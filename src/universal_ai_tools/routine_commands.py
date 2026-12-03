"""Is a shell command a routine, read-only check? For the guard's ``commands = "routine"``.

With ``[guard] commands = "routine"`` the guard still asks before every command, except one
that this module recognizes as a routine check: inspecting files and folders, searching
text, Git inspection, Python and tool versions, and the ruff linter and format check. The
guard leaves such a command to Claude Code's own permission rules, so it can run without a
prompt; everything else is asked, whatever Claude Code's mode (auto mode included).

The test is an allowlist and fails closed. ``why_not_routine`` returns ``None`` only when
every part of the command is understood:

* **Shell syntax.** Only words, quotes, and the operators ``&&``, ``||``, ``;``, ``|``.
  Redirection (``>``, ``<``), substitution (``$``, backticks), globs, braces, parentheses,
  backgrounding, comments, history, escapes outside quotes, and multi-line commands are not
  routine: they write files, run code the text does not show, or expand to words the guard
  cannot see. (Claude Code runs commands in the user's shell, zsh on macOS, so zsh's
  ``=cmd`` expansion and ``^`` globbing are refused too.)
* **Programs.** Each simple command starts with ``cd``, ``pwd``, ``echo``, or a program in
  ``PROGRAMS``, with arguments that program's rule accepts (no ``find -exec``/``-delete``,
  no ``sed -i`` or ``sed`` scripts other than line printing, no ``sort -o``, no ``git``
  subcommand that changes anything, no ``ruff --fix`` or output files, ...). No environment
  assignments and no wrappers (``env``, ``sudo``, ``xargs``) are accepted.
* **What the shell runs.** The guard's process is not the shell that runs the command.
  Claude Code's Bash tool runs commands in a shell started from a *snapshot* of your shell
  (``~/.claude/shell-snapshots``): its ``PATH``, aliases, and functions. Claude Code itself
  defines functions there: ``grep`` runs ugrep and ``find`` runs bfs, both built into the
  Claude Code program. So ``Shell`` reads every snapshot, and a bare program name is
  routine only if, under every ``PATH`` the shell may use (the snapshots' and this
  process's), each file it can run is trusted. A name the snapshot defines as an alias, or
  as a function other than Claude Code's known ``grep``/``find``/``rg`` wrappers, is not
  routine; for those wrappers, every program they start is checked too. The environment
  files Claude Code sources before each command (``$CLAUDE_ENV_FILE`` and the session's
  files hooks write, ``_session_environment``) are read too. If a snapshot or such a file
  cannot be read or does more than ``export NAME=value``, what the shell runs is unknown and
  nothing is routine.
* **The program file.** A path is resolved against the working directory (following
  ``cd``). Each file must be owned by root and not writable by you (``/bin``,
  ``/usr/bin``), or be a compiled Mach-O program: Claude Code's Write tool can overwrite a
  script that keeps its execute permission, but it writes text, not a Mach-O file (and the
  guard asks before any change to an executable file).
* **Credentials.** An argument naming a credential-looking file or folder (``.env``,
  ``.ssh``, Claude Code's ``.credentials.json``, ...) is not routine, matching the guard's
  question for reads of those.
* **Configuration that runs programs.** Git's configuration can make ``git status`` or
  ``git diff`` run programs (``core.fsmonitor``, ``diff.external``, textconv and clean
  filters), so Git is routine only in a repository whose ``.git/config`` holds nothing but
  known plain keys (``GIT_CONFIG_KEYS``), with no ``include`` in your own Git
  configuration. ``rg`` is not routine when ``RIPGREP_CONFIG_PATH`` names a file of
  options. ``ruff check`` is routine only with ``--no-fix`` or ``--diff``: a ruff
  configuration file may turn fixing on.

Deliberately not routine: ``pytest``, ``mypy`` (it imports plugins named in
``pyproject.toml``), ``python`` other than ``--version``, ``uv`` other than ``--version``
(``uv pip`` and ``uv run`` start the environment's Python, and ``uv run`` installs), anything
that installs, deletes, moves, writes, or uses the network. Those run code or have effects
the command text does not show.

Limits. The snapshots, your shell startup files, and Claude Code's settings are trusted:
the guard refuses changes to all of them. A hook that writes a session environment file
after this check but before the command runs is not seen. A routine command still reads
files with your rights. A program replaced between this check and the command by another
process is not detected (see docs/architecture.md, "The routine check's race"). This
module only decides when not to ask; the GUI check (``gui_commands``) runs first and still
asks.
"""

