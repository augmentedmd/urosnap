from __future__ import annotations

import logging
import os
import sys
import time
from typing import Iterator, Optional

import cv2
import numpy as np

from app.config import get_settings
from app.schemas.api import CaptureDevice

logger = logging.getLogger(__name__)

# Quiet OpenCV's noisy "index out of range" spam while probing empty slots.
os.environ.setdefault("OPENCV_LOG_LEVEL", "ERROR")
try:
    cv2.setLogLevel(0)
except Exception:  # noqa: BLE001
    pass

COMMON_RESOLUTIONS = ["640x480", "1280x720", "1920x1080"]
COMMON_FPS = [5, 10, 15, 24, 30, 60]

_device_cache: list[CaptureDevice] | None = None
_device_cache_at = 0.0
# Dashboard /api/health polls every few seconds. Re-opening the USB stick on a
# short TTL wears HDMI-to-USB capture devices and drops HDMI lock between cases.
_DEVICE_CACHE_TTL_SEC = 600.0
# Last known camera rows — kept even when we skip probing during acquisition.
_last_cameras: list[CaptureDevice] = []
# Remember which backend successfully opened each camera index.
_index_backends: dict[int, int] = {}


def _windows_backends() -> list[tuple[int, str]]:
    """Preferred OpenCV backends on Windows for UVC / HDMI capture sticks.

    DirectShow first — matching the PR #9 build that successfully showed camera
    preview on the user's workstation.
    """
    backends: list[tuple[int, str]] = []
    if hasattr(cv2, "CAP_DSHOW"):
        backends.append((cv2.CAP_DSHOW, "DirectShow"))
    if hasattr(cv2, "CAP_MSMF"):
        backends.append((cv2.CAP_MSMF, "MediaFoundation"))
    backends.append((cv2.CAP_ANY, "Auto"))
    return backends


def _default_backends() -> list[tuple[int, str]]:
    if sys.platform.startswith("win"):
        return _windows_backends()
    return [(cv2.CAP_ANY, "Auto")]


def _open_attempts(index: int, backend: int) -> Iterator[cv2.VideoCapture]:
    """Try both OpenCV open styles used on Windows, one handle at a time.

    Must be lazy: opening both forms at once leaves a second handle holding the
    device, after which DirectShow opens succeed but never deliver frames.
    """
    yield cv2.VideoCapture(index, backend)
    # Legacy combined form: VideoCapture(index + CAP_DSHOW)
    if backend not in (0, getattr(cv2, "CAP_ANY", 0)):
        yield cv2.VideoCapture(index + backend)


def frame_is_uniform_black(
    frame, *, max_mean: float = 6.0, max_std: float = 3.0
) -> bool:
    """True for a near-empty field with no capture-card OSD chrome."""
    if frame is None:
        return True
    try:
        sample = frame[::8, ::8]
        mean = float(np.mean(sample))
        std = float(np.std(sample))
    except Exception:  # noqa: BLE001
        return True
    return mean < max_mean and std < max_std


def frame_has_signal(
    frame,
    *,
    min_mean: float = 6.0,
    min_std: float = 3.0,
    max_dark_fraction: float = 0.90,
    dark_luma: float = 18.0,
) -> bool:
    """True when a frame is unlikely to be an unlocked / no-signal field.

    HDMI-to-USB capture sticks often deliver valid-looking black frames for a while
    after open until the input locks. Many sticks then switch to an on-screen display
    (QR code, "No signal, Waiting…", rx/tx counters) that bumps mean/std enough to
    look like "content" while remaining mostly black. Treating either as success
    leaves LivePreview stuck until the device is reopened or HDMI actually locks.
    """
    if frame is None:
        return False
    try:
        sample = frame[::8, ::8]
        mean = float(np.mean(sample))
        std = float(np.std(sample))
        # Per-pixel luma proxy (max channel) — OSD chrome is sparse on a black field.
        luma = sample.max(axis=-1) if sample.ndim == 3 else sample
        dark_fraction = float(np.mean(luma < dark_luma))
    except Exception:  # noqa: BLE001
        return False
    if dark_fraction >= max_dark_fraction:
        return False
    return mean >= min_mean or std >= min_std


