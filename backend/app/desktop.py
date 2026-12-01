"""OpenSnap desktop entrypoint — used by the Windows EXE and local `python -m app.desktop`.

Starts the local recording service and opens the UI in the default browser.
No Cloudflare, no git clone, no manual uvicorn for end users.

Also registers the Windows `opensnap://` URL protocol so the Cloudflare UI
can optionally start this EXE via a deep-link after one-time install.

Clinic reliability:
- On every launch, reclaims port 8000 when a prior OpenSnap/ours process still
  holds it (graceful Quit, then Windows PID terminate) and continues startup
  without a dialog. Foreign owners still get a clear error dialog.
- Registers atexit / signal / Windows end-session handlers so unclean closes
  (Task Manager End task, logoff, kill) still release capture when the OS
  allows clean teardown; next cold start recovers leftovers via reclaim.
"""

from __future__ import annotations

import argparse
import atexit
import logging
import signal
import sys
import threading
import time
import urllib.request
import webbrowser
from typing import Optional

import uvicorn

from app.config import get_settings
from app.main import app
from app.protocol import (
    extract_protocol_argv,
    parse_protocol_url,
    register_protocol,
)
from app.services.port_reclaim import (
    opensnap_health,
    port_is_open,
    reclaim_our_listener,
)

logger = logging.getLogger("opensnap.desktop")

_cleanup_lock = threading.Lock()
_cleanup_done = False
_active_server: Optional[uvicorn.Server] = None


def _maybe_register_protocol() -> None:
    """Best-effort HKCU registration so Cloudflare `opensnap://start` works afterward."""
    if sys.platform != "win32":
        return
    try:
        exe = register_protocol()
        logger.info("Registered opensnap:// → %s", exe)
    except Exception as exc:
        # Non-fatal: clinic can still double-click the EXE or run the PowerShell helper.
        logger.warning("Could not register opensnap:// protocol: %s", exc)


def _port_open(host: str, port: int) -> bool:
    return port_is_open(host, port)


def _wait_then_open(url: str, host: str, port: int, timeout: float = 30.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if _port_open(host, port):
            webbrowser.open(url)
            return
        time.sleep(0.2)
    # Still try — user can refresh if startup is slow.
    webbrowser.open(url)


def _redirect_output_if_windowed(log_dir) -> None:
    """The EXE is built without a console, so stdout/stderr are None; uvicorn needs real streams."""
    if sys.stdout is not None and sys.stderr is not None:
        return
    log_dir.mkdir(parents=True, exist_ok=True)
    log_file = open(log_dir / "opensnap.log", "a", encoding="utf-8", buffering=1)  # noqa: SIM115
    if sys.stdout is None:
        sys.stdout = log_file
    if sys.stderr is None:
        sys.stderr = log_file


def _running_opensnap(port: int) -> bool:
    """True when another OpenSnap is already serving this port (e.g. the EXE was double-clicked twice)."""
    health = opensnap_health(port)
    if not health:
        return False
    return health.get("service") == get_settings().app_name


def _ui_is_served(port: int) -> bool:
    """True when GET / returns the React shell (not the 'Frontend not built yet' JSON)."""
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=1.5) as res:
            content_type = (res.headers.get("Content-Type") or "").lower()
            body = res.read(512)
            if "text/html" in content_type:
                return True
            if b"Frontend not built" in body:
                return False
            head = body.lstrip()[:64].lower()
            return head.startswith(b"<!doctype") or head.startswith(b"<html")
    except Exception:
        return False


def _cleanup_runtime(reason: str = "exit") -> None:
    """Best-effort release of capture + HTTP server on any exit path.

    Hard TerminateProcess (Task Manager → End task) may skip this; cold-start
    reclaim covers that case. Prefer this path whenever the OS delivers a
    close/logoff/ctrl signal.
    """
    global _cleanup_done, _active_server
    with _cleanup_lock:
        if _cleanup_done:
            return
        _cleanup_done = True
    logger.info("Desktop cleanup starting (%s)", reason)
    try:
        from app.services.video.pipeline import get_video_pipeline

        get_video_pipeline().shutdown()
    except Exception as exc:  # noqa: BLE001
        logger.warning("Pipeline shutdown during cleanup failed: %s", exc)
    server = _active_server
    if server is not None:
        try:
            server.should_exit = True
            # Force the serve loop to notice even if stuck in accept.
            server.force_exit = True
        except Exception:  # noqa: BLE001
            pass
    logger.info("Desktop cleanup finished (%s)", reason)