from __future__ import annotations

import os
import re
import shlex
import shutil
import stat
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from universal_ai_tools.policy import SENSITIVE_DIRECTORY_NAMES, is_sensitive_file_name

MAX_COMMAND_CHARS = 4000
OPERATORS = frozenset({"&&", "||", ";", "|"})
SYSTEM_DIRECTORIES = ("/bin/", "/usr/bin/", "/sbin/", "/usr/sbin/")

# Characters with meaning to the shell outside quotes, beyond the operators above.
_UNQUOTED_FORBIDDEN = frozenset("><(){}*?[]#!^\\`$&")
_DOUBLE_QUOTED_FORBIDDEN = frozenset("`$!")
_MACH_O_MAGIC = frozenset(
    {
        b"\xcf\xfa\xed\xfe",  # 64-bit
        b"\xce\xfa\xed\xfe",  # 32-bit
        b"\xca\xfe\xba\xbe",  # universal
        b"\xca\xfe\xba\xbf",  # universal, 64-bit offsets
    }
)
_SED_PRINT = re.compile(r"[0-9]+(,[0-9]+)?p(;[0-9]+(,[0-9]+)?p)*;?")
BUILTINS = frozenset({"cd", "pwd", "echo"})

Rule = Callable[[Sequence[str]], "str | None"]

MAX_SNAPSHOTS = 200
MAX_SNAPSHOT_BYTES = 1024 * 1024
# Claude Code's own wrappers in the shell snapshot: the function, and the tool it runs.
CLAUDE_WRAPPERS = {"grep": "ugrep", "find": "bfs", "rg": "rg"}
# Anywhere in a snapshot, at any indentation (Claude Code defines rg inside an if block).
_EXPORT = re.compile(r"^[ \t]*export[ \t]+([A-Za-z_][A-Za-z0-9_]*)=(.*)$", re.MULTILINE)
_DECLARED = re.compile(
    r"^[ \t]*(?:typeset|declare|local|readonly)[ \t]+(?:-[a-zA-Z]+[ \t]+)*-[a-zA-Z]*x[a-zA-Z]*"
    r"[ \t]+([A-Za-z_][A-Za-z0-9_]*)",
    re.MULTILINE,
)
_OTHER_PATH = re.compile(
    r"^[ \t]*(?:(?:typeset|declare)[ \t][^\n]*)?\b(?:PATH=|path=|path\+=|PATH\+=)", re.MULTILINE
)
_ALIAS = re.compile(
    r"^[ \t]*alias[ \t]+((?:-[a-zA-Z]+[ \t]+)*)(?:--[ \t]+)?([^=\s]+)=", re.MULTILINE
)
_HASHED = re.compile(r"^[ \t]*hash[ \t]+(?:-[a-zA-Z]+[ \t]+)*([^=\s]+)=", re.MULTILINE)
_FUNCTIONS = (
    re.compile(r"^[ \t]*function[ \t]+([^\s(){};]+)", re.MULTILINE),
    re.compile(r"^[ \t]*([^\s(){};=]+)[ \t]*\([ \t]*\)", re.MULTILINE),
)


@dataclass(frozen=True)
class Shell:
    """What Claude Code's shell knows that the guard's process does not (module docstring)."""

    paths: tuple[str, ...] = ()
    """Every ``PATH`` the shell may use."""
    functions: frozenset[str] = frozenset()
    """Names defined as functions anywhere in a snapshot."""
    aliases: frozenset[str] = frozenset()
    """Names with a command alias, or a ``hash`` entry that fixes their program."""
    global_aliases: frozenset[str] = frozenset()
    """zsh global aliases (``alias -g``), expanded anywhere in a command."""
    suffix_aliases: frozenset[str] = frozenset()
    exported: frozenset[str] = frozenset()
    """Names of the variables the snapshots export."""
    text: str = ""
    """The snapshots, for finding the programs Claude Code's wrappers start."""
    problem: str | None = None
    """Why the shell is unknown; then no bare program name is routine."""


