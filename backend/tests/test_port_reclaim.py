"""Port ownership + reclaim helpers (clinic leftover OpenSnap / uvicorn)."""

from __future__ import annotations

from app.services import port_reclaim as pr


def test_looks_like_ours_opensnap_exe():
    assert pr.looks_like_ours("OpenSnap.exe", "") is True
    assert pr.looks_like_ours("opensnap.exe", "c:\\opensnap\\opensnap.exe") is True


def test_looks_like_ours_uvicorn_with_app_markers():
    assert pr.looks_like_ours(
        "python.exe",
        "python -m uvicorn app.main:app --port 8000",
    )
    assert pr.looks_like_ours("python.exe", "python -m app.desktop")
    assert pr.looks_like_ours(
        "python.exe",
        r"C:\urosnap\backend\.venv\Scripts\python.exe -m uvicorn app.main:app",
    )


def test_looks_like_ours_rejects_foreign():
    assert pr.looks_like_ours("chrome.exe", "") is False
    assert pr.looks_like_ours("python.exe", "python -m http.server 8000") is False
    assert pr.looks_like_ours("uvicorn.exe", "uvicorn otherapp.main:app") is False
    assert pr.looks_like_ours("python.exe", "uvicorn someapp.main:app") is False
    assert pr.looks_like_ours("python.exe", "python -m uvicorn otherapp.main:app") is False


def test_reclaim_foreign_owner_refuses_kill(monkeypatch):
    monkeypatch.setattr(pr, "port_is_open", lambda host, port, timeout=0.25: True)
    monkeypatch.setattr(pr, "opensnap_health", lambda port, timeout=1.5: None)
    monkeypatch.setattr(
        pr,
        "listeners_on_port",
        lambda port: [
            pr.PortOwner(pid=4242, name="chrome.exe", cmdline="", is_ours=False),
        ],
    )
    killed: list[int] = []
    monkeypatch.setattr(
        pr, "terminate_pid", lambda pid, timeout=4.0, trust_health=False: killed.append(pid) or True
    )

    result = pr.reclaim_our_listener(8000, desktop_token="tok", service_name="OpenSnap")
    assert result.reclaimed is False
    assert "not OpenSnap" in result.message
    assert killed == []


def test_reclaim_ours_via_graceful_shutdown(monkeypatch):
    monkeypatch.setattr(pr, "port_is_open", lambda host, port, timeout=0.25: True)
    monkeypatch.setattr(
        pr,
        "opensnap_health",
        lambda port, timeout=1.5: {"service": "OpenSnap", "status": "ok"},
    )
    monkeypatch.setattr(pr, "listeners_on_port", lambda port: [])
    monkeypatch.setattr(pr, "request_graceful_shutdown", lambda port, token, timeout=8.0: "ok")
    monkeypatch.setattr(pr, "wait_until_port_free", lambda host, port, timeout=8.0: True)

    result = pr.reclaim_our_listener(8000, desktop_token="tok", service_name="OpenSnap")
    assert result.reclaimed is True
    assert "shut down cleanly" in result.message


def test_reclaim_ours_via_graceful_gone_then_wait(monkeypatch):
    """Connection reset during Quit still counts as reclaim if the port frees."""
    monkeypatch.setattr(pr, "port_is_open", lambda host, port, timeout=0.25: True)
    monkeypatch.setattr(
        pr,
        "opensnap_health",
        lambda port, timeout=1.5: {"service": "OpenSnap", "status": "ok"},
    )
    monkeypatch.setattr(pr, "listeners_on_port", lambda port: [])
    monkeypatch.setattr(pr, "request_graceful_shutdown", lambda port, token, timeout=8.0: "gone")
    monkeypatch.setattr(pr, "wait_until_port_free", lambda host, port, timeout=8.0: True)

    result = pr.reclaim_our_listener(8000, desktop_token="tok", service_name="OpenSnap")
    assert result.reclaimed is True


def test_reclaim_recording_refuses_force_kill(monkeypatch):
    monkeypatch.setattr(pr, "port_is_open", lambda host, port, timeout=0.25: True)
    monkeypatch.setattr(
        pr,
        "opensnap_health",
        lambda port, timeout=1.5: {"service": "OpenSnap", "status": "ok"},
    )
    monkeypatch.setattr(
        pr,
        "listeners_on_port",
        lambda port: [
            pr.PortOwner(pid=99, name="opensnap.exe", cmdline="OpenSnap.exe", is_ours=True),
        ],
    )
    killed: list[int] = []
    monkeypatch.setattr(
        pr, "terminate_pid", lambda pid, timeout=4.0, trust_health=False: killed.append(pid) or True
    )
    monkeypatch.setattr(pr, "request_graceful_shutdown", lambda port, token, timeout=8.0: "recording")

    result = pr.reclaim_our_listener(8000, desktop_token="tok", service_name="OpenSnap")
    assert result.reclaimed is False
    assert "recording" in result.message.lower()
    assert killed == []


