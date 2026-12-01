from __future__ import annotations

import sys

from app import desktop


def test_windowed_exe_logs_to_file(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "stdout", None)
    monkeypatch.setattr(sys, "stderr", None)
    desktop._redirect_output_if_windowed(tmp_path / "logs")
    try:
        print("hello from windowed exe")
        sys.stdout.flush()
        assert "hello from windowed exe" in (tmp_path / "logs" / "opensnap.log").read_text()
        assert sys.stderr is sys.stdout
    finally:
        sys.stdout.close()


def test_second_launch_reclaims_then_starts(monkeypatch, tmp_path):
    """Double-click while a prior OpenSnap is up must reclaim and start fresh — no dialog."""
    calls = {"reclaim": 0, "run": 0, "errors": []}

    monkeypatch.setattr(desktop, "_running_opensnap", lambda port: True)
    monkeypatch.setattr(desktop, "_ui_is_served", lambda port: True)
    monkeypatch.setattr(desktop, "_install_exit_handlers", lambda: None)
    monkeypatch.setattr(desktop, "_show_error", calls["errors"].append)
    monkeypatch.setattr(desktop, "port_is_open", lambda host, port, timeout=0.25: True)

    def fake_ensure(port):
        calls["reclaim"] += 1

    monkeypatch.setattr(desktop, "_ensure_port_available", fake_ensure)

    index = tmp_path / "frontend" / "dist" / "index.html"
    index.parent.mkdir(parents=True)
    index.write_text("<html></html>", encoding="utf-8")
    monkeypatch.setattr("app.paths.frontend_dist_dir", lambda: index.parent)
    monkeypatch.setattr(
        desktop.uvicorn.Server,
        "run",
        lambda self: calls.__setitem__("run", calls["run"] + 1),
    )
    monkeypatch.setattr(desktop, "_cleanup_runtime", lambda reason="exit": None)

    desktop.run(port=8999, open_browser=False)
    assert calls["reclaim"] == 1
    assert calls["run"] == 1
    assert calls["errors"] == []


def test_api_without_ui_reclaims_then_starts(monkeypatch, tmp_path):
    """Leftover uvicorn/API-only OpenSnap must be reclaimed — no Task Manager dialog."""
    calls = {"reclaim": 0, "run": 0}

    monkeypatch.setattr(desktop, "_running_opensnap", lambda port: True)
    monkeypatch.setattr(desktop, "_ui_is_served", lambda port: False)
    monkeypatch.setattr(desktop, "_install_exit_handlers", lambda: None)
    monkeypatch.setattr(desktop, "_show_error", lambda message: None)
    monkeypatch.setattr(
        desktop,
        "reclaim_our_listener",
        lambda **kwargs: type(
            "R",
            (),
            {"reclaimed": True, "message": "reclaimed", "owners": []},
        )(),
    )

    def fake_ensure(port):
        calls["reclaim"] += 1
        # After reclaim, port is free — ensure just returns.
        return None

    monkeypatch.setattr(desktop, "_ensure_port_available", fake_ensure)

    index = tmp_path / "frontend" / "dist" / "index.html"
    index.parent.mkdir(parents=True)
    index.write_text("<html></html>", encoding="utf-8")
    monkeypatch.setattr("app.paths.frontend_dist_dir", lambda: index.parent)
    monkeypatch.setattr(
        desktop.uvicorn.Server,
        "run",
        lambda self: calls.__setitem__("run", calls["run"] + 1),
    )
    monkeypatch.setattr(desktop, "_cleanup_runtime", lambda reason="exit": None)

    desktop.run(port=8999, open_browser=False)
    assert calls["reclaim"] == 1
    assert calls["run"] == 1


def test_ensure_port_raises_without_dialog(monkeypatch):
    """Helpers raise; main() owns the single MessageBox (clinic saw the dialog twice)."""
    messages: list[str] = []
    monkeypatch.setattr(desktop, "port_is_open", lambda host, port, timeout=0.25: True)
    monkeypatch.setattr(desktop, "_running_opensnap", lambda port: False)

    def fake_reclaim(port, **kwargs):
        return type(
            "R",
            (),
            {
                "reclaimed": False,
                "message": "Port 8000 is in use by chrome.exe (pid 1), which is not OpenSnap.",
                "owners": [],
            },
        )()

    monkeypatch.setattr(desktop, "reclaim_our_listener", fake_reclaim)
    monkeypatch.setattr(desktop, "_show_error", messages.append)
    try:
        desktop._ensure_port_available(8000)
        raise AssertionError("expected OSError")
    except OSError as exc:
        assert "not OpenSnap" in str(exc)
    assert messages == []


def test_main_shows_port_error_once(monkeypatch):
    messages: list[str] = []
    monkeypatch.setattr(
        desktop,
        "run",
        lambda **kwargs: (_ for _ in ()).throw(
            OSError(
                "Port 8000 still has an OpenSnap API that did not exit after Quit.\n\n"
                "End OpenSnap.exe (or the leftover uvicorn) in Task Manager, then try again."
            )
        ),
    )
    monkeypatch.setattr(desktop, "_show_error", messages.append)
    assert desktop.main(["--no-browser"]) == 1
    assert len(messages) == 1
    assert "OpenSnap API" in messages[0]


def test_cleanup_runtime_shuts_down_pipeline(monkeypatch):
    desktop._cleanup_done = False
    calls: list[str] = []

    class FakePipe:
        def shutdown(self):
            calls.append("shutdown")

    monkeypatch.setattr(
        "app.services.video.pipeline.get_video_pipeline",
        lambda: FakePipe(),
    )
    desktop._active_server = None
    desktop._cleanup_runtime("test")
    assert calls == ["shutdown"]
    # Idempotent
    desktop._cleanup_runtime("test-again")
    assert calls == ["shutdown"]


def test_shutdown_endpoint(client):
    from app.main import app

    # Ensure no leftover server from other tests on the shared app.
    if hasattr(app.state, "uvicorn_server"):
        del app.state.uvicorn_server

    assert client.post("/api/system/shutdown").status_code == 501

    class FakeServer:
        should_exit = False
        force_exit = False

    app.state.uvicorn_server = FakeServer()
    try:
        res = client.post("/api/system/shutdown")
        assert res.status_code == 200
        assert app.state.uvicorn_server.should_exit is True
    finally:
        if hasattr(app.state, "uvicorn_server"):
            del app.state.uvicorn_server