def frame_looks_corrupt(
    frame,
    *,
    min_neighbor_mad: float = 42.0,
    min_entropy: float = 7.15,
    min_chroma_std: float = 48.0,
    # Near-solid / banded DirectShow garbage (clinic screenshot: vivid red + magenta bands).
    max_flat_std: float = 28.0,
    min_channel_dominance: float = 0.68,
    min_dominant_mean: float = 110.0,
    min_channel_gap: float = 80.0,
    min_band_row_mad: float = 6.0,
    max_band_col_mad: float = 4.0,
) -> bool:
    """True for scrambled / flood / banded frames (wrong stride, stale buffer, bad pixfmt).

    Covers two clinic failure modes:
    1) High-frequency multicolored noise (classic OpenCV garbage).
    2) Near-solid vivid floods (esp. red/magenta) with optional horizontal bands —
       these look "valid" to signal checks (mean/std pass) but are not endoscopy.
    """
    if frame is None:
        return False
    try:
        if frame.ndim != 3 or frame.shape[-1] < 3:
            return False
        sample = frame[::4, ::4]
        if sample.shape[0] < 4 or sample.shape[1] < 4:
            return False
        f = sample.astype(np.float32)
        hdiff = float(np.mean(np.abs(f[:, 1:] - f[:, :-1])))
        vdiff = float(np.mean(np.abs(f[1:, :] - f[:-1, :])))
        neighbor_mad = (hdiff + vdiff) * 0.5

        gray = (0.114 * f[:, :, 0] + 0.587 * f[:, :, 1] + 0.299 * f[:, :, 2]).astype(np.uint8)
        hist, _ = np.histogram(gray.ravel(), bins=256, range=(0, 256))
        total = float(hist.sum())
        if total <= 0:
            return False
        probs = hist.astype(np.float64) / total
        probs = probs[probs > 0]
        entropy = float(-np.sum(probs * np.log2(probs)))

        chroma = f.max(axis=-1) - f.min(axis=-1)
        chroma_std = float(np.std(chroma))
        chroma_mean = float(np.mean(chroma))

        # Per-channel means (OpenCV BGR).
        ch_means = f.reshape(-1, 3).mean(axis=0)
        ch_sum = float(ch_means.sum()) + 1e-6
        dominant = float(ch_means.max())
        weakest = float(ch_means.min())
        dominance = dominant / ch_sum
        # Spatial flatness must ignore cross-channel gaps (solid red has high np.std(BGR)).
        luma_std = float(np.std(gray.astype(np.float32)))
        channel_spatial_std = float(
            np.mean([float(np.std(f[:, :, c])) for c in range(3)])
        )
        flat = min(luma_std, channel_spatial_std)

        # Horizontal banding: use full-frame row means (subsample can miss thin bands).
        full = frame[::2, ::2].astype(np.float32)
        full_gray = 0.114 * full[:, :, 0] + 0.587 * full[:, :, 1] + 0.299 * full[:, :, 2]
        row_luma = full_gray.mean(axis=1)
        col_luma = full_gray.mean(axis=0)
        row_mad = float(np.mean(np.abs(np.diff(row_luma)))) if row_luma.size > 1 else 0.0
        col_mad = float(np.mean(np.abs(np.diff(col_luma)))) if col_luma.size > 1 else 0.0
    except Exception:  # noqa: BLE001
        return False

    # --- Near-solid / extreme channel flood (missed by #34 high-frequency checks) ---
    # Endoscopy FOV is never a near-uniform neon red/magenta/green/blue field.
    if flat <= max_flat_std and dominant >= min_dominant_mean:
        if dominance >= min_channel_dominance and (dominant - weakest) >= min_channel_gap:
            return True
        # Saturated red/magenta flood: R high, G suppressed (BGR indices 2 / 1).
        # Clinic screenshot was ~R 210 / G 35 with optional magenta bands — not pink tissue.
        _b_m, g_m, r_m = float(ch_means[0]), float(ch_means[1]), float(ch_means[2])
        if (
            flat <= max_flat_std * 1.25
            and r_m >= 175.0
            and g_m <= 55.0
            and (r_m - g_m) >= 100.0
            and chroma_mean >= 50.0
        ):
            return True

    # Magenta/pink horizontal bands on a flat field (common wrong-pixfmt / stride garbage).
    if (
        row_mad >= min_band_row_mad
        and col_mad <= max_band_col_mad
        and chroma_mean >= 35.0
        and dominant >= 100.0
        and flat <= max_flat_std * 2.0
    ):
        return True

    # Monochrome / low-chroma venetian-blind scanlines (clinic screenshot after reclaim):
    # strong row-to-row flicker with almost no column variation. Colorful banding above
    # already covers neon floods; this catches grayscale HDMI/UVC stride garbage that
    # still passes frame_has_signal and was previously treated as a usable preview.
    band_ratio = row_mad / max(col_mad, 0.05)
    if row_mad >= 12.0 and col_mad <= 3.5 and band_ratio >= 8.0:
        return True

    # --- High-frequency rainbow static (#34 path) ---
    if neighbor_mad < min_neighbor_mad:
        return False
    if neighbor_mad >= min_neighbor_mad * 1.25 and entropy >= min_entropy * 0.97:
        return True
    return chroma_std >= min_chroma_std and entropy >= min_entropy * 0.92