def load_shell(
    snapshots: Path, environ: Mapping[str, str] | None = None, *, session: str | None = None
) -> Shell:
    """The shell Claude Code runs commands in: its snapshots in ``snapshots``, then the
    session environment files it sources before each command (``_session_environment``)."""
    environ = os.environ if environ is None else environ
    shell = _load_snapshots(snapshots, environ)
    if shell.problem:
        return shell
    return _session_environment(shell, snapshots.parent, environ, session)


def _load_snapshots(snapshots: Path, environ: Mapping[str, str]) -> Shell:
    paths = [environ.get("PATH", os.defpath)]

    def unknown(problem: str) -> Shell:
        return Shell(paths=tuple(paths), problem=problem)

    try:
        files = [entry for entry in snapshots.iterdir() if entry.suffix == ".sh"]
    except OSError:
        return unknown("Claude Code's shell snapshot cannot be read")
    if not files:
        return unknown("Claude Code's shell snapshot cannot be read")
    if len(files) > MAX_SNAPSHOTS:
        return unknown("there are too many shell snapshots to read")
    texts: list[str] = []
    for snapshot in files:
        try:
            if snapshot.stat().st_size > MAX_SNAPSHOT_BYTES:
                return unknown(f"the snapshot {snapshot.name} is large")
            texts.append(snapshot.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError):
            return unknown("Claude Code's shell snapshot cannot be read")
    functions: set[str] = set()
    aliases: set[str] = set()
    global_aliases: set[str] = set()
    suffix_aliases: set[str] = set()
    exported: set[str] = set()
    for text in texts:
        for match in _EXPORT.finditer(text):
            exported.add(match.group(1))
            if match.group(1) != "PATH":
                continue
            try:
                value = shlex.split(match.group(2))
            except ValueError:
                return unknown("a snapshot's PATH is unclear")
            if len(value) != 1:
                return unknown("a snapshot's PATH is unclear")
            paths.append(value[0])
        exported.update(match.group(1) for match in _DECLARED.finditer(text))
        if _OTHER_PATH.search(text) or "PATH" in {
            match.group(1) for match in _DECLARED.finditer(text)
        }:
            return unknown("a snapshot sets PATH in a way the guard does not read")
        for match in _ALIAS.finditer(text):
            flags = match.group(1)
            target = global_aliases if "g" in flags else suffix_aliases if "s" in flags else aliases
            target.add(match.group(2))
        aliases.update(match.group(1) for match in _HASHED.finditer(text))
        for pattern in _FUNCTIONS:
            functions.update(match.group(1) for match in pattern.finditer(text))
    # bash defines a function for each BASH_FUNC_<name>%% variable it inherits.
    functions.update(
        name[len("BASH_FUNC_") :].removesuffix("%%")
        for name in environ
        if name.startswith("BASH_FUNC_")
    )
    return Shell(
        paths=tuple(dict.fromkeys(paths)),
        functions=frozenset(functions),
        aliases=frozenset(aliases),
        global_aliases=frozenset(global_aliases),
        suffix_aliases=frozenset(suffix_aliases),
        exported=frozenset(exported),
        text="\n".join(texts),
    )


# Variables that change how the shell parses commands or where it loads code from.
SHELL_CONTROL_VARIABLES = frozenset(
    {
        "IFS",
        "FPATH",
        "fpath",
        "BASH_ENV",
        "ENV",
        "ZDOTDIR",
        "SHELLOPTS",
        "BASHOPTS",
        "PROMPT_COMMAND",
        "CLAUDE_ENV_FILE",
    }
)
_ENV_EXPORT = re.compile(r"export[ \t]+([A-Za-z_][A-Za-z0-9_]*)=(.*)")
_ENV_REFERENCES = ("${PATH}", "$PATH", "${HOME}", "$HOME")
_SESSION_ID = re.compile(r"[A-Za-z0-9_-]+")


