"""``verify_files``: one read-only check of deliverables before work is reported as done.

Each file is reported, whatever happens to the others: present and passing, missing,
refused by the workspace rules, damaged, too small, or without an expected text. The
documents checked here are made with ``document_writer`` and by hand, so a damaged package
is one this project's writer would never produce.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any

import anyio
import pytest
from mcp import Client

from service_support import service
from support import link_file, write
from universal_ai_tools import verification
from universal_ai_tools.config import ENV_ENABLE_WRITE_TOOLS, ENV_WORKSPACE, load_config
from universal_ai_tools.document_writer import CreateDocumentInput, build
from universal_ai_tools.filesystem import DEFAULT_LIMITS, FilesystemLimits
from universal_ai_tools.server import create_server
from universal_ai_tools.tools import ToolInputError, ToolRisk, build_registry
from universal_ai_tools.verification import VerifyFilesInput, VerifyFilesResult, verify_files
from universal_ai_tools.workspace import FileTooLargeError, Workspace


def document(**raw: Any) -> bytes:
    return build(CreateDocumentInput.model_validate(raw, strict=True))[1]


@pytest.fixture
def root(tmp_path: Path) -> Path:
    path = tmp_path / "workspace"
    write(path / "report.md", "# Report\n\nRevenue  grew\n  by 12%.\n")
    write(
        path / "report.docx",
        document(
            path="r.docx", markdown="# Report\n\n| Vendor | Price |\n|---|---|\n| Acme | 12 |"
        ),
    )
    write(
        path / "prices.xlsx",
        document(
            path="t.xlsx", sheets=[{"name": "A", "rows": [["Acme", 12]]}, {"name": "B", "rows": []}]
        ),
    )
    write(path / "deck.pptx", document(path="d.pptx", slides=[{"title": "One"}, {"title": "Two"}]))
    write(path / "empty.txt", b"")
    write(path / "scan.pdf", b"%PDF-1.7\n\x00\x01binary")
    write(path / "broken.docx", b"PK\x03\x04 not really a zip")
    return path


@pytest.fixture
def workspace(root: Path) -> Workspace:
    return Workspace(root)


def check(workspace: Workspace, *files: dict[str, Any], **options: Any) -> VerifyFilesResult:
    arguments = VerifyFilesInput.model_validate({"files": list(files), **options}, strict=True)
    return verify_files(workspace, arguments, limits=DEFAULT_LIMITS)


def test_good_files_pass_with_evidence(workspace: Workspace, root: Path) -> None:
    result = check(
        workspace,
        {"path": "report.md", "contains": ["revenue grew by 12%"]},
        {"path": "report.docx", "contains": ["Acme | 12", "REPORT"]},
        {"path": "prices.xlsx", "contains": ["acme"], "min_sections": 2},
        {"path": "deck.pptx", "contains": ["Two"], "min_sections": 2},
    )

    assert (result.all_ok, result.passed, result.failed) == (True, 4, 0)
    by_path = {item.path: item for item in result.files}
    assert by_path["report.md"].format == "text"
    assert by_path["report.docx"].sections == 1
    assert by_path["prices.xlsx"].sections == 2
    assert by_path["deck.pptx"].format == "pptx"
    for item in result.files:
        assert item.readable is True
        assert item.problems == []
        assert item.missing_text == []
        assert item.sha256 == hashlib.sha256((root / item.path).read_bytes()).hexdigest()
        assert item.size_bytes == (root / item.path).stat().st_size


def test_missing_text_fails_and_is_named(workspace: Workspace) -> None:
    result = check(workspace, {"path": "report.md", "contains": ["Revenue grew", "Profit"]})

    [item] = result.files
    assert item.ok is False
    assert result.all_ok is False
    assert item.missing_text == ["Profit"]
    assert item.problems == ["1 of 2 expected texts not found"]


def test_case_counts_only_when_asked(workspace: Workspace) -> None:
    assert check(workspace, {"path": "report.md", "contains": ["REVENUE"]}).all_ok is True
    strict = check(workspace, {"path": "report.md", "contains": ["REVENUE"]}, case_sensitive=True)
    assert strict.all_ok is False


def test_too_few_sections_fail(workspace: Workspace) -> None:
    result = check(
        workspace,
        {"path": "deck.pptx", "min_sections": 3},
        {"path": "report.md", "min_sections": 1},
    )

    assert [item.problems for item in result.files] == [
        ["has 2 sections, fewer than 3"],
        ["sections apply only to .docx, .xlsx, and .pptx files that open"],
    ]


def test_every_file_is_reported_whatever_happens_to_the_others(
    workspace: Workspace, root: Path, tmp_path: Path
) -> None:
    write(tmp_path / "outside.md", "secret")
    link_file(root / "link.md", tmp_path / "outside.md")
    write(root / "two-names.md", "x")
    os.link(root / "two-names.md", root / "second-name.md")
    write(root / ".env", "KEY=1")
    (root / "folder").mkdir()

    result = check(
        workspace,
        {"path": "nowhere/missing.docx"},
        {"path": "folder"},
        {"path": "link.md"},
        {"path": "two-names.md"},
        {"path": ".env"},
        {"path": "../outside.md"},
        {"path": "report.md"},
    )

    assert (result.all_ok, result.passed, result.failed) == (False, 1, 6)
    missing, folder, link, hard, secret, outside, good = result.files
    assert (missing.exists, missing.problems) == (False, ["does not exist"])
    assert (folder.exists, folder.type) == (True, "directory")
    assert link.ok is False
    assert link.sha256 is None
    assert "link" in link.problems[0]
    assert hard.ok is False
    assert "hard-linked" in hard.problems[0]
    assert (secret.exists, secret.sha256) == (None, None)
    assert secret.problems[0].startswith("refused:")
    assert outside.exists is None
    assert "'..'" in outside.problems[0]
    assert good.ok is True
    assert "secret" not in result.model_dump_json()


def test_a_damaged_document_is_unreadable(workspace: Workspace) -> None:
    [item] = check(workspace, {"path": "broken.docx", "contains": ["x"]}).files

    assert (item.exists, item.readable, item.ok) == (True, False, False)
    assert item.problems[0].startswith("does not open as .docx: 'broken.docx' is damaged")
    assert item.missing_text == []  # nothing to search


def test_other_formats_are_checked_for_existence_and_size_only(workspace: Workspace) -> None:
    plain, searched = check(
        workspace, {"path": "scan.pdf"}, {"path": "scan.pdf", "contains": ["x"]}
    ).files

    assert (plain.ok, plain.format, plain.readable) == (True, "other", None)
    assert searched.ok is False
    assert searched.problems == [
        "its text cannot be checked here (binary, PDF, or image); for a PDF use Read"
    ]


def test_an_empty_file_fails_unless_allowed(workspace: Workspace) -> None:
    default, allowed = check(
        workspace, {"path": "empty.txt"}, {"path": "empty.txt", "min_bytes": 0}
    ).files

    assert default.problems == ["is 0 bytes, less than the 1 expected"]
    assert allowed.ok is True


def test_unsafe_characters_in_reported_texts_are_escaped(workspace: Workspace) -> None:
    [item] = check(workspace, {"path": "report.md", "contains": ["bell\x07"]}).files
    assert item.missing_text == ["bell\\x07"]


def test_the_read_budget_is_shared_by_the_whole_call(
    workspace: Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(verification, "MAX_TOTAL_BYTES", 60)
    first, second = check(workspace, {"path": "report.md"}, {"path": "report.md"}).files

    assert first.ok is True
    assert second.ok is False
    assert second.problems == ["content not checked: the 60 bytes one call may read are used up"]


def test_a_response_over_the_limit_is_refused(workspace: Workspace) -> None:
    arguments = VerifyFilesInput.model_validate({"files": [{"path": "report.md"}]}, strict=True)
    with pytest.raises(FileTooLargeError, match="check fewer files"):
        verify_files(workspace, arguments, limits=FilesystemLimits(max_response_bytes=100))


@pytest.mark.parametrize(
    "raw",
    [
        {"files": []},
        {"files": [{"path": "a"}] * 21},
        {"files": [{"path": "a", "contains": ["x"] * 21}]},
        {"files": [{"path": "a", "contains": [""]}]},
        {"files": [{"path": "a", "min_bytes": -1}]},
        {"files": [{"path": "a", "min_sections": 0}]},
        {"files": [{"path": "a", "extra": True}]},
        {"files": [{"path": "a"}], "case_sensitive": "yes"},
    ],
)
def test_bad_requests_are_refused(raw: dict[str, Any], tmp_path: Path, root: Path) -> None:
    registry = build_registry(service(tmp_path / "state", root))
    with pytest.raises(ToolInputError):
        registry.invoke("verify_files", raw)


def test_verify_files_is_a_read_only_file_mode_tool(tmp_path: Path, root: Path) -> None:
    registry = build_registry(service(tmp_path / "state", root))
    spec = registry.get("verify_files")

    assert spec.risk is ToolRisk.READ_ONLY
    assert spec.annotations.read_only_hint is True
    assert spec.annotations.idempotent_hint is True
    environment = load_config({ENV_WORKSPACE: str(root), ENV_ENABLE_WRITE_TOOLS: "true"})
    assert "verify_files" not in build_registry(environment)


def test_over_mcp_the_check_runs_unasked_and_is_audited_by_path(tmp_path: Path, root: Path) -> None:
    config = service(tmp_path / "state", root)

    async def call() -> dict[str, Any]:
        async with Client(create_server(config)) as client:
            result = await client.call_tool(
                "verify_files", {"files": [{"path": "report.md", "contains": ["Revenue"]}]}
            )
            assert result.is_error is False
            assert result.structured_content is not None
            content: dict[str, Any] = result.structured_content
            return content

    assert anyio.run(call)["all_ok"] is True
    assert config.audit_path is not None
    records = [json.loads(line) for line in config.audit_path.read_text().splitlines()]
    finished = [r for r in records if r["event"] == "finished" and r["tool"] == "verify_files"]
    assert finished[-1]["target"] == {"paths": ["report.md"], "files": 1}
    assert finished[-1]["status"] == "succeeded"
    assert "Revenue" not in config.audit_path.read_text()
