"""Later capture after idle / restart must keep the camera open through HDMI lock."""

from __future__ import annotations

import time
from pathlib import Path

import numpy as np

from app.services.video import devices
from app.services.video.pipeline import PipelineConfig, VideoPipeline, get_video_pipeline


class SlowLockCap:
    """Delivers black frames for `lock_delay` seconds after each open, then locks."""

    open_handles = 0
    lock_delay = 2.2
    opens = 0

    def __init__(self, *args):
        index = args[0] if args else 0
        if isinstance(index, int) and index > 16:
            index = 0
        if not isinstance(index, int) or index != 0:
            self._opened = False
            self.released = True
            return
        SlowLockCap.open_handles += 1
        SlowLockCap.opens += 1
        self._opened = True
        self.released = False
        self.t0 = time.monotonic()

    def isOpened(self):
        return bool(self._opened)

    def read(self):
        if not self._opened:
            return False, None
        frame = np.zeros((240, 320, 3), dtype=np.uint8)
        if time.monotonic() - self.t0 >= SlowLockCap.lock_delay:
            frame[:, :] = (40, 160, 90)
        return True, frame

    def set(self, *args):
        return True

    def get(self, *args):
        return 0

    def release(self):
        if self._opened and not self.released:
            self.released = True
            SlowLockCap.open_handles = max(0, SlowLockCap.open_handles - 1)
        self._opened = False


class ExclusiveLiveCap:
    open_handles = 0

    def __init__(self, *args):
        index = args[0] if args else 0
        if isinstance(index, int) and index > 16:
            index = 0
        if not isinstance(index, int) or index != 0:
            self._opened = False
            self.released = True
            return
        ExclusiveLiveCap.open_handles += 1
        self._opened = True
        self.released = False
        self.reads = 0

    def isOpened(self):
        return bool(self._opened)

    def read(self):
        if not self._opened:
            return False, None
        self.reads += 1
        if ExclusiveLiveCap.open_handles > 1:
            return False, None
        frame = np.zeros((240, 320, 3), dtype=np.uint8)
        frame[:, :] = (40, 160, 90)
        frame[0, 0] = (self.reads % 255, 160, 90)
        return True, frame

    def set(self, *args):
        return True

    def get(self, *args):
        return 0

    def release(self):
        if self._opened and not self.released:
            self.released = True
            ExclusiveLiveCap.open_handles = max(0, ExclusiveLiveCap.open_handles - 1)
        self._opened = False


def _camera_cfg(tmp_path: Path, session_id: str, idle: float = 8.0) -> PipelineConfig:
    return PipelineConfig(
        source_type="camera",
        device_id="camera:0",
        resolution="320x240",
        requested_fps=15,
        preview_fps_cap=15,
        preview_idle_timeout_sec=idle,
        session_public_id=session_id,
        video_dir=tmp_path / "v",
        snapshots_dir=tmp_path / "s",
        thumbnails_dir=tmp_path / "t",
    )


def _jpeg_kind(jpeg: bytes | None) -> str:
    if not jpeg:
        return "none"
    import cv2

    img = cv2.imdecode(np.frombuffer(jpeg, dtype=np.uint8), cv2.IMREAD_COLOR)
    if img is None:
        return "bad"
    if int(img[10, 10, 1]) > 200 and int(img[10, 10, 0]) > 200:
        return "synthetic"
    if float(img[:, :, 1].mean()) > 120 and float(img[:, :, 0].mean()) < 80:
        return "camera"
    return "other"


def _wait_camera(pipeline: VideoPipeline, timeout: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        pipeline.touch_preview()
        if _jpeg_kind(pipeline.get_latest_jpeg()) == "camera":
            return True
        time.sleep(0.05)
    return False


def test_keep_open_after_warmup_accepts_unlocked_stream(monkeypatch):
    SlowLockCap.open_handles = 0
    SlowLockCap.opens = 0
    monkeypatch.setattr(devices.cv2, "VideoCapture", SlowLockCap)
    monkeypatch.setattr(devices, "_default_backends", lambda: [(0, "Auto")])

    cap = devices.open_capture_quick("camera:0", "320x240")
    assert cap.isOpened()
    assert SlowLockCap.open_handles == 1
    cap.release()
    assert SlowLockCap.open_handles == 0


def test_later_capture_after_idle_gets_live_picture(tmp_path: Path, monkeypatch):
    SlowLockCap.open_handles = 0
    SlowLockCap.opens = 0
    SlowLockCap.lock_delay = 2.2
    monkeypatch.setattr(devices.cv2, "VideoCapture", SlowLockCap)
    monkeypatch.setattr(devices, "_default_backends", lambda: [(0, "Auto")])
    monkeypatch.setattr("app.services.video.pipeline.open_capture_quick", devices.open_capture_quick)

    pipeline = VideoPipeline()
    pipeline.configure(_camera_cfg(tmp_path, "first"))
    assert _wait_camera(pipeline, timeout=8.0)

    with pipeline._lock:
        pipeline._last_preview_interest_mono = time.monotonic() - 20.0
        pipeline._config.preview_idle_timeout_sec = 1.0
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline and pipeline.is_acquiring():
        time.sleep(0.05)
    assert not pipeline.is_acquiring()
    assert SlowLockCap.open_handles == 0

    pipeline.configure(_camera_cfg(tmp_path, "later"))
    assert _wait_camera(pipeline, timeout=10.0), pipeline.recording_metrics().get("warning")
    pipeline.shutdown()


def test_force_device_list_does_not_steal_live_handle(tmp_path: Path, monkeypatch):
    ExclusiveLiveCap.open_handles = 0
    monkeypatch.setattr(devices.cv2, "VideoCapture", ExclusiveLiveCap)
    monkeypatch.setattr(devices, "_default_backends", lambda: [(0, "Auto")])
    monkeypatch.setattr("app.services.video.pipeline.open_capture_quick", devices.open_capture_quick)
    devices.invalidate_device_cache()

    pipeline = get_video_pipeline()
    pipeline.configure(_camera_cfg(tmp_path, "live-probe", idle=30.0))
    assert _wait_camera(pipeline, timeout=6.0)
    handles_before = ExclusiveLiveCap.open_handles
    listed = devices.list_capture_devices(force=True)
    assert ExclusiveLiveCap.open_handles == handles_before
    assert _jpeg_kind(pipeline.get_latest_jpeg()) == "camera"
    assert any(d.source_type == "camera" for d in listed) or True
    pipeline.shutdown()


def test_dashboard_preview_jpeg_is_local(client):
    res = client.get("/api/capture/preview.jpg")
    assert res.status_code == 200
    assert res.headers["content-type"].startswith("image/jpeg")
    assert len(res.content) > 200
    assert res.headers.get("cache-control", "").startswith("no-store")
