"""Safeguards that exist because of how macOS works.

* The approval dialog is a ``CFUserNotification`` alert: only its "Allow" button approves, and
  a withdrawn alert never does.
* APFS volumes ignore case and Unicode normalization by default, so protected locations are
  compared folded: ``~/.CLAUDE`` is ``~/.claude``.
* macOS has no job object: the terminal records a command's descendants with their start
  times and kills the ones still running, never a process that only reused an id.
"""

from __future__ import annotations

import contextlib
import os
import threading
import unicodedata
from pathlib import Path
from typing import Any

import pytest

from universal_ai_tools.approval import (
    DialogHandle,
    answer_from_response,
)
from universal_ai_tools.desktop.backend import Rect
from universal_ai_tools.trusted import normalize

# The approval alert.


@pytest.mark.parametrize(
    ("received", "flags", "closed", "answer"),
    [
        (0, 1, False, "yes"),  # Allow, the alternate button
        (0, 0, False, "no"),  # Don't Allow, the default button: what Return presses
        (0, 3, False, "dismissed"),  # withdrawn (timeout or cancellation)
        (0, 2, False, "dismissed"),  # a third button there is none of
        (-1, 1, False, "dismissed"),  # no answer received
        (0, 1, True, "dismissed"),  # Allow arrived after the call was abandoned
        (0, 0x21, False, "yes"),  # flags above the response bits do not change it
    ],
)
def test_only_the_allow_button_approves(
    received: int, flags: int, closed: bool, answer: str
) -> None:
    assert answer_from_response(received, flags, closed=closed) == answer


def test_a_dialog_closed_before_it_opens_never_shows() -> None:
    handle = DialogHandle()
    handle.close()
    cancelled: list[bool] = []

    assert handle.opened(lambda: cancelled.append(True)) is False
    assert handle.closed is True


def test_closing_withdraws_an_open_dialog_once_and_never_after_release() -> None:
    handle = DialogHandle()
    cancelled: list[int] = []
    assert handle.opened(lambda: cancelled.append(1)) is True

    handle.close()
    assert cancelled == [1]

    handle.finished()
    handle.close()  # after release: must not touch the released alert
    assert cancelled == [1]


def test_close_and_release_from_two_threads_never_overlap() -> None:
    for _ in range(200):
        handle = DialogHandle()
        released = threading.Event()
        late: list[bool] = []

        def cancel(late: list[bool] = late, released: threading.Event = released) -> None:
            late.append(released.is_set())

        handle.opened(cancel)
        closer = threading.Thread(target=handle.close)
        closer.start()
        handle.finished()
        released.set()
        closer.join()
        assert late in ([], [False])


# Protected locations on case- and normalization-insensitive volumes.


def test_protected_paths_compare_without_case_or_normalization() -> None:
    home = Path.home()
    assert normalize(home / ".CLAUDE" / "Settings.JSON") == normalize(
        home / ".claude" / "settings.json"
    )
    composed = unicodedata.normalize("NFC", "café")
    decomposed = unicodedata.normalize("NFD", "café")
    assert composed != decomposed
    assert normalize(home / composed) == normalize(home / decomposed)


# The terminal's descendants.


def test_a_reused_process_id_is_never_killed() -> None:
    import subprocess
    import sys

    from universal_ai_tools import terminal

    bystander = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        started = terminal._start_time(bystander.pid)
        assert started is not None
        descendants = terminal._Descendants(os.getpid())
        # A process with the recorded id but another start time: the id was reused.
        descendants._seen[bystander.pid] = (started[0] - 1, started[1])

        descendants.kill()

        # A kill is delivered asynchronously: give one the time to take effect, so that a
        # busy machine cannot make a killed process look alive.
        with contextlib.suppress(subprocess.TimeoutExpired):
            bystander.wait(timeout=2)
        assert bystander.poll() is None
        assert terminal._start_time(bystander.pid) == started
    finally:
        bystander.kill()
        bystander.wait()


def test_children_and_start_times_are_read_from_the_kernel() -> None:
    import subprocess
    import sys

    from universal_ai_tools import terminal

    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(5)"])
    try:
        assert child.pid in terminal._children(os.getpid())
        assert terminal._start_time(child.pid) is not None
    finally:
        child.kill()
        child.wait()
    assert terminal._start_time(2**31 - 2) is None


# The permissions macOS grants to the app that runs Claude, not to this server.


@pytest.mark.parametrize(
    ("executable", "bundle"),
    [
        (
            "/System/Applications/Utilities/Terminal.app/Contents/MacOS/Terminal",
            "/System/Applications/Utilities/Terminal.app",
        ),
        (
            "/Applications/Visual Studio Code.app/Contents/Frameworks/"
            "Code Helper (Plugin).app/Contents/MacOS/Code Helper (Plugin)",
            "/Applications/Visual Studio Code.app",
        ),
        ("/Users/me/.local/bin/claude", None),
        ("/bin/zsh", None),
    ],
)
def test_the_app_is_the_outermost_bundle(executable: str, bundle: str | None) -> None:
    from universal_ai_tools.desktop import macos

    assert macos.app_bundle_of(executable) == bundle