def _session_environment(
    shell: Shell, claude: Path, environ: Mapping[str, str], session: str | None
) -> Shell:
    """``shell`` with the environment files Claude Code sources before each command.

    Claude Code sources ``$CLAUDE_ENV_FILE`` (if it is set when Claude Code starts) and the
    files hooks write for a session (SessionStart, CwdChanged, and FileChanged hooks write
    to ``~/.claude/session-env/<session>/``) in the command's shell, before the command, so
    they can change PATH or define functions and aliases. Only lines of the form
    ``export NAME=value`` are understood, with ``$PATH`` and ``$HOME`` as the only
    expansions; anything else makes the shell unknown, and then nothing is routine.
    """
    files: list[Path] = []
    configured = environ.get("CLAUDE_ENV_FILE")
    if configured:
        files.append(Path(configured))
    folder = claude / "session-env"
    if session is not None and _SESSION_ID.fullmatch(session):
        folders = [folder / session]
    else:
        # Which session the command belongs to is unknown: every session's files count.
        try:
            folders = [entry for entry in folder.iterdir() if entry.is_dir()]
        except FileNotFoundError:
            folders = []
        except OSError:
            return Shell(
                paths=shell.paths, problem="Claude Code's session environment cannot be read"
            )
    for each in folders:
        try:
            files += [entry for entry in each.iterdir() if entry.name != ".DS_Store"]
        except FileNotFoundError:
            continue
        except OSError:
            return Shell(
                paths=shell.paths, problem="Claude Code's session environment cannot be read"
            )
    if len(files) > MAX_SNAPSHOTS:
        return Shell(paths=shell.paths, problem="there are too many session environment files")
    paths = list(shell.paths)
    exported = set(shell.exported)
    home = environ.get("HOME", str(Path.home()))
    for file in files:
        try:
            if not file.exists():
                continue
            if not file.is_file() or file.stat().st_size > MAX_SNAPSHOT_BYTES:
                return Shell(
                    paths=shell.paths, problem=f"the environment file {file.name} is unclear"
                )
            text = file.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return Shell(
                paths=shell.paths, problem=f"the environment file {file.name} cannot be read"
            )
        for raw in text.splitlines():
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            match = _ENV_EXPORT.fullmatch(line)
            if not match or match.group(1) in SHELL_CONTROL_VARIABLES:
                return Shell(
                    paths=shell.paths,
                    problem=f"the environment file {file.name} does more than set variables",
                )
            name, value = match.group(1), match.group(2)
            values = _expand_export(value, paths, home)
            if values is None:
                return Shell(
                    paths=shell.paths,
                    problem=f"the environment file {file.name} sets {name} unclearly",
                )
            exported.add(name)
            if name == "PATH":
                paths += values  # earlier PATHs stay candidates: which one applies is unclear
    return Shell(
        paths=tuple(dict.fromkeys(paths)),
        functions=shell.functions,
        aliases=shell.aliases,
        global_aliases=shell.global_aliases,
        suffix_aliases=shell.suffix_aliases,
        exported=frozenset(exported),
        text=shell.text,
    )


def _expand_export(value: str, paths: Sequence[str], home: str) -> list[str] | None:
    """The values ``export NAME=value`` may give, one per known PATH; None if unclear."""
    if "`" in value or "$(" in value:
        return None
    if "$" in value and "'" in value:
        return None  # single quotes would keep "$PATH" literal: too subtle to read safely
    results: list[str] = []
    for path in paths:
        text = value
        for reference in _ENV_REFERENCES:
            text = text.replace(reference, path if "PATH" in reference else home)
        if "$" in text or "\\" in text:
            return None
        try:
            words = shlex.split(text)
        except ValueError:
            return None
        if len(words) != 1:
            return None
        results.append(words[0])
    return list(dict.fromkeys(results))


def default_snapshots(home: Path | None = None) -> Path:
    """Where Claude Code keeps its shell snapshots."""
    configured = os.environ.get("CLAUDE_CONFIG_DIR")
    if home is None and configured:
        return Path(configured) / "shell-snapshots"
    return (home or Path.home()) / ".claude" / "shell-snapshots"


