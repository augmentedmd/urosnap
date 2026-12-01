from __future__ import annotations

from fastapi import APIRouter, Depends

from app.api.deps import require_desktop_auth
from app.schemas.api import CaptureDevice, CaptureStatus
from app.services.video.devices import invalidate_device_cache, list_capture_devices
from app.services.video.pipeline import get_video_pipeline

router = APIRouter(prefix="/api/capture", tags=["capture"], dependencies=[Depends(require_desktop_auth)])


@router.get("/devices", response_model=list[CaptureDevice])
def devices(force: bool = False) -> list[CaptureDevice]:
    if force:
        invalidate_device_cache()
    return list_capture_devices(force=force)


@router.get("/status", response_model=CaptureStatus)
def status() -> CaptureStatus:
    return get_video_pipeline().capture_status()


@router.post("/reconnect")
def reconnect() -> dict:
    """Release DirectShow/MSMF handles and reopen the configured capture device.

    Clinic UI 'Retry camera' — recovers transient 'camera not found' after unclean
    exits without requiring USB unplug/replug when the device is still present.
    """
    pipeline = get_video_pipeline()
    metrics = pipeline.force_reconnect()
    devices = list_capture_devices(force=True)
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
