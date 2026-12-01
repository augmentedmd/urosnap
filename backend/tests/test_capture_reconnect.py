"""POST /api/capture/reconnect — clinic Retry camera path."""

from __future__ import annotations


def test_reconnect_endpoint_restarts_acquisition(client, monkeypatch):
    calls: list[str] = []

    class FakePipe:
        def force_reconnect(self):
            calls.append("force_reconnect")
            return {
                "reconnecting": True,
                "source_type": "camera",
                "device_id": "camera:0",
                "warning": "Reconnecting capture device…",
            }

    monkeypatch.setattr(
        "app.api.routes_capture.get_video_pipeline",
        lambda: FakePipe(),
    )
    monkeypatch.setattr(
        "app.api.routes_capture.list_capture_devices",
        lambda force=False: [],
    )

    res = client.post("/api/capture/reconnect")
    assert res.status_code == 200
    body = res.json()
    assert body["ok"] is True
    assert body["reconnecting"] is True
    assert calls == ["force_reconnect"]


def test_force_reconnect_on_pipeline(tmp_path, monkeypatch):
    from app.services.video import pipeline as pipeline_mod
    from app.services.video.pipeline import PipelineConfig, VideoPipeline

    pipeline = VideoPipeline()
    restarted: list[str] = []
    rotates: list[str] = []

    def fake_restart():
        restarted.append("restart")

    monkeypatch.setattr(pipeline, "_restart_acquisition_unlocked", fake_restart)
    monkeypatch.setattr(pipeline, "_start_acquisition_unlocked", lambda: restarted.append("start"))
    monkeypatch.setattr(
        pipeline_mod,
        "rotate_backend_preference",
        lambda device_id: rotates.append(str(device_id)) or "DirectShow",
    )

    # Simulate a live thread so force_reconnect uses restart.
    class Alive:
        def is_alive(self):
            return True

        def join(self, timeout=None):
            return None

    pipeline._thread = Alive()  # type: ignore[assignment]
    pipeline._config = PipelineConfig(
        source_type="camera",
        device_id="camera:0",
        resolution="640x480",
        session_public_id="reconnect-test",
        video_dir=tmp_path / "v",
        snapshots_dir=tmp_path / "s",
        thumbnails_dir=tmp_path / "t",
    )
    pipeline._latest_jpeg = b"bad"
    out = pipeline.force_reconnect()
    assert out["reconnecting"] is True
    assert out.get("backend") == "DirectShow"
    assert restarted == ["restart"]
    assert rotates == ["camera:0"]
    assert pipeline._latest_jpeg is None
    pipeline.shutdown()


def test_devices_force_query_param(client, monkeypatch):
    seen: list[bool] = []

    def fake_list(*, force=False):
        seen.append(force)
        return []

    monkeypatch.setattr("app.api.routes_capture.list_capture_devices", fake_list)
    monkeypatch.setattr("app.api.routes_capture.invalidate_device_cache", lambda: None)
    assert client.get("/api/capture/devices").status_code == 200
    assert client.get("/api/capture/devices?force=true").status_code == 200
    assert seen == [False, True]
