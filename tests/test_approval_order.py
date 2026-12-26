"""A call that can only be refused is refused before the human is asked, and nothing else is.

The early check (``ToolSpec.precheck``, ``Workspace.check_change``) only refuses: every
change is checked again when it runs, so a path that changes while the question is open is
still refused then.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest
from mcp import Client
from mcp.types import TextContent

from service_support import Dialog, dialog_server_kwargs, service
from universal_ai_tools.approval import DialogAnswer, DialogHandle
from universal_ai_tools.audit import read_records
from universal_ai_tools.server import create_server


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    root = tmp_path / "workspace"
    (root / "docs").mkdir(parents=True)
    (root / "docs" / "hello.txt").write_text("hello\n", encoding="utf-8")
    return root


def _server(tmp_path: Path, workspace: Path, dialog: Dialog) -> Any:
    config = service(tmp_path / "state", workspace, {"filesystem": {"write": True}})
    return create_server(config, **dialog_server_kwargs(dialog))


def _records(tmp_path: Path) -> list[dict[str, Any]]:
    return read_records(tmp_path / "state" / "audit.jsonl", limit=1000)


def _text(result: Any) -> str:
    return " ".join(c.text for c in result.content if isinstance(c, TextContent))


IMPOSSIBLE = [
    ("write_file", {"path": "../outside.txt", "content": "x"}, "must not contain '..'"),
    ("write_file", {"path": "/etc/outside.txt", "content": "x"}, "must be relative"),
    ("write_file", {"path": "docs/hello.txt", "content": "x"}, "already exists"),
    ("write_file", {"path": "missing/new.txt", "content": "x"}, "parent directory does not"),
    ("write_file", {"path": "docs/", "content": "x"}, "must name a file"),
    ("write_file", {"path": ".git/config", "content": "x"}, ""),
    ("edit_file", {"path": "docs/none.txt", "old_text": "a", "new_text": "b"}, "not found"),
    ("edit_file", {"path": "../x.txt", "old_text": "a", "new_text": "b"}, "'..'"),
    ("create_directory", {"path": "docs"}, "already exists"),
    ("create_directory", {"path": "a/b"}, "parent directory does not"),
    ("move_path", {"source": "docs/none.txt", "destination": "docs/b.txt"}, "not found"),
    ("move_path", {"source": "docs/hello.txt", "destination": "docs"}, "already exists"),
    ("move_path", {"source": "docs/hello.txt", "destination": "../b.txt"}, "'..'"),
    ("create_document", {"path": "docs/../../x.docx", "markdown": "# x"}, "'..'"),
    ("create_document", {"path": "nowhere/x.docx", "markdown": "# x"}, "parent directory"),
]


@pytest.mark.anyio
@pytest.mark.parametrize(("tool", "arguments", "words"), IMPOSSIBLE)
async def test_an_impossible_change_is_refused_without_a_question(
    workspace: Path, tmp_path: Path, tool: str, arguments: dict[str, object], words: str
) -> None:
    dialog = Dialog("yes")
    before = sorted(p.relative_to(workspace) for p in workspace.rglob("*"))

    async with Client(_server(tmp_path, workspace, dialog)) as client:
        result = await client.call_tool(tool, arguments)

    assert result.is_error is True
    assert words in _text(result)
    assert dialog.asked == []
    assert sorted(p.relative_to(workspace) for p in workspace.rglob("*")) == before
    assert not (tmp_path / "outside.txt").exists()
    found = _records(tmp_path)
    assert [r["event"] for r in found] == ["refused"]
    assert found[0]["permission"] == "approval_required"
    assert found[0]["reason"] == "invalid_operation"
    # The refusal names the path the caller sent, never the content.
    assert "content" not in found[0]["target"]


@pytest.mark.anyio
async def test_the_policy_is_checked_before_whether_a_path_exists(
    workspace: Path, tmp_path: Path
) -> None:
    """A refused location is refused as such, whether or not it is there: the refusal does
    not tell the caller what exists inside it."""
    dialog = Dialog("yes")
    async with Client(_server(tmp_path, workspace, dialog)) as client:
        for path in (".git/hooks/pre-commit", ".ssh/keys/id", "missing/.env"):
            result = await client.call_tool("write_file", {"path": path, "content": "x"})
            assert result.is_error is True
            assert "parent directory" not in _text(result)
    assert dialog.asked == []
    assert {r["error_class"] for r in _records(tmp_path)} == {"policy_refused"}


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("write_file", {"path": "docs/new.txt", "content": "new\n"}),
        ("edit_file", {"path": "docs/hello.txt", "old_text": "hello", "new_text": "hi"}),
        ("create_directory", {"path": "docs/sub"}),
        ("move_path", {"source": "docs/hello.txt", "destination": "docs/moved.txt"}),
        ("create_document", {"path": "docs/new.docx", "markdown": "# New"}),
    ],
)
async def test_a_possible_change_is_still_asked_and_a_no_still_stops_it(
    workspace: Path, tmp_path: Path, tool: str, arguments: dict[str, object]
) -> None:
    dialog = Dialog("no")
    before = sorted(p.relative_to(workspace) for p in workspace.rglob("*"))

    async with Client(_server(tmp_path, workspace, dialog)) as client:
        result = await client.call_tool(tool, arguments)

    assert result.is_error is True
    assert len(dialog.asked) == 1
    assert sorted(p.relative_to(workspace) for p in workspace.rglob("*")) == before
    assert (workspace / "docs" / "hello.txt").read_text(encoding="utf-8") == "hello\n"
    refused = _records(tmp_path)[-1]
    assert (refused["event"], refused["error_class"]) == ("refused", "not_approved")


class _SwapWhileAsking(Dialog):
    """Approves, but first replaces the target's directory with a link out of the workspace."""

    def __init__(self, directory: Path, outside: Path) -> None:
        super().__init__("yes")
        self.directory = directory
        self.outside = outside

    def __call__(self, text: str, handle: DialogHandle) -> DialogAnswer:
        os.rename(self.directory, self.directory.with_name("docs-moved"))
        os.symlink(self.outside, self.directory)
        return super().__call__(text, handle)


