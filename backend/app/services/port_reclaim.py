"""Detect and reclaim port 8000 when a prior OpenSnap / our uvicorn still holds it.

Clinic PCs often leave a leftover OpenSnap.exe or source-install uvicorn after an
unclean exit (Task Manager End task, crash, force-close). The next double-click
must recover without Task Manager when we clearly own the listener.

Windows EXE notes:
- ``psutil`` must be bundled (PyInstaller often misses lazy imports).
- ``psutil.net_connections()`` frequently returns ``pid=None`` without elevation;
  we therefore also use the IP Helper TCP table, per-process connection scans,
  and OpenSnap.exe process-name fallbacks when ``/api/health`` proves ownership.
"""

from __future__ import annotations

import json
import logging
import os
import socket
import sys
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


def request_graceful_shutdown(port: int, desktop_token: str, timeout: float = 8.0) -> str:
    """Ask a live OpenSnap instance to quit via the authenticated shutdown API.

    Returns:
        ``ok`` — server accepted shutdown
        ``recording`` — 409, active recording (do not force-kill)
        ``failed`` — could not confirm acceptance
        ``gone`` — connection dropped in a way that usually means exit started
    """
    # Try with token first, then without (deps allow missing token on localhost).
    header_sets: list[dict[str, str]] = [{"X-Desktop-Token": desktop_token}, {}]
    last = "failed"
    for headers in header_sets:
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/system/shutdown",
            method="POST",
            headers=headers,
            data=b"",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as res:
                body = json.load(res)
                return "ok" if body.get("shutting_down") else "failed"
        except urllib.error.HTTPError as exc:
            if exc.code == 409:
                logger.warning("Graceful shutdown refused: recording in progress on port %s", port)
                return "recording"
            logger.info("Graceful shutdown HTTP %s on port %s", exc.code, port)
            last = "failed"
            continue
        except Exception as exc:  # noqa: BLE001
            # Camera release can outlive the HTTP response; a reset/refused often means
            # the leftover already began exiting.
            msg = str(exc).lower()
            if any(token in msg for token in ("reset", "refused", "closed", "timed out", "timeout")):
                logger.info(
                    "Graceful shutdown connection dropped on port %s (%s); treating as in-progress",
                    port,
                    exc,
                )
                return "gone"
            logger.info("Graceful shutdown failed on port %s: %s", port, exc)
            last = "failed"
    return last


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


def _owner_from_pid(pid: int) -> Optional[PortOwner]:
    if not pid or pid <= 0:
        return None
    name = f"pid-{pid}"
    cmdline = ""
    try:
        import psutil

        proc = psutil.Process(pid)
        name = _name_of(proc) or name
        cmdline = _cmdline_of(proc)
    except Exception:  # noqa: BLE001
        # Without psutil, still try Windows image name.
        if sys.platform == "win32":
            name = _windows_image_name(pid) or name
    return PortOwner(
        pid=pid,
        name=name,
        cmdline=cmdline,
        is_ours=looks_like_ours(name, cmdline),
    )


def _windows_image_name(pid: int) -> str:
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.windll.kernel32
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            return ""
        try:
            buf = ctypes.create_unicode_buffer(260)
            size = wintypes.DWORD(len(buf))
            if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
                path = buf.value or ""
                return path.replace("/", "\\").rsplit("\\", 1)[-1].lower()
        finally:
            kernel32.CloseHandle(handle)
    except Exception:  # noqa: BLE001
        return ""
    return ""


