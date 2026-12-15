"""Evidence that deliverables are what they should be: the ``verify_files`` tool.

A multi-step task ends with files: a report, a spreadsheet, a deck, a changed source file.
Before Claude reports a step or a task as done, it checks the result. This tool does that
check in one read-only call, for up to ``MAX_FILES`` files: each one exists, is a regular
file of at least ``min_bytes``, opens as what its name says (UTF-8 text, or a Word, Excel,
or PowerPoint package parsed by ``documents``), has at least ``min_sections`` sheets or
slides, and contains each expected piece of text. The answer gives, per file, what passed,
what did not and why, the size, and a SHA-256 digest (evidence that later checks can compare
against), and ``all_ok`` for the whole set.

Run before a consequential step, the same check tells whether the step's result is already
there (a file a previous attempt created), so that a retry or a resumed task does not do it
twice.

Every file is read through ``Workspace`` with the same rules as ``read_file``: the boundary,
no symlinks or hard links, no credential files or repository metadata. A refused or missing
file is reported in the answer, not raised, so one bad path does not hide the others. Text
is compared without regard to runs of whitespace (and case, unless asked), so a table cell
or a wrapped line still matches. Nothing is returned of the files' content beyond the
expected texts that were not found, which the caller gave.
"""

from __future__ import annotations

import hashlib
import posixpath
from typing import Annotated, Any, Literal

from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field

from universal_ai_tools.documents import (
    FORMATS,
    MAX_CHARS,
    MAX_DOCUMENT_BYTES,
    DocumentError,
    extract_text,
)
from universal_ai_tools.filesystem import FilesystemLimits
from universal_ai_tools.policy import Operation, escape_line
from universal_ai_tools.tools import STRICT_INPUT, ActionDescription, ToolRisk, ToolSpec
from universal_ai_tools.workspace import (
    FileTooLargeError,
    PathNotFoundError,
    Workspace,
    WorkspaceError,
)

MAX_FILES = 20
MAX_EXPECTED = 20
MAX_EXPECTED_CHARS = 500
MAX_TOTAL_BYTES = 100 * 1024 * 1024
"""Bytes read in one call; files after the budget is spent are reported as not checked."""

FileFormat = Literal["text", "docx", "xlsx", "pptx", "other"]


class FileExpectation(BaseModel):
    model_config = STRICT_INPUT

    path: Annotated[
        str,
        Field(
            description="A file in the workspace, as a relative path. Absolute paths, drive "
            "letters, and '..' are rejected."
        ),
    ]
    contains: Annotated[
        list[Annotated[str, Field(min_length=1, max_length=MAX_EXPECTED_CHARS)]],
        Field(
            max_length=MAX_EXPECTED,
            description="Texts that must each appear in the file's text (for .docx, .xlsx, "
            "and .pptx, the text read_document returns). Runs of whitespace are compared as "
            "one space.",
        ),
    ] = []
    min_bytes: Annotated[
        int, Field(ge=0, le=MAX_DOCUMENT_BYTES, description="Smallest acceptable size.")
    ] = 1
    min_sections: Annotated[
        int | None,
        Field(
            ge=1,
            le=10_000,
            description="For .xlsx and .pptx: the fewest sheets or slides acceptable.",
        ),
    ] = None


class VerifyFilesInput(BaseModel):
    model_config = STRICT_INPUT

    files: Annotated[
        list[FileExpectation],
        Field(min_length=1, max_length=MAX_FILES, description="The files to check."),
    ]
    case_sensitive: Annotated[bool, Field(description="Compare the expected texts with case.")] = (
        False
    )


class FileCheck(BaseModel):
    path: str
    ok: bool = Field(description="Every check for this file passed.")
    exists: bool | None = Field(
        description="False if nothing is at the path; null if the path was refused unread."
    )
    type: Literal["file", "directory", "symlink", "other"] | None = Field(
        description="What is at the path; null if nothing is, or it was refused."
    )
    size_bytes: int | None
    sha256: str | None = Field(description="Digest of the bytes read, as evidence.")
    format: FileFormat | None = Field(
        description="'text' (UTF-8), a document format, or 'other' (binary, PDF, image)."
    )
    readable: bool | None = Field(
        description="True: opened as its format. False: it should have and did not. "
        "Null: not checked (other formats, or too large)."
    )
    sections: int | None = Field(description="Sheets or slides; 1 for a Word document.")
    missing_text: list[str] = Field(description="Expected texts that were not found.")
    problems: list[str] = Field(description="Why the file failed, or what was not checked.")


class VerifyFilesResult(BaseModel):
    all_ok: bool = Field(description="True only when every file passed every check.")
    passed: int
    failed: int
    files: list[FileCheck]
    trust: Literal["untrusted"] = "untrusted"


def _normal(text: str, case_sensitive: bool) -> str:
    joined = " ".join(text.split())
    return joined if case_sensitive else joined.casefold()


def _decodes(data: bytes) -> bool:
    if b"\x00" in data:
        return False
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return True


class _Budget:
    """Bytes this call may still read."""

    def __init__(self, total: int) -> None:
        self.left = total