def test_the_host_app_is_found_up_the_process_chain(monkeypatch: pytest.MonkeyPatch) -> None:
    """server -> claude -> zsh -> login -> Terminal: Terminal is the app macOS asks about."""
    from universal_ai_tools.desktop import macos

    me = os.getpid()
    parents = {me: 40, 40: 30, 30: 20, 20: 10, 10: 1}
    paths = {
        40: "/Users/me/.local/bin/claude",
        30: "/bin/zsh",
        20: "/usr/bin/login",
        10: "/System/Applications/Utilities/Terminal.app/Contents/MacOS/Terminal",
    }
    monkeypatch.setattr(macos, "_parent", parents.get)
    monkeypatch.setattr(macos, "_executable", paths.get)
    macos.host_app.cache_clear()
    try:
        assert macos.host_app() == "/System/Applications/Utilities/Terminal.app"
        macos.host_app.cache_clear()
        paths.pop(10)
        assert macos.host_app() is None  # no app found: the message stays general
    finally:
        macos.host_app.cache_clear()


def test_the_refusal_names_the_app_and_asks_macos_only_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from universal_ai_tools.desktop import macos

    asked: list[str] = []
    monkeypatch.setattr(macos, "screen_recording_allowed", lambda: False)
    import Quartz

    monkeypatch.setattr(Quartz, "CGRequestScreenCaptureAccess", lambda: asked.append("x"))
    monkeypatch.setattr(macos, "host_app", lambda: "/Applications/iTerm.app")
    monkeypatch.setattr(macos, "_asked", set())
    for _ in range(3):
        with pytest.raises(OSError, match="Screen Recording for iTerm") as raised:
            macos.MacBackend().list_windows()
    assert asked == ["x"]
    message = str(raised.value)
    assert "Screen & System Audio Recording" in message
    assert "quit iTerm completely" in message


def test_an_allowed_permission_never_prompts(monkeypatch: pytest.MonkeyPatch) -> None:
    from universal_ai_tools.desktop import macos

    asked: list[str] = []
    monkeypatch.setattr(macos, "accessibility_allowed", lambda: True)
    monkeypatch.setattr(macos, "_ask_once", asked.append)
    macos._require(macos.ACCESSIBILITY)
    assert asked == []


def test_without_a_known_app_the_message_stays_general() -> None:
    from universal_ai_tools.desktop import macos

    message = macos.permission_missing(macos.ACCESSIBILITY, None)
    assert "Terminal, VS Code, or Claude" in message
    assert "drops the input" in message


# The app in front, read live: AppKit's own answer goes stale without a run loop.


