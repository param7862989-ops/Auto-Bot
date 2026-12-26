"""Emergency-stop events in the audit log, and grant limits checked before anyone is asked.

The stop must never depend on its record (a full disk must not keep input running), but
every stop, every server that finds input stopped, every action refused because of it, and
every resume is recorded, without any text that was typed. A grant request outside a limit
is refused before the user is asked, so no approval is ever given for a grant that would
then be refused.
"""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Any

import pytest
from mcp import Client

from service_support import Dialog, dialog_server_kwargs, service
from test_desktop import FakeBackend, window
from test_desktop_control import element
from universal_ai_tools import cli
from universal_ai_tools.desktop import sensitive
from universal_ai_tools.desktop import tools as desktop_tools
from universal_ai_tools.desktop.stop import STOP_FILE_NAME, EmergencyStop
from universal_ai_tools.desktop.tools import (
    ClickInput,
    Desktop,
    GrantInput,
    InputRefused,
    InspectInput,
    LaunchInput,
    PressKeysInput,
    ScrollInput,
    TypeTextInput,
)
from universal_ai_tools.server import create_server
from universal_ai_tools.settings import ServiceConfig

SECRET = "hunter2-typed-text-never-logged"  # noqa: S105 - a marker, not a password
CHROME, TEXTEDIT = 2, 1
INPUT = {
    "enabled": True,
    "allowed_processes": ["com.apple.textedit", "com.google.chrome"],
    "grants": True,
    "max_grant_minutes": 30,
}


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def state(tmp_path: Path) -> Path:
    return tmp_path / "state"


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    path = tmp_path / "workspace"
    path.mkdir()
    return path


def config(state: Path, workspace: Path, **changes: Any) -> ServiceConfig:
    return service(state, workspace, {"screen": {"enabled": True}, "input": {**INPUT, **changes}})


@pytest.fixture
def backend() -> FakeBackend:
    return FakeBackend(
        windows={
            TEXTEDIT: window(TEXTEDIT, "com.apple.textedit"),
            CHROME: window(CHROME, "com.google.chrome"),
        },
        foreground=TEXTEDIT,
        under_point=TEXTEDIT,
    )


@pytest.fixture
def desktop(backend: FakeBackend, state: Path, workspace: Path) -> Desktop:
    return Desktop(backend, config(state, workspace))


def records(state: Path, *events: str) -> list[dict[str, Any]]:
    path = state / "audit.jsonl"
    if not path.exists():
        return []
    found = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    return [r for r in found if not events or r["event"] in events]


def press_hotkey(backend: FakeBackend) -> None:
    assert backend.hotkey is not None
    backend.hotkey()


# Task 1: stop events.


def test_the_hotkey_is_recorded_with_its_time(
    backend: FakeBackend, desktop: Desktop, state: Path
) -> None:
    press_hotkey(backend)
    [stopped] = records(state, "input_stopped")
    assert stopped["by"] == "hotkey"
    assert "Control+Option+Esc" in stopped["reason"]
    assert stopped["ts"]
    assert stopped["pid"]


def test_refusals_are_recorded_and_a_stop_is_observed_once(
    backend: FakeBackend, desktop: Desktop, state: Path
) -> None:
    EmergencyStop(state / STOP_FILE_NAME).trigger("stopped with 'universal-ai-tools input stop'")
    for _ in range(3):
        with pytest.raises(InputRefused, match="input is stopped"):
            desktop.type_text(TypeTextInput(window_id=TEXTEDIT, text=SECRET))
    observed = records(state, "input_stop_observed")
    refused = records(state, "input_refused")
    assert len(observed) == 1  # the same stop, seen three times
    assert len(refused) == 3
    assert {r["window_id"] for r in refused} == {TEXTEDIT}
    assert all("input stop" in r["reason"] for r in refused)
    assert backend.sent == []
    assert SECRET not in (state / "audit.jsonl").read_text(encoding="utf-8")


def test_a_new_stop_is_observed_again(backend: FakeBackend, desktop: Desktop, state: Path) -> None:
    stop = EmergencyStop(state / STOP_FILE_NAME)
    stop.trigger("first")
    with pytest.raises(InputRefused):
        desktop.press_keys(PressKeysInput(window_id=TEXTEDIT, keys=["enter"]))
    assert stop.path is not None
    stop.path.unlink()
    stop.trigger("first")  # the same reason, a new stop
    with pytest.raises(InputRefused):
        desktop.press_keys(PressKeysInput(window_id=TEXTEDIT, keys=["enter"]))
    assert len(records(state, "input_stop_observed")) == 2


