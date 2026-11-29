"""Asking a human to approve one tool call, and recognising the only answer that approves.

There are two ways to reach the human, and the gate (``universal_ai_tools.gate``) picks one
per call from ``[approval] channel`` in the config file:

* **The client's own dialog**, through MCP form elicitation. Claude Code shows these in
  interactive sessions. Whether Claude Desktop does depends on its version; if the client
  did not declare the capability when it connected, this channel is unavailable. Over MCP
  2025-11-25 and earlier the server sends ``elicitation/create`` while the call waits. Over
  MCP 2026-07-28, which forbids a server-initiated request mid-call, the call returns an
  ``InputRequiredResult``; the client asks the human and retries the same call with the
  answer (see ``gate.py``).
* **A dialog on this Mac** (``DesktopDialogChannel``), a system alert
  (``CFUserNotification``) with two buttons, "Don't Allow" (the default, so Return refuses)
  and "Allow". It works the same whatever the client is. It is withdrawn, which counts as
  no, when the time limit passes or the call is cancelled.

Only ``ApprovalDecision.APPROVED`` lets a call run. Denied, dismissed, cancelled, timed out,
malformed, unavailable, too large to show: all mean no. Neither the model nor anything it
reads can answer: the question goes to a human-facing dialog, never back to the model. The
input tools refuse to act while an approval dialog is open, and never send input to one (see
``desktop/tools.py``).

**The human sees the whole request.** ``render_approval`` shows every value that decides what
the call does (paths, file content, replacement text, each command argument, typed text) in
full. Nothing is shortened. Values are shown so that two different requests can never look
the same:

* a single value is quoted; if it holds any character that cannot be seen or that changes
  what is displayed (line breaks, tabs, control and format characters, unusual spaces), it is
  marked ``escaped`` and such characters are written as ``\\n``, ``\\t``, ``\\x1b``, ``\\u200b``,
  with every backslash written as ``\\\\``;
* multi-line text is shown line by line, each line behind a ``│`` gutter (``┆`` where a long
  line continues), so the text cannot imitate the dialog's own words; the header says how
  many lines and characters it has and whether it ends with a line break; the same escaping
  applies, and trailing spaces are escaped so that they are visible;
* command arguments are numbered, one per line.

Every channel has display limits (``DisplayLimits``): a line width and a number of lines and
characters it can show at once. A request that does not fit is not shortened; it is refused
(``ApprovalDecision.TOO_LARGE``) with a message saying so, and nothing runs. The Mac
alert's limits are fixed and conservative (``DEFAULT_DESKTOP_DIALOG_LIMITS``); the client's
are fixed (``CLIENT_DIALOG_LIMITS``), because MCP gives a server no way to learn how
much of a message a client displays. That a client really shows a message of that size in
full has not been verified for Claude Code or Claude Desktop.
"""

from __future__ import annotations

import logging
import textwrap
import threading
import unicodedata
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING, Literal, Protocol

import anyio
import anyio.to_thread
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from universal_ai_tools.policy import escape_line

if TYPE_CHECKING:
    from mcp.server.mcpserver import Context
    from mcp.types import ElicitResult

logger = logging.getLogger(__name__)

APPROVAL_DIALOG_TITLE = "Universal AI Tools - approval required"


class ApprovalDecision(StrEnum):
    APPROVED = "approved"
    DENIED = "denied"
    UNAVAILABLE = "unavailable"
    """No channel can reach a human: the client cannot show a dialog, and no desktop."""
    TIMED_OUT = "timed_out"
    CANCELLED = "cancelled"
    INVALID = "invalid"
    """An answer that is not a clear approval or denial."""
    TOO_LARGE = "too_large"
    """The complete request does not fit the dialog, so it was not shown and not approved."""


# Values shown exactly. Each is a ``str`` (or ``tuple``) subclass, so code that reads a
# detail as plain text still can; only ``render_approval`` treats them differently.


class ExactValue(str):
    """One value that decides what a call does, shown quoted and in full."""

    __slots__ = ()


class ExactPath(ExactValue):
    """A workspace path. ``\\`` and ``/`` are both separators there, so both show as ``/``."""

    __slots__ = ()


class ExactText(str):
    """Multi-line text (file content, replacement text, typed text), shown in full."""

    __slots__ = ()


class ExactArguments(tuple[str, ...]):
    """A program's argument list, one numbered, quoted argument per line."""

    __slots__ = ()


DetailValue = str | ExactArguments
"""A plain ``str`` is a fact the server states in its own words, such as a time limit."""


