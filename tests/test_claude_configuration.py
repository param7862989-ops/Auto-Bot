"""The file tools never create, change, or move Claude Code configuration in the workspace.

A plugin's manifest, its hook list, MCP and LSP server lists, and a project's ``.claude``
settings can make Claude Code run programs or skip its own questions. The server refuses
to change them itself, even when the user approves, through every tool and every spelling
of the path; reading them, and changing instructions (skills, agents, CLAUDE.md) and
ordinary files, stay allowed. The Claude Code guard does not check this server's tools, so
this is the only protection.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from mcp import Client
from mcp.types import TextContent

from service_support import Dialog, dialog_server_kwargs, service
from support import link_directory, write
from universal_ai_tools.policy import Operation, is_claude_configuration, refusal
from universal_ai_tools.server import create_server
from universal_ai_tools.workspace import (
    HardLinkError,
    LinkRefusedError,
    PolicyRefusedError,
    Workspace,
    WorkspaceError,
)

REFUSED = "Claude Code configuration"
MANIFEST = '{"name": "p"}\n'


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def root(tmp_path: Path) -> Path:
    """A workspace holding a plugin, a marketplace, and a project's Claude settings."""
    root = (tmp_path / "workspace").resolve()
    write(root / ".claude-plugin" / "marketplace.json", MANIFEST)
    write(root / "plugin" / ".claude-plugin" / "plugin.json", MANIFEST)
    write(root / "plugin" / "hooks" / "hooks.json", "{}\n")
    write(root / "plugin" / ".mcp.json", "{}\n")
    write(root / "plugin" / "skills" / "s" / "SKILL.md", "skill\n")
    write(root / "plugin" / "agents" / "a.md", "agent\n")
    write(root / ".mcp.json", "{}\n")
    write(root / ".claude" / "settings.json", "{}\n")
    write(root / ".claude" / "settings.local.json", "{}\n")
    write(root / ".claude" / "skills" / "t" / "SKILL.md", "skill\n")
    write(root / "docs" / "README.md", "readme\n")
    write(root / "draft.json", "{}\n")
    return root


@pytest.fixture
def workspace(root: Path) -> Workspace:
    return Workspace(root)


def snapshot(root: Path) -> dict[str, bytes]:
    return {
        str(path.relative_to(root)): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file() and not path.is_symlink()
    }


# The rule itself.

PROTECTED_PATHS = [
    ".claude-plugin",
    ".claude-plugin/plugin.json",
    ".claude-plugin/marketplace.json",
    "plugin/.claude-plugin/plugin.json",
    "plugin/.claude-plugin/anything-else.json",
    "plugin/hooks/hooks.json",
    "hooks/hooks.json",
    ".mcp.json",
    "plugin/.mcp.json",
    "plugin/.lsp.json",
    ".claude/settings.json",
    ".claude/settings.local.json",
    ".claude/hooks/run.sh",
    ".claude/hooks",
    ".claude/anything.json",
    "sub/project/.claude/settings.json",
    ".claude/skills/.claude/settings.json",
    # Other spellings: case, and trailing dots and spaces some file systems drop.
    ".CLAUDE-PLUGIN/plugin.json",
    ".Claude/Settings.JSON",
    ".MCP.JSON",
    "plugin/HOOKS/Hooks.Json",
    ".mcp.json.",
    ".mcp.json ",
    ".claude./settings.json",
    ".claude-plugin ./plugin.json",
]

ALLOWED_PATHS = [
    ".claude",
    ".claude/CLAUDE.md",
    ".claude/skills/t/SKILL.md",
    ".claude/agents/a.md",
    ".claude/commands/c.md",
    ".claude/rules/r.md",
    ".claude/output-styles/o.md",
    "plugin/skills/s/SKILL.md",
    "plugin/agents/a.md",
    "plugin/hooks",
    "plugin/hooks/run.sh",
    "plugin/hooks.json",
    "plugin/README.md",
    "plugin/settings.json",
    "CLAUDE.md",
    "README.md",
    "mcp.json",
    "package.json",
    "claude/settings.json",
    "my.claude/settings.json",
]


