# SPDX-License-Identifier: GPL-2.0-only WITH Universal-FOSS-exception-1.0
"""Start WaveMaterial: preflight, the job scheduler, the local server, and the window.

The window is pywebview (the system's web view). If it can't open, the app falls back to
the default browser and keeps running until interrupted (Ctrl+C).
"""

from __future__ import annotations

import json
import logging
import logging.handlers
import os
import secrets
import sys
import threading
import time
import webbrowser
from pathlib import Path

from wavematerial import __version__
from wavematerial.config import Paths, load_settings
from wavematerial.jobs.lock import AlreadyRunning, InstanceLock
from wavematerial.jobs.scheduler import Scheduler
from wavematerial.jobs.store import JobStore
from wavematerial.models import folders
from wavematerial.models.installer import Installer
from wavematerial.models.manifest import load_manifest
from wavematerial.preflight import detect_devices, in_wsl, physical_cores
from wavematerial.updater import Updater, current_install
from wavematerial.updates import UpdateChecker
from wavematerial.web import create_app
from wavematerial.web.context import AppContext, NativeHooks

log = logging.getLogger("wavematerial")

WINDOWED = (1280, 720)  # the window size outside full screen: 16:9, 720p
APP_ID = "io.github.s7u512.WaveMaterial"  # desktop entry name; also the Flatpak app ID


def _setup_logging(paths: Paths) -> None:
    paths.logs_dir.mkdir(parents=True, exist_ok=True)
    handler = logging.handlers.RotatingFileHandler(
        paths.logs_dir / "app.log", maxBytes=1 << 20, backupCount=3, encoding="utf-8"
    )
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    root.addHandler(handler)
    logging.getLogger("waitress").setLevel(logging.WARNING)


# Browser mode: how long after the last page stops checking in the app quits by itself.
IDLE_EXIT = 300


def _serve_browser(ctx: AppContext, idle_exit: float = IDLE_EXIT, tick: float = 15) -> str:
    """Keep serving until Quit, Ctrl+C, or no page has been open for `idle_exit` seconds."""
    ctx.last_seen = time.monotonic()  # time to open the browser
    try:
        while not ctx.quit.wait(tick):
            if time.monotonic() - ctx.last_seen > idle_exit:
                log.info("No page has been open for %d s; quitting", idle_exit)
                return "idle"
    except KeyboardInterrupt:
        return "interrupted"
    log.info("Quit from the browser")
    return "quit"