def test_reclaim_health_ours_terminates_sibling_when_port_pid_hidden(monkeypatch):
    """Clinic bug: health proves OpenSnap but net_connections hides the PID."""
    monkeypatch.setattr(pr, "port_is_open", lambda host, port, timeout=0.25: True)
    monkeypatch.setattr(
        pr,
        "opensnap_health",
        lambda port, timeout=1.5: {"service": "OpenSnap", "status": "ok"},
    )
    monkeypatch.setattr(pr, "listeners_on_port", lambda port: [])
    monkeypatch.setattr(pr, "request_graceful_shutdown", lambda port, token, timeout=8.0: "failed")
    monkeypatch.setattr(pr, "_opensnap_process_pids", lambda: [77])
    monkeypatch.setattr(pr, "_pids_to_preserve", lambda: set())
    monkeypatch.setattr(
        pr,
        "_owner_from_pid",
        lambda pid: pr.PortOwner(pid=pid, name="opensnap.exe", cmdline="", is_ours=True),
    )
    monkeypatch.setattr(pr, "terminate_pid", lambda pid, timeout=4.0, trust_health=False: pid == 77)
    monkeypatch.setattr(pr, "wait_until_port_free", lambda host, port, timeout=8.0: True)

    result = pr.reclaim_our_listener(8000, desktop_token="tok", service_name="OpenSnap")
    assert result.reclaimed is True
    assert "Reclaimed" in result.message


def test_reclaim_health_ours_kills_opaque_python_listener(monkeypatch):
    """Health proves OpenSnap even when the listener looks like generic python.exe."""
    monkeypatch.setattr(pr, "port_is_open", lambda host, port, timeout=0.25: True)
    monkeypatch.setattr(
        pr,
        "opensnap_health",
        lambda port, timeout=1.5: {"service": "OpenSnap", "status": "ok"},
    )
    monkeypatch.setattr(
        pr,
        "listeners_on_port",
        lambda port: [
            pr.PortOwner(pid=55, name="python.exe", cmdline="", is_ours=False),
        ],
    )
    monkeypatch.setattr(pr, "request_graceful_shutdown", lambda port, token, timeout=8.0: "failed")
    monkeypatch.setattr(pr, "_opensnap_process_pids", lambda: [])
    monkeypatch.setattr(pr, "_pids_to_preserve", lambda: set())
    killed: list[tuple[int, bool]] = []

    def fake_terminate(pid, timeout=4.0, trust_health=False):
        killed.append((pid, trust_health))
        return pid == 55

    monkeypatch.setattr(pr, "terminate_pid", fake_terminate)
    monkeypatch.setattr(pr, "wait_until_port_free", lambda host, port, timeout=8.0: True)

    result = pr.reclaim_our_listener(8000, desktop_token="tok", service_name="OpenSnap")
    assert result.reclaimed is True
    assert killed == [(55, True)]


def test_reclaim_ours_via_terminate(monkeypatch):
    monkeypatch.setattr(pr, "port_is_open", lambda host, port, timeout=0.25: True)
    monkeypatch.setattr(pr, "opensnap_health", lambda port, timeout=1.5: None)
    monkeypatch.setattr(
        pr,
        "listeners_on_port",
        lambda port: [
            pr.PortOwner(
                pid=99,
                name="opensnap.exe",
                cmdline="OpenSnap.exe",
                is_ours=True,
            ),
        ],
    )
    monkeypatch.setattr(pr, "_opensnap_process_pids", lambda: [])
    monkeypatch.setattr(pr, "_pids_to_preserve", lambda: set())
    monkeypatch.setattr(pr, "terminate_pid", lambda pid, timeout=4.0, trust_health=False: pid == 99)
    monkeypatch.setattr(pr, "wait_until_port_free", lambda host, port, timeout=8.0: True)

    result = pr.reclaim_our_listener(8999, desktop_token="tok", service_name="OpenSnap")
    assert result.reclaimed is True
    assert "Reclaimed" in result.message


def test_terminate_pid_refuses_non_ours(monkeypatch):
    class FakeProc:
        def name(self):
            return "chrome.exe"

        def cmdline(self):
            return ["chrome.exe"]

        def terminate(self):
            raise AssertionError("must not terminate")

    class FakePsutil:
        class TimeoutExpired(Exception):
            pass

        @staticmethod
        def Process(pid):
            return FakeProc()

    import sys

    monkeypatch.setitem(sys.modules, "psutil", FakePsutil)
    assert pr.terminate_pid(12345) is False


def test_terminate_pid_skips_self(monkeypatch):
    import os

    assert pr.terminate_pid(os.getpid()) is False
    assert pr.terminate_pid(0) is False