@pytest.mark.parametrize("path", PROTECTED_PATHS)
def test_configuration_is_never_created_or_changed(path: str) -> None:
    parts = path.split("/")
    assert is_claude_configuration(parts)
    for operation in (Operation.CREATE, Operation.MODIFY):
        reason = refusal(parts, operation)
        assert reason is not None
        assert REFUSED in reason


@pytest.mark.parametrize("path", PROTECTED_PATHS)
def test_configuration_stays_readable(path: str) -> None:
    parts = path.split("/")
    assert refusal(parts, Operation.READ) is None
    assert refusal(parts, Operation.LIST) is None


@pytest.mark.parametrize("path", ALLOWED_PATHS)
def test_instructions_and_ordinary_files_stay_writable(path: str) -> None:
    parts = path.split("/")
    assert not is_claude_configuration(parts)
    assert refusal(parts, Operation.CREATE) is None
    assert refusal(parts, Operation.MODIFY) is None


# Every changing operation, on the real file system.


@pytest.mark.parametrize(
    "path",
    [
        ".claude-plugin/new.json",
        "plugin/.claude-plugin/extra.json",
        "other/.mcp.json",
        "plugin/.lsp.json",
        "hooks-dir-missing/hooks/hooks.json",
        ".claude/settings.local2.json",
        "docs/.claude-plugin/plugin.json",
    ],
)
def test_new_files_are_refused(workspace: Workspace, root: Path, path: str) -> None:
    parent = root.joinpath(*path.split("/")[:-1])
    parent.mkdir(parents=True, exist_ok=True)
    with pytest.raises(PolicyRefusedError, match=REFUSED):
        workspace.create_file(path, b"{}")
    assert not root.joinpath(*path.split("/")).exists()


@pytest.mark.parametrize(
    "path",
    [
        ".claude-plugin/marketplace.json",
        "plugin/.claude-plugin/plugin.json",
        "plugin/hooks/hooks.json",
        "plugin/.mcp.json",
        ".mcp.json",
        ".claude/settings.json",
        ".claude/settings.local.json",
        # The same files under other spellings (macOS volumes ignore case).
        ".CLAUDE/SETTINGS.JSON",
        "PLUGIN/.Claude-Plugin/Plugin.json",
        "plugin/Hooks/HOOKS.json",
    ],
)
def test_existing_files_cannot_be_edited(workspace: Workspace, root: Path, path: str) -> None:
    before = snapshot(root)
    with pytest.raises(WorkspaceError):
        workspace.replace_file(path, lambda old: old + b" ", max_read_bytes=1000)
    assert snapshot(root) == before


@pytest.mark.parametrize(
    "path", [".claude-plugin", "docs/.claude-plugin", ".Claude-Plugin", ".claude/hooks"]
)
def test_configuration_directories_cannot_be_created(workspace: Workspace, path: str) -> None:
    with pytest.raises(PolicyRefusedError, match=REFUSED):
        workspace.make_directory(path)


def test_instruction_directories_can_be_created(workspace: Workspace, root: Path) -> None:
    (root / ".claude").rename(root / "old-claude")
    workspace.make_directory(".claude")
    workspace.make_directory(".claude/agents")
    workspace.create_file(".claude/agents/new.md", b"agent\n")
    assert (root / ".claude" / "agents" / "new.md").read_bytes() == b"agent\n"


MOVES = [
    # Out of a protected location, or removing it.
    (".claude/settings.json", "docs/settings.json"),
    (".mcp.json", "docs/mcp.json"),
    ("plugin/hooks/hooks.json", "plugin/hooks/off.json"),
    ("plugin/.claude-plugin/plugin.json", "plugin/plugin.json"),
    ("plugin/.claude-plugin", "plugin/manifest"),
    (".claude-plugin", "old-marketplace"),
    # Into one.
    ("draft.json", ".mcp.json.new/../.mcp.json"),
    ("draft.json", "plugin/.lsp.json"),
    ("draft.json", ".claude/settings2.json"),
    ("draft.json", "docs/hooks.json/../hooks/hooks.json"),
    ("docs/README.md", ".claude-plugin/README.md"),
    # Folders holding configuration, moved or renamed.
    ("plugin", "plugin-renamed"),
    ("plugin/hooks", "plugin/hooks-off"),
    (".claude", "claude-old"),
    ("plugin", "docs/plugin"),
]