def _pids_from_windows_tcp_table(port: int) -> list[int]:
    """Return owning PIDs for TCP listeners on ``port`` via IP Helper (no admin needed for local)."""
    if sys.platform != "win32":
        return []
    try:
        import ctypes
        from ctypes import wintypes

        class MIB_TCPROW_OWNER_PID(ctypes.Structure):
            _fields_ = [
                ("dwState", wintypes.DWORD),
                ("dwLocalAddr", wintypes.DWORD),
                ("dwLocalPort", wintypes.DWORD),
                ("dwRemoteAddr", wintypes.DWORD),
                ("dwRemotePort", wintypes.DWORD),
                ("dwOwningPid", wintypes.DWORD),
            ]

        class MIB_TCPTABLE_OWNER_PID(ctypes.Structure):
            _fields_ = [
                ("dwNumEntries", wintypes.DWORD),
                ("table", MIB_TCPROW_OWNER_PID * 1),
            ]

        AF_INET = 2
        TCP_TABLE_OWNER_PID_LISTENER = 3
        ERROR_INSUFFICIENT_BUFFER = 122

        iphlpapi = ctypes.windll.iphlpapi
        size = wintypes.DWORD(0)
        ret = iphlpapi.GetExtendedTcpTable(
            None,
            ctypes.byref(size),
            True,
            AF_INET,
            TCP_TABLE_OWNER_PID_LISTENER,
            0,
        )
        if ret != ERROR_INSUFFICIENT_BUFFER or size.value <= 0:
            return []

        buf = ctypes.create_string_buffer(size.value)
        ret = iphlpapi.GetExtendedTcpTable(
            buf,
            ctypes.byref(size),
            True,
            AF_INET,
            TCP_TABLE_OWNER_PID_LISTENER,
            0,
        )
        if ret != 0:
            return []

        table = ctypes.cast(buf, ctypes.POINTER(MIB_TCPTABLE_OWNER_PID)).contents
        # Rebuild with correct row count.
        class MIB_TCPTABLE_OWNER_PID_N(ctypes.Structure):
            _fields_ = [
                ("dwNumEntries", wintypes.DWORD),
                ("table", MIB_TCPROW_OWNER_PID * table.dwNumEntries),
            ]

        typed = ctypes.cast(buf, ctypes.POINTER(MIB_TCPTABLE_OWNER_PID_N)).contents
        pids: list[int] = []
        seen: set[int] = set()
        want = int(port)
        for i in range(typed.dwNumEntries):
            row = typed.table[i]
            # dwLocalPort is network byte order.
            local_port = socket.ntohs(row.dwLocalPort & 0xFFFF)
            if local_port != want:
                continue
            pid = int(row.dwOwningPid)
            if pid and pid not in seen:
                seen.add(pid)
                pids.append(pid)
        return pids
    except Exception as exc:  # noqa: BLE001
        logger.debug("Windows TCP table lookup failed: %s", exc)
        return []


def _pids_listening_via_process_scan(port: int) -> list[int]:
    """Scan each process's connections — often works when net_connections hides foreign PIDs."""
    try:
        import psutil
    except ImportError:
        return []

    want = int(port)
    pids: list[int] = []
    seen: set[int] = set()
    try:
        for proc in psutil.process_iter(["pid"]):
            pid = int(proc.info.get("pid") or 0)
            if not pid or pid in seen or pid == os.getpid():
                continue
            try:
                for conn in proc.connections(kind="inet"):
                    if conn.status != "LISTEN":
                        continue
                    if not conn.laddr or int(conn.laddr.port) != want:
                        continue
                    seen.add(pid)
                    pids.append(pid)
                    break
            except (psutil.AccessDenied, psutil.NoSuchProcess, Exception):  # noqa: BLE001
                continue
    except Exception as exc:  # noqa: BLE001
        logger.debug("Per-process connection scan failed: %s", exc)
    return pids


def _opensnap_process_pids() -> list[int]:
    """PIDs whose image/cmdline looks like OpenSnap (excluding this process)."""
    pids: list[int] = []
    seen: set[int] = set()
    me = os.getpid()

    try:
        import psutil

        for proc in psutil.process_iter(["pid", "name", "cmdline"]):
            pid = int(proc.info.get("pid") or 0)
            if not pid or pid == me or pid in seen:
                continue
            name = (proc.info.get("name") or "").lower()
            try:
                cmdline = " ".join(proc.info.get("cmdline") or []).lower()
            except Exception:  # noqa: BLE001
                cmdline = ""
            if looks_like_ours(name, cmdline):
                seen.add(pid)
                pids.append(pid)
    except ImportError:
        pass
    except Exception as exc:  # noqa: BLE001
        logger.debug("psutil OpenSnap process scan failed: %s", exc)

    if sys.platform == "win32":
        for pid in _windows_snapshot_opensnap_pids():
            if pid != me and pid not in seen:
                seen.add(pid)
                pids.append(pid)
    return pids