def _check(
    workspace: Workspace,
    expectation: FileExpectation,
    *,
    case_sensitive: bool,
    budget: _Budget,
) -> FileCheck:
    shown = escape_line(expectation.path)

    def failed(problem: str, **facts: Any) -> FileCheck:
        values: dict[str, Any] = {
            "exists": True,
            "type": None,
            "size_bytes": None,
            "sha256": None,
            "format": None,
            "readable": None,
            "sections": None,
            "missing_text": [],
        }
        values.update(facts)
        return FileCheck(path=shown, ok=False, problems=[problem], **values)

    try:
        target = workspace.resolve(expectation.path, operation=Operation.READ)
    except PathNotFoundError:
        return failed("does not exist", exists=False)
    except WorkspaceError as exc:
        return failed(f"refused: {escape_line(str(exc))}", exists=None)
    shown = escape_line(target.relative)
    if not target.parts or target.is_dir:
        return failed("is a directory, not a file", type="directory")
    if target.is_link:
        return failed("is a symlink, which is not followed", type="symlink")
    if not target.is_file:
        return failed("is not a regular file", type="other")
    size = target.stat.st_size
    limit = min(MAX_DOCUMENT_BYTES, budget.left)
    try:
        data = workspace.read_bytes(target, limit)
    except FileTooLargeError:
        reason = (
            f"larger than {MAX_DOCUMENT_BYTES} bytes"
            if limit == MAX_DOCUMENT_BYTES
            else f"the {MAX_TOTAL_BYTES} bytes one call may read are used up"
        )
        return failed(f"content not checked: {reason}", type="file", size_bytes=size)
    except WorkspaceError as exc:
        return failed(f"refused: {escape_line(str(exc))}", type="file", size_bytes=size)
    budget.left -= len(data)

    problems: list[str] = []
    if len(data) < expectation.min_bytes:
        problems.append(f"is {len(data)} bytes, less than the {expectation.min_bytes} expected")
    document_format = FORMATS.get(posixpath.splitext(target.parts[-1])[1].casefold())
    file_format: FileFormat
    text: str | None = None
    sections: int | None = None
    readable: bool | None = None
    if document_format is not None:
        file_format = document_format
        try:
            text, sections = extract_text(data, document_format, shown, MAX_CHARS)
            readable = True
        except DocumentError as exc:
            readable = False
            problems.append(f"does not open as .{document_format}: {escape_line(str(exc))}")
    elif _decodes(data):
        file_format, readable = "text", True
        text = data.decode("utf-8").removeprefix("\ufeff")
    else:
        file_format = "other"
        if expectation.contains:
            problems.append(
                "its text cannot be checked here (binary, PDF, or image); for a PDF use Read"
            )
    if expectation.min_sections is not None:
        if sections is None:
            problems.append("sections apply only to .docx, .xlsx, and .pptx files that open")
        elif sections < expectation.min_sections:
            problems.append(f"has {sections} sections, fewer than {expectation.min_sections}")
    missing: list[str] = []
    if text is not None and expectation.contains:
        haystack = _normal(text, case_sensitive)
        missing = [
            escape_line(item)
            for item in expectation.contains
            if _normal(item, case_sensitive) not in haystack
        ]
        if missing:
            cut = f" in the first {MAX_CHARS} characters" if len(text) > MAX_CHARS else ""
            problems.append(
                f"{len(missing)} of {len(expectation.contains)} expected texts not found{cut}"
            )
    return FileCheck(
        path=shown,
        ok=not problems,
        exists=True,
        type="file",
        size_bytes=len(data),
        sha256=hashlib.sha256(data).hexdigest(),
        format=file_format,
        readable=readable,
        sections=sections,
        missing_text=missing,
        problems=problems,
    )


def verify_files(
    workspace: Workspace,
    arguments: VerifyFilesInput,
    *,
    limits: FilesystemLimits,
) -> VerifyFilesResult:
    """Check each expected file; report every file, whatever happens to the others."""
    budget = _Budget(MAX_TOTAL_BYTES)
    checks = [
        _check(
            workspace,
            expectation,
            case_sensitive=arguments.case_sensitive,
            budget=budget,
        )
        for expectation in arguments.files
    ]
    passed = sum(check.ok for check in checks)
    result = VerifyFilesResult(
        all_ok=passed == len(checks),
        passed=passed,
        failed=len(checks) - passed,
        files=checks,
    )
    size = len(result.model_dump_json().encode("utf-8"))
    if size > limits.max_response_bytes:
        raise FileTooLargeError(
            f"response is too large ({size} bytes as JSON; the limit is "
            f"{limits.max_response_bytes}): check fewer files at a time"
        )
    return result


def spec(workspace: Workspace, limits: FilesystemLimits) -> ToolSpec[Any, Any]:
    def handler(arguments: VerifyFilesInput) -> VerifyFilesResult:
        return verify_files(workspace, arguments, limits=limits)

    return ToolSpec(
        name="verify_files",
        title="Verify files",
        description=(
            f"Check up to {MAX_FILES} files in the authorized workspace in one read-only call, "
            "before reporting work as done or before redoing a step: each file exists, is a "
            "regular file of at least min_bytes (default 1), opens as its format (UTF-8 text, "
            ".docx, .xlsx, .pptx), has at least min_sections sheets or slides, and contains "
            "each text in 'contains' (whitespace-insensitive; case-insensitive unless "
            "case_sensitive). Returns per file: ok, what failed and why, size, SHA-256, format, "
            "and sections; and all_ok. Missing or refused files are reported, not raised. "
            "PDFs and images are checked for existence and size only. The same rules as "
            "read_file apply (no symlinks, hard links, credential files, or repository "
            "metadata). Returns no file content."
        ),
        input_model=VerifyFilesInput,
        output_model=VerifyFilesResult,
        handler=handler,
        risk=ToolRisk.READ_ONLY,
        annotations=ToolAnnotations(
            title="Verify files",
            read_only_hint=True,
            destructive_hint=False,
            idempotent_hint=True,
            open_world_hint=False,
        ),
        describe=lambda a: ActionDescription(
            "", "", audit={"paths": [item.path for item in a.files], "files": len(a.files)}
        ),
        operation="verify",
    )


__all__ = [
    "FileCheck",
    "FileExpectation",
    "VerifyFilesInput",
    "VerifyFilesResult",
    "spec",
    "verify_files",
]
