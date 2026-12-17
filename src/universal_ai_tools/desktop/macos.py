"""The desktop backend for macOS: Quartz for windows, screenshots, and input events, AppKit for
apps, and the Accessibility API for focusing windows and reading what typing produced.

Coordinates are in global display points (the origin is the top-left corner of the main
display), which is what window bounds, mouse events, and ``capture`` regions all use, so a
point read from a screenshot maps back exactly whatever the display's scale (Retina) is.

macOS grants two permissions per app, once, in System Settings ▸ Privacy & Security:

* **Screen Recording**, without which a screenshot shows only the desktop and the menu bar
  and window titles are hidden. ``capture`` and ``list_windows`` refuse with a clear message
  instead of returning a misleading picture.
* **Accessibility**, without which posted mouse and keyboard events are silently dropped.
  Every input action checks it first and refuses with a clear message.

Both are granted to the app that runs the server: Terminal, iTerm, or VS Code for Claude
Code; Claude for Claude Desktop.

Input is posted at the HID level (``kCGHIDEventTap``), as if from the keyboard and mouse.
Nothing here can reach the secure input of a password field: macOS ignores synthetic typing
there. ``tools.py`` makes every safety decision; this backend only reports facts and does
what it is told.
"""

from __future__ import annotations

import contextlib
import ctypes
import fcntl
import functools
import os
import threading
import time
from collections.abc import Callable
from typing import Any

import AppKit
import HIServices
import Quartz

from universal_ai_tools.desktop.ax import AXTree
from universal_ai_tools.desktop.backend import (
    Bitmap,
    ElementAction,
    ElementInfo,
    MouseButton,
    Rect,
    TableData,
    WindowInfo,
)

SCREEN_RECORDING = "Screen Recording"
ACCESSIBILITY = "Accessibility"
_PANES = {
    SCREEN_RECORDING: "Screen & System Audio Recording",
    ACCESSIBILITY: "Accessibility",
}
NOTIFICATION_CENTER = "com.apple.usernotificationcenter"
"""The process that shows ``CFUserNotification`` alerts, including the approval dialog."""

_MODIFIER_FLAGS = {
    0x37: Quartz.kCGEventFlagMaskCommand,  # command
    0x36: Quartz.kCGEventFlagMaskCommand,  # right command
    0x38: Quartz.kCGEventFlagMaskShift,
    0x3C: Quartz.kCGEventFlagMaskShift,
    0x3A: Quartz.kCGEventFlagMaskAlternate,  # option
    0x3D: Quartz.kCGEventFlagMaskAlternate,
    0x3B: Quartz.kCGEventFlagMaskControl,
    0x3E: Quartz.kCGEventFlagMaskControl,
}
_RETURN = 0x24
_TAB = 0x30
_TYPING_PAUSE_SECONDS = 0.02
_INPUT_LOCK_WAIT_SECONDS = 3.0
_FOCUS_WAIT_SECONDS = 1.0
_FOCUS_ATTEMPTS = 3
_HOTKEY_WAIT_SECONDS = 5.0  # the helper's start, the first time
_FOCUS_SETTLE_SECONDS = 0.25


class _BsdInfo(ctypes.Structure):
    """``struct proc_bsdinfo`` (``<sys/proc_info.h>``): the owner of a process."""

    _fields_ = (
        ("pbi_flags", ctypes.c_uint32),
        ("pbi_status", ctypes.c_uint32),
        ("pbi_xstatus", ctypes.c_uint32),
        ("pbi_pid", ctypes.c_uint32),
        ("pbi_ppid", ctypes.c_uint32),
        ("pbi_uid", ctypes.c_uint32),
        ("pbi_gid", ctypes.c_uint32),
        ("pbi_ruid", ctypes.c_uint32),
        ("pbi_rgid", ctypes.c_uint32),
        ("pbi_svuid", ctypes.c_uint32),
        ("pbi_svgid", ctypes.c_uint32),
        ("rfu_1", ctypes.c_uint32),
        ("pbi_comm", ctypes.c_char * 16),
        ("pbi_name", ctypes.c_char * 32),
        ("pbi_nfiles", ctypes.c_uint32),
        ("pbi_pgid", ctypes.c_uint32),
        ("pbi_pjobc", ctypes.c_uint32),
        ("e_tdev", ctypes.c_uint32),
        ("e_tpgid", ctypes.c_uint32),
        ("pbi_nice", ctypes.c_int32),
        ("pbi_start_tvsec", ctypes.c_uint64),
        ("pbi_start_tvusec", ctypes.c_uint64),
    )