def _install_exit_handlers() -> None:
    atexit.register(_cleanup_runtime, "atexit")

    def _signal_handler(signum, _frame) -> None:
        _cleanup_runtime(f"signal:{signum}")
        # Ask uvicorn to stop; fall back to exit if no server yet.
        server = _active_server
        if server is not None:
            server.should_exit = True
            server.force_exit = True
        else:
            raise SystemExit(0)

    for sig_name in ("SIGINT", "SIGTERM", "SIGBREAK"):
        sig = getattr(signal, sig_name, None)
        if sig is None:
            continue
        try:
            signal.signal(sig, _signal_handler)
        except Exception:  # noqa: BLE001
            pass

    if sys.platform == "win32":
        _install_windows_close_handlers()


def _install_windows_close_handlers() -> None:
    """Catch console ctrl + logoff/shutdown so capture is released without browser Quit.

    The packaged EXE is windowless (``console=False``). Task Manager ``End task``
    often uses TerminateProcess, which skips Python atexit — cold-start reclaim
    covers that. When Windows delivers CTRL_CLOSE / logoff / shutdown, this
    handler still runs and releases DirectShow/MSMF before the process dies.
    """
    try:
        import ctypes
        from ctypes import wintypes

        HandlerRoutine = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.DWORD)

        @HandlerRoutine
        def _ctrl_handler(ctrl_type: int) -> bool:
            # 0 CTRL_C, 1 CTRL_BREAK, 2 CTRL_CLOSE, 5 CTRL_LOGOFF, 6 CTRL_SHUTDOWN
            _cleanup_runtime(f"win-ctrl:{ctrl_type}")
            server = _active_server
            if server is not None:
                server.should_exit = True
                server.force_exit = True
            # True = we handled it (avoids abrupt abort before cleanup returns).
            return True

        ctypes.windll.kernel32.SetConsoleCtrlHandler(_ctrl_handler, True)
        # Keep a reference so the callback is not GC'd.
        _install_windows_close_handlers._ctrl_handler = _ctrl_handler  # type: ignore[attr-defined]
    except Exception as exc:  # noqa: BLE001
        logger.debug("SetConsoleCtrlHandler unavailable: %s", exc)

    # Hidden top-level window so End task / session end can deliver WM_CLOSE
    # instead of only TerminateProcess. Not shown in the taskbar.
    def _message_pump() -> None:
        try:
            import ctypes
            from ctypes import wintypes

            user32 = ctypes.windll.user32
            kernel32 = ctypes.windll.kernel32

            class WNDCLASSW(ctypes.Structure):
                _fields_ = [
                    ("style", wintypes.UINT),
                    ("lpfnWndProc", ctypes.c_void_p),
                    ("cbClsExtra", ctypes.c_int),
                    ("cbWndExtra", ctypes.c_int),
                    ("hInstance", wintypes.HINSTANCE),
                    ("hIcon", wintypes.HICON),
                    ("hCursor", wintypes.HANDLE),
                    ("hbrBackground", wintypes.HBRUSH),
                    ("lpszMenuName", wintypes.LPCWSTR),
                    ("lpszClassName", wintypes.LPCWSTR),
                ]

            WNDPROC = ctypes.WINFUNCTYPE(
                ctypes.c_long, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM
            )
            WM_CLOSE = 0x0010
            WM_DESTROY = 0x0002
            WM_QUERYENDSESSION = 0x0011
            WM_ENDSESSION = 0x0016
            WS_EX_TOOLWINDOW = 0x00000080
            SW_HIDE = 0

            @WNDPROC
            def _wndproc(hwnd, msg, wparam, lparam):
                if msg in (WM_CLOSE, WM_QUERYENDSESSION, WM_ENDSESSION):
                    _cleanup_runtime(f"win-msg:{msg}")
                    server = _active_server
                    if server is not None:
                        server.should_exit = True
                        server.force_exit = True
                    if msg == WM_CLOSE:
                        user32.DestroyWindow(hwnd)
                    if msg == WM_QUERYENDSESSION:
                        return 1
                    return 0
                if msg == WM_DESTROY:
                    user32.PostQuitMessage(0)
                    return 0
                return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

            hinstance = kernel32.GetModuleHandleW(None)
            class_name = "OpenSnapHiddenCloseSink"
            wc = WNDCLASSW()
            wc.style = 0
            wc.lpfnWndProc = ctypes.cast(_wndproc, ctypes.c_void_p)
            wc.cbClsExtra = 0
            wc.cbWndExtra = 0
            wc.hInstance = hinstance
            wc.hIcon = None
            wc.hCursor = None
            wc.hbrBackground = None
            wc.lpszMenuName = None
            wc.lpszClassName = class_name
            if not user32.RegisterClassW(ctypes.byref(wc)):
                # Class may already exist from a prior thread in tests — try create anyway.
                pass
            hwnd = user32.CreateWindowExW(
                WS_EX_TOOLWINDOW,
                class_name,
                "OpenSnap",
                0,
                0,
                0,
                0,
                0,
                None,
                None,
                hinstance,
                None,
            )
            if not hwnd:
                return
            user32.ShowWindow(hwnd, SW_HIDE)
            _message_pump._keep = (_wndproc, hwnd)  # type: ignore[attr-defined]
            msg = wintypes.MSG()
            while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))
        except Exception as exc:  # noqa: BLE001
            logger.debug("Windows close sink unavailable: %s", exc)

    threading.Thread(target=_message_pump, name="opensnap-win-close", daemon=True).start()


