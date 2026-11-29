"""Does a shell command control the screen, keyboard, or mouse directly? For the guard.

macOS grants Screen Recording and Accessibility to the app Claude Code runs in (Terminal,
VS Code), and every program that app starts inherits them, including Claude Code's own Bash
tool. A command such as ``osascript -e 'tell application "System Events" to keystroke …'``
or ``screencapture`` therefore acts on the Mac directly, outside Universal AI Tools'
approvals, protected windows, stop hotkey, and audit log. The guard (``guard.py``) asks
before such a command even when ``[guard] commands = "claude"`` leaves other commands to
Claude Code's own rules.

``scan`` looks at a command in three ways, and any one is enough:

1. **Programs.** The command is parsed (``shlex``, as the shell splits words) into simple
   commands; wrappers (``env``, ``sudo``, ``xargs``, ``nohup``, ``time``, ``exec``, ...) are
   unwrapped; ``sh -c '…'`` and ``eval`` are parsed again; and every program name (the last
   path component, case-folded, since APFS ignores case) is compared with ``GUI_PROGRAMS``.
2. **Text.** The whole command, with quotes and backslashes removed (so ``o'sa'script`` and
   ``osa\\script`` are found) and case-folded, is searched for GUI programs and for GUI APIs
   (``GUI_APIS``: Quartz, CGEvent, AXUIElement, pyautogui, "System Events", ...). This covers
   inline code (``python3 -c``), here-documents, and function bodies.
3. **Scripts.** A script the command runs (``bash x.sh``, ``python3 x.py``, ``source x``,
   ``./x.sh`` with a ``#!`` line) is read, up to ``MAX_SCRIPT_BYTES``, and searched the same
   way.

It fails closed: anything it cannot analyse is reported as ``uncertain``, and the guard asks.
That covers a command that cannot be parsed, command substitution (``$(…)``, backticks),
process substitution, a program chosen at run time (``$PROGRAM``, a glob), a shell or
interpreter reading code from a pipe, and a script that cannot be read.

What it cannot see, and does not claim to: a compiled program, or code a script loads from
elsewhere (a module it imports, a file it downloads), can use the same APIs without naming
them. ``pytest`` or ``make`` run code the command text does not show. Only
``[guard] commands = "ask"`` (the default), where the guard asks before every command, covers
those. This module only decides when to ask; it never allows anything.
"""

from __future__ import annotations

import os
import re
import shlex
from dataclasses import dataclass, field

MAX_COMMAND_CHARS = 100_000
MAX_SCRIPT_BYTES = 1024 * 1024
MAX_DEPTH = 4

GUI_PROGRAMS: dict[str, str] = {
    "osascript": "osascript runs AppleScript or JavaScript that can click, type, and drive apps",
    "osacompile": "osacompile builds AppleScript",
    "screencapture": "screencapture takes screenshots",
    "cliclick": "cliclick clicks and types",
    "automator": "automator runs Automator workflows",
    "shortcuts": "shortcuts runs Shortcuts, which can drive apps",
    "open": "open opens apps, documents, and web pages",
    "hs": "hs runs Hammerspoon automation",
    "yabai": "yabai moves and focuses windows",
    "peekaboo": "peekaboo takes screenshots and drives apps",
    "sendkeys": "sendkeys types keys",
    "xdotool": "xdotool types and clicks",
    "pbcopy": "pbcopy sets the clipboard",
    "pbpaste": "pbpaste reads the clipboard",
    "tccutil": "tccutil changes privacy permissions",
    "launchctl": "launchctl starts programs in your login session",
}
"""Programs that act on the screen, keyboard, mouse, clipboard, or apps directly."""

# Distinctive enough to find anywhere in the text; "open", "shortcuts", "hs", and
# "launchctl" are found only as programs (step 1), since the words are common.
_TEXT_PROGRAMS = tuple(
    name for name in GUI_PROGRAMS if name not in {"open", "shortcuts", "hs", "launchctl"}
)
_TEXT_PROGRAM = re.compile(
    r"(?<![\w.-])(" + "|".join(map(re.escape, _TEXT_PROGRAMS)) + r")(?![\w-])"
)