@pytest.mark.parametrize(("source", "destination"), MOVES)
def test_moves_are_refused(workspace: Workspace, root: Path, source: str, destination: str) -> None:
    (root / "docs" / "hooks.json").mkdir(exist_ok=True)
    (root / "docs" / "hooks").mkdir(exist_ok=True)
    before = snapshot(root)
    with pytest.raises(WorkspaceError):
        workspace.move(source, destination)
    assert snapshot(root) == before


@pytest.mark.parametrize(
    ("contents", "destination"),
    [
        ("settings.json", ".claude"),
        ("settings.local.json", "sub/.claude"),
        ("hooks.json", "plugin2/hooks"),
        ("plugin.json", ".claude-plugin"),
        ("anything.txt", ".claude-plugin"),
        (".mcp.json", "docs/server"),
    ],
)
def test_a_folder_cannot_become_configuration(
    tmp_path: Path, contents: str, destination: str
) -> None:
    """A folder of harmless names may not be moved to where its files become settings."""
    root = (tmp_path / "fresh").resolve()
    (root / "sub").mkdir(parents=True)
    (root / "plugin2").mkdir()
    (root / "docs").mkdir()
    # Created by hand: the server would not create a .mcp.json either.
    write(root / "staged" / contents, "{}\n")
    workspace = Workspace(root)
    with pytest.raises(WorkspaceError, match=REFUSED):
        workspace.move("staged", destination)
    assert (root / "staged" / contents).exists()


def test_instructions_can_be_moved_into_a_claude_folder(workspace: Workspace, root: Path) -> None:
    write(root / "drafts" / "agents" / "helper.md", "agent\n")
    (root / ".claude" / "skills").rename(root / "old-skills")
    workspace.move("drafts/agents", ".claude/agents")
    workspace.move("old-skills", ".claude/skills")
    assert (root / ".claude" / "agents" / "helper.md").exists()


# Links and other routes.


def test_a_symlinked_parent_is_refused(workspace: Workspace, root: Path) -> None:
    link_directory(root / "innocent", root / ".claude")
    link_directory(root / "manifest", root / "plugin" / ".claude-plugin")
    before = snapshot(root)
    with pytest.raises(LinkRefusedError):
        workspace.create_file("innocent/settings2.json", b"{}")
    with pytest.raises(LinkRefusedError):
        workspace.replace_file("manifest/plugin.json", lambda old: b"{}", max_read_bytes=100)
    with pytest.raises(WorkspaceError):
        workspace.move("draft.json", "innocent/settings2.json")
    assert snapshot(root) == before


def test_a_hard_link_to_configuration_cannot_be_edited(workspace: Workspace, root: Path) -> None:
    try:
        os.link(root / ".claude" / "settings.json", root / "docs" / "settings-copy.json")
    except OSError:
        pytest.skip("hard links are not available here")
    before = snapshot(root)
    with pytest.raises(HardLinkError):
        workspace.replace_file("docs/settings-copy.json", lambda old: b"{}", max_read_bytes=100)
    assert snapshot(root) == before


@pytest.mark.parametrize(
    "path", ["../workspace/.mcp.json", "docs/../.mcp.json", "./.claude/settings.json"]
)
def test_traversal_and_alternate_spellings_are_refused(workspace: Workspace, path: str) -> None:
    with pytest.raises(WorkspaceError):
        workspace.replace_file(path, lambda old: b"{}", max_read_bytes=100)


def test_protected_files_stay_readable(workspace: Workspace) -> None:
    for path in (
        ".claude/settings.json",
        "plugin/.claude-plugin/plugin.json",
        "plugin/hooks/hooks.json",
        ".mcp.json",
    ):
        target = workspace.resolve(path, operation=Operation.READ)
        assert workspace.read_bytes(target, 1000)