def test_the_foreground_window_belongs_to_the_live_front_app(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Live: in the long-running server AppKit kept naming VS Code while Chrome was in front,
    so every input tool after the first refused Chrome as 'not in the foreground'."""
    from universal_ai_tools.desktop import macos

    windows = [
        {"kCGWindowOwnerPID": 111, "kCGWindowLayer": 0, "kCGWindowNumber": 7},  # VS Code
        {"kCGWindowOwnerPID": 222, "kCGWindowLayer": 3, "kCGWindowNumber": 8},  # a panel
        {"kCGWindowOwnerPID": 222, "kCGWindowLayer": 0, "kCGWindowNumber": 9},  # Chrome
    ]
    monkeypatch.setattr(macos, "frontmost_pid", lambda: 222)
    monkeypatch.setattr(macos, "_focused_window_frame", lambda pid: None)
    monkeypatch.setattr(macos.MacBackend, "_windows", lambda self, on_screen=True: windows)
    assert macos.MacBackend().foreground_window() == 9
    monkeypatch.setattr(macos, "frontmost_pid", lambda: 0)
    assert macos.MacBackend().foreground_window() == 0  # unknown: input is refused


def test_the_front_app_is_read_from_the_window_server() -> None:
    from universal_ai_tools.desktop import macos

    pid = macos.frontmost_pid()
    if pid == 0:
        pytest.skip("no graphical session")
    assert pid > 0
    assert macos._executable(pid)  # a real, running process


def test_in_full_screen_the_focused_window_wins_over_toolbar_strips(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Live: full-screen Chrome stacks untitled toolbar windows above the page window, and
    keys go to the page window, which Accessibility names as focused."""
    from universal_ai_tools.desktop import macos

    def item(number: int, top: int, bottom: int, name: str = "") -> dict[str, object]:
        return {
            "kCGWindowOwnerPID": 222,
            "kCGWindowLayer": 0,
            "kCGWindowNumber": number,
            "kCGWindowName": name,
            "kCGWindowBounds": {"X": 0, "Y": top, "Width": 1470, "Height": bottom - top},
        }

    windows = [item(1934, 33, 74), item(1933, 74, 121), item(1932, 121, 956, "Inbox - Gmail")]
    monkeypatch.setattr(macos, "frontmost_pid", lambda: 222)
    monkeypatch.setattr(macos.MacBackend, "_windows", lambda self, on_screen=True: windows)
    # Accessibility's title has the app name added; the frame decides.
    monkeypatch.setattr(
        macos,
        "_focused_window_frame",
        lambda pid: (Rect(0, 121, 1470, 956), "Inbox - Gmail - Google Chrome"),
    )
    assert macos.MacBackend().foreground_window() == 1932
    # No window has the focused one's frame: stacking order decides.
    monkeypatch.setattr(
        macos, "_focused_window_frame", lambda pid: (Rect(0, 200, 800, 700), "Other")
    )
    assert macos.MacBackend().foreground_window() == 1934
    # Two windows with that frame: the title tells them apart, or nothing is assumed.
    windows.append(item(1999, 121, 956, "Drafts - Gmail"))
    monkeypatch.setattr(
        macos,
        "_focused_window_frame",
        lambda pid: (Rect(0, 121, 1470, 956), "Drafts - Gmail - Google Chrome"),
    )
    assert macos.MacBackend().foreground_window() == 1999


# Screenshots: macOS returns the display's own pixels, 2 per point on a Retina display.

CORNERS = [
    bytes([0, 0, 255, 255]),
    bytes([0, 255, 0, 255]),
    bytes([255, 0, 0, 255]),
    bytes([255, 255, 255, 255]),
]
"""Red, green, blue, and white, as blue-green-red-alpha: top left, top right, bottom left,
bottom right."""


def quarters(width: int, height: int) -> bytes:
    """An image with one color in each quarter, so a shift, flip, or wrong crop shows."""
    left, right = width // 2, width - width // 2
    top, bottom = height // 2, height - height // 2
    upper = (CORNERS[0] * left + CORNERS[1] * right) * top
    return upper + (CORNERS[2] * left + CORNERS[3] * right) * bottom


def show(monkeypatch: pytest.MonkeyPatch, width: int, height: int) -> list[Any]:
    """Make macOS return a ``width`` x ``height`` image; gives the regions it is asked for."""
    import Quartz

    from universal_ai_tools.desktop import macos

    image = Quartz.CGImageCreate(
        width,
        height,
        8,
        32,
        width * 4,
        Quartz.CGColorSpaceCreateDeviceRGB(),
        Quartz.kCGImageAlphaPremultipliedFirst | Quartz.kCGBitmapByteOrder32Little,
        Quartz.CGDataProviderCreateWithCFData(quarters(width, height)),
        None,
        False,
        Quartz.kCGRenderingIntentDefault,
    )
    asked: list[Any] = []

    def create(region: Any, *_: Any) -> Any:
        asked.append(region)
        return image

    monkeypatch.setattr(macos, "screen_recording_allowed", lambda: True)
    monkeypatch.setattr(Quartz, "CGWindowListCreateImage", create)
    return asked


@pytest.mark.parametrize("size", [(732, 858), (1464, 1716), (1098, 1287)])
def test_a_native_capture_keeps_every_pixel_macos_returns(
    monkeypatch: pytest.MonkeyPatch, size: tuple[int, int]
) -> None:
    import Quartz

    from universal_ai_tools.desktop import macos

    asked = show(monkeypatch, *size)

    bitmap = macos.MacBackend().capture_native(Rect(0, 33, 732, 891), 3840)

    assert (bitmap.width, bitmap.height) == size
    assert bitmap.bgra == quarters(*size)
    assert asked == [Quartz.CGRectMake(0, 33, 732, 858)]  # in points, whatever the scale


def test_a_native_capture_is_scaled_down_only_past_the_widest_allowed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from universal_ai_tools.desktop import macos

    show(monkeypatch, 400, 200)

    bitmap = macos.MacBackend().capture_native(Rect(0, 0, 200, 100), 100)

    assert (bitmap.width, bitmap.height) == (100, 50)
    ends = [bitmap.bgra[i * 4 : i * 4 + 4] for i in (0, 99, 49 * 100, 49 * 100 + 99)]
    assert ends == CORNERS


def test_a_sized_capture_is_the_size_asked_for_on_any_display(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from universal_ai_tools.desktop import macos

    show(monkeypatch, 1464, 1716)

    bitmap = macos.MacBackend().capture(Rect(0, 33, 732, 891), 732, 858)

    assert (bitmap.width, bitmap.height, len(bitmap.bgra)) == (732, 858, 732 * 858 * 4)


def test_a_native_capture_without_a_size_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    """The size is read from the image, never guessed from the region."""
    import Quartz

    from universal_ai_tools.desktop import macos

    show(monkeypatch, 4, 4)
    monkeypatch.setattr(Quartz, "CGImageGetWidth", lambda image: 0)

    with pytest.raises(OSError, match="the screenshot has no size"):
        macos.MacBackend().capture_native(Rect(0, 0, 2, 2), 3840)
