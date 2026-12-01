"""Scrambled / rainbow preview detection and automatic capture recover."""

from __future__ import annotations

import time
from pathlib import Path

import numpy as np

from app.services.video import devices
from app.services.video import pipeline as pipeline_mod
from app.services.video.pipeline import (
    CAMERA_CORRUPT_BAD_FRAMES,
    PipelineConfig,
    VideoPipeline,
    _CORRUPT_WARNING,
)


def _soft_scope(h: int = 240, w: int = 320) -> np.ndarray:
    """Endoscopy-like circular FOV — must not look corrupt."""
    frame = np.zeros((h, w, 3), dtype=np.uint8)
    yy, xx = np.ogrid[:h, :w]
    circle = (xx - w // 2) ** 2 + (yy - h // 2) ** 2 <= (min(h, w) // 3) ** 2
    base = np.zeros((h, w, 3), dtype=np.float32)
    base[..., 0] = 55 + 20 * np.sin(xx / 18.0)
    base[..., 1] = 110 + 15 * np.cos(yy / 22.0)
    base[..., 2] = 90 + 10 * np.sin((xx + yy) / 30.0)
    frame[circle] = np.clip(base, 0, 255).astype(np.uint8)[circle]
    return frame


def _rainbow_static(h: int = 240, w: int = 320) -> np.ndarray:
    """Independent-channel noise ≈ wrong pixfmt / scrambled DirectShow buffer."""
    rng = np.random.default_rng(42)
    return rng.integers(0, 256, size=(h, w, 3), dtype=np.uint8)


def _solid_red_magenta_bands(h: int = 240, w: int = 320) -> np.ndarray:
    """Clinic failure mode missed by #34: near-solid vivid red with magenta/pink bands.

    Matches the post-#34 screenshot (Capture OK, ~10 FPS) that only cleared on app restart.
    OpenCV BGR: high R, suppressed G, optional magenta rows (R+B).
    """
    frame = np.zeros((h, w, 3), dtype=np.uint8)
    # Near-solid vivid red field.
    frame[:, :] = (20, 35, 210)  # B, G, R
    # Magenta / pink horizontal bands near the top.
    band_h = max(4, h // 16)
    for y0 in (0, band_h * 2, band_h * 4):
        frame[y0 : y0 + band_h, :] = (160, 40, 230)
    # Slight row noise so it is not perfectly uniform but still "flat".
    frame[::7, ::11, 2] = np.clip(frame[::7, ::11, 2].astype(np.int16) + 8, 0, 255).astype(
        np.uint8
    )
    return frame


def test_frame_looks_corrupt_flags_rainbow_not_scope():
    assert devices.frame_looks_corrupt(_rainbow_static())
    assert not devices.frame_looks_corrupt(_soft_scope())
    mild = np.random.default_rng(7).integers(0, 40, size=(120, 160, 3), dtype=np.uint8)
    assert not devices.frame_looks_corrupt(mild)
    black = np.zeros((120, 160, 3), dtype=np.uint8)
    assert not devices.frame_looks_corrupt(black)


def test_frame_looks_corrupt_flags_solid_red_magenta_bands():
    """Regression: #34 high-frequency detector missed this flood; must flag now."""
    bad = _solid_red_magenta_bands()
    assert devices.frame_has_signal(bad), "flood still looks like 'signal' to mean/std"
    assert devices.frame_looks_corrupt(bad)
    assert not devices.frame_is_usable(bad)
    # Pure near-solid red without bands should also trip.
    solid = np.zeros((180, 240, 3), dtype=np.uint8)
    solid[:, :] = (15, 30, 200)
    assert devices.frame_looks_corrupt(solid)


def _mono_scanlines(h: int = 240, w: int = 320) -> np.ndarray:
    """Clinic venetian-blind preview: low-chroma content with periodic black rows."""
    # Bright enough mid-gray field + white glyph so mean/std pass frame_has_signal
    # (matches the clinic screenshot that stayed up because signal checks passed).
    frame = np.full((h, w, 3), 110, dtype=np.uint8)
    yy, xx = np.ogrid[:h, :w]
    circle = (xx - w // 2) ** 2 + (yy - h // 2) ** 2 <= (min(h, w) // 3) ** 2
    frame[circle] = (230, 230, 230)
    # Horizontal black scanlines (period 7 so ::8 signal sampling is not all-black).
    for y0 in range(0, h, 7):
        frame[y0 : y0 + 2, :] = 0
    return frame


def test_frame_looks_corrupt_flags_monochrome_scanlines():
    """Regression: grayscale HDMI/UVC scanlines passed signal checks and stayed on screen."""
    bad = _mono_scanlines()
    assert devices.frame_has_signal(bad), "scanlines still look like signal to mean/std"
    assert devices.frame_looks_corrupt(bad)
    assert not devices.frame_is_usable(bad)
    # Real soft scope must not trip the scanline ratio.
    assert not devices.frame_looks_corrupt(_soft_scope())


def test_frame_is_usable_requires_signal_and_sane():
    assert devices.frame_is_usable(_soft_scope())
    assert not devices.frame_is_usable(_rainbow_static())
    assert not devices.frame_is_usable(np.zeros((80, 100, 3), dtype=np.uint8))


def test_drain_until_stable_skips_corrupt_then_accepts(monkeypatch):
    good = _soft_scope(48, 64)

    class Cap:
        def __init__(self):
            self.n = 0

        def read(self):
            self.n += 1
            if self.n < 4:
                return True, _rainbow_static(48, 64)
            return True, good

    monkeypatch.setattr(devices.time, "sleep", lambda _s: None)
    frame = devices.drain_until_stable(Cap(), tries=20, delay=0.0, stable_needed=3)
    assert frame is not None
    assert devices.frame_is_usable(frame)


def test_drain_until_stable_returns_none_if_only_corrupt(monkeypatch):
    class Cap:
        def read(self):
            return True, _rainbow_static(48, 64)

    monkeypatch.setattr(devices.time, "sleep", lambda _s: None)
    assert devices.drain_until_stable(Cap(), tries=6, delay=0.0, stable_needed=3) is None


def test_rotate_backend_preference_switches():
    devices._index_backends.clear()
    backends = devices._default_backends()
    real = [(b, n) for b, n in backends if n != "Auto"]
    if len(real) < 2:
        name = devices.rotate_backend_preference("camera:0")
        assert name is None or isinstance(name, str)
        return
    devices._index_backends[0] = real[0][0]
    nxt = devices.rotate_backend_preference("camera:0")
    assert nxt == real[1][1]
    assert devices._index_backends[0] == real[1][0]
    nxt2 = devices.rotate_backend_preference("camera:0")
    assert nxt2 == real[0][1]


def test_warm_read_skips_corrupt_when_require_signal(monkeypatch):
    good = _soft_scope(48, 64)

    class Cap:
        def __init__(self):
            self.n = 0

        def read(self):
            self.n += 1
            if self.n < 3:
                return True, _rainbow_static(48, 64)
            return True, good

    monkeypatch.setattr(devices.time, "sleep", lambda _s: None)
    frame = devices._warm_read(Cap(), tries=10, delay=0.0, require_signal=True)
    assert frame is not None
    assert not devices.frame_looks_corrupt(frame)


def test_pipeline_auto_recovers_from_corrupt_camera_frames(tmp_path: Path, monkeypatch):
    """Live loop: good open, then scrambled frames → release + rotate + reopen."""
    pipeline = VideoPipeline()
    rotates: list[str] = []
    open_calls = {"n": 0}

    class FakeCap:
        def __init__(self, mode: str):
            self.mode = mode
            self.n = 0

        def read(self):
            self.n += 1
            if self.mode == "good_then_corrupt":
                # First read is the post-open probe; then go rainbow.
                if self.n <= 1:
                    return True, _soft_scope(240, 320)
                return True, _rainbow_static(240, 320)
            return True, _soft_scope(240, 320)

        def isOpened(self):
            return True

        def release(self):
            return None

    def fake_quick(device_id, resolution):
        open_calls["n"] += 1
        if open_calls["n"] == 1:
            return FakeCap("good_then_corrupt")
        return FakeCap("good")

    monkeypatch.setattr(pipeline_mod, "open_capture_quick", fake_quick)
    monkeypatch.setattr(pipeline_mod, "CAMERA_CORRUPT_BAD_FRAMES", 2)
    monkeypatch.setattr(pipeline_mod, "CAMERA_CORRUPT_REOPEN_DELAY_SEC", 0.0)
    monkeypatch.setattr(
        pipeline_mod,
        "rotate_backend_preference",
        lambda device_id: rotates.append(str(device_id)) or "MediaFoundation",
    )
    real_sleep = time.sleep

    def fast_sleep(sec):
        real_sleep(min(float(sec), 0.01))

    monkeypatch.setattr(pipeline_mod.time, "sleep", fast_sleep)

    cfg = PipelineConfig(
        source_type="camera",
        device_id="camera:0",
        resolution="320x240",
        requested_fps=30,
        preview_fps_cap=30,
        session_public_id="corrupt-live",
        video_dir=tmp_path / "v",
        snapshots_dir=tmp_path / "s",
        thumbnails_dir=tmp_path / "t",
        preview_idle_timeout_sec=30.0,
    )
    pipeline.configure(cfg)

    deadline = time.monotonic() + 8.0
    saw_rotate = False
    saw_good = False
    while time.monotonic() < deadline:
        metrics = pipeline.recording_metrics()
        if rotates:
            saw_rotate = True
        frame = pipeline._latest_frame
        if (
            saw_rotate
            and open_calls["n"] >= 2
            and frame is not None
            and devices.frame_is_usable(frame)
            and metrics.get("warning") is None
        ):
            saw_good = True
            break
        real_sleep(0.05)

    pipeline.shutdown()
    assert saw_rotate, f"expected backend rotate; open_calls={open_calls} rotates={rotates}"
    assert open_calls["n"] >= 2, f"expected reopen after corrupt; opens={open_calls}"
    assert saw_good, "expected stable non-corrupt preview after auto recover"


def test_pipeline_auto_recovers_from_solid_red_flood(tmp_path: Path, monkeypatch):
    """Regression for post-#34 clinic screenshot: solid red/magenta must auto-reopen."""
    pipeline = VideoPipeline()
    rotates: list[str] = []
    open_calls = {"n": 0}

    class FakeCap:
        def __init__(self, mode: str):
            self.mode = mode
            self.n = 0

        def read(self):
            self.n += 1
            if self.mode == "red_flood":
                return True, _solid_red_magenta_bands(240, 320)
            return True, _soft_scope(240, 320)

        def isOpened(self):
            return True

        def release(self):
            return None

    def fake_quick(device_id, resolution):
        open_calls["n"] += 1
        # First open returns flood immediately (including probe) — reject + rotate.
        if open_calls["n"] == 1:
            return FakeCap("red_flood")
        return FakeCap("good")

    monkeypatch.setattr(pipeline_mod, "open_capture_quick", fake_quick)
    monkeypatch.setattr(pipeline_mod, "CAMERA_CORRUPT_BAD_FRAMES", 2)
    monkeypatch.setattr(pipeline_mod, "CAMERA_CORRUPT_REOPEN_DELAY_SEC", 0.0)
    monkeypatch.setattr(
        pipeline_mod,
        "rotate_backend_preference",
        lambda device_id: rotates.append(str(device_id)) or "DirectShow",
    )
    real_sleep = time.sleep

    def fast_sleep(sec):
        real_sleep(min(float(sec), 0.01))

    monkeypatch.setattr(pipeline_mod.time, "sleep", fast_sleep)

    cfg = PipelineConfig(
        source_type="camera",
        device_id="camera:0",
        resolution="320x240",
        requested_fps=30,
        preview_fps_cap=30,
        session_public_id="red-flood",
        video_dir=tmp_path / "v",
        snapshots_dir=tmp_path / "s",
        thumbnails_dir=tmp_path / "t",
        preview_idle_timeout_sec=30.0,
    )
    pipeline.configure(cfg)

    deadline = time.monotonic() + 8.0
    saw_good = False
    while time.monotonic() < deadline:
        frame = pipeline._latest_frame
        if (
            rotates
            and open_calls["n"] >= 2
            and frame is not None
            and devices.frame_is_usable(frame)
            and pipeline.recording_metrics().get("warning") is None
        ):
            saw_good = True
            break
        real_sleep(0.05)

    pipeline.shutdown()
    assert rotates, "expected backend rotate on red flood"
    assert open_calls["n"] >= 2
    assert saw_good


def test_force_reconnect_still_available(tmp_path: Path, monkeypatch):
    pipeline = VideoPipeline()
    started: list[str] = []
    rotates: list[str] = []
    monkeypatch.setattr(
        pipeline, "_start_acquisition_unlocked", lambda: started.append("start")
    )
    monkeypatch.setattr(
        pipeline, "_restart_acquisition_unlocked", lambda: started.append("restart")
    )
    monkeypatch.setattr(
        pipeline_mod,
        "rotate_backend_preference",
        lambda device_id: rotates.append(str(device_id)) or "MediaFoundation",
    )

    class Dead:
        def is_alive(self):
            return False

    pipeline._thread = Dead()  # type: ignore[assignment]
    pipeline._config = PipelineConfig(
        source_type="camera",
        device_id="camera:0",
        resolution="640x480",
        session_public_id="retry-path",
        video_dir=tmp_path / "v",
        snapshots_dir=tmp_path / "s",
        thumbnails_dir=tmp_path / "t",
    )
    # Seed a bad JPEG — Retry must clear it immediately.
    pipeline._latest_jpeg = b"stale"
    pipeline._latest_frame = _solid_red_magenta_bands(64, 80)
    out = pipeline.force_reconnect()
    assert out["reconnecting"] is True
    assert out.get("backend") == "MediaFoundation"
    assert started == ["start"]
    assert rotates == ["camera:0"]
    assert pipeline._latest_jpeg is None
    assert "scrambled" in _CORRUPT_WARNING.lower() or "flood" in _CORRUPT_WARNING.lower()
    assert CAMERA_CORRUPT_BAD_FRAMES == 2
