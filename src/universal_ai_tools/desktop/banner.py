"""The on-screen banner and the stop hotkey, in a small helper process.

The banner is a thin orange strip at the top centre of the main screen that says Claude is
controlling the Mac, which apps, for how long, and how to stop it. It shows while an input
grant is active (``grants.py``) and hides otherwise. It never takes the focus, the keyboard,
or the mouse: it is a borderless, non-activating panel that ignores mouse events, on every
Space, so clicks and keys go to whatever is under it. It is not an ordinary window (its level
is the status level), so ``list_windows`` does not list it and the input tools refuse it.

The stop hotkey (``Control+Option+Esc``) is registered with Carbon's ``RegisterEventHotKey``:
macOS then tells the helper when, and only when, that combination is pressed. Nothing else
about the keyboard is seen, unlike an event tap, and no permission is needed.

Why a helper process: AppKit windows and Carbon hotkeys need an event loop on a process's
main thread, and the server's main thread serves MCP. ``BannerHost`` (in the server) starts
``python -I -m universal_ai_tools.desktop.banner``, sends it the banner text as JSON lines on
stdin about once a second, and reads lines from its stdout: ``held`` once the hotkey is
registered (``unheld`` if it could not be), and ``hotkey`` when it is pressed, which stops all
input (``Desktop.halt``: the stop file, shared by every server process). The helper exits when
its stdin closes, that is, when the server exits. The hotkey is the only emergency stop, so
the input tools refuse to act until ``held`` has arrived (``BannerHost.wait_held``).

This module starts a process, so it is one of the modules ``tests/test_no_subprocess.py``
allows to; it is imported only when input is enabled.
"""

from __future__ import annotations

import contextlib
import ctypes
import json
import logging
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from typing import IO, Any

logger = logging.getLogger(__name__)

HOTKEY_TEXT = "Control+Option+Esc"
HOTKEY_MESSAGE = "hotkey"
HELD_MESSAGE = "held"
UNHELD_MESSAGE = "unheld"
_ESCAPE = 0x35
_CONTROL_KEY = 0x1000
_OPTION_KEY = 0x0800
_KEYBOARD_CLASS = int.from_bytes(b"keyb", "big")
_HOTKEY_PRESSED = 5
_SIGNATURE = int.from_bytes(b"UAIT", "big")
_UPDATE_SECONDS = 1.0
_RETRY_SECONDS = 5.0


class BannerHost:
    """Runs and feeds the helper from the server, and knows whether it holds the hotkey."""

    def __init__(
        self,
        text: Callable[[], str | None],
        on_hotkey: Callable[[], None],
        *,
        command: list[str] | None = None,
    ) -> None:
        self._text = text
        self._on_hotkey = on_hotkey
        self._command = command or [sys.executable, "-I", "-m", "universal_ai_tools.desktop.banner"]
        self._process: subprocess.Popen[str] | None = None
        self._stopping = threading.Event()
        self._held = threading.Event()

    def wait_held(self, timeout: float) -> bool:
        """Whether the helper holds the stop hotkey, waiting up to ``timeout`` seconds."""
        return self._held.wait(timeout)

    def start(self) -> bool:
        try:
            self._process = subprocess.Popen(  # noqa: S603 - this package's own helper, no shell
                self._command,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                bufsize=1,
                close_fds=True,
            )
        except OSError as exc:
            logger.warning("the banner helper could not start: %s", type(exc).__name__)
            return False
        threading.Thread(target=self._feed, daemon=True, name="banner-feed").start()
        threading.Thread(target=self._listen, daemon=True, name="banner-listen").start()
        return True

    def stop(self) -> None:
        self._stopping.set()
        process = self._process
        if process is not None and process.stdin is not None:
            with contextlib.suppress(OSError):
                process.stdin.close()

    def _feed(self) -> None:
        process = self._process
        if process is None or process.stdin is None:
            return
        last: str | None = None
        while not self._stopping.is_set() and process.poll() is None:
            try:
                text = self._text() or ""
            except Exception:
                text = ""
            if text != last:
                try:
                    process.stdin.write(json.dumps({"text": text}) + "\n")
                    process.stdin.flush()
                except (OSError, ValueError):
                    return
                last = text
            time.sleep(_UPDATE_SECONDS)

    def _listen(self) -> None:
        process = self._process
        if process is None or process.stdout is None:
            return
        try:
            for line in process.stdout:
                message = line.strip()
                if message == HOTKEY_MESSAGE:
                    try:
                        self._on_hotkey()
                    except Exception:
                        logger.exception("the stop hotkey handler failed")
                elif message == HELD_MESSAGE:
                    self._held.set()
                elif message == UNHELD_MESSAGE:
                    self._held.clear()
        finally:
            # The helper has gone, and the hotkey with it: input is refused from now on.
            self._held.clear()
            # Release both pipes and reap it, so nothing is left open.
            self._stopping.set()
            for stream in (process.stdout, process.stdin):
                if stream is not None:
                    with contextlib.suppress(OSError):
                        stream.close()
            with contextlib.suppress(subprocess.TimeoutExpired):
                process.wait(timeout=5)


# The helper process.


def _read_texts(stream: IO[str], latest: dict[str, Any]) -> None:
    for line in stream:
        try:
            message = json.loads(line)
        except ValueError:
            continue
        if isinstance(message, dict) and isinstance(message.get("text"), str):
            latest["text"] = message["text"]
    latest["closed"] = True