def frame_is_usable(frame) -> bool:
    """Frame has HDMI lock-like content and is not scrambled garbage."""
    return frame_has_signal(frame) and not frame_looks_corrupt(frame)


def camera_index_from_device_id(device_id: Optional[str]) -> int:
    if device_id and device_id.startswith("camera:"):
        return int(device_id.split(":", 1)[1])
    if device_id and device_id.isdigit():
        return int(device_id)
    return 0


def rotate_backend_preference(device_id: Optional[str]) -> Optional[str]:
    """Prefer the other Windows backend (MSMF ↔ DSHOW) after corrupt-frame recovery."""
    index = camera_index_from_device_id(device_id)
    backends = [(b, n) for b, n in _default_backends() if n != "Auto"]
    if not backends:
        _index_backends.pop(index, None)
        return None
    current = _index_backends.get(index)
    if current is None:
        # No preference yet — pin the second backend so reopen is not identical.
        if len(backends) > 1:
            _index_backends[index] = backends[1][0]
            logger.info(
                "Corrupt recover: preferring %s for camera:%s", backends[1][1], index
            )
            return backends[1][1]
        return backends[0][1]
    for i, (backend, name) in enumerate(backends):
        if backend == current:
            nxt_b, nxt_n = backends[(i + 1) % len(backends)]
            _index_backends[index] = nxt_b
            logger.info("Corrupt recover: rotated camera:%s to %s", index, nxt_n)
            return nxt_n
    _index_backends[index] = backends[0][0]
    return backends[0][1]


def _warm_read(
    cap: cv2.VideoCapture,
    tries: int = 20,
    delay: float = 0.05,
    *,
    require_signal: bool = False,
):
    """DirectShow capture cards often return no frame for the first reads after open.

    When require_signal=True, keep reading past empty/black/corrupt frames so we do not
    "lock" onto a no-signal black field or scrambled buffer (common on session start).
    """
    last = None
    for _ in range(tries):
        ok, frame = cap.read()
        if ok and frame is not None:
            last = frame
            if not require_signal:
                return frame
            if frame_is_usable(frame):
                return frame
        time.sleep(delay)
    if require_signal:
        return None
    return last


def drain_until_stable(
    cap: cv2.VideoCapture,
    *,
    tries: int = 45,
    delay: float = 0.04,
    stable_needed: int = 3,
    require_signal: bool = True,
):
    """Discard leading frames until several consecutive usable frames arrive.

    Stale DirectShow/MSMF buffers after reopen often deliver a few bad frames before
    a stable good one. Returns the last frame of the stable streak, or None.
    """
    streak = 0
    last_good = None
    for _ in range(tries):
        ok, frame = cap.read()
        if not ok or frame is None:
            streak = 0
            time.sleep(delay)
            continue
        usable = frame_is_usable(frame) if require_signal else not frame_looks_corrupt(frame)
        if not usable:
            streak = 0
            time.sleep(delay)
            continue
        streak += 1
        last_good = frame
        if streak >= stable_needed:
            return frame
        time.sleep(delay)
    return None if require_signal else last_good


