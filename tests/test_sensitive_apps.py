"""Sensitive apps (H1): no grant or session approval covers a consequential action there.

A browser holds every account you are signed in to; mail and messaging send in your name;
finance apps move money. In those apps a click, Enter, Space, or a shortcut is asked one by
one, and grants last at most a few minutes. Typing, scrolling, and moving between fields stay
covered, so a grant is still useful for filling in a form.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from mcp import Client

from service_support import Dialog, dialog_server_kwargs, service
from test_desktop import FakeBackend, window
from universal_ai_tools.desktop import tools as desktop_tools
from universal_ai_tools.desktop.sensitive import (
    SENSITIVE_GRANT_MINUTES,
    consequential,
    is_sensitive,
)
from universal_ai_tools.desktop.tools import (
    PROTECTED_PROCESSES,
    ClickInput,
    Desktop,
    GrantInput,
    InvokeElementInput,
    PressKeysInput,
    ScrollInput,
    SetElementValueInput,
    TypeTextInput,
)
from universal_ai_tools.server import create_server
from universal_ai_tools.settings import ServiceConfig
from universal_ai_tools.tools import ToolCallError

CHROME, TEXTEDIT, BANK = 2, 1, 5
INPUT = {
    "enabled": True,
    "allowed_processes": ["com.apple.textedit", "com.google.chrome", "com.example.bank"],
    "grants": True,
    "max_grant_minutes": 30,
    "sensitive_processes": ["com.example.bank"],
}


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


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
            BANK: window(BANK, "com.example.bank"),
        },
        foreground=CHROME,
        under_point=CHROME,
    )


@pytest.fixture
def desktop(backend: FakeBackend, state: Path, workspace: Path) -> Desktop:
    return Desktop(backend, config(state, workspace))


def grant(desktop: Desktop, programs: list[str], minutes: int = 5) -> str:
    return desktop.request_grant(
        GrantInput(programs=programs, minutes=minutes, purpose="fill in the form")
    ).grant_id


# The policy.


@pytest.mark.parametrize(
    "program",
    [
        "com.google.chrome",
        "com.google.chrome.canary",
        "com.google.chrome.app.gmail-shim",  # Chrome's web-app shims
        "com.apple.safari",
        "org.mozilla.firefox",
        "com.microsoft.edgemac",
        "company.thebrowser.browser",
        "com.apple.mail",
        "com.microsoft.outlook",
        "com.tinyspeck.slackmacgap",
        "com.apple.mobilesms",
        "com.apple.appstore",
        "COM.APPLE.SAFARI",
    ],
)
def test_browsers_mail_messaging_and_money_are_sensitive(program: str) -> None:
    assert is_sensitive(program)


def test_the_user_can_add_but_never_remove(desktop: Desktop) -> None:
    assert is_sensitive("com.example.bank", ["com.example.bank"])
    assert not is_sensitive("com.example.bank")
    assert desktop.is_sensitive("com.example.bank")
    assert not is_sensitive("com.apple.textedit")
    assert not is_sensitive("")


def test_password_managers_stay_protected_not_merely_sensitive() -> None:
    for program in (
        "com.1password.1password",
        "com.bitwarden.desktop",
        "com.apple.passwords",
        "org.keepassxc.keepassxc",
        "com.lastpass.lastpass",
    ):
        assert program in PROTECTED_PROCESSES


@pytest.mark.parametrize(
    ("tool", "facts", "commits"),
    [
        ("click", {}, True),
        ("invoke_element", {"action": "invoke"}, True),
        ("invoke_element", {"action": "toggle"}, True),
        ("invoke_element", {"action": "select"}, True),
        ("invoke_element", {"action": "focus"}, False),
        ("type_text", {"text": "hello claude testing"}, False),
        ("type_text", {"text": "line\n"}, True),
        ("type_text", {"text": "line\r"}, True),
        ("type_text", {}, True),
        ("press_keys", {"keys": ["enter"]}, True),
        ("press_keys", {"keys": ["space"]}, True),
        ("press_keys", {"keys": ["cmd", "enter"]}, True),
        ("press_keys", {"keys": ["cmd", "v"]}, True),
        ("press_keys", {"keys": ["ctrl", "d"]}, True),
        ("press_keys", {"keys": ["alt", "left"]}, True),
        ("press_keys", {"keys": []}, True),
        ("press_keys", {"keys": ["tab"]}, False),
        ("press_keys", {"keys": ["shift", "tab"]}, False),
        ("press_keys", {"keys": ["down"]}, False),
        ("press_keys", {"keys": ["backspace"]}, False),
        ("press_keys", {"keys": ["esc"]}, False),
        ("focus_window", {}, False),
        ("scroll", {}, False),
        ("set_element_value", {}, False),
        ("a_future_tool", {}, True),
    ],
)
def test_what_counts_as_consequential(tool: str, facts: dict[str, object], commits: bool) -> None:
    assert consequential(tool, facts) is commits


# Grants in a sensitive app.


def test_a_grant_covers_preparing_but_never_committing(
    backend: FakeBackend, desktop: Desktop
) -> None:
    grant_id = grant(desktop, ["com.google.chrome"])
    covered = [
        ("type_text", TypeTextInput(window_id=CHROME, text="hello claude testing")),
        ("press_keys", PressKeysInput(window_id=CHROME, keys=["Tab"])),
        ("press_keys", PressKeysInput(window_id=CHROME, keys=["shift", "tab"])),
        ("focus_window", None),
        (
            "scroll",
            ScrollInput(window_id=CHROME, capture_id="c", x=1, y=1, direction="down"),
        ),
        (
            "set_element_value",
            SetElementValueInput(window_id=CHROME, inspection_id="i", element_id="e1", value="x"),
        ),
        (
            "invoke_element",
            InvokeElementInput(
                window_id=CHROME, inspection_id="i", element_id="e1", action="focus"
            ),
        ),
    ]
    for tool, arguments in covered:
        args = arguments if arguments is not None else TypeTextInput(window_id=CHROME, text="x")
        assert desktop.grant_for(tool, CHROME, args) == grant_id, tool
    asked = [
        ("click", ClickInput(window_id=CHROME, capture_id="c", x=1, y=1)),
        ("type_text", TypeTextInput(window_id=CHROME, text="send it\n")),
        ("press_keys", PressKeysInput(window_id=CHROME, keys=["enter"])),
        ("press_keys", PressKeysInput(window_id=CHROME, keys=["Return"])),  # an alias
        ("press_keys", PressKeysInput(window_id=CHROME, keys=["command", "Enter"])),
        ("press_keys", PressKeysInput(window_id=CHROME, keys=["space"])),
        (
            "invoke_element",
            InvokeElementInput(window_id=CHROME, inspection_id="i", element_id="e1"),
        ),
    ]
    for tool, arguments in asked:
        assert desktop.grant_for(tool, CHROME, arguments) is None, (tool, arguments)
    # Without the call's arguments, nothing is covered in a sensitive app.
    assert desktop.grant_for("type_text", CHROME) is None


def test_an_ordinary_app_keeps_full_grants(desktop: Desktop) -> None:
    grant_id = grant(desktop, ["com.apple.textedit"], minutes=30)
    click = ClickInput(window_id=TEXTEDIT, capture_id="c", x=1, y=1)
    enter = PressKeysInput(window_id=TEXTEDIT, keys=["cmd", "s"])
    assert desktop.grant_for("click", TEXTEDIT, click) == grant_id
    assert desktop.grant_for("press_keys", TEXTEDIT, enter) == grant_id
    assert desktop.grant_for("type_text", TEXTEDIT) == grant_id


def test_a_users_sensitive_app_gets_the_same_rules(desktop: Desktop) -> None:
    grant(desktop, ["com.example.bank"])
    click = ClickInput(window_id=BANK, capture_id="c", x=1, y=1)
    assert desktop.grant_for("click", BANK, click) is None


@pytest.mark.parametrize("minutes", [SENSITIVE_GRANT_MINUTES + 1, 30])
def test_a_long_grant_for_a_sensitive_app_is_refused(desktop: Desktop, minutes: int) -> None:
    with pytest.raises(ToolCallError, match=f"at most {SENSITIVE_GRANT_MINUTES} minutes"):
        grant(desktop, ["com.google.chrome"], minutes)
    with pytest.raises(ToolCallError, match="sensitive"):
        grant(desktop, ["com.apple.textedit", "com.google.chrome"], minutes)
    assert desktop.grants.active() == []


def test_a_short_grant_for_a_sensitive_app_says_what_it_does_not_cover(
    desktop: Desktop,
) -> None:
    result = desktop.request_grant(
        GrantInput(programs=["com.google.chrome"], minutes=SENSITIVE_GRANT_MINUTES, purpose="x")
    )
    assert "still asked one by one" in result.detail


def test_an_expired_grant_covers_nothing(
    backend: FakeBackend, state: Path, workspace: Path
) -> None:
    clock = Clock()
    desktop = Desktop(backend, config(state, workspace))
    desktop.grants._clock = clock  # the store's monotonic clock
    grant(desktop, ["com.google.chrome"], minutes=SENSITIVE_GRANT_MINUTES)
    typing = TypeTextInput(window_id=CHROME, text="x")
    assert desktop.grant_for("type_text", CHROME, typing) is not None
    clock.now += SENSITIVE_GRANT_MINUTES * 60 + 1
    assert desktop.grant_for("type_text", CHROME, typing) is None


def test_a_revoked_grant_covers_nothing(desktop: Desktop) -> None:
    grant(desktop, ["com.google.chrome"])
    typing = TypeTextInput(window_id=CHROME, text="x")
    assert desktop.grant_for("type_text", CHROME, typing) is not None
    desktop.grants.revoke_all()
    assert desktop.grant_for("type_text", CHROME, typing) is None


def test_an_unknown_window_always_needs_its_own_approval(desktop: Desktop) -> None:
    assert desktop.needs_own_approval("type_text", TypeTextInput(window_id=99, text="x"))


# Through the real gate and MCP server.


@pytest.fixture
def fake_desktop(monkeypatch: pytest.MonkeyPatch, backend: FakeBackend) -> FakeBackend:
    monkeypatch.setattr(desktop_tools, "default_backend", lambda: backend)
    return backend


def _channels(state: Path, tool: str) -> list[str]:
    log = (state / "audit.jsonl").read_text(encoding="utf-8")
    records = [json.loads(line) for line in log.splitlines()]
    return [
        r["approval"]["channel"] for r in records if r["event"] == "started" and r["tool"] == tool
    ]


@pytest.mark.anyio
async def test_under_a_grant_typing_runs_and_each_commit_is_asked(
    state: Path, workspace: Path, fake_desktop: FakeBackend
) -> None:
    dialog = Dialog("yes")
    server = create_server(config(state, workspace), **dialog_server_kwargs(dialog))
    async with Client(server) as client:
        granted = await client.call_tool(
            "request_input_grant",
            {"programs": ["com.google.chrome"], "minutes": 5, "purpose": "write the email"},
        )
        typed = await client.call_tool("type_text", {"window_id": CHROME, "text": "hello"})
        sent = await client.call_tool("press_keys", {"window_id": CHROME, "keys": ["cmd", "enter"]})
        again = await client.call_tool("press_keys", {"window_id": CHROME, "keys": ["enter"]})
    assert granted.is_error is False
    assert typed.is_error is False
    assert sent.is_error is False
    assert again.is_error is False
    assert len(dialog.asked) == 3  # the grant, then each commit on its own
    assert "sensitive app" in dialog.asked[0]
    assert _channels(state, "type_text") == ["grant"]
    assert _channels(state, "press_keys") == ["desktop_dialog", "desktop_dialog"]


@pytest.mark.anyio
async def test_a_refused_commit_does_not_happen(
    state: Path, workspace: Path, fake_desktop: FakeBackend
) -> None:
    dialog = Dialog("yes")
    server = create_server(config(state, workspace), **dialog_server_kwargs(dialog))
    async with Client(server) as client:
        await client.call_tool(
            "request_input_grant",
            {"programs": ["com.google.chrome"], "minutes": 5, "purpose": "write the email"},
        )
        dialog.answer = "no"
        result = await client.call_tool("press_keys", {"window_id": CHROME, "keys": ["enter"]})
    assert result.is_error is True
    assert ("keys", [0x24]) not in fake_desktop.sent
    assert all(kind != "keys" for kind, _value in fake_desktop.sent)


@pytest.mark.anyio
async def test_a_session_approval_never_covers_a_commit_in_a_sensitive_app(
    state: Path, workspace: Path, fake_desktop: FakeBackend
) -> None:
    dialog = Dialog("yes")
    server = create_server(
        config(state, workspace, approval="once_per_session", grants=False),
        **dialog_server_kwargs(dialog),
    )
    async with Client(server) as client:
        for text in ("one", "two"):
            await client.call_tool("type_text", {"window_id": CHROME, "text": text})
        for _ in range(2):
            await client.call_tool("press_keys", {"window_id": CHROME, "keys": ["enter"]})
        for _ in range(2):
            await client.call_tool("press_keys", {"window_id": TEXTEDIT, "keys": ["enter"]})
    # Typing in Chrome: one session approval. Each Enter in Chrome: its own. TextEdit's
    # Enter: covered by the session approval already given.
    assert len(dialog.asked) == 3
    assert sum("Type" in question for question in dialog.asked) == 1


@pytest.mark.anyio
async def test_a_failing_check_asks_instead_of_using_the_session_approval(
    state: Path, workspace: Path, fake_desktop: FakeBackend, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(self: Desktop, tool: str, arguments: object) -> bool:
        raise RuntimeError("boom")

    monkeypatch.setattr(Desktop, "needs_own_approval", broken)
    dialog = Dialog("yes")
    server = create_server(
        config(state, workspace, approval="once_per_session", grants=False),
        **dialog_server_kwargs(dialog),
    )
    async with Client(server) as client:
        for text in ("one", "two"):
            await client.call_tool("type_text", {"window_id": TEXTEDIT, "text": text})
    assert len(dialog.asked) == 2