@pytest.mark.anyio
async def test_a_path_changed_while_the_question_is_open_is_still_refused(
    workspace: Path, tmp_path: Path
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    dialog = _SwapWhileAsking(workspace / "docs", outside)

    async with Client(_server(tmp_path, workspace, dialog)) as client:
        result = await client.call_tool("write_file", {"path": "docs/new.txt", "content": "x"})

    assert len(dialog.asked) == 1  # the early check passed
    assert result.is_error is True  # the check when it ran did not
    assert list(outside.iterdir()) == []
    finished = _records(tmp_path)[-1]
    assert (finished["event"], finished["status"]) == ("finished", "failed")
    assert finished["error_class"] == "link_refused"


@pytest.mark.anyio
async def test_an_early_check_that_breaks_still_asks(
    workspace: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from universal_ai_tools.workspace import Workspace

    def broken(*_arguments: object, **_keywords: object) -> str:
        raise RuntimeError("unexpected")

    monkeypatch.setattr(Workspace, "check_change", broken)
    dialog = Dialog("no")

    async with Client(_server(tmp_path, workspace, dialog)) as client:
        result = await client.call_tool("write_file", {"path": "docs/new.txt", "content": "x"})

    assert result.is_error is True
    assert len(dialog.asked) == 1  # never a reason to run without asking
    assert not (workspace / "docs" / "new.txt").exists()


@pytest.mark.anyio
async def test_a_long_whole_number_is_refused_unasked_and_the_same_digits_as_text_are_kept(
    workspace: Path, tmp_path: Path
) -> None:
    import zipfile

    dialog = Dialog("yes")
    sheet = {"name": "IDs", "rows": [["id"], [12345678901234567890]]}
    as_text = {"name": "IDs", "rows": [["id"], ["12345678901234567890"]]}

    async with Client(_server(tmp_path, workspace, dialog)) as client:
        number = await client.call_tool(
            "create_document", {"path": "docs/ids.xlsx", "sheets": [sheet]}
        )
        assert dialog.asked == []
        text = await client.call_tool(
            "create_document", {"path": "docs/ids.xlsx", "sheets": [as_text]}
        )

    assert number.is_error is True
    assert "send it as text" in _text(number)
    assert text.is_error is False, _text(text)
    assert len(dialog.asked) == 1
    with zipfile.ZipFile(workspace / "docs" / "ids.xlsx") as made:
        assert ">12345678901234567890</t>" in made.read("xl/sharedStrings.xml").decode()