GUI_APIS = (
    "cgevent",
    "cgwarpmousecursorposition",
    "cgwindowlistcreateimage",
    "cgdisplaycreateimage",
    "screencapturekit",
    "axuielement",
    "axisprocesstrusted",
    "applicationservices",
    "hiservices",
    "quartz",
    "appkit",
    "nsworkspace",
    "nsapplescript",
    "pyautogui",
    "pynput",
    "pyobjc",
    "robotjs",
    "nut-tree",
    "system events",
    "tell application",
    "keystroke",
    "universal_ai_tools.desktop",
)
"""Names that only code driving the screen, keyboard, mouse, or apps needs."""

_WRAPPERS: dict[str, frozenset[str]] = {
    # wrapper: its options that take the next word as their value
    "env": frozenset({"-u", "--unset", "-P", "-C", "--chdir"}),
    "command": frozenset(),
    "builtin": frozenset(),
    "exec": frozenset({"-a"}),
    "nohup": frozenset(),
    "time": frozenset(),
    "nice": frozenset({"-n"}),
    "sudo": frozenset({"-u", "-g", "-C", "-h", "-p", "-U", "-r", "-t", "-D", "-R", "-T"}),
    "doas": frozenset({"-u", "-C"}),
    "caffeinate": frozenset({"-t", "-w"}),
    "arch": frozenset({"-arch"}),
    "timeout": frozenset({"-s", "--signal", "-k", "--kill-after"}),
    "gtimeout": frozenset({"-s", "--signal", "-k", "--kill-after"}),
    "stdbuf": frozenset({"-i", "-o", "-e"}),
    "xargs": frozenset({"-I", "-J", "-L", "-n", "-P", "-s", "-E", "-d", "-a"}),
    "watch": frozenset({"-n", "-d"}),
    "unbuffer": frozenset(),
    "chronic": frozenset(),
}
# Wrappers whose first plain word is a value, not the program (timeout's duration).
_WRAPPER_FIRST_VALUE = frozenset({"timeout", "gtimeout"})

_SHELLS = frozenset({"sh", "bash", "zsh", "dash", "ksh", "fish", "csh", "tcsh"})
_INTERPRETER = re.compile(
    r"(python[0-9.]*|pypy[0-9.]*|node|nodejs|deno|bun|ruby|perl[0-9.]*|php|swift|lua|"
    r"rscript|tclsh|wish|jxa)"
)
_INLINE_FLAGS = frozenset({"-c", "-e", "-E", "-p", "-r", "--eval", "--print", "eval"})
_KEYWORDS = frozenset(
    {"if", "then", "else", "elif", "fi", "do", "done", "while", "until", "!", "{", "}", "esac"}
)
_SKIP_STATEMENT = frozenset({"for", "case", "select", "function"})
_ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\+?=")
_HEREDOC = re.compile(r"<<(-?)[ \t]*(['\"]?)([A-Za-z0-9_.-]+)\2")
_PUNCTUATION = ";&|()<>"


@dataclass
class Scan:
    gui: list[str] = field(default_factory=list)
    """Why the command can act on the screen, keyboard, mouse, or apps directly."""
    uncertain: list[str] = field(default_factory=list)
    """Why the command could not be fully analysed."""

    def add_gui(self, reason: str) -> None:
        if reason not in self.gui:
            self.gui.append(reason)

    def add_uncertain(self, reason: str) -> None:
        if reason not in self.uncertain:
            self.uncertain.append(reason)


def scan(command: str, cwd: str = "", *, powershell: bool = False) -> Scan:
    """What ``command`` (Bash syntax, or PowerShell) may do to the screen, keyboard, or mouse."""
    found = Scan()
    if len(command) > MAX_COMMAND_CHARS:
        found.add_uncertain("the command is too long to analyse")
        return found
    _scan_text(command, found)
    if powershell:
        # The parser below knows the shell's syntax, not PowerShell's.
        found.add_uncertain("PowerShell commands are not parsed")
        return found
    _scan_shell(command, cwd, found, depth=0)
    return found


def _normalize(text: str) -> str:
    """Case-folded, with line continuations, quotes, and backslashes removed."""
    text = text.replace("\\\r\n", "").replace("\\\n", "")
    for char in "'\"\\":
        text = text.replace(char, "")
    return text.casefold()


def _scan_text(text: str, found: Scan) -> None:
    flat = _normalize(text)
    for match in _TEXT_PROGRAM.finditer(flat):
        found.add_gui(GUI_PROGRAMS[match.group(1)])
    for api in GUI_APIS:
        if api in flat:
            found.add_gui(f"it uses {api!r}, which drives the screen, keyboard, mouse, or apps")