class _Hotkey:
    """Control+Option+Esc through Carbon's hot key API."""

    class _HotKeyId(ctypes.Structure):
        _fields_ = (("signature", ctypes.c_uint32), ("id", ctypes.c_uint32))

    class _EventTypeSpec(ctypes.Structure):
        _fields_ = (("eventClass", ctypes.c_uint32), ("eventKind", ctypes.c_uint32))

    _HANDLER = ctypes.CFUNCTYPE(ctypes.c_int32, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p)

    def __init__(self, pressed: Callable[[], None]) -> None:
        carbon = ctypes.CDLL("/System/Library/Frameworks/Carbon.framework/Carbon")
        carbon.GetApplicationEventTarget.restype = ctypes.c_void_p
        carbon.InstallEventHandler.argtypes = [
            ctypes.c_void_p, self._HANDLER, ctypes.c_uint32, ctypes.c_void_p,
            ctypes.c_void_p, ctypes.c_void_p,
        ]  # fmt: skip
        carbon.InstallEventHandler.restype = ctypes.c_int32
        carbon.RegisterEventHotKey.argtypes = [
            ctypes.c_uint32, ctypes.c_uint32, self._HotKeyId, ctypes.c_void_p, ctypes.c_uint32,
            ctypes.POINTER(ctypes.c_void_p),
        ]  # fmt: skip
        carbon.RegisterEventHotKey.restype = ctypes.c_int32
        target = carbon.GetApplicationEventTarget()

        def handler(_call: int, _event: int, _data: int) -> int:
            pressed()
            return 0

        self._callback = self._HANDLER(handler)  # kept alive for the life of the helper
        spec = self._EventTypeSpec(_KEYBOARD_CLASS, _HOTKEY_PRESSED)
        status = carbon.InstallEventHandler(
            target, self._callback, 1, ctypes.byref(spec), None, None
        )
        if status != 0:
            raise OSError(f"cannot install the hot key handler ({status})")
        self._ref = ctypes.c_void_p()
        status = carbon.RegisterEventHotKey(
            _ESCAPE,
            _CONTROL_KEY | _OPTION_KEY,
            self._HotKeyId(_SIGNATURE, 1),
            target,
            0,
            ctypes.byref(self._ref),
        )
        if status != 0:
            raise OSError(f"cannot register {HOTKEY_TEXT} ({status}); another app may hold it")


def _run_helper() -> int:
    import AppKit
    from Foundation import NSMakeRect, NSTimer

    app = AppKit.NSApplication.sharedApplication()
    # No Dock icon, no menu bar, never the active app.
    app.setActivationPolicy_(AppKit.NSApplicationActivationPolicyAccessory)

    def report_hotkey() -> None:
        print(HOTKEY_MESSAGE, flush=True)

    # Only one process can hold the hotkey (Claude Desktop and Claude Code may each run a
    # helper). One that could not register keeps trying, so the hotkey outlives the other.
    hotkey: dict[str, Any] = {"held": None, "tried": 0.0}

    def register() -> None:
        hotkey["tried"] = time.monotonic()
        try:
            hotkey["held"] = _Hotkey(report_hotkey)
        except OSError as exc:
            print(f"# {exc}", file=sys.stderr, flush=True)
            print(UNHELD_MESSAGE, flush=True)
            return
        print(HELD_MESSAGE, flush=True)

    register()

    width, height = 640, 28
    panel = AppKit.NSPanel.alloc().initWithContentRect_styleMask_backing_defer_(
        NSMakeRect(0, 0, width, height),
        AppKit.NSWindowStyleMaskBorderless | AppKit.NSWindowStyleMaskNonactivatingPanel,
        AppKit.NSBackingStoreBuffered,
        False,
    )
    panel.setLevel_(AppKit.NSStatusWindowLevel)
    panel.setIgnoresMouseEvents_(True)
    panel.setHidesOnDeactivate_(False)
    panel.setOpaque_(False)
    panel.setHasShadow_(True)
    panel.setBackgroundColor_(
        AppKit.NSColor.colorWithCalibratedRed_green_blue_alpha_(0.93, 0.45, 0.07, 0.94)
    )
    panel.setCollectionBehavior_(
        AppKit.NSWindowCollectionBehaviorCanJoinAllSpaces
        | AppKit.NSWindowCollectionBehaviorStationary
        | AppKit.NSWindowCollectionBehaviorFullScreenAuxiliary
        | AppKit.NSWindowCollectionBehaviorIgnoresCycle
    )
    label = AppKit.NSTextField.labelWithString_("")
    label.setTextColor_(AppKit.NSColor.whiteColor())
    label.setFont_(AppKit.NSFont.boldSystemFontOfSize_(13))
    label.setAlignment_(AppKit.NSTextAlignmentCenter)
    label.setFrame_(NSMakeRect(8, 5, width - 16, height - 10))
    panel.contentView().addSubview_(label)

    latest: dict[str, Any] = {"text": "", "closed": False}
    threading.Thread(target=_read_texts, args=(sys.stdin, latest), daemon=True).start()
    shown = {"text": None}

    def update(_timer: Any) -> None:
        if latest["closed"]:
            app.terminate_(None)
            return
        if hotkey["held"] is None and time.monotonic() - hotkey["tried"] > _RETRY_SECONDS:
            register()
        text = latest["text"]
        if text == shown["text"]:
            return
        shown["text"] = text
        if not text:
            panel.orderOut_(None)
            return
        label.setStringValue_(text)
        screen = AppKit.NSScreen.mainScreen().visibleFrame()
        x = screen.origin.x + (screen.size.width - width) / 2
        y = screen.origin.y + screen.size.height - height - 6
        panel.setFrameOrigin_((x, y))
        panel.orderFrontRegardless()

    timer = NSTimer.scheduledTimerWithTimeInterval_repeats_block_(0.25, True, update)
    app.run()
    del timer
    return 0


if __name__ == "__main__":
    raise SystemExit(_run_helper())