@dataclass(frozen=True)
class ApprovalRequest:
    """What a human is asked to approve. Nothing in it is ever shortened."""

    tool: str
    risk: str
    operation: str
    """One line: what will happen, in the tool's words."""
    consequences: str
    """What approving means, in fixed words chosen by the tool."""
    details: tuple[tuple[str, DetailValue], ...] = ()
    """Labelled facts: the path, the command and each argument, the complete content."""
    scope: Literal["call", "session"] = "call"
    """``session``: approving also allows this capability for a limited time."""
    capability: str = ""
    session_minutes: float = 0
    client: str = "the MCP client"


@dataclass(frozen=True)
class DisplayLimits:
    """How much a dialog can show at once, in full, without scrolling or cutting."""

    where: str
    width: int
    """Display cells per line; a wide (East Asian) character takes two."""
    max_lines: int
    max_chars: int


CLIENT_DIALOG_LIMITS = DisplayLimits(
    "the client's approval dialog", width=100, max_lines=200, max_chars=20_000
)
DEFAULT_DESKTOP_DIALOG_LIMITS = DisplayLimits(
    "the Mac approval dialog", width=56, max_lines=30, max_chars=30 * 56
)


class ApprovalTooLargeError(Exception):
    """The complete request does not fit ``limits``. Nothing was shown."""

    def __init__(self, lines: int, chars: int, limits: DisplayLimits) -> None:
        self.lines = lines
        self.chars = chars
        self.limits = limits
        super().__init__(
            f"the complete request is {lines} lines and {chars} characters, and "
            f"{limits.where} can show at most {limits.max_lines} lines and "
            f"{limits.max_chars} characters in full; it is never shortened, so it was not "
            "shown. Split the change into smaller steps"
        )


# Exact rendering.

_NAMED_ESCAPES = {"\\": "\\\\", "\n": "\\n", "\r": "\\r", "\t": "\\t"}
_GUTTER = "  │ "
_CONTINUED = "  ┆ "


def _special(char: str, *, first: bool) -> bool:
    """Whether a character cannot be shown as itself without ambiguity."""
    if char == " ":
        return False
    if char in "\n\r\t":
        return True
    category = unicodedata.category(char)
    # Controls, format characters (bidirectional controls, zero-width characters), lone
    # surrogates, private use, unassigned, and every space and separator but U+0020.
    if category[0] in "CZ":
        return True
    # A combining mark at the start would combine with the quote or the gutter before it.
    return first and category[0] == "M"


def _escape(char: str) -> str:
    if char in _NAMED_ESCAPES:
        return _NAMED_ESCAPES[char]
    code = ord(char)
    if code <= 0xFF:
        return f"\\x{code:02x}"
    if code <= 0xFFFF:
        return f"\\u{code:04x}"
    return f"\\U{code:08x}"


def _tokens(text: str, *, escaped: bool, trailing: bool = False) -> list[str]:
    """``text`` as display tokens: characters, or an escape that must stay whole."""
    if not escaped:
        return list(text)
    end = len(text.rstrip(" ")) if trailing else len(text)
    tokens = []
    for index, char in enumerate(text):
        if char == "\\" or _special(char, first=index == 0) or index >= end:
            tokens.append(_escape(char))
        else:
            tokens.append(char)
    return tokens


def _needs_escapes(text: str, *, lines: bool) -> bool:
    if not lines:
        return any(_special(char, first=index == 0) for index, char in enumerate(text))
    for line in text.split("\n"):
        if line != line.rstrip(" "):
            return True
        if any(_special(char, first=index == 0) for index, char in enumerate(line)):
            return True
    return False


def _cells(token: str) -> int:
    if len(token) != 1:
        return len(token)
    return 2 if unicodedata.east_asian_width(token) in ("W", "F") else 1


def _wrap_tokens(tokens: list[str], first_room: int, room: int) -> list[str]:
    """Cut a token list into lines of at most ``first_room``, then ``room``, cells."""
    lines: list[str] = []
    current: list[str] = []
    used = 0
    limit = first_room
    for token in tokens:
        width = _cells(token)
        if current and used + width > limit:
            lines.append("".join(current))
            current, used, limit = [], 0, room
        current.append(token)
        used += width
    lines.append("".join(current))
    return lines