def _ensure_port_available(port: int) -> None:
    """Reclaim our leftover/prior listener if needed; dialog only for foreign owners / hard failures."""
    settings = get_settings()

    if not port_is_open("127.0.0.1", port):
        return

    if _running_opensnap(port):
        if _ui_is_served(port):
            logger.info("Prior OpenSnap still on port %s; reclaiming so this launch can start", port)
        else:
            logger.warning("OpenSnap API without UI on port %s; reclaiming", port)

    result = reclaim_our_listener(
        port,
        desktop_token=settings.desktop_api_token,
        service_name=settings.app_name,
    )
    if result.reclaimed:
        logger.info("%s", result.message)
        return

    # Raise only — main() shows a single dialog (avoid duplicate MessageBoxes).
    logger.error("%s", result.message.replace("\n\n", " "))
    raise OSError(result.message)


def run(host: str | None = None, port: int | None = None, open_browser: bool = True) -> None:
    global _active_server, _cleanup_done

    from app.paths import frontend_dist_dir

    settings = get_settings()
    _redirect_output_if_windowed(settings.data_dir / "logs")
    # Listen on the LAN so the iPhone remote can connect. LanRemoteOnlyMiddleware
    # limits other devices to the PHI-free remote endpoints.
    host = host or "0.0.0.0"
    port = int(port or settings.port or 8000)
    url = f"http://127.0.0.1:{port}"

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    _cleanup_done = False
    _install_exit_handlers()

    # Always reclaim our prior listener so a double-click starts a fresh instance.
    # Foreign owners still get a dialog; active recording refuses reclaim without force-kill.
    _ensure_port_available(port)

    ui_dir = frontend_dist_dir()
    index = ui_dir / "index.html"
    if not index.is_file():
        message = (
            f"OpenSnap UI is missing at:\n{index}\n\n"
            "Re-extract OpenSnap-windows.zip so OpenSnap.exe and the _internal "
            "folder sit side by side at the extract location."
        )
        logger.error("UI missing: %s", index)
        raise OSError(message)

    logger.info("Starting OpenSnap on %s (data: %s, ui: %s)", url, settings.data_dir, ui_dir)
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    settings.sessions_dir.mkdir(parents=True, exist_ok=True)

    if open_browser:
        threading.Thread(
            target=_wait_then_open,
            args=(url, "127.0.0.1", port),
            daemon=True,
        ).start()

    config = uvicorn.Config(app, host=host, port=port, log_level="info", timeout_graceful_shutdown=8)
    server = uvicorn.Server(config)
    _active_server = server
    app.state.uvicorn_server = server
    try:
        server.run()
    except SystemExit:
        # uvicorn calls sys.exit(1) when it cannot bind instead of raising.
        if not server.started:
            # Last-chance reclaim if something grabbed the port during startup.
            try:
                _ensure_port_available(port)
                server.run()
            except Exception:
                raise OSError(
                    f"Port {port} is already in use. If a previous OpenSnap did not exit, "
                    "start OpenSnap.exe again — it will try to reclaim the port automatically."
                ) from None
            return
        raise
    finally:
        _cleanup_runtime("server-exit")
        _active_server = None


