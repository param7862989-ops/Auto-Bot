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
* **The program file.** A bare name is looked up on ``PATH``; a path is resolved against the
  working directory (following ``cd``). The file must be owned by root and not writable by
  you (``/bin``, ``/usr/bin``), or be a compiled Mach-O program: Claude Code's Write tool
  can overwrite a script that keeps its execute permission, but it writes text, not a
  Mach-O file.
* **Credentials.** An argument naming a credential-looking file or folder (``.env``,
  ``.ssh``, Claude Code's ``.credentials.json``, ...) is not routine, matching the guard's
  question for reads of those.

Deliberately not routine: ``pytest``, ``mypy`` (it imports plugins named in
``pyproject.toml``), ``python`` other than ``--version``, ``uv`` other than ``--version``
(``uv pip`` and ``uv run`` start the environment's Python, and ``uv run`` installs), anything
that installs, deletes, moves, writes, or uses the network. Those run code or have effects
the command text does not show.

Limits. ``PATH`` is the guard's own, which can differ from the shell's if a shell startup
file changes it (those files are protected). A routine command still reads files with your
rights. This module only decides when not to ask; the GUI check (``gui_commands``) runs
first and still asks.
"""

from __future__ import annotations

import os
import re
import shlex
import shutil
import stat
from collections.abc import Callable, Sequence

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


def why_not_routine(command: str, cwd: str) -> str | None:
    """``None`` if ``command`` is a routine check, else a short reason it is not."""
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
    # None: unknown (a relative cd, which CDPATH may redirect).
    directory: str | None = cwd or os.getcwd()
    for index, segment in enumerate(segments):
        if segment[0] == "cd":
            around = operators[max(index - 1, 0) : index + 1]
            if "|" in around:
                # bash runs it in a subshell, zsh in the current shell: refuse to guess.
                return "it uses cd in a pipeline"
        problem, directory = _check_simple(segment, directory)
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


def _check_simple(words: list[str], directory: str | None) -> tuple[str | None, str | None]:
    """``(reason or None, working directory after it)`` for one simple command."""
    first = words[0]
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
    problem = _check_program_file(first, directory)
    if problem:
        return problem, directory
    return rule(words[1:]), directory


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


def _check_program_file(word: str, directory: str | None) -> str | None:
    """The program must be a system program or a compiled one (see the module docstring)."""
    if "/" in word:
        path = os.path.expanduser(word)
        if not os.path.isabs(path):
            if directory is None:
                return f"{word!r} is relative to a folder cd may have changed"
            path = os.path.join(directory, path)
    else:
        search = os.environ.get("PATH", os.defpath)
        if not all(os.path.isabs(entry) for entry in search.split(os.pathsep)):
            return "PATH has relative folders"
        found = shutil.which(word, path=search)
        if found is None:
            return f"{word!r} is not installed"
        path = found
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
    actions = {
        "-exec",
        "-execdir",
        "-ok",
        "-okdir",
        "-delete",
        "-fls",
        "-fprint",
        "-fprint0",
        "-fprintf",
    }
    for arg in args:
        if arg in actions:
            return f"find {arg} runs programs or changes files"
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
    "tree": _forbid("-o", "--output", short="o"),
    "find": _find,
    "sort": _forbid("-o", "--output", "--compress-program", short="o"),
    "uniq": _uniq,
    "sed": _sed,
    # Searching.
    "grep": _any,
    "egrep": _any,
    "fgrep": _any,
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


__all__ = ["PROGRAMS", "why_not_routine"]