def why_not_routine(command: str, cwd: str, shell: Shell | None = None) -> str | None:
    """``None`` if ``command`` is a routine check, else a short reason it is not.

    ``shell`` is Claude Code's shell; by default it is read from the snapshots.
    """
    if shell is None:
        shell = load_shell(default_snapshots())
    if shell.problem:
        # A function or alias the guard cannot see may replace any program, cd included.
        return f"{shell.problem}, so what the shell runs is unknown"
    if not isinstance(command, str) or not command.strip():
        return "the command is empty"
    if len(command) > MAX_COMMAND_CHARS:
        return "the command is long"
    problem = _check_characters(command)
    if problem:
        return problem
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=";&|")
        lexer.whitespace_split = True
        lexer.commenters = ""
        words = list(lexer)
    except ValueError:
        return "the command cannot be parsed"
    segments: list[list[str]] = [[]]
    operators: list[str] = []
    for word in words:
        if word and all(char in ";&|" for char in word):
            if word not in OPERATORS or not segments[-1]:
                return f"it uses the shell operator {word!r}"
            operators.append(word)
            segments.append([])
        else:
            segments[-1].append(word)
    if not segments[-1]:
        segments.pop()
        if not segments or words[-1] != ";":
            return "the command ends with an operator"
    for word in words:
        if word in shell.global_aliases:
            return f"the shell has a global alias {word!r}"
    # None: unknown (a relative cd, which CDPATH may redirect).
    directory: str | None = cwd or os.getcwd()
    for index, segment in enumerate(segments):
        if segment[0] == "cd":
            around = operators[max(index - 1, 0) : index + 1]
            if "|" in around:
                # bash runs it in a subshell, zsh in the current shell: refuse to guess.
                return "it uses cd in a pipeline"
        problem, directory = _check_simple(segment, directory, shell)
        if problem:
            return problem
    return None


def _check_characters(command: str) -> str | None:
    """Refuse shell syntax beyond words, quotes, and the operators."""
    if any(char in command for char in "\n\r\x00"):
        return "it has more than one line"
    quote = ""
    index = 0
    while index < len(command):
        char = command[index]
        index += 1
        if quote == "'":
            if char == "'":
                quote = ""
        elif quote == '"':
            if char == '"':
                quote = ""
            elif char in _DOUBLE_QUOTED_FORBIDDEN:
                return f"it uses {char!r}, which the shell expands"
            elif char == "\\":
                index += 1  # keeps the next character literal, as the shell does
        elif char in "'\"":
            quote = char
        elif char == "&":
            if command[index : index + 1] != "&":
                return "it runs something in the background"
            index += 1
        elif char in _UNQUOTED_FORBIDDEN:
            return f"it uses {char!r}, which the shell expands, redirects, or groups"
    if quote:
        return "a quote is not closed"
    return None


def _check_simple(
    words: list[str], directory: str | None, shell: Shell
) -> tuple[str | None, str | None]:
    """``(reason or None, working directory after it)`` for one simple command."""
    first = words[0]
    if first in shell.aliases or any(first.endswith("." + s) for s in shell.suffix_aliases):
        return f"the shell has an alias for {first!r}", directory
    if first in shell.functions and first not in CLAUDE_WRAPPERS:
        return f"the shell defines {first!r} as a function", directory
    if first.startswith("=") or ("=" in first and not first.startswith("-")):
        return "it sets environment variables or uses '=' expansion", directory
    if any(word.startswith("=") for word in words):
        return "it uses '=' expansion", directory
    for word in words[1:]:
        if _names_credentials(word):
            return f"it names a credential-looking path ({word!r})", directory
    if first == "cd":
        target = words[1] if len(words) > 1 else "~"
        if len(words) > 2 or target.startswith("-"):
            return "it uses cd with options", directory
        target = os.path.expanduser(target)
        if os.path.isabs(target):
            return None, os.path.normpath(target)
        if directory is not None and target.split("/", 1)[0] in (".", ".."):
            return None, os.path.normpath(os.path.join(directory, target))
        return None, None
    if first in BUILTINS:
        return None, directory
    name = os.path.basename(first)
    rule = PROGRAMS.get(name)
    if rule is None:
        return f"{name!r} is not a routine check", directory
    problem = _check_program(first, directory, shell)
    if problem:
        return problem, directory
    problem = rule(words[1:]) or _check_configuration(name, directory, shell)
    return problem, directory


def _names_credentials(word: str) -> bool:
    value = word.split("=", 1)[1] if word.startswith("-") and "=" in word else word
    parts = [part for part in value.casefold().split("/") if part]
    if not parts:
        return False
    if ".credentials.json" in parts:
        return True
    if any(part in SENSITIVE_DIRECTORY_NAMES for part in parts):
        return True
    return is_sensitive_file_name(parts[-1])