def _hard_wrap(prefix: str, tokens: list[str], width: int) -> list[str]:
    """``prefix`` and then ``tokens``, never changing a character, continued with ``┆``."""
    room = max(width - len(_CONTINUED), 8)
    first_room = max(width - len(prefix), 8)
    chunks = _wrap_tokens(tokens, first_room, room)
    return [prefix + chunks[0], *(_CONTINUED + chunk for chunk in chunks[1:])]


def _value_lines(label: str, value: str, width: int) -> list[str]:
    shown = value.replace("\\", "/") if isinstance(value, ExactPath) else value
    escaped = _needs_escapes(shown, lines=False)
    prefix = f"{label}: " + ("escaped " if escaped else "")
    tokens = ['"', *_tokens(shown, escaped=escaped), '"']
    return _hard_wrap(prefix, tokens, width)


def _text_lines(label: str, text: str, width: int) -> list[str]:
    if text == "":
        return [f"{label}: (empty)"]
    escaped = _needs_escapes(text, lines=True)
    rows = text.split("\n")
    ends_with_break = rows[-1] == ""
    if ends_with_break:
        rows.pop()
    facts = [
        f"{len(rows)} line" + ("" if len(rows) == 1 else "s"),
        f"{len(text)} characters",
        "ends with a line break" if ends_with_break else "no line break at the end",
    ]
    lines = [f"{label} ({', '.join(facts)}):"]
    if escaped:
        lines += textwrap.wrap(
            "(Characters that cannot be seen are shown as escapes such as \\t or \\x1b, "
            "and each backslash as \\\\.)",
            width,
        )
    room = max(width - len(_GUTTER), 8)
    for row in rows:
        chunks = _wrap_tokens(_tokens(row, escaped=escaped, trailing=True), room, room)
        lines.append(_GUTTER + chunks[0])
        lines += [_CONTINUED + chunk for chunk in chunks[1:]]
    return lines


def _arguments_lines(label: str, arguments: ExactArguments, width: int) -> list[str]:
    if not arguments:
        return [f"{label}: (none)"]
    lines = [f"{label} ({len(arguments)}, each passed exactly as shown):"]
    for number, argument in enumerate(arguments, start=1):
        lines += _value_lines(f"  [{number}]", argument, width)
    return lines


def _detail_lines(label: str, value: DetailValue, width: int) -> list[str]:
    label = escape_line(label)
    if isinstance(value, ExactArguments):
        return _arguments_lines(label, value, width)
    if isinstance(value, ExactText):
        return _text_lines(label, value, width)
    if isinstance(value, ExactValue):
        return _value_lines(label, value, width)
    return _hard_wrap(f"{label}: ", list(escape_line(str(value))), width)


def _paragraph(text: str, width: int) -> list[str]:
    """Server-written prose, word-wrapped."""
    return textwrap.wrap(escape_line(text), width, break_on_hyphens=False) or [""]


def render_approval(request: ApprovalRequest, limits: DisplayLimits, *, closing: str = "") -> str:
    """The complete question for ``request``, laid out for a dialog with ``limits``.

    Raises:
        ApprovalTooLargeError: If the complete question does not fit ``limits``. It is
            never shortened instead.
    """
    width = limits.width
    lines = _paragraph(
        f"Claude, through {request.client}, asks to run an action that needs your approval.",
        width,
    )
    lines.append("")
    lines += _hard_wrap("Action: ", list(escape_line(request.operation)), width)
    lines += _hard_wrap(
        "Tool: ", list(escape_line(f"{request.tool} (risk: {request.risk})")), width
    )
    lines += _paragraph("What it means: " + request.consequences, width)
    if request.details:
        lines.append("")
        for label, value in request.details:
            lines += _detail_lines(label, value, width)
    lines.append("")
    if request.scope == "session":
        lines += _paragraph(
            f"Approving also allows further '{request.capability}' actions for up to "
            f"{request.session_minutes:g} minutes, without asking again and without showing "
            "them to you.",
            width,
        )
    lines += _paragraph(
        "This is the complete request: nothing in it has been shortened. It comes from the "
        "AI model, which may have been influenced by files, web pages, or windows it has "
        "seen. Approve only if you want exactly this to happen.",
        width,
    )
    if closing:
        lines += ["", *_paragraph(closing, width)]
    message = "\n".join(lines)
    if len(lines) > limits.max_lines or len(message) > limits.max_chars:
        raise ApprovalTooLargeError(len(lines), len(message), limits)
    return message


