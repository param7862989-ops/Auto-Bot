"""The banner helper's protocol, the stop hotkey's path, and the Accessibility vocabulary.

The helper itself (an AppKit panel and a Carbon hot key) is checked live: the server sends it
text, and a ``hotkey`` line from it stops all input. Here a stand-in helper speaks the same
protocol, so no window appears and no key is pressed.
"""

from __future__ import annotations

import json
import sys
import threading
import time
from pathlib import Path

from universal_ai_tools.desktop.ax import ROLES
from universal_ai_tools.desktop.banner import (
    HELD_MESSAGE,
    HOTKEY_MESSAGE,
    HOTKEY_TEXT,
    UNHELD_MESSAGE,
    BannerHost,
)
from universal_ai_tools.desktop.tools import STOP_HOTKEY

STAND_IN = """
import json, sys
for line in sys.stdin:
    message = json.loads(line)
    with open(sys.argv[1], "a", encoding="utf-8") as log:
        log.write(message["text"] + "\\n")
    if message["text"] == "press":
        print("hotkey", flush=True)
"""


def _wait(condition: object, seconds: float = 10) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():  # type: ignore[operator]
            return True
        time.sleep(0.05)
    return False


def test_the_host_sends_text_and_hears_the_hotkey(tmp_path: Path) -> None:
    log = tmp_path / "shown.txt"
    text: dict[str, str | None] = {"value": "Claude is controlling com.apple.textedit"}
    pressed = threading.Event()
    host = BannerHost(
        lambda: text["value"],
        pressed.set,
        command=[sys.executable, "-c", STAND_IN, str(log)],
    )
    assert host.start() is True
    try:
        assert _wait(lambda: log.exists() and "Claude is controlling" in log.read_text())
        text["value"] = "press"
        assert pressed.wait(10)
        text["value"] = None  # hide: sent as an empty text
        assert _wait(lambda: log.read_text().splitlines()[-1:] == [""])
    finally:
        host.stop()
    assert _wait(lambda: host._process is not None and host._process.poll() is not None)


def test_a_helper_that_cannot_start_is_not_fatal(tmp_path: Path) -> None:
    host = BannerHost(lambda: "x", lambda: None, command=[str(tmp_path / "missing")])
    assert host.start() is False


def test_only_the_exact_message_is_a_hotkey(tmp_path: Path) -> None:
    script = "import sys\nprint('hotkey please', flush=True)\nprint(' hotkey ', flush=True)\n"
    calls: list[int] = []
    host = BannerHost(lambda: None, lambda: calls.append(1), command=[sys.executable, "-c", script])
    host.start()
    assert _wait(lambda: host._process is not None and host._process.poll() is not None)
    time.sleep(0.2)
    assert calls == [1]  # " hotkey " counts once it is stripped; "hotkey please" does not
    assert HOTKEY_MESSAGE == "hotkey"


def test_input_waits_for_the_helper_to_hold_the_hotkey(tmp_path: Path) -> None:
    """'held' arms it; 'unheld' and the helper's exit disarm it."""
    script = (
        "import sys, time\n"
        f"print({HELD_MESSAGE!r}, flush=True)\n"
        "sys.stdin.readline()\n"
        f"print({UNHELD_MESSAGE!r}, flush=True)\n"
        "sys.stdin.readline()\n"
        f"print({HELD_MESSAGE!r}, flush=True)\n"
        "sys.stdin.readline()\n"
    )
    text = {"value": "a"}
    host = BannerHost(lambda: text["value"], lambda: None, command=[sys.executable, "-c", script])
    assert host.wait_held(0.01) is False  # not started: not held
    host.start()
    try:
        assert host.wait_held(10) is True
        text["value"] = "b"  # the helper reads a line and reports it lost the hotkey
        assert _wait(lambda: not host.wait_held(0))
        text["value"] = "c"
        assert host.wait_held(10) is True
    finally:
        host.stop()
    assert _wait(lambda: not host.wait_held(0))  # gone: never held again


def test_a_helper_that_never_reports_is_never_held(tmp_path: Path) -> None:
    script = "import sys\nprint('helds', flush=True)\nsys.stdin.read()\n"
    host = BannerHost(lambda: None, lambda: None, command=[sys.executable, "-c", script])
    host.start()
    try:
        assert host.wait_held(1.0) is False
    finally:
        host.stop()


def test_the_hotkey_is_named_the_same_everywhere() -> None:
    assert HOTKEY_TEXT == STOP_HOTKEY == "Control+Option+Esc"


def test_accessibility_roles_use_the_tools_vocabulary() -> None:
    assert ROLES["AXButton"] == "button"
    assert ROLES["AXTextField"] == "edit"
    assert ROLES["AXTextArea"] == "document"
    assert ROLES["AXCheckBox"] == "check box"
    assert ROLES["AXMenuItem"] == "menu item"
    assert ROLES["AXRow"] == "list item"
    assert ROLES["AXTable"] == "table"
    assert all(value == value.casefold() for value in ROLES.values())
    assert json.dumps(ROLES)  # plain strings only