def _check_program(word: str, directory: str | None, shell: Shell) -> str | None:
    """Every file the shell may run for ``word`` must be trusted (``_check_file``)."""
    if "/" in word:
        path = os.path.expanduser(word)
        if not os.path.isabs(path):
            if directory is None:
                return f"{word!r} is relative to a folder cd may have changed"
            path = os.path.join(directory, path)
        return _check_file(word, path)
    candidates: list[str] = []
    if word in shell.functions:
        wrapped = _wrapped_programs(word, shell.text)
        if wrapped is None:
            return f"the shell's {word!r} function is not Claude Code's own"
        candidates += wrapped
    for search in shell.paths:
        if not all(os.path.isabs(entry) for entry in search.split(os.pathsep) if entry):
            return "a PATH the shell may use has relative folders"
        if "" in search.split(os.pathsep):
            return "a PATH the shell may use has an empty entry (the working directory)"
        found = shutil.which(word, path=search)
        if found is not None:
            candidates.append(found)
    if not candidates:
        return f"{word!r} is not installed"
    for candidate in dict.fromkeys(candidates):
        problem = _check_file(word, candidate)
        if problem:
            return problem
    return None


def _wrapped_programs(name: str, body: str) -> list[str] | None:
    """Every program Claude Code's wrapper for ``name`` may start (each ``ARGV0=<tool>``
    in the snapshots), or None if there is no such wrapper. Its fallback,
    ``command <name>``, is found on ``PATH`` by the caller."""
    tool = CLAUDE_WRAPPERS.get(name)
    if tool is None or (f"ARGV0={tool} " not in body and f"exec -a {tool} " not in body):
        return None
    found = re.findall(rf"(?:ARGV0={tool}|exec -a {tool}) ('[^']*'|\"[^\"]*\"|[^\s'\"]+)", body)
    programs: list[str] = []
    for raw in found:
        try:
            [path] = shlex.split(raw)
        except ValueError:
            return None
        if not os.path.isabs(path):
            return None
        if os.path.exists(path):
            programs.append(path)
    return programs


def _check_file(word: str, path: str) -> str | None:
    """A root-owned system program, or a compiled one (see the module docstring)."""
    try:
        real = os.path.realpath(path)
        info = os.stat(real)
        if not stat.S_ISREG(info.st_mode):
            return f"{word!r} is not a regular program file"
        if (
            info.st_uid == 0
            and real.startswith(SYSTEM_DIRECTORIES)
            and not os.access(real, os.W_OK)
        ):
            return None
        with open(real, "rb") as handle:
            magic = handle.read(4)
    except OSError:
        return f"{word!r} cannot be checked"
    if magic in _MACH_O_MAGIC:
        return None
    return f"{word!r} is not a system or compiled program"


# Git configuration keys that run no program and change no file, by section.
GIT_CONFIG_KEYS: Mapping[str, frozenset[str]] = {
    "core": frozenset(
        {
            "repositoryformatversion",
            "filemode",
            "bare",
            "logallrefupdates",
            "ignorecase",
            "precomposeunicode",
            "symlinks",
            "autocrlf",
            "safecrlf",
            "eol",
            "quotepath",
        }
    ),
    "remote": frozenset({"url", "pushurl", "fetch", "tagopt", "prune"}),
    "branch": frozenset({"remote", "merge", "rebase", "pushremote", "description"}),
    "user": frozenset({"name", "email"}),
}
# Editors record what they need under keys like these; neither git nor anything else runs them.
_GIT_EDITOR_KEYS = re.compile(r"vscode-[a-z0-9-]+")
_GIT_SECTION = re.compile(r'^\[\s*([A-Za-z0-9.-]+)(?:\s+"(?:[^"\\]|\\.)*")?\s*\]$')
_GIT_KEY = re.compile(r"^([A-Za-z][A-Za-z0-9-]*)\s*(?:=|$)")
GIT_ENVIRONMENT = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_CONFIG",
    "GIT_CONFIG_GLOBAL",
    "GIT_CONFIG_SYSTEM",
    "GIT_CONFIG_COUNT",
    "GIT_CONFIG_PARAMETERS",
    "GIT_EXTERNAL_DIFF",
    "GIT_EXEC_PATH",
)


