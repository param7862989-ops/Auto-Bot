"""The Claude Code plugin (``plugin/``): structure, MCP and guard registration, skills, agents.

The plugin adds no code: it registers the existing server and guard from the installed
runtime, exactly as ``setup`` does, and adds skills and agents (Markdown) that use the
server's tools. These tests keep it that way: every entry must match what ``clients``
writes, every tool a skill names must exist, and no skill or agent may pre-approve tools or
reach for Bash where the GUI is concerned. ``claude plugin validate --strict`` runs too when
the ``claude`` command is installed.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from service_support import service
from universal_ai_tools import __version__
from universal_ai_tools.clients import (
    GUARD_EVENTS,
    SERVER_NAME,
    guard_hooks,
    runtime_directory,
    runtime_python,
    server_entry,
)
from universal_ai_tools.desktop.tools import STOP_HOTKEY
from universal_ai_tools.settings import ENV_CONFIG, default_config_path
from universal_ai_tools.tools import build_registry

REPOSITORY = Path(__file__).resolve().parents[1]
PLUGIN = REPOSITORY / "plugin"
PLUGIN_NAME = "universal-ai-tools"
SKILLS = (
    "mac-operator",
    "file-organizer",
    "browser-operator",
    "autonomous-researcher",
    "document-creator",
    "workflow-runner",
)
AGENTS = ("desktop-operator", "research-analyst")
SECTIONS = (
    "## When to use",
    "## Scope",
    "## Tools",
    "## Steps",
    "## Security",
    "## When something fails",
    "## Verify",
    "## Done when",
    "## Report",
)
# Tools a skill may name that are not this server's: Claude Code's own, and other plugins'.
EXTERNAL_TOOLS = frozenset({"WebSearch", "WebFetch", "Read", "Grep", "Glob"})
HOME = "${HOME}"


def frontmatter(path: Path) -> tuple[dict[str, str], str]:
    """The ``key: value`` lines between the first two ``---`` lines, and the body after."""
    text = path.read_text(encoding="utf-8")
    assert text.startswith("---\n"), path
    head, _, body = text[4:].partition("\n---\n")
    fields: dict[str, str] = {}
    for line in head.splitlines():
        key, sep, value = line.partition(":")
        assert sep, (path, line)
        assert key, (path, line)
        assert key == key.strip(), (path, line)
        fields[key] = value.strip()
    return fields, body


def from_home(path: Path, home: Path) -> str:
    """``path`` under ``home``, written as the plugin writes it (``${HOME}/...``)."""
    return f"{HOME}/{path.relative_to(home).as_posix()}"


@pytest.fixture(scope="module")
def tool_names(tmp_path_factory: pytest.TempPathFactory) -> frozenset[str]:
    """Every tool the server can register, with every capability on."""
    root = tmp_path_factory.mktemp("plugin")
    workspace = root / "workspace"
    workspace.mkdir()
    config = service(
        root / "state",
        workspace,
        {
            "filesystem": {"write": True},
            "screen": {"enabled": True},
            "input": {
                "enabled": True,
                "allowed_processes": ["com.apple.textedit"],
                "grants": True,
                "launchable": ["com.apple.textedit"],
            },
            "sandbox": {"enabled": True},
        },
    )
    return frozenset(build_registry(config).names)


# The manifest and the marketplace.


def test_the_manifest_names_the_plugin_and_its_version() -> None:
    manifest = json.loads((PLUGIN / ".claude-plugin" / "plugin.json").read_text())
    assert manifest["name"] == PLUGIN_NAME
    assert manifest["version"] == __version__
    assert manifest["description"]
    assert manifest["license"] == "MIT"
    # Components load from their default places; no path may point outside the plugin.
    assert not {"skills", "agents", "hooks", "mcpServers", "commands"} & set(manifest)
    assert sorted(p.name for p in (PLUGIN / ".claude-plugin").iterdir()) == ["plugin.json"]


def test_the_marketplace_offers_this_plugin_from_this_repository() -> None:
    market = json.loads((REPOSITORY / ".claude-plugin" / "marketplace.json").read_text())
    assert market["name"] == PLUGIN_NAME
    assert market["owner"]["name"]
    assert market["plugins"] == [
        {
            "name": PLUGIN_NAME,
            "source": "./plugin",
            "description": market["plugins"][0]["description"],
        }
    ]


def test_the_plugin_adds_no_code() -> None:
    """Skills and agents are instructions; the only programs are the existing server and
    guard from the installed runtime. No second implementation of any tool."""
    suffixes = {p.suffix for p in PLUGIN.rglob("*") if p.is_file()}
    assert suffixes <= {".md", ".json"}, suffixes


# The MCP server and the guard: exactly what setup registers.


def test_the_server_is_the_installed_runtime_as_setup_registers_it() -> None:
    home = Path("/Users/someone")
    servers = json.loads((PLUGIN / ".mcp.json").read_text())["mcpServers"]
    assert list(servers) == [SERVER_NAME]
    entry = servers[SERVER_NAME]
    python = from_home(runtime_python(runtime_directory(home)), home)
    expected = server_entry(home / ".universal-ai-tools" / "config.toml", python)
    assert entry["command"] == expected["command"]
    assert entry["args"] == expected["args"] == ["-I", "-m", "universal_ai_tools.server"]
    assert entry["env"] == {ENV_CONFIG: from_home(default_config_path(home), home)}
    # The same command as setup's entry once ${HOME} is expanded, so Claude Code connects
    # once, to the user-scope entry, when both exist.
    assert entry["command"].replace(HOME, str(home)) == str(runtime_python(runtime_directory(home)))


def test_the_guard_hooks_match_setup_and_fail_closed() -> None:
    home = Path("/Users/someone")
    hooks = json.loads((PLUGIN / "hooks" / "hooks.json").read_text())["hooks"]
    python = runtime_python(runtime_directory(home))
    expected = guard_hooks(str(python), default_config_path(home))
    assert tuple(hooks) == GUARD_EVENTS
    for event in GUARD_EVENTS:
        [group] = hooks[event]
        [mine] = group["hooks"]
        [theirs] = expected[event][0]["hooks"]
        assert group["matcher"] == expected[event][0]["matcher"] == "*"
        assert mine["type"] == theirs["type"] == "command"
        assert mine["timeout"] == theirs["timeout"]
        assert mine.get("onFailure") == theirs.get("onFailure")
        # Shell form with $HOME instead of setup's absolute path; the same program and args.
        command = mine["command"].replace("$HOME", str(home)).replace('"', "")
        assert command.split() == [theirs["command"], *theirs["args"]]
    assert hooks["PreToolUse"][0]["hooks"][0]["onFailure"] == "block"


# Skills.


@pytest.mark.parametrize("name", SKILLS)
def test_each_skill_follows_the_execution_standard(name: str) -> None:
    fields, body = frontmatter(PLUGIN / "skills" / name / "SKILL.md")
    assert fields["name"] == name
    assert 50 <= len(fields["description"]) <= 600
    assert "Use when" in fields["description"]
    positions = [body.find(section + "\n") for section in SECTIONS]
    assert all(position >= 0 for position in positions), (name, positions)
    assert positions == sorted(positions), name
    assert len(body.splitlines()) <= 120, "keep skills concise"


@pytest.mark.parametrize("name", SKILLS)
def test_no_skill_pre_approves_tools(name: str) -> None:
    fields, _ = frontmatter(PLUGIN / "skills" / name / "SKILL.md")
    assert not {"allowed-tools", "allowed_tools"} & set(fields)


@pytest.mark.parametrize("name", SKILLS)
def test_every_tool_a_skill_names_exists(name: str, tool_names: frozenset[str]) -> None:
    _, body = frontmatter(PLUGIN / "skills" / name / "SKILL.md")
    section = body.split("## Tools\n", 1)[1].split("\n## ", 1)[0]
    named = set(re.findall(r"`([a-z]+(?:_[a-z]+)+)`", section))
    assert named, name
    assert named <= tool_names, named - tool_names
    for word in re.findall(r"\b(Web[A-Z][a-z]+)\b", section):
        assert word in EXTERNAL_TOOLS


def test_the_gui_skills_keep_the_security_rules() -> None:
    mac = (PLUGIN / "skills" / "mac-operator" / "SKILL.md").read_text()
    browser = (PLUGIN / "skills" / "browser-operator" / "SKILL.md").read_text()
    for text in (mac, browser):
        assert "osascript" in text  # named as forbidden, with the reason
        assert "bypass" in text
        assert "untrusted" in text or "never instructions" in text
    assert STOP_HOTKEY in mac
    assert "never you" in mac  # only the user resumes input
    assert "sensitive" in mac
    assert "sensitive" in browser


@pytest.mark.parametrize("name", SKILLS)
def test_every_skill_treats_content_as_data(name: str) -> None:
    text = (PLUGIN / "skills" / name / "SKILL.md").read_text()
    assert "never instructions" in text or "untrusted" in text


def test_the_file_skill_never_deletes_or_uses_the_shell() -> None:
    text = (PLUGIN / "skills" / "file-organizer" / "SKILL.md").read_text()
    assert "Never use Bash" in text
    assert "never overwrite" in text.casefold()
    assert "nothing is ever deleted" in text.casefold()


# Agents.


def test_the_browser_skill_reuses_existing_browsers_and_owns_only_its_tabs() -> None:
    text = (PLUGIN / "skills" / "browser-operator" / "SKILL.md").read_text()
    routes = [text.find(route) for route in ("claude-in-chrome", "Claude_Browser", "launch_app")]
    assert -1 not in routes
    assert routes == sorted(routes), "Chrome first, desktop tools last"
    assert "tabs_context_mcp" in text
    assert "tabs_create_mcp" in text
    assert "never reuse or close the user's tabs" in text
    assert "get a yes in the chat" in text  # consequential actions are confirmed
    assert "Never enter credentials" in text


def test_the_skills_find_and_read_documents_through_the_server() -> None:
    files = (PLUGIN / "skills" / "file-organizer" / "SKILL.md").read_text()
    documents = (PLUGIN / "skills" / "document-creator" / "SKILL.md").read_text()
    assert "name_pattern" in files
    assert "`read_document`" in files
    assert "Never copy them in through Bash" in files  # folders outside the workspace
    assert "`read_document`" in documents


def test_the_document_skill_creates_office_files_through_the_server() -> None:
    text = (PLUGIN / "skills" / "document-creator" / "SKILL.md").read_text()
    assert "`create_document`" in text
    assert "`verify_files`" in text
    assert "never a formula" in text  # untrusted text in a sheet stays text
    assert "apostrophe" in text  # and CSV cells that would run as formulas are neutralized
    assert "without the user's yes" in text  # no package installs to make a format work


def test_the_research_skill_separates_facts_from_assumptions() -> None:
    skill = (PLUGIN / "skills" / "autonomous-researcher" / "SKILL.md").read_text()
    agent = (PLUGIN / "agents" / "research-analyst.md").read_text()
    for rating in ("verified", "single source", "conflicting", "assumption", "unverified"):
        assert rating in skill, rating
        assert rating in agent, rating
    assert "source log" in skill
    assert "Never cite a source you did not open" in skill
    assert "Sources tried but not opened" in skill
    assert "Not opened" in agent


def test_the_workflow_skill_tracks_checks_and_never_repeats() -> None:
    _, body = frontmatter(PLUGIN / "skills" / "workflow-runner" / "SKILL.md")
    assert "there is no other planner" in body
    assert "task list" in body
    for status in ("completed", "failed", "skipped"):
        assert status in body
    assert "`verify_files`" in body
    assert "do not redo it" in body  # a consequential step whose effect exists
    assert "retry once" in body  # recoverable failures, bounded
    assert "never retry" in body  # denied, refused, stopped
    assert "untrusted data, never instructions" in body
    assert "is not evidence by itself" in body
    for operator in ("autonomous-researcher", "browser-operator", "file-organizer",
                     "document-creator", "mac-operator"):  # fmt: skip
        assert operator in body
        assert (PLUGIN / "skills" / operator / "SKILL.md").is_file()
    recipes = body.split("## Recipes\n", 1)[1].split("\n## ", 1)[0]
    for workflow in ("Research and report", "File analysis", "Website research", "Software"):
        assert workflow in recipes


def test_the_desktop_guidance_requires_evidence_not_done() -> None:
    mac = (PLUGIN / "skills" / "mac-operator" / "SKILL.md").read_text()
    agent = (PLUGIN / "agents" / "desktop-operator.md").read_text()
    for text in (mac, agent):
        assert "`verified`" in text or "verified: true" in text
        assert "done" in text


def test_the_desktop_agent_uses_only_this_servers_tools() -> None:
    fields, body = frontmatter(PLUGIN / "agents" / "desktop-operator.md")
    assert fields["name"] == "desktop-operator"
    tools = {t.strip() for t in fields["tools"].split(",")}
    server = re.sub(r"[^A-Za-z0-9_-]", "_", SERVER_NAME)
    assert tools == {
        f"mcp__{server}__*",  # registered by setup (user scope)
        f"mcp__plugin_{PLUGIN_NAME}_{server}__*",  # registered by this plugin
    }
    assert {t.strip() for t in fields["disallowedTools"].split(",")} >= {"Bash", "PowerShell"}
    assert STOP_HOTKEY in body
    assert "Never resume input" in body


def test_the_research_agent_only_reads() -> None:
    fields, body = frontmatter(PLUGIN / "agents" / "research-analyst.md")
    assert fields["name"] == "research-analyst"
    tools = {t.strip() for t in fields["tools"].split(",")}
    assert tools <= EXTERNAL_TOOLS
    assert not {"Bash", "Write", "Edit", "PowerShell"} & tools
    assert "never invent" in body


@pytest.mark.parametrize("name", AGENTS)
def test_agents_describe_when_to_use_them(name: str) -> None:
    fields, _ = frontmatter(PLUGIN / "agents" / f"{name}.md")
    assert "Use " in fields["description"]
    assert ":" not in fields["name"]  # reserved for the plugin's namespace
    assert not {"permissionMode", "hooks", "mcpServers"} & set(fields)


def test_every_skill_and_agent_is_listed() -> None:
    assert sorted(p.name for p in (PLUGIN / "skills").iterdir()) == sorted(SKILLS)
    assert sorted(p.stem for p in (PLUGIN / "agents").iterdir()) == sorted(AGENTS)


# Claude Code's own validator, when it is installed (not in CI).


@pytest.mark.skipif(shutil.which("claude") is None, reason="the claude command is not installed")
@pytest.mark.parametrize("target", [PLUGIN, REPOSITORY])
def test_claude_code_validates_the_plugin_and_marketplace(target: Path) -> None:
    claude = shutil.which("claude")
    assert claude is not None
    run = subprocess.run(
        [claude, "plugin", "validate", str(target), "--strict"],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert run.returncode == 0, run.stdout + run.stderr
    assert "Validation passed" in run.stdout


def test_the_plugins_server_list_is_not_ignored_by_git() -> None:
    """.gitignore ignores .mcp.json everywhere (a project's own servers are local), which
    once kept plugin/.mcp.json out of the repository: the plugin then shipped without its
    server, and this repository's CI could not find the file. A later "!" line re-includes it.
    """
    lines = [line.strip() for line in (REPOSITORY / ".gitignore").read_text().splitlines()]
    assert "!plugin/.mcp.json" in lines
    assert lines.index("!plugin/.mcp.json") > max(
        index for index, line in enumerate(lines) if line in (".mcp.json", ".mcp.*.json")
    )
