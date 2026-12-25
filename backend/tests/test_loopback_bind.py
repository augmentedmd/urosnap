from __future__ import annotations

from app import desktop
from app.config import get_settings


def test_settings_default_host_is_loopback():
    assert get_settings().host == "127.0.0.1"


def test_desktop_run_defaults_to_loopback(monkeypatch, tmp_path):
    captured: dict[str, str] = {}

    monkeypatch.setattr(desktop, "_install_exit_handlers", lambda: None)
    monkeypatch.setattr(desktop, "_ensure_port_available", lambda port: None)
    monkeypatch.setattr(desktop, "_cleanup_runtime", lambda reason="exit": None)

    index = tmp_path / "frontend" / "dist" / "index.html"
    index.parent.mkdir(parents=True)
    index.write_text("<html></html>", encoding="utf-8")
    monkeypatch.setattr("app.paths.frontend_dist_dir", lambda: index.parent)

    class FakeConfig:
        def __init__(self, app, host, port, log_level, timeout_graceful_shutdown):
            captured["host"] = host
            captured["port"] = str(port)

    class FakeServer:
        def __init__(self, config):
            self.started = True
            self.should_exit = False
            self.force_exit = False

        def run(self):
            return None

    monkeypatch.setattr(desktop.uvicorn, "Config", FakeConfig)
    monkeypatch.setattr(desktop.uvicorn, "Server", FakeServer)

    desktop.run(port=8999, open_browser=False)
    assert captured["host"] == "127.0.0.1"


def test_desktop_cli_rejects_removed_lan_flags():
    for flag in ("--lan", "--local-only"):
        try:
            desktop.main([flag, "--no-browser"])
            raise AssertionError(f"expected SystemExit for {flag}")
        except SystemExit as exc:
            assert exc.code != 0


def _assert_api_gone(res) -> None:
    # Unmatched POST can 404/405; GET of a removed /api path may hit the SPA JSON fallback.
    if res.status_code in {404, 405}:
        return
    assert res.status_code == 200
    assert res.json() == {"detail": "Not found"}


def test_practice_phone_is_clinic_letterhead(client):
    body = client.get("/api/settings").json()
    assert body["practice_phone"] == "(631) 628-5000"
    assert "pairing_token_ttl_seconds" not in body


def test_pairing_and_remote_apis_removed(client):
    session = client.post("/api/sessions", json={"capture_source": "synthetic"}).json()
    sid = session["public_id"]
    _assert_api_gone(client.post(f"/api/sessions/{sid}/pairing"))
    _assert_api_gone(client.post("/api/pairing/claim", json={"token": "x"}))
    _assert_api_gone(client.post(f"/api/pairing/revoke?session_id={sid}"))
    _assert_api_gone(client.get("/api/remote/status"))
    _assert_api_gone(client.post("/api/remote/command", json={"command_id": "cmd_local_1", "action": "start"}))