_libproc = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
_libproc.proc_pidinfo.argtypes = [
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_uint64,
    ctypes.c_void_p,
    ctypes.c_int,
]
_libproc.proc_pidinfo.restype = ctypes.c_int


def _runs_as_someone_else(pid: int) -> bool | None:
    """Whether ``pid`` runs as root or as another user than this process; None if unknown.

    macOS refuses synthetic input to some of those anyway; the tools refuse them up front.
    """
    info = _BsdInfo()
    size = ctypes.sizeof(info)
    if _libproc.proc_pidinfo(pid, 3, 0, ctypes.byref(info), size) != size:  # PROC_PIDTBSDINFO
        return None
    me = os.getuid()
    return bool(info.pbi_uid != me or info.pbi_ruid != me or info.pbi_uid == 0)


_libproc.proc_pidpath.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
_libproc.proc_pidpath.restype = ctypes.c_int
_PATH_MAX = 4096  # PROC_PIDPATHINFO_MAXSIZE


def _parent(pid: int) -> int | None:
    info = _BsdInfo()
    size = ctypes.sizeof(info)
    if _libproc.proc_pidinfo(pid, 3, 0, ctypes.byref(info), size) != size:  # PROC_PIDTBSDINFO
        return None
    return int(info.pbi_ppid)


def _executable(pid: int) -> str | None:
    buffer = ctypes.create_string_buffer(_PATH_MAX)
    length = _libproc.proc_pidpath(pid, buffer, _PATH_MAX)
    if length <= 0:
        return None
    return buffer.raw[:length].decode("utf-8", "replace")


def app_bundle_of(executable: str) -> str | None:
    """The outermost ``.app`` bundle an executable is inside: the app macOS asks about.

    A helper inside an app (``Code Helper (Plugin).app`` in ``Visual Studio Code.app``)
    counts as that app.
    """
    marker = executable.find(".app/")
    return executable[: marker + 4] if marker >= 0 else None


@functools.cache
def host_app() -> str | None:
    """The app this server runs under (Terminal, VS Code, Claude, ...), by its bundle path:
    the first ancestor process inside an ``.app``. None if there is none or it cannot be read.

    macOS grants Screen Recording and Accessibility to that app, not to this process.
    """
    pid = _parent(os.getpid())
    for _ in range(64):
        if pid is None or pid <= 1:
            return None
        executable = _executable(pid)
        bundle = app_bundle_of(executable) if executable else None
        if bundle is not None:
            return bundle
        pid = _parent(pid)
    return None


def app_name(bundle: str | None) -> str:
    if bundle is None:
        return "the app that runs Claude (Terminal, VS Code, or Claude)"
    return os.path.basename(bundle).removesuffix(".app")


def permission_missing(permission: str, bundle: str | None = None) -> str:
    """What to tell Claude, and through it the user, when ``permission`` is not allowed."""
    named = bundle is not None
    who = app_name(bundle)
    consequence = " (without it macOS drops the input)" if permission == ACCESSIBILITY else ""
    where = f" ({bundle})" if named else ""
    return (
        f"macOS has not allowed {permission} for {who}{where}, the app that runs Claude"
        f"{consequence}. Ask the user to allow it: System Settings > Privacy & Security > "
        f"{_PANES[permission]}, turn on {who if named else 'that app'} (add it with + if it "
        f"is not listed), then quit {who if named else 'that app'} completely and open it "
        "again; Claude has to be started again too. Running 'universal-ai-tools permissions' "
        f"in {who if named else 'that app'} shows what is missing."
    )


_asked: set[str] = set()
_asked_lock = threading.Lock()