class ApprovalChannel(Protocol):
    name: str
    closing: str
    """A last line the channel's dialog needs, such as the question its buttons answer."""

    def limits(self) -> DisplayLimits:
        """How much this channel's dialog can show in full, now."""
        ...

    async def request_approval(self, request: ApprovalRequest, message: str) -> ApprovalDecision:
        """Show ``message`` (``render_approval`` of ``request``) to a human and wait.

        Must never answer ``APPROVED`` on anyone's behalf.
        """
        ...


class UnavailableChannel:
    name = "none"
    closing = ""

    def limits(self) -> DisplayLimits:
        return CLIENT_DIALOG_LIMITS

    async def request_approval(self, request: ApprovalRequest, message: str) -> ApprovalDecision:
        return ApprovalDecision.UNAVAILABLE


# The client's dialog: MCP form elicitation.


class ApprovalForm(BaseModel):
    # Closed: an answer with any other field does not match the form, so it is not approval.
    model_config = ConfigDict(extra="forbid", strict=True)

    decision: Literal["approve", "deny"] = Field(
        description="Choose 'approve' to let this action run, or 'deny' to refuse it."
    )


def client_supports_form_elicitation(ctx: Context) -> bool:
    """Whether the connected client declared form-mode elicitation.

    An ``elicitation`` capability with neither ``form`` nor ``url`` is the older spelling of
    form mode. Anything else, including no declared capabilities, is no.
    """
    try:
        capabilities = ctx.client_capabilities
    except ValueError:
        return False
    elicitation = capabilities.elicitation if capabilities is not None else None
    if elicitation is None:
        return False
    return elicitation.form is not None or elicitation.url is None


class ElicitationChannel:
    """Asks through the client while the call waits (MCP 2025-11-25 and earlier)."""

    name = "client"
    closing = ""

    def __init__(self, ctx: Context) -> None:
        self._ctx = ctx

    def limits(self) -> DisplayLimits:
        return CLIENT_DIALOG_LIMITS

    async def request_approval(self, request: ApprovalRequest, message: str) -> ApprovalDecision:
        if not client_supports_form_elicitation(self._ctx):
            return ApprovalDecision.UNAVAILABLE
        try:
            answer = await self._ctx.elicit(message, ApprovalForm)
        except ValueError:
            # Accepted, but without content or with content that is not the form.
            return ApprovalDecision.INVALID
        except Exception as exc:
            logger.warning("elicitation failed: %s", type(exc).__name__)
            return ApprovalDecision.UNAVAILABLE
        if answer.action == "accept":
            data = getattr(answer, "data", None)
            if isinstance(data, ApprovalForm):
                if data.decision == "approve":
                    return ApprovalDecision.APPROVED
                return ApprovalDecision.DENIED
            return ApprovalDecision.INVALID
        if answer.action == "decline":
            return ApprovalDecision.DENIED
        if answer.action == "cancel":
            return ApprovalDecision.CANCELLED
        return ApprovalDecision.INVALID


def decision_from_responses(responses: Mapping[str, object] | None, key: str) -> ApprovalDecision:
    """The human's answer in a 2026-07-28 retry. Anything unclear is not approval."""
    from mcp.types import ElicitResult

    response = responses.get(key) if responses else None
    if not isinstance(response, ElicitResult):
        return ApprovalDecision.INVALID
    return decision_from_elicit_result(response)


def decision_from_elicit_result(response: ElicitResult) -> ApprovalDecision:
    if response.action == "decline":
        return ApprovalDecision.DENIED
    if response.action == "cancel":
        return ApprovalDecision.CANCELLED
    if response.action != "accept" or response.content is None:
        return ApprovalDecision.INVALID
    try:
        form = ApprovalForm.model_validate(response.content, strict=True)
    except ValidationError:
        return ApprovalDecision.INVALID
    return ApprovalDecision.APPROVED if form.decision == "approve" else ApprovalDecision.DENIED


# A dialog on this Mac.

DialogAnswer = Literal["yes", "no", "dismissed", "unavailable"]


@dataclass
class DialogHandle:
    """Lets another thread close an open dialog, which then counts as No."""

    timeout_seconds: float = 120
    """How long the dialog may stay up on its own, even if nobody closes it."""
    _lock: threading.Lock = field(default_factory=threading.Lock)
    _cancel: Callable[[], None] | None = None
    _closed: bool = False

    def opened(self, cancel: Callable[[], None]) -> bool:
        """Record how to withdraw the open dialog. False if it was closed before it opened."""
        with self._lock:
            self._cancel = cancel
            return not self._closed

    def close(self) -> None:
        # Cancelled under the lock, so it cannot run after ``finished`` released the dialog.
        with self._lock:
            self._closed = True
            if self._cancel is not None:
                self._cancel()

    def finished(self) -> None:
        """The dialog is about to be released: from now on ``close`` must not touch it."""
        with self._lock:
            self._cancel = None

    @property
    def closed(self) -> bool:
        with self._lock:
            return self._closed


