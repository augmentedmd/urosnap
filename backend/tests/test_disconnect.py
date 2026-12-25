from __future__ import annotations

import time
from datetime import date


def test_recording_continues_without_ui_polling(client):
    payload = {
        "patient": {
            "first_name": "Pat",
            "last_name": "Local",
            "date_of_birth": "1988-03-03",
            "medical_record_number": "TEST-DISC-1",
        },
        "procedure_type": "Prostate Biopsy",
        "physician": "Dr. Test",
        "location": "OR-2",
        "procedure_date": date.today().isoformat(),
        "capture_source": "synthetic",
        "capture_device_id": "synthetic",
        "resolution": "640x480",
        "requested_fps": 10,
        "snapshot_interval_sec": 1.0,
        "images_per_page": 4,
    }
    sid = client.post("/api/sessions", json=payload).json()["public_id"]
    start = client.post(f"/api/sessions/{sid}/recording/start")
    assert start.status_code == 200
    assert start.json()["state"] == "recording"

    # Recording lives in the local service; a closed browser tab must not stop it.
    time.sleep(1.2)
    status = client.get(f"/api/sessions/{sid}/recording/status").json()
    assert status["state"] == "recording"
    assert "remote_connected" not in status

    stop = client.post(f"/api/sessions/{sid}/recording/stop")
    assert stop.status_code == 200
    assert stop.json()["state"] == "stopped"