def _scan_shell(command: str, cwd: str, found: Scan, *, depth: int) -> None:
    if depth > MAX_DEPTH:
        found.add_uncertain("shells are nested too deeply to analyse")
        return
    stripped = _without_heredocs(command, found)
    if stripped is None:
        return
    _check_substitutions(stripped, found)
    try:
        words = _words(stripped)
    except ValueError:
        found.add_uncertain("the command cannot be parsed (unbalanced quotes)")
        return
    for simple in _simple_commands(words):
        _scan_simple(simple, cwd, found, depth=depth)


def _without_heredocs(command: str, found: Scan) -> str | None:
    """The command with here-document bodies taken out (the text scan has read them).

    Substitutions in a body run unless its delimiter is quoted, so those are checked here.
    """
    lines = command.split("\n")
    kept: list[str] = []
    index = 0
    while index < len(lines):
        line = lines[index]
        kept.append(line)
        index += 1
        for match in _HEREDOC.finditer(line):
            if match.start() > 0 and line[match.start() - 1] == "<":
                continue  # <<< here-string: one word, already in the text
            tabs, quote, delimiter = match.group(1), match.group(2), match.group(3)
            body: list[str] = []
            while index < len(lines):
                candidate = lines[index].lstrip("\t") if tabs else lines[index]
                index += 1
                if candidate == delimiter:
                    break
                body.append(lines[index - 1])
            else:
                found.add_uncertain("a here-document has no end")
                return None
            if not quote:
                _check_substitutions("\n".join(body), found, quoting=False)
    return "\n".join(kept)


def _check_substitutions(text: str, found: Scan, *, quoting: bool = True) -> None:
    """Command and process substitution run code the guard cannot see in advance."""
    single = double = False
    index = 0
    while index < len(text):
        char = text[index]
        if char == "\\" and not single:
            index += 2
            continue
        if quoting and char == "'" and not double:
            single = not single
        elif quoting and char == '"' and not single:
            double = not double
        elif not single:
            pair = text[index : index + 2]
            if char == "`" or (pair == "$(" and text[index : index + 3] != "$(("):
                found.add_uncertain("it runs a command substitution ($(…) or backticks)")
            elif pair in ("<(", ">(") and not double:
                found.add_uncertain("it runs a process substitution")
        index += 1


def _words(command: str) -> list[str]:
    lexer = shlex.shlex(command.replace("\n", " ; "), posix=True, punctuation_chars=_PUNCTUATION)
    lexer.whitespace_split = True
    # No comments: newlines are already separators, so a "#" comment would hide every line
    # after it. Words in a comment are read as a command instead, which can only add a
    # question, never hide one.
    lexer.commenters = ""
    return list(lexer)


def _is_operator(word: str) -> bool:
    return bool(word) and all(char in _PUNCTUATION for char in word)


def _simple_commands(words: list[str]) -> list[tuple[list[str], dict[str, object]]]:
    """``(words, facts)`` per simple command; facts: ``stdin`` ("heredoc", a file, or None)."""
    commands: list[tuple[list[str], dict[str, object]]] = []
    current: list[str] = []
    facts: dict[str, object] = {}
    skip_target = False
    for word in words:
        if skip_target:
            skip_target = False
            if facts.get("stdin") == "<":
                facts["stdin"] = word
            continue
        if _is_operator(word):
            if "<" in word or ">" in word:
                if word.startswith("<<"):
                    facts["stdin"] = "heredoc"
                elif word == "<":
                    facts["stdin"] = "<"
                skip_target = True
                continue
            if current:
                commands.append((current, facts))
            current, facts = [], {}
            continue
        current.append(word)
    if current:
        commands.append((current, facts))
    return commands


def _program(word: str) -> str:
    return os.path.basename(word).casefold()


