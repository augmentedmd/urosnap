# OpenSnap Windows EXE

Physicians should not need Git, Python, or Cloudflare. The desktop package is a double-click app:

1. Download **OpenSnap-windows.zip** from the Cloudflare UI (**Download Windows package**, path `/download/windows`) or from the GitHub Release latest asset
2. Extract the zip — **`OpenSnap.exe`** and **`_internal`** appear at the top level (do not run the EXE from inside the zip)
3. Double-click **`OpenSnap.exe`**
4. The default browser opens to `http://127.0.0.1:8000` with the full UI + local recorder

If port 8000 is held by a **previous OpenSnap / leftover uvicorn** (common after Task Manager End task, crash, or closing without **Quit OpenSnap**), the next `OpenSnap.exe` launch **reclaims that listener automatically** (graceful Quit API, then terminate our PID via Windows TCP table / process scan) and continues startup — no Task Manager, no scary dialog for our leftovers.

If something **else** owns port 8000, OpenSnap shows a dialog naming that program and does not kill it — close that program or run `OpenSnap.exe --port 8001`. If a prior OpenSnap is mid-recording, launch asks you to stop the recording first instead of force-killing.

**Quit OpenSnap** in the browser is still the preferred clean exit (releases the camera immediately). Unclean closes are treated as a first-class case: exit handlers release capture when Windows allows, and the next cold start recovers leftovers.

All video, snapshots, patient data, and PDFs stay on that Windows PC under:

`%LOCALAPPDATA%\OpenSnap\data\`

## What the EXE does

- Starts the local FastAPI recording service
- Serves the built React UI from the same origin (no separate Vite / Cloudflare needed)
- Opens the browser automatically
- Prefers a real USB/webcam capture device when Windows exposes one; otherwise uses synthetic video

Optional: you may also bookmark the Cloudflare-hosted **UI shell** while still running this EXE as the local recorder. That site hosts the Windows download redirect and never receives PHI or media; see [CLOUDFLARE.md](CLOUDFLARE.md). The EXE packaging path is independent and remains fully supported.

### Optional `opensnap://` deep-link

A webpage cannot start Windows programs by itself. Download + double-click is primary. On first launch, `OpenSnap.exe` registers a per-user URL protocol (`opensnap://start` / `opensnap://open`). IT can also run `register-opensnap-protocol.ps1` (bundled next to the EXE) or `OpenSnap.exe --register-protocol`. After that, the Cloudflare UI can optionally offer **Try opensnap://**. Ignore that control if the browser has no handler — re-download and run the EXE instead.

### If the app says “Synthetic pattern” / camera not found

1. On the **Dashboard**, press the **Capture device** card to open a live preview and confirm a picture before starting a session. On **New Session** or **Active Recording**, tap **Retry camera** — OpenSnap releases and reopens the DirectShow/MSMF handle without unplugging USB. After the software sits idle between cases, the stick is kept open long enough for HDMI to lock again.
2. Confirm the HDMI-to-USB device (or webcam) appears under **Device Manager → Cameras**.
3. **Windows Settings → Privacy & security → Camera** → enable camera access and **Let desktop apps access your camera**.
4. Close Zoom / Teams / OBS / other apps that may lock the device.
5. Fully quit via **Quit OpenSnap**, start again, open **New Session** — you should see `Capture device 0 (DirectShow)` (or similar) and it should be selected automatically.
6. **Scrambled / rainbow / solid-red / scanline preview:** OpenSnap detects corrupt frames (including near-solid red/magenta floods and monochrome horizontal “venetian blind” scanlines), drains stale buffers after open/reconnect, and auto-reopens (flipping MSMF ↔ DirectShow). Prefer **Retry camera** over killing the EXE if auto-recover stalls — Retry clears the bad frame and switches backend without quitting.
7. **Hardware-only:** if HDMI into the stick is unlocked (dongle “No signal” OSD), reseat HDMI / power the tower. USB unplug/replug is a last resort when Windows itself lost the UVC device.

## Local bind

`OpenSnap.exe` binds **127.0.0.1:8000** only. The browser on this PC (local UI or the Cloudflare shell) talks to that loopback address. The recording service is not reachable from other devices on the clinic LAN.

## FFmpeg (recommended)

For MP4 finalization, place `ffmpeg.exe` next to `OpenSnap.exe` (or on PATH). Without it, OpenSnap keeps an AVI fallback from OpenCV.

## Build from source (maintainers)

On a Windows machine with Python 3.12+ and Node 20+:

```powershell
git clone https://github.com/augmentedmd/urosnap.git
cd urosnap
.\packaging\build-windows.ps1
```

Output: `dist\OpenSnap-windows.zip`

CI: `.github/workflows/build-windows-exe.yml` builds the same zip on `main` and publishes it to the GitHub Release used by `/download/windows` (`releases/latest/download/OpenSnap-windows.zip`). Version tags (`v*`) also attach the zip.
