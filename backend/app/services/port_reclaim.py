"""Detect and reclaim port 8000 when a prior OpenSnap / our uvicorn still holds it.

Clinic PCs often leave a leftover OpenSnap.exe or source-install uvicorn after an
unclean exit (Task Manager End task, crash, force-close). The next double-click
must recover without Task Manager when we clearly own the listener.
"""

from __future__ import annotations

import json
import logging
import os
import socket
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Optional

logger = logging.getLogger("opensnap.port_reclaim")

# Process identity heuristics — never kill a PID that fails these checks.
_OUR_EXE_NAMES = {
    "opensnap.exe",
    "opensnap",
}


@dataclass(frozen=True)
class PortOwner:
    pid: int
    name: str
    cmdline: str
    is_ours: bool


def port_is_open(host: str, port: int, timeout: float = 0.25) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(timeout)
        return sock.connect_ex((host, port)) == 0


def wait_until_port_free(host: str, port: int, timeout: float = 8.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if not port_is_open(host, port):
            return True
        time.sleep(0.15)
    return not port_is_open(host, port)


def opensnap_health(port: int, timeout: float = 1.5) -> Optional[dict]:
    """Return /api/health JSON when an OpenSnap-compatible service answers."""
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=timeout) as res:
            data = json.load(res)
            if isinstance(data, dict) and data.get("service"):
                return data
    except Exception:  # noqa: BLE001
        return None
    return None


def request_graceful_shutdown(port: int, desktop_token: str, timeout: float = 2.0) -> bool:
    """Ask a live OpenSnap instance to quit via the authenticated shutdown API."""
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/system/shutdown",
        method="POST",
        headers={"X-Desktop-Token": desktop_token},
        data=b"",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as res:
            body = json.load(res)
            return bool(body.get("shutting_down"))
    except urllib.error.HTTPError as exc:
        # 409 = recording in progress — do not force-kill over an active take.
        if exc.code == 409:
            logger.warning("Graceful shutdown refused: recording in progress on port %s", port)
            return False
        logger.info("Graceful shutdown HTTP %s on port %s", exc.code, port)
        return False
    except Exception as exc:  # noqa: BLE001
        logger.info("Graceful shutdown failed on port %s: %s", port, exc)
        return False


def _cmdline_of(proc) -> str:
    try:
        parts = proc.cmdline() or []
        return " ".join(parts).lower()
    except Exception:  # noqa: BLE001
        return ""


def _name_of(proc) -> str:
    try:
        return (proc.name() or "").lower()
    except Exception:  # noqa: BLE001
        return ""


def looks_like_ours(name: str, cmdline: str) -> bool:
    n = (name or "").lower()
    c = (cmdline or "").lower()
    if n in _OUR_EXE_NAMES or n.startswith("opensnap"):
        return True
    # python/uvicorn only when command line clearly points at this app.
    # Avoid substring traps like "otherapp.main:app" matching "app.main:app".
    if "opensnap" in c or "urosnap" in c or "opensnap_desktop" in c:
        return True
    if "app.desktop" in c or "-m app.main" in c:
        return True
    # Exact module form used by clinic source installs / docs.
    if "uvicorn app.main:app" in c or "uvicorn app.main " in c:
        return True
    return False


def listeners_on_port(port: int) -> list[PortOwner]:
    """Return processes with a LISTEN socket on ``port`` (best-effort)."""
    try:
        import psutil
    except ImportError:
        logger.warning("psutil unavailable; cannot inspect port %s owners", port)
        return []

    owners: list[PortOwner] = []
    seen: set[int] = set()
    try:
        for conn in psutil.net_connections(kind="inet"):
            if conn.status != "LISTEN":
                continue
            if not conn.laddr or int(conn.laddr.port) != int(port):
                continue
            pid = conn.pid
            if not pid or pid in seen:
                continue
            seen.add(pid)
            try:
                proc = psutil.Process(pid)
                name = _name_of(proc)
                cmdline = _cmdline_of(proc)
            except Exception:  # noqa: BLE001
                name, cmdline = f"pid-{pid}", ""
            owners.append(
                PortOwner(
                    pid=pid,
                    name=name or f"pid-{pid}",
                    cmdline=cmdline,
                    is_ours=looks_like_ours(name, cmdline),
                )
            )
    except Exception as exc:  # noqa: BLE001
        logger.warning("Failed to list listeners on port %s: %s", port, exc)
    return owners