ShowDialog = Callable[[str, DialogHandle], DialogAnswer]


class DesktopDialogChannel:
    """A two-button alert on this Mac's screen, shown for the server process."""

    name = "desktop_dialog"
    closing = "Allow this action? Allow runs it; Don't Allow refuses it."

    def __init__(
        self,
        show: ShowDialog | None = None,
        *,
        timeout_seconds: float = 120,
        limits: DisplayLimits | None = None,
    ) -> None:
        self._show = show or show_mac_dialog
        self._timeout = timeout_seconds
        self._limits = limits

    def limits(self) -> DisplayLimits:
        return self._limits if self._limits is not None else desktop_dialog_limits()

    async def request_approval(self, request: ApprovalRequest, message: str) -> ApprovalDecision:
        handle = DialogHandle(timeout_seconds=self._timeout)
        answer: DialogAnswer = "dismissed"
        timed_out = False
        try:
            with anyio.move_on_after(self._timeout) as scope:
                answer = await anyio.to_thread.run_sync(
                    self._show, message, handle, abandon_on_cancel=True
                )
            timed_out = scope.cancelled_caught
        finally:
            # On timeout or cancellation the dialog is still open in its thread: withdraw it.
            if timed_out or answer == "dismissed":
                handle.close()
        if timed_out:
            return ApprovalDecision.TIMED_OUT
        if answer == "yes" and not handle.closed:
            return ApprovalDecision.APPROVED
        if answer == "unavailable":
            return ApprovalDecision.UNAVAILABLE
        if answer == "no":
            return ApprovalDecision.DENIED
        return ApprovalDecision.CANCELLED


def desktop_dialog_limits() -> DisplayLimits:
    """How much the Mac alert shows in full. Fixed: the alert wraps text at a fixed width."""
    return DEFAULT_DESKTOP_DIALOG_LIMITS


def desktop_dialog_available() -> bool:
    """Whether this process runs in a logged-in graphical session that can show an alert.

    False over SSH, in a background session, or before login: there is no window server
    session to show the alert in, so nobody could answer it.
    """
    try:
        session = _cg.CGSessionCopyCurrentDictionary()
    except (AttributeError, OSError):
        return False
    if not session:
        return False
    _cf.CFRelease(session)
    return True


import ctypes  # noqa: E402

_cf = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
_cg = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
_cg.CGSessionCopyCurrentDictionary.restype = ctypes.c_void_p
_cg.CGSessionCopyCurrentDictionary.argtypes = []
_cf.CFRelease.argtypes = [ctypes.c_void_p]
_cf.CFRelease.restype = None
_cf.CFStringCreateWithCString.restype = ctypes.c_void_p
_cf.CFStringCreateWithCString.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_uint32]
_cf.CFDictionaryCreate.restype = ctypes.c_void_p
_cf.CFDictionaryCreate.argtypes = [
    ctypes.c_void_p,
    ctypes.POINTER(ctypes.c_void_p),
    ctypes.POINTER(ctypes.c_void_p),
    ctypes.c_long,
    ctypes.c_void_p,
    ctypes.c_void_p,
]
_cf.CFUserNotificationCreate.restype = ctypes.c_void_p
_cf.CFUserNotificationCreate.argtypes = [
    ctypes.c_void_p,
    ctypes.c_double,
    ctypes.c_ulong,
    ctypes.POINTER(ctypes.c_int32),
    ctypes.c_void_p,
]
_cf.CFUserNotificationReceiveResponse.restype = ctypes.c_int32
_cf.CFUserNotificationReceiveResponse.argtypes = [
    ctypes.c_void_p,
    ctypes.c_double,
    ctypes.POINTER(ctypes.c_ulong),
]
_cf.CFUserNotificationCancel.restype = ctypes.c_int32
_cf.CFUserNotificationCancel.argtypes = [ctypes.c_void_p]

_UTF8 = 0x08000100
_CAUTION_ALERT_LEVEL = 2
_DEFAULT_RESPONSE = 0
_ALTERNATE_RESPONSE = 1
_RESPONSE_MASK = 0x3


