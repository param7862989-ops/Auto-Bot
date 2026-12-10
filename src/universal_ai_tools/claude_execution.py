"""What Claude Code runs or permits because of a file in the workspace, for the file tools.

``policy.is_claude_configuration`` refuses changes to Claude Code's configuration by name:
plugin manifests, hook lists, MCP and LSP server lists, a project's ``.claude`` settings.
Those files also point at other files, and some files say what Claude Code may do. This
module finds both, so the workspace's file tools (``write_file``, ``edit_file``,
``move_path``, ``create_directory``) refuse to change them. Reading stays allowed.

**Files a command runs.** For the target and every folder above it in the workspace, the
configuration Claude Code reads there is parsed:

* a plugin's manifest (``.claude-plugin/plugin.json``) and the files its ``hooks``,
  ``mcpServers``, ``lspServers``, and ``experimental.monitors`` fields name;
* ``hooks/hooks.json`` (with its JavaScript hook ``modules``), ``.mcp.json``, ``.lsp.json``,
  and ``monitors/monitors.json``;
* a project's ``.claude/settings.json`` and ``.claude/settings.local.json``.

Every string under a ``command``, ``args``, ``env``, ``cwd``, or ``modules`` key is split
into words, ``${CLAUDE_PLUGIN_ROOT}`` and ``${CLAUDE_PROJECT_DIR}`` are filled in, and each
word that names a path in the workspace (relative words against the folder and each folder
above it, since a hook runs in the project folder) is protected: that path, everything
under it, and everything in the folder of a named file (a script imports and sources files
beside it), unless that folder is the configuration's own folder or above it. The files
that name other configuration are protected too, and so is a plugin's ``bin/`` (on the
Bash tool's PATH while the plugin is enabled). A configuration that cannot be read or
parsed refuses every change under its folder.

**What a skill, agent, or command may do.** These are Markdown files with YAML frontmatter
(``skills/<name>/SKILL.md``, ``agents/*.md``, ``commands/*.md``, in a plugin or a project's
``.claude``). Their instructions stay editable, but a change to a frontmatter key in
``SENSITIVE_KEYS`` is refused, and so is a new file that sets one. For skills and commands
the shell commands they run when loaded (``!`command``` and ````!`` blocks) are refused
the same way. Frontmatter the parser cannot read with certainty (anchors used by a
sensitive key, merge keys, flow mappings, unclosed) may not change at all.

What this does not model: programs found on PATH or through an interpreter's own search
path (``python -c`` imports from the working folder; ``node .`` runs a package's ``main``);
a command naming a whole folder (``.``, the project); and plugin features whose effect is
not documented (``workflows``, a plugin-root ``settings.json``). Hooks that must not be
changed from inside the workspace should run programs installed outside it, as Universal
AI Tools' own guard does.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import unicodedata
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from typing import Literal

Kind = Literal["skill", "agent", "command"]

SENSITIVE_KEYS: dict[Kind, frozenset[str]] = {
    # Subagents: which tools it has, its permission mode, servers and hooks while it runs.
    # Claude Code ignores the last three for plugin agents but not for a project's.
    "agent": frozenset({"tools", "disallowedtools", "permissionmode", "mcpservers", "hooks"}),
    # Skills and commands (same frontmatter): tools allowed without asking, removed tools,
    # hooks, the subagent it forks into, the shell for its commands, and whether Claude may
    # load it by itself.
    "skill": frozenset(
        {
            "allowed-tools",
            "disallowed-tools",
            "hooks",
            "context",
            "agent",
            "shell",
            "disable-model-invocation",
        }
    ),
}
SENSITIVE_KEYS["command"] = SENSITIVE_KEYS["skill"]

# Configuration files Claude Code reads in a folder, relative to it.
MANIFEST = (".claude-plugin", "plugin.json")
FOLDER_CONFIGURATION = (
    ("hooks", "hooks.json"),
    (".mcp.json",),
    (".lsp.json",),
    ("monitors", "monitors.json"),
    (".claude", "settings.json"),
    (".claude", "settings.local.json"),
)
MANIFEST_CONFIGURATION_FIELDS = ("hooks", "mcpServers", "lspServers")
COMMAND_KEYS = frozenset({"command", "args", "env", "cwd", "modules"})
PLUGIN_MARKERS = ((".claude-plugin",), ("skills",), ("agents",), ("hooks", "hooks.json"))
MAX_CONFIGURATION_BYTES = 1024 * 1024
_PLUGIN_ROOT = re.compile(r"\$\{CLAUDE_PLUGIN_ROOT\}|\$CLAUDE_PLUGIN_ROOT\b")
_PROJECT_DIR = re.compile(r"\$\{CLAUDE_PROJECT_DIR\}|\$CLAUDE_PROJECT_DIR\b")


class UnclearConfiguration(Exception):
    """A configuration file exists but cannot be read or parsed with certainty."""


def fold(part: str) -> str:
    """A path component as APFS compares it: case-insensitive, NFD-normalized."""
    return unicodedata.normalize("NFD", part).casefold()


def folded(parts: Sequence[str]) -> tuple[str, ...]:
    return tuple(fold(part) for part in parts)


# Definitions: skills, agents, commands.


def definition_kind(parts: Sequence[str]) -> Kind | None:
    """Whether a workspace path is where Claude Code looks for a skill, agent, or command."""
    names = folded(parts)
    if len(names) < 2 or not names[-1].endswith(".md"):
        return None
    if names[-1] == "skill.md" and "skills" in names[:-2]:
        return "skill"
    if "agents" in names[:-1]:
        return "agent"
    if "commands" in names[:-1]:
        return "command"
    return None


_KEY_LINE = re.compile(r"""^(["']?)([A-Za-z0-9_.-]+)\1[ \t]*:(?:[ \t]|$)(.*)$""")
_ALIAS = re.compile(r"(?:^|[\s\[,{])\*[^\s,\]}]+")
_INLINE_COMMAND = re.compile(r"!`[^`\n]*`")


@dataclass(frozen=True)
class Frontmatter:
    """The sensitive keys' text, and whether the frontmatter could be read with certainty."""

    text: str
    blocks: tuple[tuple[str, str], ...]
    clear: bool


def _normalize(data: bytes) -> str:
    text = data.decode("utf-8", "replace").removeprefix("﻿")
    return text.replace("\r\n", "\n").replace("\r", "\n")


def parse_frontmatter(data: bytes, kind: Kind) -> Frontmatter:
    """The blocks of ``SENSITIVE_KEYS[kind]`` in the YAML frontmatter of ``data``."""
    lines = _normalize(data).split("\n")
    if not lines or lines[0].rstrip() != "---":
        return Frontmatter("", (), True)
    try:
        end = next(i for i in range(1, len(lines)) if lines[i].rstrip() in ("---", "..."))
    except StopIteration:
        # Not closed: Claude Code may read none of it, or more; it cannot change.
        return Frontmatter("\n".join(lines), (), False)
    body = lines[1:end]
    keys = SENSITIVE_KEYS[kind]
    blocks: list[tuple[str, str]] = []
    clear = True
    current: list[str] | None = None
    current_key = ""

    def finish() -> None:
        if current is not None:
            blocks.append((current_key, "\n".join(line.rstrip() for line in current)))

    for line in body:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        match = _KEY_LINE.match(line)
        if match:
            finish()
            current_key = match.group(2).casefold()
            current = [line] if current_key in keys else None
            continue
        if (line[0] in " \t" or line.startswith("- ")) and current_key:
            # The value of the key above. Before any key, an indented line would make the
            # whole frontmatter an indented mapping or a list, which cannot hide here.
            if current is not None:
                current.append(line)
            continue
        clear = False  # a flow mapping, a merge key, or anything else
    finish()
    if any(_ALIAS.search(text) for _, text in blocks):
        clear = False  # its value is defined elsewhere in the frontmatter
    return Frontmatter("\n".join(body), tuple(sorted(blocks)), clear)


def _commands_run_when_loaded(data: bytes) -> list[str]:
    """``!`command``` and ````!`` blocks, which a skill or command runs when loaded."""
    text = _normalize(data)
    found = _INLINE_COMMAND.findall(text)
    lines = text.split("\n")
    index = 0
    while index < len(lines):
        if lines[index].lstrip().startswith("```!"):
            start = index
            index += 1
            while index < len(lines) and not lines[index].lstrip().startswith("```"):
                index += 1
            found.append("\n".join(lines[start : index + 1]))
        index += 1
    return sorted(found)


def definition_refusal(kind: Kind, old: bytes | None, new: bytes) -> str | None:
    """Why changing a definition from ``old`` (None: it is new) to ``new`` is refused."""
    after = parse_frontmatter(new, kind)
    if old is None:
        if not after.clear:
            return f"a new {kind} definition must have frontmatter that can be read with certainty"
        if after.blocks:
            names = ", ".join(sorted({key for key, _ in after.blocks}))
            return (
                f"a new {kind} definition may not set {names}, which change what Claude Code "
                "permits or runs; add those yourself"
            )
        if kind != "agent" and _commands_run_when_loaded(new):
            return f"a new {kind} may not run shell commands when it loads (!`...`)"
        return None
    before = parse_frontmatter(old, kind)
    if not (before.clear and after.clear):
        if before.text != after.text:
            return f"this {kind}'s frontmatter cannot be read with certainty, so it may not change"
    elif before.blocks != after.blocks:
        changed = sorted(
            {key for key, _ in before.blocks} ^ {key for key, _ in after.blocks}
            | {key for key, text in before.blocks if (key, text) not in after.blocks}
        )
        return (
            f"changing {', '.join(changed)} in a {kind} definition changes what Claude Code "
            "permits or runs; change that yourself"
        )
    if kind != "agent" and _commands_run_when_loaded(old) != _commands_run_when_loaded(new):
        return (
            f"changing the shell commands a {kind} runs when it loads (!`...`) is not allowed; "
            "change them yourself"
        )
    return None


# Files that configured commands run.

Reader = Callable[[tuple[str, ...], tuple[str, ...]], bytes | None]
"""Reads the configuration file ``relative`` in the workspace folder ``folder``: its bytes,
None if it does not exist, or raises ``UnclearConfiguration`` if it exists but cannot be
read safely (a link on the way, a hard link, not a regular file)."""
Exists = Callable[[tuple[str, ...]], bool]


@dataclass
class _Protected:
    exact: set[tuple[str, ...]] = field(default_factory=set)
    """Folded paths protected with everything under them."""
    why: dict[tuple[str, ...], str] = field(default_factory=dict)


def _strings(value: object, *, under_command: bool = False) -> Iterator[str]:
    """Every string under a key in ``COMMAND_KEYS``, at any depth."""
    if isinstance(value, str):
        if under_command:
            yield value
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item, under_command=under_command)
    elif isinstance(value, dict):
        for key, item in value.items():
            yield from _strings(
                item, under_command=under_command or (isinstance(key, str) and key in COMMAND_KEYS)
            )