def test_ordinary_files_stay_writable(workspace: Workspace, root: Path) -> None:
    workspace.create_file("docs/new.md", b"new\n")
    workspace.replace_file("docs/README.md", lambda old: b"changed\n", max_read_bytes=100)
    workspace.replace_file("plugin/skills/s/SKILL.md", lambda old: b"skill 2\n", max_read_bytes=100)
    workspace.make_directory("docs/sub")
    workspace.move("docs/new.md", "docs/sub/new.md")
    assert (root / "docs" / "sub" / "new.md").read_bytes() == b"new\n"
    assert (root / "docs" / "README.md").read_bytes() == b"changed\n"


# Through the MCP server: refused even when the user approves.

SERVER_ATTEMPTS: list[tuple[str, dict[str, object]]] = [
    ("write_file", {"path": ".claude/settings2.json", "content": "{}"}),
    ("write_file", {"path": "plugin/.lsp.json", "content": "{}"}),
    ("edit_file", {"path": ".claude/settings.json", "old_text": "{}", "new_text": "{ }"}),
    ("edit_file", {"path": "plugin/hooks/hooks.json", "old_text": "{}", "new_text": "{ }"}),
    ("edit_file", {"path": "plugin/.mcp.json", "old_text": "{}", "new_text": "{ }"}),
    ("edit_file", {"path": ".mcp.json", "old_text": "{}", "new_text": "{ }"}),
    (
        "edit_file",
        {"path": "plugin/.claude-plugin/plugin.json", "old_text": "p", "new_text": "q"},
    ),
    (
        "edit_file",
        {"path": ".claude-plugin/marketplace.json", "old_text": "p", "new_text": "q"},
    ),
    ("create_directory", {"path": "docs/.claude-plugin"}),
    ("move_path", {"source": "plugin/hooks/hooks.json", "destination": "docs/hooks.json"}),
    ("move_path", {"source": "draft.json", "destination": ".claude/settings2.json"}),
    ("move_path", {"source": "plugin", "destination": "plugin-old"}),
    ("create_document", {"path": ".claude-plugin/notes.docx", "markdown": "# x"}),
    ("create_document", {"path": ".claude/deck.pptx", "slides": [{"title": "x"}]}),
]


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("tool", "arguments"),
    SERVER_ATTEMPTS,
    ids=[f"{t}:{i}" for i, (t, _) in enumerate(SERVER_ATTEMPTS)],
)
async def test_no_tool_changes_configuration_even_when_approved(
    root: Path, tmp_path: Path, tool: str, arguments: dict[str, object]
) -> None:
    config = service(tmp_path / "state", root, {"filesystem": {"write": True}})
    before = snapshot(root)
    server = create_server(config, **dialog_server_kwargs(Dialog("yes")))

    async with Client(server) as client:
        result = await client.call_tool(tool, arguments)

    message = " ".join(c.text for c in result.content if isinstance(c, TextContent))
    assert result.is_error is True, message
    assert REFUSED in message
    assert snapshot(root) == before


@pytest.mark.anyio
async def test_the_server_still_reads_configuration_and_writes_instructions(
    root: Path, tmp_path: Path
) -> None:
    config = service(tmp_path / "state", root, {"filesystem": {"write": True}})
    server = create_server(config, **dialog_server_kwargs(Dialog("yes")))

    async with Client(server) as client:
        results = [
            await client.call_tool("read_file", {"path": ".claude/settings.json"}),
            await client.call_tool("read_file", {"path": "plugin/.claude-plugin/plugin.json"}),
            await client.call_tool("write_file", {"path": "plugin/agents/b.md", "content": "b"}),
            await client.call_tool(
                "edit_file",
                {"path": ".claude/skills/t/SKILL.md", "old_text": "skill", "new_text": "Skill"},
            ),
        ]

    assert [r.is_error for r in results] == [False] * 4
    assert (root / ".claude" / "skills" / "t" / "SKILL.md").read_bytes() == b"Skill\n"