def _check_configuration(name: str, directory: str | None, shell: Shell) -> str | None:
    """Refuse a program whose configuration may make it run other programs."""
    if name == "rg" and (
        "RIPGREP_CONFIG_PATH" in os.environ or "RIPGREP_CONFIG_PATH" in shell.exported
    ):
        return "rg reads options from RIPGREP_CONFIG_PATH"
    if name != "git":
        return None
    for variable in GIT_ENVIRONMENT:
        if variable in os.environ or variable in shell.exported:
            return f"{variable} changes which repository or configuration git uses"
    for user_config in (Path.home() / ".gitconfig", Path.home() / ".config" / "git" / "config"):
        problem = _git_user_configuration(user_config)
        if problem:
            return problem
    if directory is None:
        return "git runs in a folder cd may have changed"
    current = Path(directory)
    for folder in (current, *current.parents):
        marker = folder / ".git"
        if marker.is_dir():
            if (marker / "config.worktree").exists():
                return "the repository has per-worktree configuration"
            return _git_repository_configuration(marker / "config")
        if marker.exists():
            return "the repository's .git is not a folder (a worktree or submodule)"
    return None


def _git_user_configuration(path: Path) -> str | None:
    """An include in your own Git configuration can pull in a file Claude may write."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError):
        return f"{path.name} cannot be read"
    for line in text.splitlines():
        section = _GIT_SECTION.match(line.strip())
        if section and section.group(1).casefold() in ("include", "includeif"):
            return "your Git configuration includes another file"
    return None


def _git_repository_configuration(path: Path) -> str | None:
    """None if the repository's configuration holds only keys in ``GIT_CONFIG_KEYS``."""
    try:
        if path.stat().st_size > MAX_SNAPSHOT_BYTES:
            return "the repository's configuration is large"
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError):
        return "the repository's configuration cannot be read"
    section: str | None = None
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line[0] in "#;":
            continue
        if line.startswith("["):
            match = _GIT_SECTION.match(line)
            if not match:
                return f"the repository's configuration has an unclear line ({line[:40]!r})"
            section = match.group(1).casefold()
            if section not in GIT_CONFIG_KEYS:
                return f"the repository's configuration has a [{section}] section"
            continue
        key = _GIT_KEY.match(line)
        if section is None or not key or line.endswith("\\"):
            return f"the repository's configuration has an unclear line ({line[:40]!r})"
        name = key.group(1).casefold()
        if name not in GIT_CONFIG_KEYS[section] and not _GIT_EDITOR_KEYS.fullmatch(name):
            return f"the repository's configuration sets {section}.{name}"
    return None


# Argument rules: each returns None when the arguments are fine, else a reason.


def _any(_: Sequence[str]) -> str | None:
    return None


def _forbid(*prefixes: str, short: str = "") -> Rule:
    """Refuse options starting with one of ``prefixes``, and single-dash option clusters
    containing one of the letters in ``short`` (``-uo`` holds ``-o``)."""

    def rule(args: Sequence[str]) -> str | None:
        for arg in args:
            if arg == "--":
                return None
            if any(
                arg == p or arg.startswith(p + "=") or (len(p) == 2 and arg.startswith(p))
                for p in prefixes
            ):
                return f"it uses the option {arg!r}"
            cluster = arg.startswith("-") and not arg.startswith("--")
            if short and cluster and any(letter in arg[1:] for letter in short):
                return f"it uses the option {arg!r}"
        return None

    return rule


def _find(args: Sequence[str]) -> str | None:
    """BSD find, or bfs (Claude Code's ``find``), which also deletes with ``-rm``."""
    for arg in args:
        if arg in ("-delete", "-rm", "-fls") or arg.startswith(("-exec", "-ok", "-fprint")):
            return f"find {arg} runs programs or changes files"
    return None


_GREP_RISKY = ("filter", "pager", "view", "config", "format-open", "query")


def _grep(args: Sequence[str]) -> str | None:
    """BSD grep, or ugrep (Claude Code's ``grep``), whose ``--filter`` runs programs and
    ``--save-config`` writes a file. Claude Code's wrapper hands such options to BSD grep,
    which rejects them; this does not rely on that."""
    for arg in args:
        if arg == "--":
            return None
        if arg.startswith(("---", "-@")):
            return f"grep {arg!r} is not routine"
        if arg.startswith("--") and any(word in arg for word in _GREP_RISKY):
            return f"grep {arg!r} can run programs, open a viewer, or write a file"
        if arg.startswith("-") and not arg.startswith("--") and "Q" in arg[1:]:
            return f"grep {arg!r} opens ugrep's interactive query"
    return None