def _open_window(ctx: AppContext, url: str) -> None:
    """Show the app window; returns when it is closed. Raises if no window can be shown."""
    if sys.platform == "win32":
        # Without the WebView2 runtime, pywebview quietly falls back to MSHTML (Internet
        # Explorer's engine), where this UI can't work. Refuse it, so the app opens in the
        # browser instead.
        from webview.platforms import winforms

        if winforms.renderer != "edgechromium":
            raise RuntimeError(f"WebView2 is not available (pywebview chose {winforms.renderer})")
    elif sys.platform == "linux":
        # The window's app ID (Wayland) and WM_CLASS (X11) come from the program name, which
        # would otherwise be "python3.12"; docks match it to io.github.s7u512.WaveMaterial.desktop.
        from gi.repository import GLib

        GLib.set_prgname(APP_ID)
        GLib.set_application_name("WaveMaterial")
    import webview
    from webview.dom import DOMEventHandler

    window = webview.create_window(
        "WaveMaterial",
        url,
        width=WINDOWED[0],
        height=WINDOWED[1],
        fullscreen=True,
        min_size=(960, 720),
        background_color="#111214",
        text_select=True,
    )
    state = {"full": True}

    def toggle_fullscreen() -> bool:
        window.toggle_fullscreen()
        state["full"] = not state["full"]
        if not state["full"]:  # leaving full screen: a 16:9 720p window, centred if allowed
            window.resize(*WINDOWED)
            if webview.screens:
                screen = webview.screens[0]
                window.move(
                    max(0, (screen.width - WINDOWED[0]) // 2),
                    max(0, (screen.height - WINDOWED[1]) // 2),
                )
        return state["full"]

    def pick_files() -> list[str]:
        return list(window.create_file_dialog(webview.FileDialog.OPEN, allow_multiple=True) or [])

    def pick_folder() -> str | None:
        chosen = window.create_file_dialog(webview.FileDialog.FOLDER)
        return chosen[0] if chosen else None

    def save_file(name: str, folder: str) -> str | None:
        chosen = window.create_file_dialog(
            webview.FileDialog.SAVE, directory=folder, save_filename=name
        )
        if isinstance(chosen, (list, tuple)):  # some platforms return a one-item tuple
            chosen = chosen[0] if chosen else None
        return chosen or None

    def on_drop(event: dict) -> None:
        files = event.get("dataTransfer", {}).get("files", [])
        paths = [f["pywebviewFullPath"] for f in files if f.get("pywebviewFullPath")]
        if paths:
            window.evaluate_js(f"window.wmAddDropped({json.dumps(paths)})")

    def on_loaded() -> None:
        window.dom.document.events.drop += DOMEventHandler(on_drop, True, True)

    window.events.loaded += on_loaded
    ctx.native = NativeHooks(pick_files, pick_folder, toggle_fullscreen, save_file, window.destroy)
    ctx.fullscreen = True
    # Linux uses WebKitGTK. Without this, pywebview tries Qt first on KDE and logs an error.
    gui = "gtk" if sys.platform.startswith("linux") else None
    webview.start(private_mode=True, gui=gui)


def _running_marker() -> None:
    """On Windows, a named mutex the installer waits on while it exists (see the .iss)."""
    if sys.platform == "win32":
        import ctypes

        global _MUTEX
        _MUTEX = ctypes.windll.kernel32.CreateMutexW(None, False, "WaveMaterialRunning")


_MUTEX = None
# Build tests only (packaging/tarball/update_selftest.py): a file to write "started" into,
# then exit at once instead of opening a window, so an update's restart can be seen.
SELFTEST_STARTED = "WAVEMATERIAL_SELFTEST_STARTED"


def main(argv: list[str] | None = None) -> int:
    if marker := os.environ.get(SELFTEST_STARTED):
        Path(marker).write_text(f"started {__version__} from {sys.executable}\n", encoding="utf-8")
        return 0
    paths = Paths.default()
    _setup_logging(paths)
    log.info("WaveMaterial %s starting", __version__)

    lock = InstanceLock(paths.state_dir / "instance.lock")
    _running_marker()
    try:
        lock.acquire()
    except AlreadyRunning:
        print("WaveMaterial is already running.", file=sys.stderr)
        return 1

    started = time.monotonic()
    devices = detect_devices()
    cores, wsl = physical_cores(), in_wsl()
    log.info("Preflight took %.2f s; devices: %s", time.monotonic() - started, devices)

    manifest = load_manifest()
    store = JobStore(paths.jobs_db)

    def settings():
        return load_settings(paths.settings_file)

    scheduler = Scheduler(store, paths, settings, devices, cores, wsl=wsl)
    installer = Installer(manifest, lambda: paths.models_dir(settings()), paths.cache_dir)
    folders.write_pointer(paths.data_dir, paths.models_dir(settings()))  # for the uninstaller
    updates = UpdateChecker(paths.state_dir / "update.json")
    install, update_why = current_install()
    updater = Updater(paths.cache_dir, install) if install else None
    if updater:
        updater.clean()
    ctx = AppContext(
        paths=paths, store=store, scheduler=scheduler, installer=installer, updates=updates,
        manifest=manifest, devices=devices, cores=cores, wsl=wsl,
        token=secrets.token_urlsafe(32), updater=updater, update_why=update_why,
    )  # fmt: skip

    from waitress import create_server

    server = create_server(create_app(ctx), host="127.0.0.1", port=0, threads=8)
    ctx.port = server.effective_port
    threading.Thread(target=server.run, name="http", daemon=True).start()
    scheduler.start()
    if settings().update_check:
        updates.check_in_background()

    url = f"http://127.0.0.1:{ctx.port}/?token={ctx.token}"
    try:
        try:
            _open_window(ctx, url)
        except Exception:
            log.exception("The app window could not open; using the browser instead")
            ctx.native = NativeHooks()
            print(
                "The WaveMaterial window could not open, so it opened in your browser.\n"
                "To quit, use Quit WaveMaterial in its sidebar (or press Ctrl+C here). It also\n"
                "quits by itself a few minutes after you close its last tab.",
                file=sys.stderr,
            )
            webbrowser.open(url)
            _serve_browser(ctx)
    finally:
        log.info("Shutting down")
        scheduler.shutdown()
        ctx.passages.shutdown()  # after the scheduler, which would start the next job
        ctx.playback.shutdown()
        server.close()
        lock.release()
        if updater:
            updater.apply()  # after everything has shut down
    return 0