def test_the_hotkeys_own_stop_is_not_reported_as_observed(
    backend: FakeBackend, desktop: Desktop, state: Path
) -> None:
    press_hotkey(backend)
    with pytest.raises(InputRefused):
        desktop.press_keys(PressKeysInput(window_id=TEXTEDIT, keys=["enter"]))
    assert records(state, "input_stop_observed") == []
    assert len(records(state, "input_refused")) == 1


def test_a_stop_holds_even_when_it_cannot_be_recorded(
    backend: FakeBackend, state: Path, workspace: Path
) -> None:
    desktop = Desktop(backend, config(state, workspace))
    (state / "audit.jsonl").mkdir(parents=True)  # a directory: every write fails
    press_hotkey(backend)
    assert desktop.stop.reason() is not None
    with pytest.raises(InputRefused):
        desktop.type_text(TypeTextInput(window_id=TEXTEDIT, text="x"))
    assert backend.sent == []


def test_a_missing_hotkey_refusal_is_recorded(
    backend: FakeBackend, desktop: Desktop, state: Path
) -> None:
    backend.hotkey_ready = False
    with pytest.raises(InputRefused, match="not active"):
        desktop.press_keys(PressKeysInput(window_id=TEXTEDIT, keys=["enter"]))
    [refused] = records(state, "input_refused")
    assert refused["reason"] == "the stop hotkey is not active"