def _ask_once(permission: str) -> None:
    """Let macOS show its own prompt for ``permission``, once per server process.

    The prompt asks the user; it grants nothing by itself, and macOS shows it only while
    the app has never been asked.
    """
    with _asked_lock:
        if permission in _asked:
            return
        _asked.add(permission)
    try:
        if permission == SCREEN_RECORDING:
            Quartz.CGRequestScreenCaptureAccess()
        else:
            HIServices.AXIsProcessTrustedWithOptions({HIServices.kAXTrustedCheckOptionPrompt: True})
    except Exception:
        return


def _require(permission: str) -> None:
    allowed = screen_recording_allowed if permission == SCREEN_RECORDING else accessibility_allowed
    if allowed():
        return
    _ask_once(permission)
    raise OSError(permission_missing(permission, host_app()))


class _ProcessSerialNumber(ctypes.Structure):
    _fields_ = (("high", ctypes.c_uint32), ("low", ctypes.c_uint32))


_process_manager = ctypes.CDLL(
    "/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices"
)
_process_manager.GetFrontProcess.argtypes = [ctypes.POINTER(_ProcessSerialNumber)]
_process_manager.GetFrontProcess.restype = ctypes.c_int32
_process_manager.GetProcessPID.argtypes = [
    ctypes.POINTER(_ProcessSerialNumber),
    ctypes.POINTER(ctypes.c_int32),
]
_process_manager.GetProcessPID.restype = ctypes.c_int32


def frontmost_pid() -> int:
    """The process of the app in front now; 0 if it cannot be told.

    Asked of the window server each time (the Process Manager's ``GetFrontProcess``,
    deprecated but still the one live answer that needs no run loop). Not
    ``NSWorkspace.frontmostApplication()``: AppKit refreshes that only from notifications on
    the main run loop, which this server never runs, so it keeps naming whichever app was in
    front when it was first asked (found live: it named VS Code while Chrome was in front).
    Not Accessibility either: an Electron app in front (VS Code) does not answer it.
    """
    serial = _ProcessSerialNumber()
    pid = ctypes.c_int32(0)
    if _process_manager.GetFrontProcess(ctypes.byref(serial)) != 0:
        return 0
    if _process_manager.GetProcessPID(ctypes.byref(serial), ctypes.byref(pid)) != 0:
        return 0
    return int(pid.value) if pid.value > 0 else 0


def screen_recording_allowed() -> bool:
    return bool(Quartz.CGPreflightScreenCaptureAccess())


def accessibility_allowed() -> bool:
    return bool(HIServices.AXIsProcessTrusted())


def request_permissions() -> tuple[bool, bool]:
    """Ask macOS to show its permission prompts, once. Returns what is allowed now."""
    if not screen_recording_allowed():
        Quartz.CGRequestScreenCaptureAccess()
    if not accessibility_allowed():
        options = {HIServices.kAXTrustedCheckOptionPrompt: True}
        HIServices.AXIsProcessTrustedWithOptions(options)
    return screen_recording_allowed(), accessibility_allowed()


def _rect(bounds: Any) -> Rect:
    x = round(float(bounds.get("X", 0)))
    y = round(float(bounds.get("Y", 0)))
    width = round(float(bounds.get("Width", 0)))
    height = round(float(bounds.get("Height", 0)))
    return Rect(x, y, x + width, y + height)


def _cg_rect(region: Rect) -> Any:
    return Quartz.CGRectMake(region.left, region.top, region.width, region.height)


def _drawn(image: Any, width: int, height: int) -> Bitmap:
    """The image's pixels, scaled to ``width`` x ``height``."""
    space = Quartz.CGColorSpaceCreateDeviceRGB()
    context = Quartz.CGBitmapContextCreate(
        None,
        width,
        height,
        8,
        width * 4,
        space,
        Quartz.kCGImageAlphaPremultipliedFirst | Quartz.kCGBitmapByteOrder32Little,
    )
    if context is None:
        raise OSError("cannot allocate the screenshot")
    Quartz.CGContextSetInterpolationQuality(context, Quartz.kCGInterpolationHigh)
    Quartz.CGContextDrawImage(context, Quartz.CGRectMake(0, 0, width, height), image)
    drawn = Quartz.CGBitmapContextCreateImage(context)
    data = Quartz.CGDataProviderCopyData(Quartz.CGImageGetDataProvider(drawn))
    pixels = bytes(data)
    if len(pixels) != width * height * 4:
        raise OSError("the screenshot has an unexpected size")
    # Memory order is blue, green, red, alpha (32-bit little-endian, alpha first).
    return Bitmap(width, height, pixels)