def _show_error(message: str) -> None:
    """With no console window, a dialog is the only way the user sees a startup failure."""
    if sys.platform != "win32":
        return
    try:
        import ctypes

        ctypes.windll.user32.MessageBoxW(None, message, "OpenSnap", 0x10)
    except Exception:
        pass


def main(argv: list[str] | None = None) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)
    remaining, protocol_url = extract_protocol_argv(raw)

    parser = argparse.ArgumentParser(description="OpenSnap desktop recording service")
    parser.add_argument("--host", default=None, help="Bind address (default 0.0.0.0 / LAN)")
    parser.add_argument("--port", type=int, default=None, help="Port (default 8000)")
    parser.add_argument(
        "--no-browser",
        action="store_true",
        help="Do not open the default browser automatically",
    )
    parser.add_argument(
        "--local-only",
        action="store_true",
        help="Bind 127.0.0.1 only (disables the iPhone remote)",
    )
    parser.add_argument(
        "--register-protocol",
        action="store_true",
        help="Register opensnap:// in HKCU for this EXE and exit (no service start)",
    )
    parser.add_argument(
        "--lan",
        action="store_true",
        help="Bind 0.0.0.0 so clinic LAN devices can reach the service (default)",
    )
    args = parser.parse_args(remaining)

    open_browser = not args.no_browser
    if protocol_url:
        try:
            launch = parse_protocol_url(protocol_url)
        except ValueError as exc:
            logger.error("%s", exc)
            _show_error(str(exc))
            return 2
        if launch.action == "register" or args.register_protocol:
            try:
                exe = register_protocol()
                logger.info("Registered opensnap:// → %s", exe)
                return 0
            except OSError as exc:
                _show_error(f"Could not register opensnap://:\n\n{exc}")
                return 1
        # Deep-link from Cloudflare: start the recorder; browser open only if requested.
        open_browser = launch.open_browser and not args.no_browser
        logger.info("Protocol launch %s (open_browser=%s)", launch.raw, open_browser)

    if args.register_protocol and not protocol_url:
        try:
            exe = register_protocol()
            logger.info("Registered opensnap:// → %s", exe)
            return 0
        except OSError as exc:
            _show_error(f"Could not register opensnap://:\n\n{exc}")
            return 1

    # Keep protocol registration fresh whenever the EXE runs (path may move after re-extract).
    _maybe_register_protocol()

    host = "127.0.0.1" if args.local_only else args.host
    if args.lan and host is None:
        host = "0.0.0.0"
    try:
        run(host=host, port=args.port, open_browser=open_browser)
    except KeyboardInterrupt:
        _cleanup_runtime("keyboard-interrupt")
        return 0
    except OSError as exc:
        logger.error("Failed to start OpenSnap: %s", exc)
        # One dialog only (startup helpers raise without MessageBox).
        _show_error(str(exc))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