def test_a_stop_during_another_stop_does_not_take_its_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same race as the next test, at its worst moment every time: a second stop runs
    after the first has written its temporary file and before it has moved it into place."""
    stop = EmergencyStop(tmp_path / STOP_FILE_NAME)
    real_replace = os.replace
    moved: list[Path] = []

    def replace(source: Path, target: Path) -> None:
        moved.append(source)
        if len(moved) == 1:
            stop.trigger("second")
        real_replace(source, target)

    monkeypatch.setattr(os, "replace", replace)
    stop.trigger("first")

    assert len(set(moved)) == 2
    assert json.loads((tmp_path / STOP_FILE_NAME).read_text(encoding="utf-8"))["reason"] == "first"
    assert list(tmp_path.glob(".*.tmp")) == []


def test_repeated_stops_never_leave_a_half_written_file(tmp_path: Path) -> None:
    stop = EmergencyStop(tmp_path / STOP_FILE_NAME)
    seen: list[str] = []
    done = threading.Event()

    def read() -> None:
        while not done.is_set():
            text = (
                (tmp_path / STOP_FILE_NAME).read_text(encoding="utf-8")
                if (tmp_path / STOP_FILE_NAME).exists()
                else ""
            )
            if text:
                seen.append(text)

    reader = threading.Thread(target=read)
    reader.start()

    def write(n: int) -> None:
        for _ in range(200):
            stop.trigger(f"stop {n}")

    writers = [threading.Thread(target=write, args=(n,)) for n in range(4)]
    for thread in writers:
        thread.start()
    for thread in writers:
        thread.join()
    done.set()
    reader.join()
    assert seen
    for text in seen:
        assert json.loads(text)["reason"].startswith("stop ")
    assert list(tmp_path.glob(".*.tmp")) == []


def _write_config(state: Path, workspace: Path) -> Path:
    state.mkdir(parents=True, exist_ok=True)
    path = state / "config.toml"
    path.write_text(f"version = 1\nworkspace = {json.dumps(str(workspace))}\n", encoding="utf-8")
    return path


def test_resume_is_recorded_before_input_runs_again(state: Path, workspace: Path) -> None:
    path = _write_config(state, workspace)
    EmergencyStop(state / STOP_FILE_NAME).trigger("the stop hotkey was pressed")
    with pytest.raises(SystemExit) as exited:
        cli.main(["input", "--config", str(path), "resume"])
    assert exited.value.code == 0
    assert not (state / STOP_FILE_NAME).exists()
    [resumed] = records(state, "input_resume")
    assert resumed["by"] == "cli"
    assert resumed["was"] == "the stop hotkey was pressed"


def test_resume_that_cannot_be_recorded_keeps_input_stopped(state: Path, workspace: Path) -> None:
    path = _write_config(state, workspace)
    EmergencyStop(state / STOP_FILE_NAME).trigger("the stop hotkey was pressed")
    (state / "audit.jsonl").mkdir()
    with pytest.raises(SystemExit) as exited:
        cli.main(["input", "--config", str(path), "resume"])
    assert exited.value.code == 1
    assert (state / STOP_FILE_NAME).exists()


@pytest.fixture
def fake_desktop(monkeypatch: pytest.MonkeyPatch, backend: FakeBackend) -> FakeBackend:
    monkeypatch.setattr(desktop_tools, "default_backend", lambda: backend)
    return backend


@pytest.mark.anyio
async def test_nothing_is_asked_while_input_is_stopped(
    state: Path, workspace: Path, fake_desktop: FakeBackend
) -> None:
    dialog = Dialog("yes")
    server = create_server(config(state, workspace), **dialog_server_kwargs(dialog))
    EmergencyStop(state / STOP_FILE_NAME).trigger("stopped")
    async with Client(server) as client:
        typed = await client.call_tool("type_text", {"window_id": TEXTEDIT, "text": SECRET})
    assert typed.is_error is True
    assert dialog.asked == []
    assert fake_desktop.sent == []
    [refused] = records(state, "refused")
    assert refused["tool"] == "type_text"
    assert refused["reason"] == "emergency_stop"
    assert SECRET not in (state / "audit.jsonl").read_text(encoding="utf-8")


# Task 2: grant limits before approval.


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        ({"programs": ["com.google.chrome"], "minutes": 10}, "at most 5 minutes"),
        ({"programs": ["com.apple.textedit"], "minutes": 31}, "at most 30 minutes"),
        ({"programs": ["com.microsoft.excel"], "minutes": 5}, "not granted: com.microsoft.excel"),
        ({"programs": ["com.anthropic.claudefordesktop"], "minutes": 5}, "not granted"),
    ],
)
async def test_a_grant_outside_a_limit_is_refused_before_asking(
    state: Path,
    workspace: Path,
    fake_desktop: FakeBackend,
    arguments: dict[str, Any],
    message: str,
) -> None:
    dialog = Dialog("yes")
    server = create_server(config(state, workspace), **dialog_server_kwargs(dialog))
    async with Client(server) as client:
        result = await client.call_tool("request_input_grant", {**arguments, "purpose": "x"})
    assert result.is_error is True
    assert message in str(result.content)
    assert dialog.asked == []  # no question for a grant that would be refused
    [refused] = records(state, "refused")
    assert refused["tool"] == "request_input_grant"


@pytest.mark.anyio
async def test_a_grant_is_made_only_after_approval(
    state: Path, workspace: Path, fake_desktop: FakeBackend
) -> None:
    dialog = Dialog("no")
    server = create_server(config(state, workspace), **dialog_server_kwargs(dialog))
    request = {"programs": ["com.google.chrome"], "minutes": 5, "purpose": "write the email"}
    async with Client(server) as client:
        denied = await client.call_tool("request_input_grant", request)
        dialog.answer = "yes"
        granted = await client.call_tool("request_input_grant", request)
    assert denied.is_error is True
    assert granted.is_error is False
    assert len(dialog.asked) == 2
    assert "sensitive app" in dialog.asked[1]


@pytest.mark.anyio
async def test_a_grant_is_not_asked_for_while_input_is_stopped(
    state: Path, workspace: Path, fake_desktop: FakeBackend
) -> None:
    dialog = Dialog("yes")
    server = create_server(config(state, workspace), **dialog_server_kwargs(dialog))
    EmergencyStop(state / STOP_FILE_NAME).trigger("stopped")
    async with Client(server) as client:
        result = await client.call_tool(
            "request_input_grant",
            {"programs": ["com.apple.textedit"], "minutes": 5, "purpose": "x"},
        )
    assert result.is_error is True
    assert dialog.asked == []


@pytest.mark.anyio
async def test_a_policy_that_cannot_be_evaluated_refuses_without_asking(
    state: Path, workspace: Path, fake_desktop: FakeBackend, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*_args: object, **_kwargs: object) -> bool:
        raise RuntimeError("boom")

    monkeypatch.setattr(desktop_tools, "is_sensitive", broken)
    dialog = Dialog("yes")
    server = create_server(config(state, workspace), **dialog_server_kwargs(dialog))
    async with Client(server) as client:
        result = await client.call_tool(
            "request_input_grant",
            {"programs": ["com.apple.textedit"], "minutes": 5, "purpose": "x"},
        )
    assert result.is_error is True
    assert "could not be checked" in str(result.content)
    assert dialog.asked == []


def test_the_grant_is_checked_again_when_made(desktop: Desktop) -> None:
    """The handler repeats every check: the stop may have come after the approval."""
    desktop.stop.trigger("stopped after approval")
    with pytest.raises(InputRefused):
        desktop.request_grant(GrantInput(programs=["com.apple.textedit"], minutes=5, purpose="x"))
    assert desktop.grants.active() == []


def test_the_sensitive_limit_is_the_policys(desktop: Desktop) -> None:
    programs, flagged = desktop.check_grant(
        GrantInput(
            programs=["com.google.chrome"], minutes=sensitive.SENSITIVE_GRANT_MINUTES, purpose="x"
        )
    )
    assert programs == flagged == ["com.google.chrome"]


# Phase 2.3: every refusal names its tool; an interrupted typing action is recorded.


def _calls(desktop: Desktop, capture_id: str, inspection_id: str) -> dict[str, Any]:
    return {
        "focus_window": lambda: desktop.focus(TEXTEDIT),
        "click": lambda: desktop.click(
            ClickInput(window_id=TEXTEDIT, capture_id=capture_id, x=5, y=5)
        ),
        "scroll": lambda: desktop.scroll(
            ScrollInput(window_id=TEXTEDIT, capture_id=capture_id, x=5, y=5, direction="down")
        ),
        "type_text": lambda: desktop.type_text(TypeTextInput(window_id=TEXTEDIT, text=SECRET)),
        "press_keys": lambda: desktop.press_keys(PressKeysInput(window_id=TEXTEDIT, keys=["a"])),
        "invoke_element": lambda: desktop.act_on_element(TEXTEDIT, inspection_id, "e0", "invoke"),
        "set_element_value": lambda: desktop.act_on_element(
            TEXTEDIT, inspection_id, "e1", "set_value", SECRET
        ),
        "launch_app": lambda: desktop.launch(LaunchInput(program="com.apple.textedit")),
        "request_input_grant": lambda: desktop.request_grant(
            GrantInput(programs=["com.apple.textedit"], minutes=5, purpose="x")
        ),
    }


@pytest.mark.parametrize(
    "tool",
    [
        "focus_window",
        "click",
        "scroll",
        "type_text",
        "press_keys",
        "invoke_element",
        "set_element_value",
        "launch_app",
        "request_input_grant",
    ],
)
def test_every_refusal_names_its_tool(
    backend: FakeBackend, state: Path, workspace: Path, tool: str
) -> None:
    backend.elements = {
        TEXTEDIT: [
            element(11, "button", "Save", "invoke"),
            element(12, "edit", "Text", "set_value"),
        ]
    }
    desktop = Desktop(backend, config(state, workspace, launchable=["com.apple.textedit"]))
    capture_id = desktop.capture(TEXTEDIT).capture_id
    inspection_id = desktop.inspect(InspectInput(window_id=TEXTEDIT)).inspection_id
    desktop.stop.trigger("stopped for the test")
    with pytest.raises(InputRefused):
        _calls(desktop, capture_id, inspection_id)[tool]()
    [refused] = records(state, "input_refused")
    assert refused["tool"] == tool
    assert backend.sent == []
    assert SECRET not in (state / "audit.jsonl").read_text(encoding="utf-8")


def test_a_stop_during_typing_is_recorded_without_the_text(
    backend: FakeBackend, desktop: Desktop, state: Path
) -> None:
    backend.press_hotkey_after = 5
    with pytest.raises(InputRefused, match="emergency stop"):
        desktop.type_text(TypeTextInput(window_id=TEXTEDIT, text=SECRET))
    [interrupted] = records(state, "input_interrupted")
    assert interrupted["tool"] == "type_text"
    assert interrupted["window_id"] == TEXTEDIT
    assert interrupted["reason"] == "the emergency stop was triggered"
    assert set(interrupted) == {"ts", "pid", "event", "reason", "tool", "window_id"}
    assert [r["event"] for r in records(state, "input_stopped", "input_interrupted")] == [
        "input_stopped",
        "input_interrupted",
    ]
    log = (state / "audit.jsonl").read_text(encoding="utf-8")
    assert SECRET not in log
    assert SECRET[:5] not in log  # nor the part that was typed


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ("lose_focus_after", "the window lost the focus"),
        ("open_dialog_after", "an approval dialog opened"),
    ],
)
def test_other_typing_interruptions_are_recorded(
    backend: FakeBackend, desktop: Desktop, state: Path, change: str, reason: str
) -> None:
    setattr(backend, change, 3)
    with pytest.raises(InputRefused):
        desktop.type_text(TypeTextInput(window_id=TEXTEDIT, text=SECRET))
    [interrupted] = records(state, "input_interrupted")
    assert interrupted["reason"] == reason
    assert SECRET[:3] not in (state / "audit.jsonl").read_text(encoding="utf-8")


def test_finished_typing_records_no_interruption(
    backend: FakeBackend, desktop: Desktop, state: Path
) -> None:
    desktop.type_text(TypeTextInput(window_id=TEXTEDIT, text="abc"))
    assert records(state, "input_interrupted") == []