def _windows_snapshot_opensnap_pids() -> list[int]:
    if sys.platform != "win32":
        return []
    try:
        import ctypes
        from ctypes import wintypes

        TH32CS_SNAPPROCESS = 0x00000002
        INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

        class PROCESSENTRY32W(ctypes.Structure):
            _fields_ = [
                ("dwSize", wintypes.DWORD),
                ("cntUsage", wintypes.DWORD),
                ("th32ProcessID", wintypes.DWORD),
                ("th32DefaultHeapID", ctypes.POINTER(ctypes.c_ulong)),
                ("th32ModuleID", wintypes.DWORD),
                ("cntThreads", wintypes.DWORD),
                ("th32ParentProcessID", wintypes.DWORD),
                ("pcPriClassBase", ctypes.c_long),
                ("dwFlags", wintypes.DWORD),
                ("szExeFile", wintypes.WCHAR * 260),
            ]

        kernel32 = ctypes.windll.kernel32
        snap = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
        if snap == INVALID_HANDLE_VALUE:
            return []
        try:
            entry = PROCESSENTRY32W()
            entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
            pids: list[int] = []
            if not kernel32.Process32FirstW(snap, ctypes.byref(entry)):
                return []
            while True:
                name = (entry.szExeFile or "").lower()
                if looks_like_ours(name, ""):
                    pid = int(entry.th32ProcessID)
                    if pid and pid != os.getpid():
                        pids.append(pid)
                if not kernel32.Process32NextW(snap, ctypes.byref(entry)):
                    break
            return pids
        finally:
            kernel32.CloseHandle(snap)
    except Exception as exc:  # noqa: BLE001
        logger.debug("Toolhelp32 OpenSnap scan failed: %s", exc)
        return []


