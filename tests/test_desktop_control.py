"""The emergency stop and controls by name (UI Automation).

Against the fake desktop from ``test_desktop``, except the last tests, which drive real
Windows controls in a small window this test process creates for itself (no other program
is touched, and no mouse or keyboard input is sent: UI Automation acts on the controls).
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from test_desktop import FakeBackend, window
from universal_ai_tools import cli
from universal_ai_tools.config import AppConfig
from universal_ai_tools.desktop.backend import ElementInfo, Rect
from universal_ai_tools.desktop.stop import (
    STOP_FILE_NAME,
    EmergencyStop,
)
from universal_ai_tools.desktop.tools import (
    INSPECTION_TTL_SECONDS,
    ClickInput,
    Desktop,
    InputRefused,
    InspectInput,
    InspectResult,
    PressKeysInput,
    TypeTextInput,
    only_case_changed,
    specs,
    typing_arrived,
)
from universal_ai_tools.settings import InputSettings, ScreenSettings, ServiceConfig
from universal_ai_tools.tools import ToolCallError

SCREEN = Rect(0, 0, 2560, 1440)


def element(handle: int, control: str, name: str, *actions: str, **changes: Any) -> ElementInfo:
    base = ElementInfo(
        handle=handle,
        depth=1,
        control_type=control,
        name=name,
        automation_id=f"id{handle}",
        class_name="normal",
        enabled=True,
        offscreen=False,
        password=False,
        value=None,
        actions=tuple(actions),  # type: ignore[arg-type]
        rect=Rect(10, 10, 110, 40),
        process_id=1001,
    )
    return replace(base, **changes)


def service(state: Path, workspace: Path) -> ServiceConfig:
    return ServiceConfig(
        app=AppConfig(workspace_root=workspace.resolve()),
        source="file",
        config_path=state / "config.toml",
        screen=ScreenSettings(enabled=True),
        input=InputSettings(enabled=True),
    )


@pytest.fixture
def backend() -> FakeBackend:
    fake = FakeBackend(
        windows={
            1: window(1, "com.apple.textedit"),
            2: window(2, "com.anthropic.claudefordesktop"),
        },
        foreground=1,
        under_point=1,
    )
    fake.elements = {
        1: [
            element(11, "button", "Save", "invoke", "focus"),
            element(12, "edit", "Text editor", "set_value", "focus", value="hello"),
            # A backend that wrongly reports a password field's text: the tools still hide it.
            element(13, "edit", "Password", "set_value", password=True, value="hunter2"),
            element(14, "check box", "Word wrap", "toggle"),
            element(15, "button", "Disabled", "invoke", enabled=False),
            element(16, "text", "Line\u202eevil", depth=2),
        ]
    }
    return fake


@pytest.fixture
def state(tmp_path: Path) -> Path:
    path = tmp_path / "state"
    path.mkdir()
    return path


@pytest.fixture
def desktop(backend: FakeBackend, state: Path, tmp_path: Path) -> Desktop:
    return Desktop(backend, service(state, tmp_path))


def desktop_inspection_id(result: object) -> str:
    assert isinstance(result, InspectResult)
    return result.inspection_id


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


# The stop: only Control+Option+Esc (or 'input stop'); the mouse is not watched.


def test_the_hotkey_stops_all_input_until_resumed(
    backend: FakeBackend, desktop: Desktop, state: Path
) -> None:
    assert backend.hotkey is not None
    backend.hotkey()
    with pytest.raises(InputRefused, match="input is stopped") as refused:
        desktop.press_keys(PressKeysInput(window_id=1, keys=["enter"]))
    assert "universal-ai-tools input resume" in str(refused.value)
    assert (state / STOP_FILE_NAME).is_file()
    with pytest.raises(InputRefused, match="input is stopped"):
        desktop.type_text(TypeTextInput(window_id=1, text="x"))
    with pytest.raises(InputRefused, match="input is stopped"):
        desktop.focus(1)
    assert backend.sent == []


def test_without_a_working_hotkey_no_input_is_sent(backend: FakeBackend, desktop: Desktop) -> None:
    """The hotkey is the only stop: input never runs without it."""
    backend.hotkey_ready = False
    capture = desktop.capture(None)
    attempts: list[Callable[[], object]] = [
        lambda: desktop.press_keys(PressKeysInput(window_id=1, keys=["enter"])),
        lambda: desktop.type_text(TypeTextInput(window_id=1, text="x")),
        lambda: desktop.click(ClickInput(window_id=1, capture_id=capture.capture_id, x=5, y=5)),
        lambda: desktop.focus(1),
    ]
    for attempt in attempts:
        with pytest.raises(InputRefused, match="hotkey Control\\+Option\\+Esc is not active"):
            attempt()
    assert backend.sent == []


def test_the_mouse_does_not_stop_anything(backend: FakeBackend, desktop: Desktop) -> None:
    backend.cursor = (0, 0)  # a corner: no longer a stop
    desktop.press_keys(PressKeysInput(window_id=1, keys=["enter"]))
    backend.move_cursor_after = (3, (2559, 1439))
    desktop.type_text(TypeTextInput(window_id=1, text="0123456789"))
    assert backend.sent[-1] == ("type", "0123456789")
    assert desktop.stop.reason() is None


def test_every_server_process_sees_the_stop(
    backend: FakeBackend, state: Path, tmp_path: Path
) -> None:
    first = Desktop(backend, service(state, tmp_path))
    second = Desktop(backend, service(state, tmp_path))
    first.stop.trigger("test")
    with pytest.raises(InputRefused, match="input is stopped"):
        second.press_keys(PressKeysInput(window_id=1, keys=["enter"]))


def test_controls_by_name_obey_the_stop(backend: FakeBackend, desktop: Desktop) -> None:
    inspection = desktop.inspect(InspectInput(window_id=1))
    desktop.stop.trigger("test")
    with pytest.raises(InputRefused, match="input is stopped"):
        desktop.act_on_element(1, inspection.inspection_id, "e0", "invoke")
    assert backend.sent == []


def test_the_hotkey_during_typing_stops_it(backend: FakeBackend, desktop: Desktop) -> None:
    backend.press_hotkey_after = 5
    with pytest.raises(InputRefused, match="emergency stop"):
        desktop.type_text(TypeTextInput(window_id=1, text="0123456789"))
    assert backend.sent == [("type", "01234")]
    assert desktop.stop.reason() is not None


def test_typing_stops_when_an_approval_dialog_opens(backend: FakeBackend, desktop: Desktop) -> None:
    backend.open_dialog_after = 4
    with pytest.raises(InputRefused, match="an approval dialog opened"):
        desktop.type_text(TypeTextInput(window_id=1, text="0123456789"))
    assert backend.sent == [("type", "0123")]


def test_typing_is_read_back_and_confirmed(backend: FakeBackend, desktop: Desktop) -> None:
    backend.field = "already here\r\n"
    result = desktop.type_text(TypeTextInput(window_id=1, text="new line\nsecond"))
    assert "read back and matches" in result.detail
    assert result.verified is True


def test_typing_that_arrived_wrong_is_reported_as_a_failure(
    backend: FakeBackend, desktop: Desktop
) -> None:
    """Live: the Windows 11 Notepad turned 'the quick ... 12345.' into 'tttthe 5555.'."""
    backend.field = ""
    backend.garble = True
    with pytest.raises(ToolCallError, match="shows different text than was typed"):
        desktop.type_text(TypeTextInput(window_id=1, text="the quick brown fox"))


def test_automatic_capitalization_is_named_and_still_a_failure(
    backend: FakeBackend, desktop: Desktop
) -> None:
    """Live on macOS 26: TextEdit turned 'after hotkey ' into 'After hotkey '."""
    backend.field = ""
    backend.capitalize = True
    with pytest.raises(ToolCallError, match="changed their capitalization") as raised:
        desktop.type_text(TypeTextInput(window_id=1, text="after hotkey "))
    assert "read back and matches" not in str(raised.value)


def test_lost_characters_are_not_called_capitalization(
    backend: FakeBackend, desktop: Desktop
) -> None:
    backend.field = ""
    backend.garble = True
    with pytest.raises(ToolCallError) as raised:
        desktop.type_text(TypeTextInput(window_id=1, text="after hotkey "))
    assert "capitalization" not in str(raised.value)


@pytest.mark.parametrize(
    ("before", "after", "text", "case_only"),
    [
        ("", "After hotkey ", "after hotkey ", True),
        ("end. ", "end. Next one", "next one", True),
        ("", "after hotkey ", "after hotkey ", False),  # arrived exactly: not this case
        ("", "Aftr hotkey ", "after hotkey ", False),  # a letter was lost
        ("", "After hotkey", "after hotkey ", False),  # the space was lost
        (None, "After", "after", False),
        ("", None, "after", False),
    ],
)
def test_what_counts_as_only_case_changed(
    before: str | None, after: str | None, text: str, case_only: bool
) -> None:
    assert only_case_changed(before, after, text) is case_only


def test_a_slow_application_is_given_time(
    backend: FakeBackend, state: Path, tmp_path: Path
) -> None:
    pauses: list[float] = []
    slow = Desktop(backend, service(state, tmp_path), sleep=pauses.append)
    backend.field = ""
    backend.lag_reads = 3
    result = slow.type_text(TypeTextInput(window_id=1, text="abc"))
    assert "read back and matches" in result.detail
    assert len(pauses) == 2


def test_typing_into_an_unreadable_control_says_it_was_not_checked(
    backend: FakeBackend, desktop: Desktop
) -> None:
    result = desktop.type_text(TypeTextInput(window_id=1, text="abc"))
    assert "not checked" in result.detail
    assert result.verified is None


@pytest.mark.parametrize(
    ("before", "after", "text", "arrived"),
    [
        ("", "abc", "abc", True),
        ("x\r\n", "x\r\nab\rc", "ab\nc", True),
        ("hello", "hello world", " world", True),
        ("", "abd", "abc", False),
        ("", "abcc", "abc", False),
        ("old", "abc", "abc", False),  # a selection was replaced: cannot be confirmed
        (None, "abc", "abc", False),
        ("", None, "abc", False),
    ],
)
def test_what_counts_as_arrived(
    before: str | None, after: str | None, text: str, arrived: bool
) -> None:
    assert typing_arrived(before, after, text) is arrived


def test_a_stop_that_cannot_be_written_holds_in_memory(
    backend: FakeBackend, tmp_path: Path
) -> None:
    blocked = tmp_path / "not-a-directory"
    blocked.write_text("", encoding="utf-8")
    stop = EmergencyStop(blocked / STOP_FILE_NAME)
    stop.trigger("test")
    assert stop.reason() == "test"


def test_an_unreadable_stop_file_still_stops(tmp_path: Path) -> None:
    path = tmp_path / STOP_FILE_NAME
    path.write_text("not json", encoding="utf-8")
    assert EmergencyStop(path).reason() == "stopped"


def _cli(*arguments: str) -> int:
    with pytest.raises(SystemExit) as exit_info:
        cli.main(list(arguments))
    code = exit_info.value.code
    return code if isinstance(code, int) else 1


def test_the_cli_stops_and_resumes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], backend: FakeBackend
) -> None:
    workspace = tmp_path / "scratch"
    workspace.mkdir()
    config = tmp_path / "state" / "config.toml"
    config.parent.mkdir()
    config.write_text(f"version = 1\nworkspace = {json.dumps(str(workspace))}\n", encoding="utf-8")

    assert _cli("input", "--config", str(config), "stop") == 0
    assert (config.parent / STOP_FILE_NAME).is_file()
    desktop = Desktop(backend, service(config.parent, workspace))
    with pytest.raises(InputRefused):
        desktop.press_keys(PressKeysInput(window_id=1, keys=["enter"]))
    assert _cli("input", "--config", str(config), "status") == 0
    assert "input is stopped" in capsys.readouterr().out

    assert _cli("input", "--config", str(config), "resume") == 0
    assert not (config.parent / STOP_FILE_NAME).exists()
    desktop.press_keys(PressKeysInput(window_id=1, keys=["enter"]))
    assert backend.sent == [("keys", [0x24])]  # Return
    log = (config.parent / "audit.jsonl").read_text(encoding="utf-8")
    events = [json.loads(line)["event"] for line in log.splitlines()]
    assert events == ["input_stop", "input_resume"]


def test_input_can_be_limited_to_named_programs(tmp_path: Path) -> None:
    from universal_ai_tools.settings import read_config_file

    workspace = tmp_path / "scratch"
    workspace.mkdir()
    config = tmp_path / "state" / "config.toml"
    config.parent.mkdir()
    config.write_text(f"version = 1\nworkspace = {json.dumps(str(workspace))}\n", encoding="utf-8")

    assert _cli("config", "--config", str(config), "allow-input", "com.apple.TextEdit") == 0
    assert read_config_file(config).input.allowed_processes == ("com.apple.textedit",)
    for bad in (["/Applications/TextEdit.app"], ["TextEdit"], []):
        assert _cli("config", "--config", str(config), "allow-input", *bad) == 2
    assert read_config_file(config).input.allowed_processes == ("com.apple.textedit",)
    assert _cli("config", "--config", str(config), "allow-input", "--clear") == 0
    assert read_config_file(config).input.allowed_processes == ()


# Controls by name.


def test_inspection_lists_the_controls(backend: FakeBackend, desktop: Desktop) -> None:
    result = desktop.inspect(InspectInput(window_id=1))

    assert [e.element_id for e in result.elements] == ["e0", "e1", "e2", "e3", "e4", "e5"]
    save = result.elements[0]
    assert (save.control_type, save.name, save.actions) == ("button", "Save", ["invoke", "focus"])
    assert result.elements[1].value == "hello"
    assert result.elements[2].password is True
    assert result.elements[2].value is None
    assert "\u202e" not in result.elements[5].name
    assert result.accepts_input is True
    assert result.trust == "untrusted"


def test_inspection_says_when_input_is_refused(backend: FakeBackend, desktop: Desktop) -> None:
    backend.elements[2] = [element(21, "button", "Send", "invoke")]
    result = desktop.inspect(InspectInput(window_id=2))
    assert result.accepts_input is False
    assert result.refusal is not None
    assert "com.anthropic.claudefordesktop" in result.refusal
    with pytest.raises(InputRefused, match=r"com\.anthropic\.claudefordesktop"):
        desktop.act_on_element(2, result.inspection_id, "e0", "invoke")
    assert backend.sent == []


def test_inspection_is_limited_and_says_so(backend: FakeBackend, desktop: Desktop) -> None:
    result = desktop.inspect(InspectInput(window_id=1, max_elements=2))
    assert len(result.elements) == 2
    assert result.truncated is True


def test_an_unreadable_window_is_an_error(backend: FakeBackend, desktop: Desktop) -> None:
    def broken(window_id: int, limit: int) -> tuple[list[ElementInfo], bool]:
        raise OSError("the application did not answer")

    backend.inspect_window = broken  # type: ignore[method-assign]
    with pytest.raises(ToolCallError, match="did not answer"):
        desktop.inspect(InspectInput(window_id=1))
    with pytest.raises(ToolCallError, match="does not exist"):
        desktop.inspect(InspectInput(window_id=99))


def test_invoking_and_setting_text(backend: FakeBackend, desktop: Desktop) -> None:
    inspection = desktop.inspect(InspectInput(window_id=1)).inspection_id

    pressed = desktop.act_on_element(1, inspection, "e0", "invoke")
    desktop.act_on_element(1, inspection, "e1", "set_value", "new text")
    desktop.act_on_element(1, inspection, "e3", "toggle")

    assert "invoke done on the button 'Save'" in pressed.detail
    assert backend.sent == [
        ("element", (11, "invoke", None)),
        ("element", (12, "set_value", "new text")),
        ("element", (14, "toggle", None)),
    ]


def test_a_set_value_is_read_back_and_verified(backend: FakeBackend, desktop: Desktop) -> None:
    backend.texts[12] = "hello"
    inspection = desktop.inspect(InspectInput(window_id=1)).inspection_id

    result = desktop.act_on_element(1, inspection, "e1", "set_value", "line one\nline two")

    assert result.verified is True
    assert "read back and matches" in result.detail
    assert backend.texts[12] == "line one\nline two"


def test_a_set_value_the_application_changed_is_an_error(
    backend: FakeBackend, desktop: Desktop
) -> None:
    """Sending the value is not success: the field must show it."""
    backend.texts[12] = "hello"
    backend.garble = True
    inspection = desktop.inspect(InspectInput(window_id=1)).inspection_id

    with pytest.raises(ToolCallError, match="shows different text"):
        desktop.act_on_element(1, inspection, "e1", "set_value", "new text")
    assert backend.sent == [("element", (12, "set_value", "new text"))]


def test_a_set_value_that_cannot_be_read_back_is_not_verified(
    backend: FakeBackend, desktop: Desktop
) -> None:
    inspection = desktop.inspect(InspectInput(window_id=1)).inspection_id

    result = desktop.act_on_element(1, inspection, "e1", "set_value", "new text")

    assert result.verified is None
    assert "not checked" in result.detail


def test_clicks_keys_and_invokes_are_never_reported_as_verified(
    backend: FakeBackend, desktop: Desktop
) -> None:
    capture = desktop.capture(None)
    inspection = desktop.inspect(InspectInput(window_id=1)).inspection_id

    results = [
        desktop.click(ClickInput(window_id=1, capture_id=capture.capture_id, x=10, y=10)),
        desktop.press_keys(PressKeysInput(window_id=1, keys=["cmd", "s"])),
        desktop.act_on_element(1, inspection, "e0", "invoke"),
        desktop.focus(1),
    ]

    assert [result.verified for result in results] == [None, None, None, None]
    assert all(result.done for result in results)


@pytest.mark.parametrize(
    ("element_id", "action", "message"),
    [
        ("e2", "set_value", "password fields are never set"),
        ("e4", "invoke", "disabled"),
        ("e0", "toggle", "does not support 'toggle'"),
        ("e9", "invoke", "no element 'e9'"),
    ],
)
def test_actions_that_are_refused(
    backend: FakeBackend, desktop: Desktop, element_id: str, action: Any, message: str
) -> None:
    inspection = desktop.inspect(InspectInput(window_id=1)).inspection_id
    with pytest.raises(InputRefused, match=message):
        desktop.act_on_element(1, inspection, element_id, action, "x")
    assert backend.sent == []


def test_the_element_is_read_again_before_acting(backend: FakeBackend, desktop: Desktop) -> None:
    inspection = desktop.inspect(InspectInput(window_id=1)).inspection_id
    backend.live[11] = None
    with pytest.raises(InputRefused, match="no longer exists"):
        desktop.act_on_element(1, inspection, "e0", "invoke")
    backend.live[11] = element(11, "button", "Save", "invoke", process_id=666)
    with pytest.raises(InputRefused, match="another program"):
        desktop.act_on_element(1, inspection, "e0", "invoke")
    backend.live[11] = element(11, "button", "Save", "invoke", enabled=False)
    with pytest.raises(InputRefused, match="disabled"):
        desktop.act_on_element(1, inspection, "e0", "invoke")
    backend.live[11] = element(11, "button", "Save")
    with pytest.raises(InputRefused, match="does not support"):
        desktop.act_on_element(1, inspection, "e0", "invoke")
    assert backend.sent == []


def test_a_replaced_window_is_refused(backend: FakeBackend, desktop: Desktop) -> None:
    inspection = desktop.inspect(InspectInput(window_id=1)).inspection_id
    # Another program now owns window id 1, and the element reports that program too, so
    # only the window's own check can tell.
    backend.windows[1] = window(1, "com.apple.textedit", pid=5555)
    backend.live[11] = element(11, "button", "Save", "invoke", process_id=5555)
    with pytest.raises(InputRefused, match="the window now belongs to another program"):
        desktop.act_on_element(1, inspection, "e0", "invoke")
    assert backend.sent == []


def test_inspections_expire_and_belong_to_one_window(
    backend: FakeBackend, state: Path, tmp_path: Path
) -> None:
    clock = Clock()
    desktop = Desktop(backend, service(state, tmp_path), clock=clock)
    inspection = desktop.inspect(InspectInput(window_id=1)).inspection_id
    backend.windows[3] = window(3, "com.apple.textedit")
    with pytest.raises(InputRefused, match="is of window 1"):
        desktop.act_on_element(3, inspection, "e0", "invoke")
    with pytest.raises(InputRefused, match="unknown inspection_id"):
        desktop.act_on_element(1, "nope", "e0", "invoke")
    clock.now += INSPECTION_TTL_SECONDS + 1
    with pytest.raises(InputRefused, match="too old"):
        desktop.act_on_element(1, inspection, "e0", "invoke")
    assert backend.sent == []


def test_old_inspections_release_their_elements(backend: FakeBackend, desktop: Desktop) -> None:
    for _ in range(6):
        desktop.inspect(InspectInput(window_id=1))
    assert backend.forgotten == [11, 12, 13, 14, 15, 16]


def test_an_unfinished_action_is_reported_as_such(backend: FakeBackend, desktop: Desktop) -> None:
    backend.action_finishes = False
    inspection = desktop.inspect(InspectInput(window_id=1)).inspection_id
    result = desktop.act_on_element(1, inspection, "e0", "invoke")
    assert "still handling it" in result.detail


def test_no_action_while_an_approval_dialog_is_open(backend: FakeBackend, desktop: Desktop) -> None:
    inspection = desktop.inspect(InspectInput(window_id=1)).inspection_id
    backend.dialog_open = True
    with pytest.raises(InputRefused, match="approval dialog"):
        desktop.act_on_element(1, inspection, "e0", "invoke")
    assert backend.sent == []


def test_the_approval_names_the_control_and_the_audit_omits_the_text(
    backend: FakeBackend, desktop: Desktop, state: Path, tmp_path: Path
) -> None:
    registered = {spec.name: spec for spec in specs(service(state, tmp_path), backend)}
    inspect = registered["inspect_window"]
    inspection = desktop_inspection_id(inspect.handler(inspect.validate({"window_id": 1})))

    spec = registered["set_element_value"]
    assert spec.describe is not None
    arguments = spec.validate(
        {"window_id": 1, "inspection_id": inspection, "element_id": "e1", "value": "s3cret"}
    )
    described = spec.describe(arguments)
    assert ("Control", "the edit 'Text editor'") in described.details
    assert ("New text", "s3cret") in described.details
    assert "s3cret" not in repr(described.audit)
    assert described.audit["characters"] == 6

    invoke = registered["invoke_element"]
    assert invoke.describe is not None
    pressed = invoke.describe(
        invoke.validate({"window_id": 1, "inspection_id": inspection, "element_id": "e0"})
    )
    assert "Invoke the button 'Save'" in pressed.operation


def test_controls_by_name_need_the_screen(
    backend: FakeBackend, state: Path, tmp_path: Path
) -> None:
    without_screen = replace(service(state, tmp_path), screen=ScreenSettings(enabled=False))
    names = [spec.name for spec in specs(without_screen, backend)]
    assert "invoke_element" not in names
    assert "set_element_value" not in names
    assert "inspect_window" not in names