def _scan_simple(
    simple: tuple[list[str], dict[str, object]], cwd: str, found: Scan, *, depth: int
) -> None:
    words, facts = simple
    words = list(words)
    while words:
        word = words[0]
        if word in _KEYWORDS:
            words.pop(0)
            continue
        if word in _SKIP_STATEMENT:
            return  # its words are names and patterns; their commands follow a separator
        if _ASSIGNMENT.match(word):
            words.pop(0)
            continue
        if any(char in word for char in "$`*?["):
            found.add_uncertain(f"the program ({word!r}) is chosen when the command runs")
            return
        name = _program(word)
        if name in GUI_PROGRAMS:
            found.add_gui(GUI_PROGRAMS[name])
        if name in _WRAPPERS:
            words = _unwrap(name, words[1:])
            continue
        if name == "eval":
            _scan_shell(" ".join(words[1:]), cwd, found, depth=depth + 1)
            return
        if name in ("source", "."):
            _scan_script(words[1] if len(words) > 1 else "", cwd, found)
            return
        if name in _SHELLS:
            _scan_shell_call(words[1:], facts, cwd, found, depth=depth)
            return
        if _INTERPRETER.fullmatch(name):
            _scan_interpreter_call(name, words[1:], facts, cwd, found)
            return
        if "/" in word:
            _scan_script(word, cwd, found, only_text_scripts=True)
        return


def _unwrap(wrapper: str, rest: list[str]) -> list[str]:
    """The words after a wrapper's own options: the program it runs, and its arguments."""
    takes_value = _WRAPPERS[wrapper]
    index = 0
    first_value_pending = wrapper in _WRAPPER_FIRST_VALUE
    while index < len(rest):
        word = rest[index]
        if word == "--":
            return rest[index + 1 :]
        if word.startswith("-") and word != "-":
            index += 2 if word in takes_value else 1
            continue
        if wrapper == "env" and _ASSIGNMENT.match(word):
            index += 1
            continue
        if first_value_pending:
            first_value_pending = False
            index += 1
            continue
        return rest[index:]
    return []


def _scan_shell_call(
    args: list[str], facts: dict[str, object], cwd: str, found: Scan, *, depth: int
) -> None:
    for index, arg in enumerate(args):
        if arg.startswith("-") and not arg.startswith("--") and "c" in arg[1:]:
            if index + 1 < len(args):
                _scan_shell(args[index + 1], cwd, found, depth=depth + 1)
            else:
                found.add_uncertain("a shell's -c has no command")
            return
        if arg.startswith("-") or arg.startswith("+"):
            continue
        _scan_script(arg, cwd, found)
        return
    _scan_stdin(facts, cwd, found)


def _scan_interpreter_call(
    name: str, args: list[str], facts: dict[str, object], cwd: str, found: Scan
) -> None:
    if any(arg in _INLINE_FLAGS for arg in args):
        return  # inline code: the text scan has read it
    if name.startswith("python") and "-m" in args:
        return  # a module: its code is not in the command (see the module's limits)
    for arg in args:
        if arg == "-":
            break
        if not arg.startswith("-"):
            _scan_script(arg, cwd, found)
            return
    _scan_stdin(facts, cwd, found)


def _scan_stdin(facts: dict[str, object], cwd: str, found: Scan) -> None:
    stdin = facts.get("stdin")
    if stdin == "heredoc":
        return  # the text scan has read it
    if isinstance(stdin, str) and stdin != "<":
        _scan_script(stdin, cwd, found)
        return
    found.add_uncertain("a shell or interpreter reads code from a pipe or the terminal")


def _scan_script(raw: str, cwd: str, found: Scan, *, only_text_scripts: bool = False) -> None:
    if not raw:
        found.add_uncertain("a script is named but cannot be found")
        return
    path = os.path.expanduser(raw)
    if not os.path.isabs(path):
        path = os.path.join(cwd or os.getcwd(), path)
    try:
        with open(path, "rb") as handle:
            head = handle.read(MAX_SCRIPT_BYTES + 1)
    except OSError:
        if only_text_scripts:
            return  # a program that does not exist yet fails by itself
        found.add_uncertain(f"the script {raw!r} cannot be read")
        return
    if only_text_scripts and not head.startswith(b"#!"):
        return  # a compiled program: see the module's limits
    if len(head) > MAX_SCRIPT_BYTES:
        found.add_uncertain(f"the script {raw!r} is too large to read")
        return
    before = len(found.gui)
    _scan_text(head.decode("utf-8", "replace"), found)
    for index in range(before, len(found.gui)):
        found.gui[index] = f"{found.gui[index]} (in {raw})"


__all__ = ["GUI_APIS", "GUI_PROGRAMS", "MAX_SCRIPT_BYTES", "Scan", "scan"]