def answer_from_response(received: int, flags: int, *, closed: bool) -> DialogAnswer:
    """What the alert's answer means. Only the "Allow" button (the alternate one) is yes.

    The default button ("Don't Allow") is what Return presses. A withdrawn alert (timeout,
    cancellation) answers with the cancel response, or fails to answer at all.
    """
    if received != 0 or closed:
        return "dismissed"
    response = flags & _RESPONSE_MASK
    if response == _ALTERNATE_RESPONSE:
        return "yes"
    if response == _DEFAULT_RESPONSE:
        return "no"
    return "dismissed"


def _constant(name: str) -> int:
    value = ctypes.c_void_p.in_dll(_cf, name).value
    if not value:
        raise OSError(f"CoreFoundation has no {name}")
    return value


def _cf_string(text: str) -> int:
    # NUL cannot be shown and would end the C string early; the approval text never has one
    # (render_approval escapes control characters), but never let it truncate silently.
    if "\x00" in text:
        raise ValueError("dialog text must not contain NUL")
    value = _cf.CFStringCreateWithCString(None, text.encode("utf-8"), _UTF8)
    if not value:
        raise OSError("cannot create the dialog text")
    return value  # type: ignore[no-any-return]


def show_mac_dialog(text: str, handle: DialogHandle) -> DialogAnswer:
    """Show the alert and wait for an answer. "Allow" is the only answer that is yes."""
    try:
        pairs = [
            ("kCFUserNotificationAlertHeaderKey", APPROVAL_DIALOG_TITLE),
            ("kCFUserNotificationAlertMessageKey", text),
            # The default button answers Return: it must be the refusal.
            ("kCFUserNotificationDefaultButtonTitleKey", "Don't Allow"),
            ("kCFUserNotificationAlternateButtonTitleKey", "Allow"),
        ]
        keys = [_constant(key) for key, _value in pairs]
    except (OSError, ValueError):
        return "unavailable"
    values: list[int] = []
    try:
        for _key, label in pairs:
            values.append(_cf_string(label))
    except (OSError, ValueError):
        for created in values:
            _cf.CFRelease(created)
        return "unavailable"
    key_array = (ctypes.c_void_p * len(keys))(*keys)
    value_array = (ctypes.c_void_p * len(values))(*values)
    dictionary = _cf.CFDictionaryCreate(
        None,
        key_array,
        value_array,
        len(keys),
        ctypes.addressof(ctypes.c_char.in_dll(_cf, "kCFTypeDictionaryKeyCallBacks")),
        ctypes.addressof(ctypes.c_char.in_dll(_cf, "kCFTypeDictionaryValueCallBacks")),
    )
    for created in values:
        _cf.CFRelease(created)
    if not dictionary:
        return "unavailable"
    error = ctypes.c_int32(0)
    notification = _cf.CFUserNotificationCreate(
        None,
        # Withdrawn by the system after this long even if this process is gone by then.
        float(max(handle.timeout_seconds, 1.0)),
        _CAUTION_ALERT_LEVEL,
        ctypes.byref(error),
        dictionary,
    )
    _cf.CFRelease(dictionary)
    if not notification or error.value != 0:
        if notification:
            _cf.CFRelease(notification)
        return "unavailable"
    try:
        if not handle.opened(lambda: _cf.CFUserNotificationCancel(notification)):
            _cf.CFUserNotificationCancel(notification)
            return "dismissed"
        flags = ctypes.c_ulong(0)
        received = _cf.CFUserNotificationReceiveResponse(notification, 0.0, ctypes.byref(flags))
        return answer_from_response(received, flags.value, closed=handle.closed)
    finally:
        handle.finished()
        # Withdrawing an answered alert is harmless; it guarantees none is left open.
        _cf.CFUserNotificationCancel(notification)
        _cf.CFRelease(notification)


__all__ = [
    "APPROVAL_DIALOG_TITLE",
    "CLIENT_DIALOG_LIMITS",
    "DEFAULT_DESKTOP_DIALOG_LIMITS",
    "ApprovalChannel",
    "ApprovalDecision",
    "ApprovalForm",
    "ApprovalRequest",
    "ApprovalTooLargeError",
    "DesktopDialogChannel",
    "DetailValue",
    "DialogHandle",
    "DisplayLimits",
    "ElicitationChannel",
    "ExactArguments",
    "ExactPath",
    "ExactText",
    "ExactValue",
    "UnavailableChannel",
    "client_supports_form_elicitation",
    "decision_from_responses",
    "desktop_dialog_available",
    "desktop_dialog_limits",
    "render_approval",
]
