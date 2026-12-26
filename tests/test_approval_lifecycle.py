"""Every approval question has one coherent life in the audit log, and ends with a reason.

With the client's dialog (MCP 2026-07-28) a question is asked in one call and answered in the
next: ``approval_requested`` (with an ``approval_id``), then exactly one end, linked by that
id: ``started``/``finished`` (``approved``), ``refused`` (``denied``, ``cancelled``,
``late_response``, ``unknown_approval``), or ``approval_ended`` when nobody answers
(``timed_out``, or ``cancelled`` when the server stops). No answer after the time limit
approves anything. Nothing in these records is an argument's value.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from mcp import Client
from mcp.types import ElicitResult

from service_support import Dialog, dialog_server_kwargs, service
from universal_ai_tools.audit import AuditLog, read_records
from universal_ai_tools.gate import Gate
from universal_ai_tools.server import create_server
from universal_ai_tools.tools import build_registry

APPROVE = ElicitResult(action="accept", content={"decision": "approve"})
DENY = ElicitResult(action="accept", content={"decision": "deny"})
CANCEL = ElicitResult(action="cancel")
SECRET = "lifecycle-secret-content"  # noqa: S105 - a marker, not a password
WRITE = {"path": "docs/new.txt", "content": SECRET}
TIMEOUT = 120


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    root = tmp_path / "workspace"
    (root / "docs").mkdir(parents=True)
    return root


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class _Ctx:
    """A 2026-07-28 client that answers an InputRequiredResult in a second call."""

    protocol_version = "2026-07-28"
    request_id = "1"

    def __init__(self, state: str | None = None, answer: ElicitResult | None = None) -> None:
        self.session = type("Session", (), {"can_send_request": False, "client_params": None})()
        self.client_capabilities = type(
            "Caps", (), {"elicitation": type("E", (), {"form": {}, "url": None})()}
        )()
        self.request_state = state
        self.input_responses = {"approval": answer} if answer is not None else None


def _gate(tmp_path: Path, workspace: Path, clock: _Clock) -> Gate:
    config = service(
        tmp_path / "state",
        workspace,
        {"filesystem": {"write": True}, "approval": {"timeout_seconds": TIMEOUT}},
    )
    return Gate(
        config,
        build_registry(config),
        audit=AuditLog(tmp_path / "state" / "audit.jsonl"),
        clock=clock,
    )


def _records(tmp_path: Path) -> list[dict[str, Any]]:
    return read_records(tmp_path / "state" / "audit.jsonl", limit=1000)


def _log(tmp_path: Path) -> str:
    return (tmp_path / "state" / "audit.jsonl").read_text(encoding="utf-8")


async def _ask(gate: Gate) -> str:
    asked = await gate.call("write_file", WRITE, _Ctx())  # type: ignore[arg-type]
    state = asked.request_state  # type: ignore[union-attr]
    assert isinstance(state, str)
    return state


async def _answer(gate: Gate, state: str, answer: ElicitResult) -> Any:
    return await gate.call("write_file", WRITE, _Ctx(state, answer))  # type: ignore[arg-type]


def _ends(found: list[dict[str, Any]], approval_id: object) -> list[dict[str, Any]]:
    return [r for r in found if r.get("approval_id") == approval_id and r["event"] != "started"][1:]


@pytest.mark.anyio
async def test_an_approved_question_ends_in_the_call_it_allowed(
    tmp_path: Path, workspace: Path
) -> None:
    gate = _gate(tmp_path, workspace, _Clock())
    await _answer(gate, await _ask(gate), APPROVE)

    requested, started, finished = _records(tmp_path)
    assert (requested["event"], requested["status"]) == ("approval_requested", "waiting")
    assert requested["expires_in_seconds"] == TIMEOUT
    assert requested["approval_id"] == started["approval_id"] == finished["approval_id"]
    assert (started["event"], finished["event"]) == ("started", "finished")
    assert finished["reason"] == "approved"
    assert finished["status"] == "succeeded"
    assert SECRET not in _log(tmp_path)


@pytest.mark.anyio
@pytest.mark.parametrize(("answer", "reason"), [(DENY, "denied"), (CANCEL, "cancelled")])
async def test_a_refused_question_ends_with_its_reason(
    tmp_path: Path, workspace: Path, answer: ElicitResult, reason: str
) -> None:
    gate = _gate(tmp_path, workspace, _Clock())
    with pytest.raises(Exception, match="not approved"):
        await _answer(gate, await _ask(gate), answer)

    requested, refused = _records(tmp_path)
    assert refused["approval_id"] == requested["approval_id"]
    assert (refused["event"], refused["reason"]) == ("refused", reason)
    assert not (workspace / "docs" / "new.txt").exists()


@pytest.mark.anyio
async def test_an_unanswered_question_ends_as_timed_out(tmp_path: Path, workspace: Path) -> None:
    clock = _Clock()
    gate = _gate(tmp_path, workspace, clock)
    await _ask(gate)
    clock.now += TIMEOUT - 1
    await gate.call("list_files", {"path": "."})  # not yet expired: nothing ends
    assert [r["event"] for r in _records(tmp_path)] == ["approval_requested", "finished"]

    clock.now += 1
    await gate.call("list_files", {"path": "."})  # any later call ends it
    requested, _, ended, _ = _records(tmp_path)
    assert ended["event"] == "approval_ended"
    assert (ended["status"], ended["reason"]) == ("unanswered", "timed_out")
    assert ended["approval_id"] == requested["approval_id"]
    assert ended["arguments_sha256"] == requested["arguments_sha256"]
    assert ended["target"] == requested["target"]


@pytest.mark.anyio
@pytest.mark.parametrize("swept_first", [False, True])
async def test_a_late_yes_approves_nothing(
    tmp_path: Path, workspace: Path, swept_first: bool
) -> None:
    clock = _Clock()
    gate = _gate(tmp_path, workspace, clock)
    state = await _ask(gate)
    clock.now += TIMEOUT
    if swept_first:  # another call ended the question before the answer came
        await gate.call("list_files", {"path": "."})

    with pytest.raises(Exception, match="after the time limit"):
        await _answer(gate, state, APPROVE)

    found = _records(tmp_path)
    approval_id = found[0]["approval_id"]
    ended, refused = _ends(found, approval_id)
    assert (ended["event"], ended["reason"]) == ("approval_ended", "timed_out")
    assert (refused["event"], refused["reason"]) == ("refused", "late_response")
    assert not any(r["event"] == "started" for r in found)
    assert not (workspace / "docs" / "new.txt").exists()
    # And it cannot be used later either.
    with pytest.raises(Exception, match="no longer pending"):
        await _answer(gate, state, APPROVE)
    assert not (workspace / "docs" / "new.txt").exists()


@pytest.mark.anyio
async def test_a_made_up_or_mismatched_answer_is_recorded_as_unknown(
    tmp_path: Path, workspace: Path
) -> None:
    gate = _gate(tmp_path, workspace, _Clock())
    with pytest.raises(Exception, match="no longer pending"):
        await _answer(gate, json.dumps({"approval": "made-up"}), APPROVE)
    [forged] = _records(tmp_path)
    assert (forged["reason"], "approval_id" in forged) == ("unknown_approval", False)

    state = await _ask(gate)
    other = {"path": "docs/other.txt", "content": SECRET}
    with pytest.raises(Exception, match="no longer pending"):
        await gate.call("write_file", other, _Ctx(state, APPROVE))  # type: ignore[arg-type]
    _, requested, mismatched = _records(tmp_path)
    # The question it answered is named, so its life ends here.
    assert mismatched["approval_id"] == requested["approval_id"]
    assert mismatched["reason"] == "unknown_approval"
    assert list((workspace / "docs").iterdir()) == []


@pytest.mark.anyio
async def test_questions_open_when_the_server_stops_end_as_cancelled(
    tmp_path: Path, workspace: Path
) -> None:
    gate = _gate(tmp_path, workspace, _Clock())
    await _ask(gate)
    gate.expire_pending(stopping=True)
    gate.expire_pending(stopping=True)  # once only

    requested, ended = _records(tmp_path)
    assert ended["approval_id"] == requested["approval_id"]
    assert (ended["event"], ended["reason"]) == ("approval_ended", "cancelled")


# The non-deferred channels: the answer comes within the call.


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("answer", "reason"),
    [("yes", "approved"), ("no", "denied"), ("dismissed", "cancelled")],
)
async def test_the_mac_dialog_answer_is_the_reason(
    tmp_path: Path, workspace: Path, answer: Any, reason: str
) -> None:
    config = service(tmp_path / "state", workspace, {"filesystem": {"write": True}})
    server = create_server(config, **dialog_server_kwargs(Dialog(answer)))

    async with Client(server) as client:
        await client.call_tool("write_file", WRITE)

    assert _records(tmp_path)[-1]["reason"] == reason
    assert SECRET not in _log(tmp_path)
