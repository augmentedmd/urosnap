from __future__ import annotations

from fastapi import APIRouter, Depends
from fastapi.responses import Response
from sqlalchemy.orm import Session

from app.api.deps import require_desktop_auth
from app.database import get_db
from app.schemas.api import CaptureDevice, CaptureStatus
from app.services.settings_store import get_all_settings
from app.services.video.devices import invalidate_device_cache, list_capture_devices
from app.services.video.pipeline import PipelineConfig, get_video_pipeline

router = APIRouter(prefix="/api/capture", tags=["capture"], dependencies=[Depends(require_desktop_auth)])


def _placeholder_jpeg(message: str = "Opening camera...") -> bytes:
    import cv2
    import numpy as np

    img = np.zeros((360, 640, 3), dtype=np.uint8)
    img[:] = (28, 28, 28)
    cv2.putText(
        img,
        message,
        (36, 190),
        cv2.FONT_HERSHEY_SIMPLEX,
        0.8,
        (220, 220, 220),
        2,
        cv2.LINE_AA,
    )
    ok, buf = cv2.imencode(".jpg", img, [int(cv2.IMWRITE_JPEG_QUALITY), 70])
    return buf.tobytes() if ok else b""


def bind_idle_preview(db: Session) -> None:
    """Start a local preview without creating a patient session.

    Used by the Dashboard capture-device button so staff can confirm a live
    picture before starting a case. Patient/session media stays on this PC.
    """
    pipeline = get_video_pipeline()
    metrics = pipeline.recording_metrics()
    if str(metrics.get("state") or "") == "recording":
        pipeline.touch_preview()
        return

    settings = get_all_settings(db)
    devices = list_capture_devices()
    preferred_id = (settings.preferred_capture_device_id or "").strip()
    chosen = next((d for d in devices if d.id == preferred_id and d.available), None)
    if chosen is None:
        chosen = next((d for d in devices if d.source_type == "camera" and d.available), None)
    if chosen is None:
        chosen = next((d for d in devices if d.id == "synthetic"), None)

    source_type = chosen.source_type if chosen else "synthetic"
    device_id = chosen.id if chosen else "synthetic"
    pipeline.configure(
        PipelineConfig(
            source_type=source_type,
            device_id=device_id,
            resolution=settings.default_resolution or "1280x720",
            requested_fps=int(settings.default_fps or 15),
            snapshot_interval_sec=float(settings.default_snapshot_interval_sec or 3.0),
            session_public_id=None,
        )
    )
    pipeline.touch_preview()


@router.get("/devices", response_model=list[CaptureDevice])
def devices(force: bool = False) -> list[CaptureDevice]:
    if force:
        invalidate_device_cache()
    return list_capture_devices(force=force)


@router.get("/status", response_model=CaptureStatus)
def status() -> CaptureStatus:
    return get_video_pipeline().capture_status()


@router.get("/preview.jpg")
def preview_jpeg(db: Session = Depends(get_db)) -> Response:
    """Session-less live JPEG for the Dashboard camera check. Local service only."""
    bind_idle_preview(db)
    pipeline = get_video_pipeline()
    frame = pipeline.get_latest_jpeg() or pipeline.wait_for_jpeg(timeout=0.4)
    if frame is None:
        frame = _placeholder_jpeg("Opening camera...")
    return Response(
        content=frame,
        media_type="image/jpeg",
        headers={"Cache-Control": "no-store, no-cache, must-revalidate"},
    )


@router.post("/reconnect")
def reconnect() -> dict:
    """Release DirectShow/MSMF handles and reopen the configured capture device.

    Clinic UI 'Retry camera' — recovers transient 'camera not found' after unclean
    exits without requiring USB unplug/replug when the device is still present.
    """
    pipeline = get_video_pipeline()
    metrics = pipeline.force_reconnect()
    # Do not force-probe while the acquisition thread is reopening the exclusive
    # camera handle — a second open blanks DirectShow until the stick is replugged.
    devices = list_capture_devices(force=False)
    cameras = [d for d in devices if d.source_type == "camera" and d.available]
    return {
        "ok": True,
        "reconnecting": True,
        "source_type": metrics.get("source_type"),
        "device_id": metrics.get("device_id"),
        "warning": metrics.get("warning"),
        "cameras_detected": len(cameras),
        "camera_names": [d.name for d in cameras],
        "devices": [d.model_dump() for d in devices],
    }
