# Windows Installation — OpenSnap

## Overview

OpenSnap runs as a local recording service on the Windows computer attached to the HDMI-to-USB capture device. The desktop UI is a browser app served by that service. The iPhone remote reaches the same service over the clinic LAN using HTTPS.

## Prerequisites

- Windows 10/11 x64
- Python 3.12+
- Node.js 20+ (build machine only; optional on clinic PC if you deploy a prebuilt `frontend/dist`)
- FFmpeg on `PATH`
- USB Video Class (UVC) HDMI capture adapter (optional for simulation mode)

## Install (clinic PC)

1. Copy the application folder to a local path, e.g. `C:\OpenSnap`.
2. Open PowerShell as the clinic workstation account that will run procedures.
3. Create and activate a virtual environment:

```powershell
cd C:\OpenSnap\backend
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

4. Initialize storage and database:

```powershell
mkdir ..\data -Force
alembic upgrade head
```

5. Build frontend assets (or copy a prebuilt `frontend\dist`):

```powershell
cd ..\frontend
npm ci
npm run build
```

6. Start the service:

```powershell
cd ..\backend
.\.venv\Scripts\Activate.ps1
uvicorn app.main:app --host 0.0.0.0 --port 8000
```

7. Open Edge/Chrome to `http://localhost:8000`.

## Automatic startup

Prototype options:

1. **Task Scheduler** — create a task at user logon that runs:

```
C:\OpenSnap\backend\.venv\Scripts\python.exe -m uvicorn app.main:app --host 0.0.0.0 --port 8000
```

Working directory: `C:\OpenSnap\backend`.

2. **NSSM** (recommended for service-like behavior) — install as a Windows service that restarts on failure.

3. Optional: open the default browser to `http://localhost:8000` after service start.

Production deployment should use an institution-approved service account, restricted ACLs on `data\`, and BitLocker or approved disk encryption.

## Capture device

1. Connect endoscopy HDMI → (optional wireless HDMI) → HDMI-to-USB adapter → Windows PC.
2. Confirm the adapter appears as a camera in Windows Settings.
3. In OpenSnap → New Session / Settings, select the device by name (do not assume index 0).
4. Validate resolution and frame-rate options. Unsupported rates show warnings.

Simulation mode (synthetic pattern / sample video / webcam) can be used without the endoscopy tower.

### “No signal” / QR code on the live preview

If LivePreview shows a mostly black screen with a QR code, “more information”, “No signal, Waiting…”, and rx/tx counters, that image is the **HDMI-to-USB capture dongle’s own OSD**, not OpenSnap UI and not the iPhone remote pairing QR.

It means OpenSnap opened the USB capture device successfully, but the dongle has **no locked HDMI input**. Video never travels over the phone remote — only HDMI → capture stick → PC.

Recovery checklist:

1. Power on the endoscopy tower / source and confirm its HDMI (or DVI-HDMI) output is active.
2. Reseat the HDMI cable at both ends; try a different cable or port if available.
3. Confirm the capture stick’s HDMI-in LED (if any) and that Windows Camera / Device Manager still lists the UVC device.
4. In OpenSnap → New Session, pick the USB capture device (not “Synthetic pattern”). Wrong index after replug is common — refresh devices / reselect by name.
5. In OpenSnap tap **Retry camera** (New Session or Active Recording) before unplugging USB — software reopen often recovers after unclean EXE exit.
6. If LivePreview shows **multicolored scrambled / rainbow static**, OpenSnap will auto-release and reopen the capture device (and may switch DirectShow ↔ Media Foundation). Tap **Retry camera** if it does not clear within a couple of seconds; a full app restart should not be required.
7. Unplug the capture stick USB for 5 seconds, replug into a USB 3 port directly on the PC (avoid unpowered hubs), then start a new session — **hardware-only last resort** when Windows lost the UVC device.
8. If the source uses HDCP-only output, use a non-HDCP / specialty output or an approved splitter — many UVC sticks will stay on “No signal” under HDCP.
9. Distinguish QRs: Recording page “iPhone remote” QR pairs the phone for **buttons only**; the preview OSD QR is the dongle saying HDMI is unlocked.

## iPhone remote networking

The phone cannot reach `localhost` on the Windows PC. Use the PC’s LAN IP, e.g. `https://192.168.x.x:8000/remote/<token>`.

### HTTPS (required for clinical prototype hardening)

1. Obtain an institution-approved certificate for the workstation name or use an IT-approved local CA.
2. Terminate TLS with a reverse proxy (IIS / Caddy / nginx) or uvicorn SSL options.
3. Open Windows Firewall for the service port **only** on the approved clinic network profile.
4. Do not expose the service to the public internet.

### Certificate / firewall checklist

- [ ] TLS certificate installed and trusted on clinic iPhones
- [ ] Firewall allows inbound 443/8000 from clinic WLAN/VLAN only
- [ ] mDNS/hostname documented for physicians
- [ ] Pairing TTL reviewed with security team
- [ ] Workstation confirmation / additional auth policy decided for production

## Storage

Default: `C:\OpenSnap\data\opensnap_sessions\`

Restrict NTFS permissions to the recording service account and authorized clinical staff. Patient identifiers live in SQLite and must not appear in directory names.

## Uninstall

1. Stop the service / scheduled task.
2. Archive or securely wipe `data\` per institutional retention policy.
3. Remove the application folder.