def terminate_pid(pid: int, timeout: float = 4.0) -> bool:
    """Terminate one process; escalate to kill if it ignores SIGTERM/TerminateProcess."""
    if pid <= 0 or pid == os.getpid():
        return False
    try:
        import psutil

        proc = psutil.Process(pid)
        name = _name_of(proc)
        cmdline = _cmdline_of(proc)
        if not looks_like_ours(name, cmdline):
            logger.error("Refusing to kill non-OpenSnap pid=%s name=%s", pid, name)
            return False
        logger.warning("Terminating leftover OpenSnap process pid=%s name=%s", pid, name)
        proc.terminate()
        try:
            proc.wait(timeout=timeout)
            return True
        except psutil.TimeoutExpired:
            logger.warning("Force-killing leftover OpenSnap process pid=%s", pid)
            proc.kill()
            proc.wait(timeout=2)
            return True
    except Exception as exc:  # noqa: BLE001
        logger.warning("Could not terminate pid=%s: %s", pid, exc)
        return False


@dataclass
class ReclaimResult:
    reclaimed: bool
    message: str
    owners: list[PortOwner]


def reclaim_our_listener(
    port: int,
    *,
    desktop_token: str,
    service_name: str,
    host: str = "127.0.0.1",
) -> ReclaimResult:
    """Free ``port`` when a prior OpenSnap owns it; refuse foreign owners.

    Order: graceful HTTP shutdown → wait → terminate our PIDs → wait.
    """
    health = opensnap_health(port)
    owners = listeners_on_port(port)
    ours = [o for o in owners if o.is_ours]
    foreign = [o for o in owners if not o.is_ours]

    # Health proves ownership even when psutil cannot name the process (permissions).
    health_is_ours = bool(health and health.get("service") == service_name)

    if foreign and not ours and not health_is_ours:
        label = ", ".join(f"{o.name} (pid {o.pid})" for o in foreign) or "unknown program"
        return ReclaimResult(
            reclaimed=False,
            message=(
                f"Port {port} is in use by {label}, which is not OpenSnap.\n\n"
                "Close that program or start OpenSnap on a different port "
                f"(OpenSnap.exe --port {port + 1})."
            ),
            owners=owners,
        )

    if health_is_ours:
        if request_graceful_shutdown(port, desktop_token):
            if wait_until_port_free(host, port, timeout=6.0):
                return ReclaimResult(
                    reclaimed=True,
                    message=f"Previous OpenSnap on port {port} shut down cleanly.",
                    owners=owners,
                )

    # Stale / crashed / API-only leftover — terminate only PIDs we identify as ours.
    targets = ours
    if not targets and health_is_ours:
        # Health said it is us but we could not map a PID — last resort: any listener
        # whose name we could not read is skipped; without a PID we cannot kill safely.
        return ReclaimResult(
            reclaimed=False,
            message=(
                f"Port {port} still has an OpenSnap API that did not exit after Quit.\n\n"
                "End OpenSnap.exe (or the leftover uvicorn) in Task Manager, then try again."
            ),
            owners=owners,
        )

    killed_any = False
    for owner in targets:
        if owner.pid == os.getpid():
            continue
        killed_any = terminate_pid(owner.pid) or killed_any

    if killed_any and wait_until_port_free(host, port, timeout=6.0):
        return ReclaimResult(
            reclaimed=True,
            message=f"Reclaimed port {port} from a leftover OpenSnap process.",
            owners=owners,
        )

    if not owners and not port_is_open(host, port):
        return ReclaimResult(reclaimed=True, message="Port is free.", owners=owners)

    if not owners and port_is_open(host, port):
        # Connect succeeds but no LISTEN pid visible — brief race / TIME_WAIT noise.
        if wait_until_port_free(host, port, timeout=2.0):
            return ReclaimResult(reclaimed=True, message="Port freed after brief wait.", owners=[])
        return ReclaimResult(
            reclaimed=False,
            message=(
                f"Port {port} appears busy but OpenSnap could not identify the owner.\n\n"
                "Wait a few seconds and try again, or reboot if it keeps failing."
            ),
            owners=[],
        )

    detail = ", ".join(f"{o.name} (pid {o.pid})" for o in owners) or "unknown"
    return ReclaimResult(
        reclaimed=False,
        message=(
            f"Could not free port {port} (still held by {detail}).\n\n"
            "End that OpenSnap process in Task Manager, then start OpenSnap.exe again."
        ),
        owners=owners,
    )