def _sed(args: Sequence[str]) -> str | None:
    """Only ``sed -n 'N,Mp'`` style printing of line ranges."""
    script_seen = False
    quiet = False
    index = 0
    while index < len(args):
        arg = args[index]
        if arg in ("-n", "--quiet", "--silent"):
            quiet = True
        elif arg in ("-E", "-r"):
            pass
        elif arg in ("-nE", "-En"):
            quiet = True
        elif arg == "-e" and index + 1 < len(args):
            index += 1
            if not _SED_PRINT.fullmatch(args[index]):
                return "sed runs a script other than printing line ranges"
            script_seen = True
        elif arg.startswith("-"):
            return f"sed {arg!r} is not routine"
        elif not script_seen:
            if not _SED_PRINT.fullmatch(arg):
                return "sed runs a script other than printing line ranges"
            script_seen = True
        index += 1
    if not quiet or not script_seen:
        return "sed is routine only as 'sed -n N,Mp'"
    return None


def _uniq(args: Sequence[str]) -> str | None:
    operands = [arg for arg in args if not arg.startswith("-")]
    if len(operands) > 1:
        return "uniq writes its second operand"
    return None


GIT_READ_SUBCOMMANDS = frozenset(
    {"status", "diff", "log", "show", "blame", "ls-files", "rev-parse"}
)
GIT_BRANCH_LISTING = frozenset({"-a", "-r", "-v", "-vv", "-l", "--list", "--all", "--show-current"})


def _git(args: Sequence[str]) -> str | None:
    if not args or args[0].startswith("-"):
        return "git with global options is not routine"
    subcommand, rest = args[0], args[1:]
    for arg in rest:
        if arg.startswith(("--output", "--ext-diff", "--exec")):
            return f"git {arg!r} writes files or runs programs"
    if subcommand in GIT_READ_SUBCOMMANDS:
        return None
    if subcommand == "branch" and all(arg in GIT_BRANCH_LISTING for arg in rest):
        return None
    return f"'git {subcommand}' is not a routine check"


def _version_only(args: Sequence[str]) -> str | None:
    if list(args) in (["--version"], ["-V"]):
        return None
    return "only '--version' is routine for this program"


_RUFF_FORBIDDEN = _forbid(
    "--fix",
    "--unsafe-fixes",
    "--fix-only",
    "--add-noqa",
    "--output-file",
    "-o",
    "--cache-dir",
    "--config",
    "--watch",
    "-w",
)


def _ruff(args: Sequence[str]) -> str | None:
    if list(args) in (["--version"], ["-V"]):
        return None
    if not args:
        return "ruff with no subcommand is not routine"
    subcommand, rest = args[0], args[1:]
    if subcommand == "check":
        if "--no-fix" not in rest and "--diff" not in rest:
            # A ruff configuration file (fix = true) can make a plain check fix files.
            return "ruff check is routine only with --no-fix or --diff"
        return _RUFF_FORBIDDEN(rest)
    if subcommand == "format":
        if "--check" not in rest and "--diff" not in rest:
            return "ruff format changes files without --check or --diff"
        return _RUFF_FORBIDDEN(rest)
    return f"'ruff {subcommand}' is not a routine check"


PROGRAMS: dict[str, Rule] = {
    # Files and folders.
    "ls": _any,
    "cat": _any,
    "head": _any,
    "tail": _any,
    "wc": _any,
    "nl": _any,
    "stat": _any,
    "du": _any,
    "df": _any,
    "realpath": _any,
    "readlink": _any,
    "basename": _any,
    "dirname": _any,
    "diff": _any,
    "cmp": _any,
    "comm": _any,
    "cut": _any,
    "tr": _any,
    "column": _any,
    "tree": _forbid("-o", "--output", "-R", short="oR"),
    "find": _find,
    "sort": _forbid("-o", "--output", "--compress-program", short="o"),
    "uniq": _uniq,
    "sed": _sed,
    # Searching.
    "grep": _grep,
    "egrep": _grep,
    "fgrep": _grep,
    "rg": _forbid("--pre", "--pre-glob", "--hostname-bin"),
    # The system, Python, and tools.
    "which": _any,
    "uname": _any,
    "sw_vers": _any,
    "python": _version_only,
    "python3": _version_only,
    "python3.13": _version_only,
    "uv": _version_only,
    "git": _git,
    "ruff": _ruff,
}
"""Programs a routine check may start, by file name, and the rule for their arguments."""


__all__ = ["PROGRAMS", "Shell", "default_snapshots", "load_shell", "why_not_routine"]