def keep_open_after_warmup(cap: cv2.VideoCapture) -> bool:
    """True when this handle should stay open for the live capture loop.

    Prefer a short streak of locked, non-corrupt frames. HDMI-to-USB sticks often
    need several seconds after a cold reopen (idle between cases, server restart,
    USB sleep) before the input locks. Releasing during that window resets the
    lock timer, so a later capture never gets a live picture. If the device is
    delivering frames at all, keep the handle and let the pipeline wait for lock.
    """
    if drain_until_stable(cap, tries=36, delay=0.04, stable_needed=3) is not None:
        return True
    warmed = _warm_read(cap, tries=10, delay=0.04, require_signal=False)
    return warmed is not None


def _probe_camera(index: int, backend: int, backend_name: str) -> Optional[CaptureDevice]:
    for cap in _open_attempts(index, backend):
        try:
            if not cap.isOpened():
                cap.release()
                continue
            frame = _warm_read(cap, tries=10)
            if frame is None:
                cap.release()
                continue
            width = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH) or frame.shape[1] or 640)
            height = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT) or frame.shape[0] or 480)
            fps_raw = float(cap.get(cv2.CAP_PROP_FPS) or 0)
            fps = int(fps_raw) if fps_raw >= 1 else 30
            cap.release()
            _index_backends[index] = backend
            return CaptureDevice(
                id=f"camera:{index}",
                name=f"Capture device {index} ({backend_name})",
                index=index,
                source_type="camera",
                resolutions=sorted(
                    set(COMMON_RESOLUTIONS + [f"{width}x{height}"]),
                    key=lambda s: int(s.split("x")[0]) * int(s.split("x")[1]),
                ),
                frame_rates=sorted(set(COMMON_FPS + ([fps] if fps in COMMON_FPS else [fps]))),
                available=True,
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug("Camera probe failed index=%s backend=%s: %s", index, backend_name, exc)
            try:
                cap.release()
            except Exception:  # noqa: BLE001
                pass
    return None


def invalidate_device_cache() -> None:
    """Drop the probe cache so the next list/open re-enumerates USB capture devices."""
    global _device_cache, _device_cache_at
    _device_cache = None
    _device_cache_at = 0.0


def release_capture(cap: Optional[cv2.VideoCapture]) -> None:
    """Release a DirectShow/MSMF handle; never raise to the caller."""
    if cap is None:
        return
    try:
        cap.release()
    except Exception:  # noqa: BLE001
        pass
    # Brief pause so Windows finishes tearing down the filter graph before reopen.
    time.sleep(0.15)


def list_capture_devices(max_index: int = 8, *, force: bool = False) -> list[CaptureDevice]:
    """Enumerate synthetic/file sources and real OpenCV capture devices."""
    global _device_cache, _device_cache_at, _last_cameras
    now = time.monotonic()
    if (
        not force
        and _device_cache is not None
        and now - _device_cache_at < _DEVICE_CACHE_TTL_SEC
    ):
        return list(_device_cache)

    settings = get_settings()

    def _base_devices() -> list[CaptureDevice]:
        rows = [
            CaptureDevice(
                id="synthetic",
                name="Synthetic pattern (simulator)",
                source_type="synthetic",
                resolutions=COMMON_RESOLUTIONS,
                frame_rates=COMMON_FPS,
                available=True,
            ),
            CaptureDevice(
                id="file",
                name="Prerecorded test video",
                source_type="file",
                resolutions=COMMON_RESOLUTIONS,
                frame_rates=COMMON_FPS,
                available=settings.sample_video_path.exists(),
            ),
        ]
        return rows

    # Never steal the camera while acquisition owns it — even force=True.
    # Probe opens a second exclusive handle; DirectShow then delivers no frames.
    try:
        from app.services.video.pipeline import get_video_pipeline

        if get_video_pipeline().is_acquiring():
            if _device_cache is not None:
                return list(_device_cache)
            return _base_devices() + list(_last_cameras)
    except Exception:  # noqa: BLE001
        pass

    devices: list[CaptureDevice] = _base_devices()

    seen_indexes: set[int] = set()
    consecutive_misses = 0
    for index in range(max_index):
        found = False
        for backend, backend_name in _default_backends():
            probed = _probe_camera(index, backend, backend_name)
            if probed is None:
                continue
            devices.append(probed)
            seen_indexes.add(index)
            found = True
            logger.info("Detected capture device index=%s via %s", index, backend_name)
            break
        if found:
            consecutive_misses = 0
        else:
            consecutive_misses += 1
            # Stop after two empty indexes — avoids DSHOW spam on unused slots.
            if consecutive_misses >= 2:
                break

    if seen_indexes:
        _last_cameras = [d for d in devices if d.source_type == "camera"]
    elif _last_cameras:
        # Probe failed (often because another handle still holds the device) —
        # keep showing the last known cameras as available for session setup.
        devices.extend(_last_cameras)
    elif sys.platform.startswith("win"):
        logger.warning(
            "No cameras detected. Check Windows Settings → Privacy → Camera "
            "(allow desktop apps), Device Manager, and that no other app has exclusive access."
        )

    _device_cache = list(devices)
    _device_cache_at = now
    return devices


def parse_resolution(resolution: str) -> tuple[int, int]:
    w, h = resolution.lower().split("x")
    return int(w), int(h)


def open_capture(
    source_type: str,
    device_id: Optional[str],
    resolution: str,
) -> cv2.VideoCapture:
    settings = get_settings()

    if source_type == "synthetic":
        return cv2.VideoCapture()

    if source_type == "file":
        path = str(settings.sample_video_path)
        cap = cv2.VideoCapture(path)
        if not cap.isOpened():
            raise RuntimeError(f"Unable to open sample video at {path}")
        return cap

    index = camera_index_from_device_id(device_id)

    backends = list(_default_backends())
    preferred = _index_backends.get(index)
    if preferred is not None:
        preferred_name = next((n for b, n in backends if b == preferred), "Preferred")
        backends = [(preferred, preferred_name)] + [(b, n) for b, n in backends if b != preferred]

    last_error = "unknown"
    # Extra attempts help after unclean EXE exit / USB re-enumeration without unplug.
    for attempt in range(3):
        for backend, backend_name in backends:
            for cap in _open_attempts(index, backend):
                if not cap.isOpened():
                    release_capture(cap)
                    last_error = f"{backend_name} could not open index {index}"
                    continue
                # Keep the handle if frames arrive, even when HDMI has not locked yet.
                if not keep_open_after_warmup(cap):
                    release_capture(cap)
                    last_error = (
                        f"{backend_name} opened index {index} but delivered no frames"
                    )
                    continue
                _index_backends[index] = backend
                logger.info(
                    "Opened camera:%s with %s (attempt %s)", index, backend_name, attempt + 1
                )
                return cap
        time.sleep(0.45 * (attempt + 1))

    raise RuntimeError(
        f"Unable to open camera index {index} ({last_error}). "
        "On Windows: Settings → Privacy & security → Camera → allow desktop apps, "
        "confirm the USB capture device in Device Manager, close other apps using it, "
        "or tap Retry camera in the recording screen."
    )


def open_capture_quick(
    device_id: Optional[str],
    resolution: str,
) -> cv2.VideoCapture:
    """One-shot camera open for the live loop (no nested retry storms).

    Used for reconnect / upgrade so a hung MSMF/DirectShow read cannot stall
    the preview thread for seconds. Caller must invoke this on the acquisition thread.
    """
    index = camera_index_from_device_id(device_id)

    backends = list(_default_backends())
    preferred = _index_backends.get(index)
    if preferred is not None:
        preferred_name = next((n for b, n in backends if b == preferred), "Preferred")
        backends = [(preferred, preferred_name)] + [(b, n) for b, n in backends if b != preferred]
    # Real camera backends only; CAP_ANY just re-picks one of these.
    backends = [(b, n) for b, n in backends if n != "Auto"] or backends

    last_error = "unknown"
    for attempt in range(2):
        for backend, backend_name in backends:
            for cap in _open_attempts(index, backend):
                if not cap.isOpened():
                    release_capture(cap)
                    last_error = f"{backend_name} could not open index {index}"
                    continue
                # Do not force a resolution: renegotiating format right after open can make
                # DirectShow stop delivering frames. The pipeline resizes frames instead.
                # Keep streaming through a cold HDMI lock instead of aborting after ~1.4s.
                if not keep_open_after_warmup(cap):
                    release_capture(cap)
                    last_error = (
                        f"{backend_name} opened index {index} but delivered no frames"
                    )
                    continue
                _index_backends[index] = backend
                logger.info(
                    "Quick-opened camera:%s with %s (attempt %s)",
                    index,
                    backend_name,
                    attempt + 1,
                )
                return cap
        time.sleep(0.3 * (attempt + 1))
    raise RuntimeError(last_error)