def _words(text: str) -> list[str]:
    try:
        words = shlex.split(text, posix=True)
    except ValueError:
        words = text.split()
    pieces: list[str] = []
    for word in words:
        for piece in re.split(r"[=:,;]", word):
            piece = piece.strip("\"'()")
            if piece and "://" not in word and not piece.startswith("-"):
                pieces.append(piece)
    return pieces


def _parse(data: bytes, where: str) -> object:
    if len(data) > MAX_CONFIGURATION_BYTES:
        raise UnclearConfiguration(f"{where} is too large to check")
    try:
        return json.loads(data.decode("utf-8-sig"))
    except (UnicodeDecodeError, ValueError):
        raise UnclearConfiguration(f"{where} is not valid JSON") from None


class ExecutionFiles:
    """The workspace files Claude Code runs because configuration names them.

    ``root`` is the workspace's real path; ``read`` and ``exists`` look at workspace files
    by their parts, safely (no links followed).
    """

    def __init__(self, root: str, read: Reader, exists: Exists) -> None:
        self._root = os.path.normpath(root)
        self._read = read
        self._exists = exists
        self._folders: dict[tuple[str, ...], _Protected | str] = {}

    def refusal(self, parts: Sequence[str]) -> str | None:
        """Why changing (creating, editing, moving) the path ``parts`` is refused, if it is."""
        target = folded(parts)
        # The folders above the target: the target itself, if a folder, holds nothing yet
        # that names it (a moved folder's entries are checked one by one).
        for depth in range(len(parts) - 1, -1, -1):
            folder = tuple(parts[:depth])
            protected = self._folder(folder)
            if isinstance(protected, str):
                return protected
            # The most specific match first, so the reason given is always the same.
            for path in sorted(protected.exact, key=len, reverse=True):
                if target[: len(path)] == path:
                    return protected.why[path]
        return None

    def _folder(self, folder: tuple[str, ...]) -> _Protected | str:
        """What the configuration in ``folder`` protects, or why it is unclear."""
        if folder not in self._folders:
            try:
                self._folders[folder] = self._scan(folder)
            except UnclearConfiguration as exc:
                place = "/".join(folder) or "the workspace root"
                self._folders[folder] = (
                    f"Claude Code configuration in '{place}' cannot be checked ({exc}), so "
                    "the files it runs are unknown; nothing under it may change"
                )
        return self._folders[folder]

    def _scan(self, folder: tuple[str, ...]) -> _Protected:
        protected = _Protected()
        documents: list[tuple[tuple[str, ...], object]] = []
        manifest_parts = (*folder, *MANIFEST)
        manifest = self._read(folder, MANIFEST)
        is_plugin = manifest is not None or any(
            self._exists((*folder, *marker)) for marker in PLUGIN_MARKERS
        )
        if manifest is not None:
            parsed = _parse(manifest, "/".join(manifest_parts))
            documents.append((manifest_parts, parsed))
            for path in self._manifest_paths(parsed):
                parts = self._inside(folder, path)
                if parts is None:
                    continue
                self._protect(protected, parts, "it is configuration a plugin manifest names")
                data = (
                    self._read(folder, parts[len(folder) :])
                    if parts[: len(folder)] == folder
                    else None
                )
                if data is not None and not path.endswith((".mcpb", ".dxt")):
                    documents.append((parts, _parse(data, "/".join(parts))))
        for relative in FOLDER_CONFIGURATION:
            parts = (*folder, *relative)
            data = self._read(folder, relative)
            if data is not None:
                documents.append((parts, _parse(data, "/".join(parts))))
        if is_plugin:
            self._protect(
                protected,
                (*folder, "bin"),
                "a plugin's bin folder is on the PATH of Claude Code's shell",
            )
            self._protect(
                protected,
                (*folder, "monitors", "monitors.json"),
                "a plugin's monitors run shell commands with your rights",
            )
        for where, document in documents:
            for text in _strings(document):
                for parts in self._references(folder, text):
                    self._protect_reference(protected, folder, parts, "/".join(where))
        return protected

    def _manifest_paths(self, manifest: object) -> Iterable[str]:
        if not isinstance(manifest, dict):
            return []
        values = [manifest.get(name) for name in MANIFEST_CONFIGURATION_FIELDS]
        experimental = manifest.get("experimental")
        if isinstance(experimental, dict):
            values.append(experimental.get("monitors"))
        found: list[str] = []
        for value in values:
            items = value if isinstance(value, list) else [value]
            found += [item for item in items if isinstance(item, str) and "://" not in item]
        return found

    def _inside(self, folder: tuple[str, ...], path: str) -> tuple[str, ...] | None:
        """``path`` (relative to ``folder``, or absolute) as workspace parts, if inside."""
        full = path if os.path.isabs(path) else os.path.join(self._root, *folder, path)
        full = os.path.normpath(os.path.expanduser(full))
        relative = os.path.relpath(full, self._root)
        if relative == "." or relative.startswith(".."):
            return None
        return tuple(relative.split(os.sep))

    def _references(self, folder: tuple[str, ...], text: str) -> Iterator[tuple[str, ...]]:
        """The workspace paths a command string may name."""
        plugin_root = os.path.join(self._root, *folder)
        expanded = _PLUGIN_ROOT.sub(plugin_root.replace("\\", "\\\\"), text)
        # The project folder is where Claude Code runs: this folder or one above it.
        bases = [tuple(folder[:depth]) for depth in range(len(folder), -1, -1)]
        variants = [
            _PROJECT_DIR.sub(os.path.join(self._root, *base).replace("\\", "\\\\"), expanded)
            for base in bases
        ]
        for variant in dict.fromkeys(variants):
            for word in _words(variant):
                if os.path.isabs(word) or word.startswith("~"):
                    candidates = [self._inside((), word)]
                else:
                    candidates = [self._inside(base, word) for base in bases]
                for parts in candidates:
                    if parts is not None:
                        yield parts

    def _protect_reference(
        self, protected: _Protected, folder: tuple[str, ...], parts: tuple[str, ...], where: str
    ) -> None:
        names = folded(parts)
        if names == folded(folder)[: len(names)]:
            return  # names this folder or one above it: too broad to be a program
        why = f"'{where}' runs it"
        self._protect(protected, parts, why)
        directory = parts[:-1]
        if len(directory) > len(folder) and folded(directory)[: len(folder)] == folded(folder):
            self._protect(protected, directory, f"a program in this folder is run by '{where}'")

    @staticmethod
    def _protect(protected: _Protected, parts: tuple[str, ...], why: str) -> None:
        key = folded(parts)
        if key not in protected.exact:
            protected.exact.add(key)
            protected.why[key] = why


__all__ = [
    "SENSITIVE_KEYS",
    "ExecutionFiles",
    "Frontmatter",
    "UnclearConfiguration",
    "definition_kind",
    "definition_refusal",
    "parse_frontmatter",
]