def _pids_from_netstat(port: int) -> list[int]:
    """Parse ``netstat -ano`` for LISTENING owners of ``port`` (Windows clinic fallback)."""
    if sys.platform != "win32":
        return []
    try:
        import re
        import subprocess

        completed = subprocess.run(
            ["netstat", "-ano", "-p", "tcp"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if completed.returncode not in (0, 1):
            return []
        # Local address ends with :port; state LISTENING; last column is PID.
        pattern = re.compile(
            rf"^\s*TCP\s+\S+:{int(port)}\s+\S+\s+LISTENING\s+(\d+)\s*$",
            re.IGNORECASE | re.MULTILINE,
        )
        pids: list[int] = []
        seen: set[int] = set()
        for match in pattern.finditer(completed.stdout or ""):
            pid = int(match.group(1))
            if pid and pid not in seen:
                seen.add(pid)
                pids.append(pid)
        return pids
    except Exception as exc:  # noqa: BLE001
        logger.debug("netstat PID lookup failed: %s", exc)
        return []


def _pids_to_preserve() -> set[int]:
    """This process and its parent/children — never kill our own launch tree."""
    me = os.getpid()
    preserve = {me}
    try:
        import psutil

        proc = psutil.Process(me)
        parent = proc.ppid()
        if parent:
            preserve.add(int(parent))
        for child in proc.children(recursive=True):
            try:
                preserve.add(int(child.pid))
            except Exception:  # noqa: BLE001
                continue
    except Exception:  # noqa: BLE001
        pass
    return preserve


def listeners_on_port(port: int) -> list[PortOwner]:
    """Return processes with a LISTEN socket on ``port`` (best-effort)."""
    owners: list[PortOwner] = []
    seen: set[int] = set()

    def _add(pid: int) -> None:
        if not pid or pid in seen:
            return
        owner = _owner_from_pid(pid)
        if owner is None:
            return
        seen.add(pid)
        owners.append(owner)

    # 1) Windows IP Helper — most reliable PID source for clinic EXE launches.
    for pid in _pids_from_windows_tcp_table(port):
        _add(pid)

    # 2) netstat -ano (works when IP Helper ctypes path fails in some EXE builds).
    for pid in _pids_from_netstat(port):
        _add(pid)

    # 3) psutil global table (may omit PIDs without elevation).
    try:
        import psutil

        try:
            for conn in psutil.net_connections(kind="inet"):
                if conn.status != "LISTEN":
                    continue
                if not conn.laddr or int(conn.laddr.port) != int(port):
                    continue
                _add(int(conn.pid) if conn.pid else 0)
        except Exception as exc:  # noqa: BLE001
            logger.warning("psutil.net_connections failed for port %s: %s", port, exc)
    except ImportError:
        logger.warning("psutil unavailable; using OS fallbacks for port %s owners", port)

    # 4) Per-process connection scan fills gaps when global table hides PIDs.
    for pid in _pids_listening_via_process_scan(port):
        _add(pid)

    return owners


def _terminate_pid_windows(pid: int) -> bool:
    try:
        import ctypes

        kernel32 = ctypes.windll.kernel32
        PROCESS_TERMINATE = 0x0001
        handle = kernel32.OpenProcess(PROCESS_TERMINATE, False, int(pid))
        if not handle:
            return False
        try:
            ok = bool(kernel32.TerminateProcess(handle, 1))
            return ok
        finally:
            kernel32.CloseHandle(handle)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Windows TerminateProcess failed for pid=%s: %s", pid, exc)
        return False


def terminate_pid(pid: int, timeout: float = 4.0, *, trust_health: bool = False) -> bool:
    """Terminate one process; escalate to kill if it ignores SIGTERM/TerminateProcess.

    When ``trust_health`` is True, ``/api/health`` already proved the listener is
    OpenSnap — allow killing the port owner even if the image name is opaque
    (AccessDenied cmdline, generic python.exe, etc.).
    """
    if pid <= 0 or pid in _pids_to_preserve():
        return False

    name = f"pid-{pid}"
    cmdline = ""
    try:
        import psutil

        proc = psutil.Process(pid)
        name = _name_of(proc) or name
        cmdline = _cmdline_of(proc)
        if not trust_health and not looks_like_ours(name, cmdline):
            logger.error("Refusing to kill non-OpenSnap pid=%s name=%s", pid, name)
            return False
        logger.warning(
            "Terminating leftover OpenSnap process pid=%s name=%s trust_health=%s",
            pid,
            name,
            trust_health,
        )
        proc.terminate()
        try:
            proc.wait(timeout=timeout)
            return True
        except psutil.TimeoutExpired:
            logger.warning("Force-killing leftover OpenSnap process pid=%s", pid)
            proc.kill()
            proc.wait(timeout=2)
            return True
    except ImportError:
        name = _windows_image_name(pid) or name
        if not trust_health and not looks_like_ours(name, cmdline):
            logger.error("Refusing to kill non-OpenSnap pid=%s name=%s", pid, name)
            return False
        logger.warning("Terminating leftover OpenSnap process pid=%s name=%s (no psutil)", pid, name)
        if _terminate_pid_windows(pid):
            deadline = time.time() + timeout
            while time.time() < deadline:
                try:
                    import ctypes

                    handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, int(pid))
                    if not handle:
                        return True
                    ctypes.windll.kernel32.CloseHandle(handle)
                except Exception:  # noqa: BLE001
                    return True
                time.sleep(0.1)
            return True
        return False
    except Exception as exc:  # noqa: BLE001
        logger.warning("Could not terminate pid=%s via psutil: %s", pid, exc)
        if trust_health or looks_like_ours(name, cmdline) or looks_like_ours(_windows_image_name(pid), ""):
            return _terminate_pid_windows(pid)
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

    Order: graceful HTTP shutdown → wait → terminate our PIDs (port owners and,
    when health proves OpenSnap, sibling OpenSnap.exe processes) → wait.
    """
    if not port_is_open(host, port):
        return ReclaimResult(reclaimed=True, message="Port is free.", owners=[])

    health = opensnap_health(port)
    owners = listeners_on_port(port)
    ours = [o for o in owners if o.is_ours]
    foreign = [o for o in owners if not o.is_ours]

    # Health proves ownership even when we cannot yet name the process.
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
        shutdown = request_graceful_shutdown(port, desktop_token)
        if shutdown == "recording":
            return ReclaimResult(
                reclaimed=False,
                message=(
                    f"OpenSnap is already recording on port {port}.\n\n"
                    "Stop the recording (or use Quit OpenSnap) before starting again."
                ),
                owners=owners,
            )
        if shutdown in ("ok", "gone"):
            # Short wait — if camera release hangs, fall through to force-kill.
            if wait_until_port_free(host, port, timeout=4.0):
                return ReclaimResult(
                    reclaimed=True,
                    message=f"Previous OpenSnap on port {port} shut down cleanly.",
                    owners=owners,
                )

    preserve = _pids_to_preserve()

    # Build terminate targets.
    # When health proves OpenSnap owns the port, ANY listener PID on that port is
    # a valid kill target (opaque python.exe / AccessDenied cmdline still counts).
    targets_by_pid: dict[int, PortOwner] = {}
    for owner in ours:
        if owner.pid not in preserve:
            targets_by_pid[owner.pid] = owner
    if health_is_ours:
        for owner in owners:
            if owner.pid not in preserve:
                targets_by_pid[owner.pid] = owner

    if health_is_ours or ours:
        for pid in _opensnap_process_pids():
            if pid in preserve or pid in targets_by_pid:
                continue
            owner = _owner_from_pid(pid)
            if owner is None:
                continue
            if owner.is_ours or health_is_ours:
                targets_by_pid[pid] = owner

    targets = list(targets_by_pid.values())

    if not targets and health_is_ours:
        # Refresh every PID source once more (TCP table / netstat / process scan).
        owners = listeners_on_port(port)
        for owner in owners:
            if owner.pid not in preserve:
                targets_by_pid[owner.pid] = owner
        for pid in _opensnap_process_pids():
            if pid in preserve or pid in targets_by_pid:
                continue
            owner = _owner_from_pid(pid)
            if owner is not None:
                targets_by_pid[pid] = owner
        # Raw netstat / TCP table PIDs even if owner naming failed.
        for pid in _pids_from_windows_tcp_table(port) + _pids_from_netstat(port):
            if pid in preserve or pid in targets_by_pid:
                continue
            owner = _owner_from_pid(pid) or PortOwner(
                pid=pid, name=f"pid-{pid}", cmdline="", is_ours=True
            )
            targets_by_pid[pid] = owner
        targets = list(targets_by_pid.values())

    if not targets and health_is_ours:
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
        if owner.pid in preserve:
            continue
        killed_any = (
            terminate_pid(owner.pid, trust_health=health_is_ours or owner.is_ours) or killed_any
        )

    if killed_any and wait_until_port_free(host, port, timeout=10.0):
        return ReclaimResult(
            reclaimed=True,
            message=f"Reclaimed port {port} from a leftover OpenSnap process.",
            owners=owners,
        )

    if not port_is_open(host, port):
        return ReclaimResult(reclaimed=True, message="Port is free.", owners=owners)

    if port_is_open(host, port) and health_is_ours:
        # Final sweep: kill every discovered port PID + OpenSnap siblings again.
        sweep_pids = set(_pids_from_windows_tcp_table(port))
        sweep_pids.update(_pids_from_netstat(port))
        sweep_pids.update(_opensnap_process_pids())
        for owner in listeners_on_port(port):
            sweep_pids.add(owner.pid)
        sibling_killed = False
        for pid in sweep_pids:
            if pid in preserve:
                continue
            sibling_killed = terminate_pid(pid, trust_health=True) or sibling_killed
        if sibling_killed and wait_until_port_free(host, port, timeout=10.0):
            return ReclaimResult(
                reclaimed=True,
                message=f"Reclaimed port {port} from a leftover OpenSnap process.",
                owners=owners,
            )
        if wait_until_port_free(host, port, timeout=2.0):
            return ReclaimResult(reclaimed=True, message="Port freed after brief wait.", owners=owners)

    if not owners and port_is_open(host, port):
        return ReclaimResult(
            reclaimed=False,
            message=(
                f"Port {port} appears busy but OpenSnap could not identify the owner.\n\n"
                "Wait a few seconds and try again, or reboot if it keeps failing."
            ),
            owners=[],
        )

    detail = ", ".join(f"{o.name} (pid {o.pid})" for o in (targets or owners)) or "unknown"
    if any(not o.is_ours for o in owners) and not health_is_ours:
        return ReclaimResult(
            reclaimed=False,
            message=(
                f"Port {port} is in use by {detail}, which is not OpenSnap.\n\n"
                "Close that program or start OpenSnap on a different port "
                f"(OpenSnap.exe --port {port + 1})."
            ),
            owners=owners,
        )

    return ReclaimResult(
        reclaimed=False,
        message=(
            f"Could not free port {port} (still held by {detail}).\n\n"
            "End that OpenSnap process in Task Manager, then start OpenSnap.exe again."
        ),
        owners=owners,
    )