class MacBackend:
    def __init__(self) -> None:
        self._tree = AXTree()
        self._banner: Any = None

    # Facts about windows.

    def own_process_id(self) -> int:
        return os.getpid()

    def _identity(self, pid: int, owner_name: str) -> tuple[str, bool]:
        """An app's bundle identifier (lower case), or its process name; and whether it is a
        regular app with a Dock icon (``activationPolicy`` regular)."""
        app = AppKit.NSRunningApplication.runningApplicationWithProcessIdentifier_(pid)
        if app is None:
            return owner_name.casefold(), False
        identifier = app.bundleIdentifier()
        name = str(identifier).casefold() if identifier else owner_name.casefold()
        regular = app.activationPolicy() == AppKit.NSApplicationActivationPolicyRegular
        return name, bool(regular)

    def _windows(self, *, on_screen: bool = True) -> list[dict[str, Any]]:
        options = Quartz.kCGWindowListExcludeDesktopElements
        if on_screen:
            options |= Quartz.kCGWindowListOptionOnScreenOnly
        found = Quartz.CGWindowListCopyWindowInfo(options, Quartz.kCGNullWindowID) or []
        return [dict(item) for item in found]

    def _info(self, item: dict[str, Any]) -> WindowInfo:
        pid = int(item.get("kCGWindowOwnerPID", 0))
        owner = str(item.get("kCGWindowOwnerName") or "")
        name, _regular = self._identity(pid, owner)
        layer = int(item.get("kCGWindowLayer", 0))
        return WindowInfo(
            window_id=int(item.get("kCGWindowNumber", 0)),
            title=str(item.get("kCGWindowName") or ""),
            process_name=name,
            pid=pid,
            rect=_rect(item.get("kCGWindowBounds") or {}),
            minimized=not bool(item.get("kCGWindowIsOnscreen", False)),
            class_name="normal" if layer == 0 else f"layer {layer}",
            elevated=_runs_as_someone_else(pid),
        )

    def list_windows(self) -> list[WindowInfo]:
        """Windows of apps, front to back: normal windows (layer 0) with a size."""
        _require(SCREEN_RECORDING)
        windows = []
        for item in self._windows():
            if int(item.get("kCGWindowLayer", 0)) != 0:
                continue
            info = self._info(item)
            if info.rect.width < 2 or info.rect.height < 2:
                continue
            windows.append(info)
        return windows

    def window(self, window_id: int) -> WindowInfo | None:
        if window_id <= 0:
            return None
        found = Quartz.CGWindowListCopyWindowInfo(
            Quartz.kCGWindowListOptionIncludingWindow, window_id
        )
        for item in found or []:
            item = dict(item)
            if int(item.get("kCGWindowNumber", 0)) == window_id:
                info = self._info(item)
                return info
        return None

    def foreground_window(self) -> int:
        """The window keys go to: the frontmost app's focused window.

        Asked of Accessibility and matched to a window id by frame and title. Stacking order
        alone is wrong in full screen, where an app's toolbar strips are separate windows
        above the focused one (Chrome). An app that does not answer Accessibility (Electron
        apps such as VS Code) falls back to its first normal on-screen window.
        """
        pid = frontmost_pid()
        if pid <= 0:
            return 0
        own = [
            item
            for item in self._windows()
            if int(item.get("kCGWindowOwnerPID", 0)) == pid
            and int(item.get("kCGWindowLayer", 0)) == 0
        ]
        focused = _focused_window_frame(pid)
        if focused is not None:
            frame, title = focused
            same = [i for i in own if _same_frame(_rect(i.get("kCGWindowBounds") or {}), frame)]
            if len(same) > 1:
                # Only to tell apart windows with one frame. The two titles need not be equal:
                # Chrome adds " - Google Chrome" to the Accessibility one.
                same = [
                    i
                    for i in same
                    if str(i.get("kCGWindowName") or "")
                    and title.startswith(str(i.get("kCGWindowName") or ""))
                ]
            if len(same) == 1:
                return int(same[0].get("kCGWindowNumber", 0))
        return int(own[0].get("kCGWindowNumber", 0)) if own else 0

    def window_at(self, x: int, y: int) -> int:
        """The window that would receive a click at a point, or 0 if that is not an app window
        or cannot be told.

        Asked of the Accessibility API, which hit-tests the way the window server routes a
        click. Window geometry cannot answer it on macOS: the Dock keeps an invisible window
        over the whole screen, above every app. The element found is traced to its window,
        which is matched to a window id by owner and frame. Anything else (the Dock, a menu,
        an alert, no match) gives 0, so the tools refuse the click.
        """
        if not accessibility_allowed():
            return 0
        system = HIServices.AXUIElementCreateSystemWide()
        error, element = HIServices.AXUIElementCopyElementAtPosition(system, x, y, None)
        if error != 0 or element is None:
            return 0
        error, pid = HIServices.AXUIElementGetPid(element, None)
        if error != 0 or not pid:
            return 0
        window = _ax_window_of(element)
        if window is None:
            return 0
        frame = _ax_frame(window)
        if frame is None:
            return 0
        for item in self._windows():
            if int(item.get("kCGWindowOwnerPID", 0)) != pid:
                continue
            if int(item.get("kCGWindowLayer", 0)) != 0:
                continue
            bounds = _rect(item.get("kCGWindowBounds") or {})
            if _same_frame(bounds, frame) and bounds.contains(x, y):
                return int(item.get("kCGWindowNumber", 0))
        return 0

    def screen_rect(self) -> Rect:
        """Every display together, in points."""
        error, displays, count = Quartz.CGGetActiveDisplayList(16, None, None)
        if error != 0 or not count:
            return self.primary_screen()
        rects = [Quartz.CGDisplayBounds(display) for display in displays[:count]]
        left = min(round(r.origin.x) for r in rects)
        top = min(round(r.origin.y) for r in rects)
        right = max(round(r.origin.x + r.size.width) for r in rects)
        bottom = max(round(r.origin.y + r.size.height) for r in rects)
        return Rect(left, top, right, bottom)

    def primary_screen(self) -> Rect:
        bounds = Quartz.CGDisplayBounds(Quartz.CGMainDisplayID())
        left, top = round(bounds.origin.x), round(bounds.origin.y)
        return Rect(left, top, left + round(bounds.size.width), top + round(bounds.size.height))

    def cursor_position(self) -> tuple[int, int]:
        event = Quartz.CGEventCreate(None)
        location = Quartz.CGEventGetLocation(event)
        return round(location.x), round(location.y)

    def approval_dialog_open(self) -> bool:
        """Whether any system alert is showing, such as a Universal AI Tools approval.

        The alert belongs to the UserNotificationCenter process, not to the server, so any
        of its windows on screen counts, whichever process asked.
        """
        for item in self._windows():
            pid = int(item.get("kCGWindowOwnerPID", 0))
            name, _regular = self._identity(pid, str(item.get("kCGWindowOwnerName") or ""))
            if name == NOTIFICATION_CENTER or name == "usernotificationcenter":
                return True
        return False

    # Screenshots.

    def capture(self, region: Rect, width: int, height: int) -> Bitmap:
        return _drawn(self._image(region), width, height)

    def capture_native(self, region: Rect, max_width: int) -> Bitmap:
        # The image has the display's own pixels, so its size, not a scale looked up
        # elsewhere, says how many there are.
        image = self._image(region)
        width, height = Quartz.CGImageGetWidth(image), Quartz.CGImageGetHeight(image)
        if not width or not height:
            raise OSError("the screenshot has no size")
        scale = max(1.0, width / max_width)
        return _drawn(image, round(width / scale), max(1, round(height / scale)))

    def _image(self, region: Rect) -> Any:
        _require(SCREEN_RECORDING)
        image = Quartz.CGWindowListCreateImage(
            _cg_rect(region),
            Quartz.kCGWindowListOptionOnScreenOnly,
            Quartz.kCGNullWindowID,
            Quartz.kCGWindowImageDefault,
        )
        if image is None:
            raise OSError("the screen could not be read (is the session locked?)")
        return image

    # Input.

    def _require_accessibility(self) -> None:
        _require(ACCESSIBILITY)

    def focus(self, window_id: int) -> bool:
        self._require_accessibility()
        window = self.window(window_id)
        if window is None:
            return False
        app = AppKit.NSRunningApplication.runningApplicationWithProcessIdentifier_(window.pid)
        if app is None:
            return False
        ax_window = self._ax_window(window)
        ax_app = HIServices.AXUIElementCreateApplication(window.pid)
        # The approval the user just clicked may be in the app Claude runs in (VS Code, the
        # Claude app), which comes to the front again as that click finishes, after this
        # raised the window. So try again a few times; success is still only what is seen.
        for _attempt in range(_FOCUS_ATTEMPTS):
            if ax_window is not None:
                HIServices.AXUIElementSetAttributeValue(ax_window, "AXMinimized", False)
                HIServices.AXUIElementPerformAction(ax_window, "AXRaise")
                HIServices.AXUIElementSetAttributeValue(ax_window, "AXMain", True)
            # Since macOS 14 an app is activated only cooperatively: a request from a
            # background process (this one) is ignored. Accessibility can make an app
            # frontmost directly.
            HIServices.AXUIElementSetAttributeValue(ax_app, "AXFrontmost", True)
            app.activateWithOptions_(AppKit.NSApplicationActivateAllWindows)
            deadline = time.monotonic() + _FOCUS_WAIT_SECONDS
            while time.monotonic() < deadline:
                if self.foreground_window() == window_id:
                    # Stay only if it is still in front a moment later.
                    time.sleep(_FOCUS_SETTLE_SECONDS)
                    if self.foreground_window() == window_id:
                        return True
                    break
                time.sleep(0.03)
        return self.foreground_window() == window_id

    def _ax_window(self, window: WindowInfo) -> Any:
        """The Accessibility element of a window, matched by its frame (and title if any)."""
        app = HIServices.AXUIElementCreateApplication(window.pid)
        error, windows = HIServices.AXUIElementCopyAttributeValue(app, "AXWindows", None)
        if error != 0 or not windows:
            return None
        for candidate in windows:
            frame = _ax_frame(candidate)
            if frame is None or not _same_frame(frame, window.rect):
                continue
            if window.title:
                error, title = HIServices.AXUIElementCopyAttributeValue(candidate, "AXTitle", None)
                if error == 0 and title is not None and str(title) != window.title:
                    continue
            return candidate
        return None

    def click(self, x: int, y: int, button: MouseButton, count: int) -> None:
        self._require_accessibility()
        down, up, which = {
            "left": (
                Quartz.kCGEventLeftMouseDown,
                Quartz.kCGEventLeftMouseUp,
                Quartz.kCGMouseButtonLeft,
            ),
            "right": (
                Quartz.kCGEventRightMouseDown,
                Quartz.kCGEventRightMouseUp,
                Quartz.kCGMouseButtonRight,
            ),
            "middle": (
                Quartz.kCGEventOtherMouseDown,
                Quartz.kCGEventOtherMouseUp,
                Quartz.kCGMouseButtonCenter,
            ),
        }[button]
        point = Quartz.CGPointMake(x, y)
        move = Quartz.CGEventCreateMouseEvent(None, Quartz.kCGEventMouseMoved, point, which)
        Quartz.CGEventPost(Quartz.kCGHIDEventTap, move)
        for number in range(1, count + 1):
            for kind in (down, up):
                event = Quartz.CGEventCreateMouseEvent(None, kind, point, which)
                Quartz.CGEventSetIntegerValueField(event, Quartz.kCGMouseEventClickState, number)
                Quartz.CGEventPost(Quartz.kCGHIDEventTap, event)

    def scroll(self, x: int, y: int, clicks: int, horizontal: bool) -> None:
        self._require_accessibility()
        point = Quartz.CGPointMake(x, y)
        move = Quartz.CGEventCreateMouseEvent(
            None, Quartz.kCGEventMouseMoved, point, Quartz.kCGMouseButtonLeft
        )
        Quartz.CGEventPost(Quartz.kCGHIDEventTap, move)
        vertical, sideways = (0, clicks) if horizontal else (clicks, 0)
        event = Quartz.CGEventCreateScrollWheelEvent(
            None, Quartz.kCGScrollEventUnitLine, 2, vertical, sideways
        )
        Quartz.CGEventPost(Quartz.kCGHIDEventTap, event)

    def _key(self, code: int, down: bool, flags: int = 0) -> None:
        event = Quartz.CGEventCreateKeyboardEvent(None, code, down)
        Quartz.CGEventSetFlags(event, flags)
        Quartz.CGEventPost(Quartz.kCGHIDEventTap, event)

    def type_text(self, text: str, keep_going: Callable[[], bool]) -> int:
        self._require_accessibility()
        typed = 0
        for index, character in enumerate(text):
            if index % 4 == 0 and not keep_going():
                break
            if character == "\r":
                typed += 1
                continue
            if character in "\n\t":
                code = _RETURN if character == "\n" else _TAB
                self._key(code, True)
                self._key(code, False)
            else:
                for down in (True, False):
                    event = Quartz.CGEventCreateKeyboardEvent(None, 0, down)
                    Quartz.CGEventSetFlags(event, 0)
                    units = character.encode("utf-16-le")
                    Quartz.CGEventKeyboardSetUnicodeString(event, len(units) // 2, character)
                    Quartz.CGEventPost(Quartz.kCGHIDEventTap, event)
            typed += 1
            time.sleep(_TYPING_PAUSE_SECONDS)
        return typed

    def press_keys(self, keys: list[int]) -> None:
        """Press the keys in order (modifiers first), then release them in reverse."""
        self._require_accessibility()
        flags = 0
        for code in keys:
            flags |= _MODIFIER_FLAGS.get(code, 0)
            self._key(code, True, flags)
        for code in reversed(keys):
            self._key(code, False, flags)
            flags &= ~_MODIFIER_FLAGS.get(code, 0)

    def input_lock(self) -> Callable[[], None] | None:
        """A lock shared by every server process of this user (flock on a file)."""
        from universal_ai_tools.settings import default_state_directory

        directory = default_state_directory()
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / "input.lock"
        handle = open(path, "a+b")  # noqa: SIM115 - held until the returned release
        deadline = time.monotonic() + _INPUT_LOCK_WAIT_SECONDS
        while True:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() > deadline:
                    handle.close()
                    return None
                time.sleep(0.02)

        def release() -> None:
            with contextlib.suppress(OSError):
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            handle.close()

        return release

    def focused_text(self) -> str | None:
        """The value of the focused text control, read through Accessibility; None for a
        password field, a control without text, or when it cannot be read."""
        if not accessibility_allowed():
            return None
        system = HIServices.AXUIElementCreateSystemWide()
        error, element = HIServices.AXUIElementCopyAttributeValue(
            system, "AXFocusedUIElement", None
        )
        if error != 0 or element is None:
            return None
        error, subrole = HIServices.AXUIElementCopyAttributeValue(element, "AXSubrole", None)
        if error == 0 and subrole is not None and str(subrole) == "AXSecureTextField":
            return None
        error, value = HIServices.AXUIElementCopyAttributeValue(element, "AXValue", None)
        if error != 0 or not isinstance(value, str):
            return None
        return str(value)

    # Controls by name (Accessibility).

    def inspect_window(self, window_id: int, limit: int) -> tuple[list[ElementInfo], bool]:
        self._require_accessibility()
        window = self.window(window_id)
        if window is None:
            raise OSError("the window does not exist")
        ax_window = self._ax_window(window)
        if ax_window is None:
            raise OSError("the window could not be found through Accessibility")
        return self._tree.inspect(ax_window, window.pid, limit)

    def element_state(self, handle: int) -> ElementInfo | None:
        try:
            return self._tree.state(handle)
        except OSError:
            return None

    def element_action(self, handle: int, action: ElementAction, value: str | None) -> bool:
        self._require_accessibility()
        return self._tree.act(handle, action, value)

    def forget_elements(self, handles: list[int]) -> None:
        self._tree.forget(handles)

    def element_text(self, handle: int, limit: int) -> str:
        return self._tree.text(handle, limit)

    def element_table(self, handle: int, max_rows: int, max_columns: int) -> TableData:
        return self._tree.table(handle, max_rows, max_columns)

    # The banner and the stop hotkey run in a helper process (``banner.py``).

    def start_overlay(self, text: Callable[[], str | None], on_hotkey: Callable[[], None]) -> None:
        from universal_ai_tools.desktop.banner import BannerHost

        self._banner = BannerHost(text, on_hotkey)
        self._banner.start()

    def stop_hotkey_ready(self) -> bool:
        return self._banner is not None and bool(self._banner.wait_held(_HOTKEY_WAIT_SECONDS))


def _same_frame(first: Rect, second: Rect, slack: int = 2) -> bool:
    return (
        abs(first.left - second.left) <= slack
        and abs(first.top - second.top) <= slack
        and abs(first.width - second.width) <= slack
        and abs(first.height - second.height) <= slack
    )


def _ax_window_of(element: Any) -> Any:
    """The window an Accessibility element belongs to (itself, its AXWindow, or an ancestor
    whose role is AXWindow), or None."""
    error, role = HIServices.AXUIElementCopyAttributeValue(element, "AXRole", None)
    if error == 0 and role is not None and str(role) == "AXWindow":
        return element
    error, window = HIServices.AXUIElementCopyAttributeValue(element, "AXWindow", None)
    if error == 0 and window is not None:
        return window
    current = element
    for _ in range(64):
        error, parent = HIServices.AXUIElementCopyAttributeValue(current, "AXParent", None)
        if error != 0 or parent is None:
            return None
        error, role = HIServices.AXUIElementCopyAttributeValue(parent, "AXRole", None)
        if error == 0 and role is not None and str(role) == "AXWindow":
            return parent
        current = parent
    return None


def _focused_window_frame(pid: int) -> tuple[Rect, str] | None:
    """The frame and title of ``pid``'s focused window, by Accessibility; None if unknown."""
    app = HIServices.AXUIElementCreateApplication(pid)
    HIServices.AXUIElementSetMessagingTimeout(app, 0.5)
    error, window = HIServices.AXUIElementCopyAttributeValue(app, "AXFocusedWindow", None)
    if error != 0 or window is None:
        return None
    frame = _ax_frame(window)
    if frame is None:
        return None
    error, title = HIServices.AXUIElementCopyAttributeValue(window, "AXTitle", None)
    return frame, str(title) if error == 0 and title is not None else ""


def _ax_frame(element: Any) -> Rect | None:
    error, position = HIServices.AXUIElementCopyAttributeValue(element, "AXPosition", None)
    if error != 0 or position is None:
        return None
    error, size = HIServices.AXUIElementCopyAttributeValue(element, "AXSize", None)
    if error != 0 or size is None:
        return None
    ok, point = HIServices.AXValueGetValue(position, HIServices.kAXValueCGPointType, None)
    ok2, extent = HIServices.AXValueGetValue(size, HIServices.kAXValueCGSizeType, None)
    if not ok or not ok2:
        return None
    left, top = round(point.x), round(point.y)
    return Rect(left, top, left + round(extent.width), top + round(extent.height))


__all__ = [
    "ACCESSIBILITY",
    "SCREEN_RECORDING",
    "MacBackend",
    "accessibility_allowed",
    "app_bundle_of",
    "app_name",
    "frontmost_pid",
    "host_app",
    "permission_missing",
    "request_permissions",
    "screen_recording_allowed",
]
