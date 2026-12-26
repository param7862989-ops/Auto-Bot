"""``create_document``: new Word, Excel, and PowerPoint files in the workspace.

Each package is checked as a package (every part well-formed XML, every part typed, every
relationship pointing at a part that exists, the ids PowerPoint requires), then read back
with ``documents`` (the reader from the same project), and, for Word, by macOS's own
``textutil`` when it is there: a reader this project did not write. Refusals are checked for
when they happen (before anything is asked, for bad content) and for what they leave behind
(nothing). Opening the files in Microsoft Office, Pages, Numbers, or Keynote is not tested
here; that is a Phase 4 manual check.
"""

from __future__ import annotations

import io
import json
import re
import shutil
import subprocess
import zipfile
from pathlib import Path
from typing import Any
from xml.etree import ElementTree

import anyio
import pytest
from mcp import Client
from mcp.types import TextContent

from service_support import Dialog, dialog_server_kwargs, service
from support import link_directory, write
from universal_ai_tools import document_writer
from universal_ai_tools.audit import read_records
from universal_ai_tools.config import ENV_ENABLE_WRITE_TOOLS, ENV_WORKSPACE, load_config
from universal_ai_tools.document_writer import (
    CreateDocumentInput,
    build,
    column_letters,
    create_document,
    describe,
    render,
)
from universal_ai_tools.documents import extract_text, read_document
from universal_ai_tools.filesystem import DEFAULT_LIMITS
from universal_ai_tools.server import create_server
from universal_ai_tools.tools import ToolInputError, ToolRisk, build_registry
from universal_ai_tools.workspace import (
    FileTooLargeError,
    LinkRefusedError,
    PolicyRefusedError,
    Workspace,
    WorkspaceError,
)

REPORT = """# Quarterly report

## Summary

Sales grew **12%** this *quarter*; see [the data](https://example.com/data) and `x = 1`.
The second line joins the same paragraph.

- First point
- Second point
  - A detail
1. Step one
2. Step two

| Region | Total |
|---|---|
| North | 40 |
| South \\| East | 60 |

> A quoted remark.

```
code line
    indented
```

### Sources

1. Source A, https://example.org/a
"""

READ_BACK = """# Quarterly report
## Summary
Sales grew 12% this quarter; see the data (https://example.com/data) and x = 1. The second \
line joins the same paragraph.
- First point
- Second point
- A detail
- Step one
- Step two
Region | Total
North | 40
South | East | 60

A quoted remark.
code line
indented
### Sources
- Source A, https://example.org/a"""


def arguments(**raw: Any) -> CreateDocumentInput:
    return CreateDocumentInput.model_validate(raw, strict=True)


def parts(data: bytes) -> dict[str, bytes]:
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        return {info.filename: archive.read(info) for info in archive.infolist()}


def tree(data: bytes) -> ElementTree.Element:
    # S314: parses only packages these tests just built, never a file from elsewhere.
    return ElementTree.fromstring(data)  # noqa: S314


def local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def assert_valid_package(data: bytes) -> dict[str, bytes]:
    """Every part parses; every part has a content type; every relationship resolves."""
    found = parts(data)
    assert next(iter(found)) == "[Content_Types].xml"
    trees = {name: tree(content) for name, content in found.items()}
    types = trees["[Content_Types].xml"]
    defaults = {e.get("Extension") for e in types if local(e.tag) == "Default"}
    overrides = {e.get("PartName", "") for e in types if local(e.tag) == "Override"}
    for name in found:
        if name != "[Content_Types].xml":
            assert f"/{name}" in overrides or name.rsplit(".", 1)[-1] in defaults, name
    assert {o.lstrip("/") for o in overrides} <= set(found)
    for name, relations in trees.items():
        if not name.endswith(".rels"):
            continue
        folder = name.split("_rels/")[0]
        ids = [relation.get("Id") for relation in relations]
        assert len(ids) == len(set(ids)), name
        for relation in relations:
            assert relation.get("TargetMode") != "External"
            target = (folder + (relation.get("Target") or "")).split("/")
            resolved: list[str] = []
            for piece in target:
                if piece == "..":
                    resolved.pop()
                elif piece:
                    resolved.append(piece)
            assert "/".join(resolved) in found, (name, relation.get("Target"))
    return found


@pytest.fixture
def root(tmp_path: Path) -> Path:
    path = tmp_path / "workspace"
    (path / "out").mkdir(parents=True)
    return path


@pytest.fixture
def workspace(root: Path) -> Workspace:
    return Workspace(root)


# Word.


def test_markdown_becomes_a_word_document_that_reads_back_in_order() -> None:
    document_format, data, sections, headings = build(arguments(path="r.docx", markdown=REPORT))

    assert (document_format, sections) == ("docx", 1)
    assert headings == ["Quarterly report", "Summary", "Sources"]
    found = assert_valid_package(data)
    assert {"word/document.xml", "word/styles.xml", "word/numbering.xml"} <= set(found)
    text, _ = extract_text(data, "docx", "r.docx", 100_000)
    assert text == READ_BACK


def test_inline_formatting_becomes_runs() -> None:
    markdown = (
        "**bold** and *italic* and _also_ and `a*b*c` and snake_case_name and 5 * 3 * 2 and "
        "\\*not italic\\* and [same](same) and <https://example.org/x>"
    )
    _, data, _, _ = build(arguments(path="r.docx", markdown=markdown))
    body = parts(data)["word/document.xml"].decode()

    assert '<w:rPr><w:b/></w:rPr><w:t xml:space="preserve">bold</w:t>' in body
    assert '<w:rPr><w:i/></w:rPr><w:t xml:space="preserve">italic</w:t>' in body
    assert '<w:rPr><w:i/></w:rPr><w:t xml:space="preserve">also</w:t>' in body
    assert 'w:ascii="Courier New"' in body
    text, _ = extract_text(data, "docx", "r.docx", 100_000)
    assert text == (
        "bold and italic and also and a*b*c and snake_case_name and 5 * 3 * 2 and *not "
        "italic* and same and https://example.org/x"
    )


def test_xml_special_characters_are_escaped_not_interpreted() -> None:
    markdown = '# A <b>tag</b> & "quotes"\n\n| <x> | & |\n'
    _, data, _, headings = build(arguments(path="r.docx", markdown=markdown))

    assert_valid_package(data)
    text, _ = extract_text(data, "docx", "r.docx", 100_000)
    assert text.splitlines()[:2] == ['# A <b>tag</b> & "quotes"', "<x> | &"]
    assert headings == ['A <b>tag</b> & "quotes"']


def test_every_numbered_list_starts_at_one() -> None:
    markdown = "1. a\n2. b\n\nBetween.\n\n1. c\n\n- x\n\n3. d\n"
    _, data, _, _ = build(arguments(path="r.docx", markdown=markdown))
    found = parts(data)
    numbering = tree(found["word/numbering.xml"])
    body = found["word/document.xml"].decode()

    definitions = [e for e in numbering if local(e.tag) == "abstractNum"]
    lists = {
        e.get(f"{{{e.tag.split('}')[0][1:]}}}numId"): e[0].get(f"{{{e.tag.split('}')[0][1:]}}}val")
        for e in numbering
        if local(e.tag) == "num"
    }
    # Bullets (1) plus one definition per numbered list, each list its own definition.
    assert len(definitions) == 3
    assert lists == {"1": "0", "2": "1", "3": "2"}
    used = re.findall(r'<w:numId w:val="(\d+)"/>', body)
    assert used == ["2", "2", "3", "1", "3"]  # the list after the bullet continues: Markdown


def test_tables_are_padded_separated_and_followed_by_a_paragraph() -> None:
    markdown = "| a | b | c |\n| d |\n\n| e |\n"
    _, data, _, _ = build(arguments(path="r.docx", markdown=markdown))
    body = tree(parts(data)["word/document.xml"])
    blocks = [local(child.tag) for child in body[0]]

    assert blocks == ["tbl", "p", "tbl", "p", "sectPr"]
    first = body[0][0]
    rows = [child for child in first if local(child.tag) == "tr"]
    assert [len([c for c in row if local(c.tag) == "tc"]) for row in rows] == [3, 3]


def test_a_markdown_rule_or_blank_text_is_not_content() -> None:
    for markdown in ("", "   \n\n", "---\n***\n"):
        with pytest.raises(ValueError, match="no content"):
            arguments(path="r.docx", markdown=markdown)


@pytest.mark.skipif(shutil.which("textutil") is None, reason="macOS textutil is not available")
def test_macos_reads_the_word_document(tmp_path: Path) -> None:
    """``textutil`` is Apple's converter (Cocoa's Word importer): a reader we did not write."""
    _, data, _, _ = build(arguments(path="r.docx", markdown=REPORT))
    path = write(tmp_path / "r.docx", data)
    textutil = shutil.which("textutil")
    assert textutil is not None

    run = subprocess.run(
        [textutil, "-convert", "txt", "-stdout", str(path)],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )

    assert run.returncode == 0, run.stderr
    lines = [line.strip() for line in run.stdout.splitlines() if line.strip()]
    assert lines[:2] == ["Quarterly report", "Summary"]
    for expected in ("First point", "Step two", "South | East", "A quoted remark.", "Sources"):
        assert any(expected in line for line in lines), expected


# Excel.

SHEETS: list[dict[str, Any]] = [
    {
        "name": "Comparison",
        "rows": [
            ["Vendor", "Price", "In stock", "Note"],
            ["Acme", 12.5, True, '=HYPERLINK("http://evil.example","click")'],
            ["Bolt", 3, False, None],
            ["Crate", 9007199254740991, None, "line one\nline two"],
            ["Dyne", -0.25, None, "x" * 80],
        ],
    },
    {"name": "Left out", "rows": [["File", "Reason"], ["broken.docx", "damaged"]], "header": False},
    {"name": "Empty", "rows": []},
]


def test_rows_become_a_workbook_that_reads_back() -> None:
    document_format, data, sections, names = build(arguments(path="t.xlsx", sheets=SHEETS))

    assert (document_format, sections, names) == ("xlsx", 3, ["Comparison", "Left out", "Empty"])
    assert_valid_package(data)
    text, counted = extract_text(data, "xlsx", "t.xlsx", 100_000)
    assert counted == 3
    assert text.splitlines()[:6] == [
        "## Sheet 'Comparison'",
        "1\tVendor\tPrice\tIn stock\tNote",
        '2\tAcme\t12.5\tTRUE\t=HYPERLINK("http://evil.example","click")',
        "3\tBolt\t3\tFALSE",
        "4\tCrate\t9007199254740991\t\tline one line two",
        f"5\tDyne\t-0.25\t\t{'x' * 80}",
    ]


def test_cells_keep_their_types_and_text_is_never_a_formula() -> None:
    _, data, _, _ = build(arguments(path="t.xlsx", sheets=SHEETS))
    found = parts(data)
    sheet = found["xl/worksheets/sheet1.xml"].decode()
    strings = found["xl/sharedStrings.xml"].decode()

    assert "<f>" not in sheet  # no formula anywhere
    assert "<f " not in sheet
    assert "=HYPERLINK(" in strings  # stored as plain text
    assert '<c r="B2"><v>12.5</v></c>' in sheet
    assert '<c r="C2" t="b"><v>1</v></c>' in sheet
    assert '<c r="B3"><v>3</v></c>' in sheet
    assert '<c r="D3"' not in sheet  # null: no cell
    # A whole number Excel would round is kept as text, digit for digit.
    assert '<c r="B4" t="s">' in sheet
    assert "9007199254740991" in strings


@pytest.mark.parametrize(
    "number",
    [
        2**53,
        -(2**53),
        12345678901234567890,  # what was meant
        12345678901234567000,  # what Claude Code sends for it: refused just the same
    ],
)
def test_a_whole_number_a_client_may_have_rounded_is_refused(number: int) -> None:
    with pytest.raises(ValueError, match="may already have changed its last digits"):
        arguments(path="t.xlsx", sheets=[{"name": "S", "rows": [[number]]}])


def test_whole_numbers_every_client_keeps_exactly_are_written_digit_for_digit() -> None:
    edge = 2**53 - 1
    rows = [[edge, -edge, 10**15 - 1, True, 1.2345678901234567e19, "12345678901234567890"]]
    sheets = [{"name": "S", "rows": rows, "header": False}]
    _, data, _, _ = build(arguments(path="t.xlsx", sheets=sheets))
    found = parts(data)
    sheet = found["xl/worksheets/sheet1.xml"].decode()
    strings = found["xl/sharedStrings.xml"].decode()
    # Past 15 digits Excel would round a number, so these are text, exactly as sent.
    assert ">9007199254740991</t>" in strings
    assert ">-9007199254740991</t>" in strings
    assert '<c r="C1"><v>999999999999999</v></c>' in sheet  # 15 digits: a number
    assert '<c r="D1" t="b"><v>1</v></c>' in sheet  # true is not a whole number here
    assert '<c r="E1"><v>1.2345678901234567e+19</v></c>' in sheet  # a decimal: approximate
    assert ">12345678901234567890</t>" in strings  # text keeps every digit


def test_the_schema_says_to_send_long_numbers_as_text() -> None:
    # A JavaScript client (Claude Code) turns 12345678901234567890 into 12345678901234567000
    # before the server sees it, so the schema the client reads has to say so.
    rows = CreateDocumentInput.model_json_schema()["$defs"]["SheetInput"]["properties"]["rows"]
    assert "more than 15 digits" in rows["description"]
    assert "beyond 9007199254740991 is refused" in rows["description"]
    sheets = [{"name": "IDs", "rows": [["12345678901234567890"]]}]
    _, data, _, _ = build(arguments(path="t.xlsx", sheets=sheets))
    assert "12345678901234567890" in parts(data)["xl/sharedStrings.xml"].decode()


@pytest.mark.parametrize(
    ("text", "stored"),
    [
        ("_x0041_", "_x005F_x0041_"),
        ("a_x0041_b_x000a_c", "a_x005F_x0041_b_x005F_x000a_c"),
        ("_x0041_x0042_", "_x005F_x0041_x005F_x0042_"),  # two that share an underscore
        ("_x005F_x0041_", "_x005F_x005F_x005F_x0041_"),  # text that is itself an escape
        ("snake_case __init__ _", "snake_case __init__ _"),
        ("caf\u00e9_\u6771\u4eac_\U0001f600", "caf\u00e9_\u6771\u4eac_\U0001f600"),
        ("\u00e9_x00E9_\U0001f600", "\u00e9_x005F_x00E9_\U0001f600"),
        ("_x004_ _x00411_ _x0041 x0041_ _xZZZZ_ _X0041_",) * 2,  # not escapes: left alone
        ("_xD83D_", "_x005F_xD83D_"),
    ],
)
def test_text_that_looks_like_an_excel_escape_stays_literal(text: str, stored: str) -> None:
    """Excel reads _xHHHH_ in a cell or sheet name as one character (ST_Xstring)."""
    sheet = {"name": text[:31], "header": False, "rows": [[text]]}
    _, data, _, _ = build(arguments(path="t.xlsx", sheets=[sheet]))
    found = parts(data)

    [cell] = [e.text for e in tree(found["xl/sharedStrings.xml"]).iter() if local(e.tag) == "t"]
    assert cell == stored
    if len(text) <= 31:
        names = [e.get("name") for e in tree(found["xl/workbook.xml"]).iter()]
        assert stored in names
    read_back, _ = extract_text(data, "xlsx", "t.xlsx", 1000)
    assert read_back.splitlines() == [f"## Sheet '{text[:31]}'", f"1\t{text}"]


def test_word_and_powerpoint_text_needs_no_such_escape() -> None:
    _, word, _, _ = build(arguments(path="t.docx", markdown="see a_x0041_b"))
    _, slides, _, _ = build(arguments(path="t.pptx", slides=[{"title": "a_x0041_b"}]))

    assert b"a_x0041_b" in parts(word)["word/document.xml"]
    assert b"a_x0041_b" in parts(slides)["ppt/slides/slide1.xml"]


def test_the_header_is_bold_and_frozen_and_long_text_wraps() -> None:
    _, data, _, _ = build(arguments(path="t.xlsx", sheets=SHEETS))
    found = parts(data)
    first = found["xl/worksheets/sheet1.xml"].decode()
    second = found["xl/worksheets/sheet2.xml"].decode()

    assert '<c r="A1" s="1" t="s">' in first
    assert 'state="frozen"' in first
    assert 'tabSelected="1"' in first
    assert '<c r="D4" s="2" t="s">' in first  # a line break: wrapped
    assert '<c r="D5" s="2" t="s">' in first  # longer than a column: wrapped
    assert 'state="frozen"' not in second  # header: False
    assert ' s="1"' not in second
    widths = re.findall(r'<col min="(\d+)" max="\d+" width="(\d+)"', first)
    assert widths == [("1", "8"), ("2", "18"), ("3", "10"), ("4", "60")]
    assert '<dimension ref="A1:D5"/>' in first


def test_column_letters() -> None:
    assert [column_letters(n) for n in (0, 25, 26, 51, 52, 701, 702)] == [
        "A", "Z", "AA", "AZ", "BA", "ZZ", "AAA",
    ]  # fmt: skip


@pytest.mark.parametrize(
    ("sheets", "message"),
    [
        ([{"name": "A", "rows": []}, {"name": "a", "rows": []}], "repeats an earlier sheet"),
        ([{"name": "a/b", "rows": []}], "may not contain"),
        ([{"name": "'quoted'", "rows": []}], "apostrophe"),
        ([{"name": "History", "rows": []}], "reserved"),
        ([{"name": "x" * 32, "rows": []}], "at most 31"),
        ([{"name": "S", "rows": [[float("nan")]]}], "not a finite number"),
        ([{"name": "S", "rows": [[float("inf")]]}], "not a finite number"),
        ([{"name": "S", "rows": [["a\x01b"]]}], r"U\+0001"),
        ([{"name": "S", "rows": [["1"] * 201]}], "at most 200"),
        ([], "at least 1"),
    ],
)
def test_bad_sheets_are_refused(sheets: list[dict[str, Any]], message: str) -> None:
    with pytest.raises(ValueError, match=message):
        arguments(path="t.xlsx", sheets=sheets)


def test_too_many_cells_are_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(document_writer, "MAX_CELLS", 3)
    with pytest.raises(ValueError, match="too many cells: 4"):
        arguments(path="t.xlsx", sheets=[{"name": "S", "rows": [[1, 2], [3, 4]]}])


# PowerPoint.

SLIDES: list[dict[str, Any]] = [
    {"title": "Findings", "subtitle": "December 2026"},
    {"title": "Key points", "bullets": ["One", "  Detail", "    Fine print", "Two & <three>"]},
    {"title": "Questions?"},
]


def test_slides_become_a_presentation_that_reads_back() -> None:
    document_format, data, sections, titles = build(
        arguments(path="d.pptx", title="Deck", slides=SLIDES)
    )

    assert (document_format, sections, titles) == (
        "pptx",
        3,
        ["Findings", "Key points", "Questions?"],
    )
    found = assert_valid_package(data)
    text, counted = extract_text(data, "pptx", "d.pptx", 100_000)
    assert counted == 3
    assert text.split("\n") == [
        "## Slide 1", "Findings", "December 2026", "",
        "## Slide 2", "Key points", "One", "Detail", "Fine print", "Two & <three>", "",
        "## Slide 3", "Questions?",
    ]  # fmt: skip
    core = found["docProps/core.xml"].decode()
    assert "<dc:title>Deck</dc:title>" in core


def test_slides_use_the_right_layouts_levels_and_ids() -> None:
    _, data, _, _ = build(arguments(path="d.pptx", slides=SLIDES))
    found = parts(data)

    def layout_of(number: int) -> str:
        rels = found[f"ppt/slides/_rels/slide{number}.xml.rels"].decode()
        found_layout = re.search(r"slideLayout(\d)\.xml", rels)
        assert found_layout is not None
        return found_layout.group(1)

    assert [layout_of(n) for n in (1, 2, 3)] == ["1", "2", "2"]
    second = found["ppt/slides/slide2.xml"].decode()
    assert re.findall(r'<a:pPr lvl="(\d)"/>', second) == ["1", "2"]
    assert "Two &amp; &lt;three&gt;" in second
    assert 'type="subTitle"' in found["ppt/slides/slide1.xml"].decode()
    assert '<p:ph idx="1"/>' not in found["ppt/slides/slide3.xml"].decode()  # title only
    presentation = found["ppt/presentation.xml"].decode()
    assert re.findall(r'<p:sldId id="(\d+)"', presentation) == ["256", "257", "258"]
    master = found["ppt/slideMasters/slideMaster1.xml"].decode()
    ids = [int(i) for i in re.findall(r'<p:sldLayoutId id="(\d+)"', master)]
    assert all(i > 2**31 for i in ids)
    assert len(set(ids)) == 2
    theme = tree(found["ppt/theme/theme1.xml"])
    for name in ("fillStyleLst", "lnStyleLst", "effectStyleLst", "bgFillStyleLst"):
        [styles] = [e for e in theme.iter() if local(e.tag) == name]
        assert len(styles) == 3, name  # the schema requires at least three


@pytest.mark.parametrize(
    ("slides", "message"),
    [
        ([{"title": "T", "subtitle": "S", "bullets": ["x"]}], "has no bullets"),
        ([{"title": "Two\nlines"}], "one line"),
        ([{"title": "T", "bullets": ["a\nb"]}], "one line"),
        ([{"title": "T", "bullets": ["      too deep"]}], "deeper than 3"),
        ([{"title": ""}], "at least 1"),
        ([{"title": "T", "bullets": ["x"] * 41}], "at most 40"),
    ],
)
def test_bad_slides_are_refused(slides: list[dict[str, Any]], message: str) -> None:
    with pytest.raises(ValueError, match=message):
        arguments(path="d.pptx", slides=slides)


# What the path and the fields must agree on.


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        ({"path": "r.docx", "sheets": [{"name": "S", "rows": []}]}, "takes 'markdown'"),
        ({"path": "t.xlsx", "markdown": "# x"}, "takes 'sheets'"),
        ({"path": "d.pptx", "markdown": "# x", "slides": [{"title": "T"}]}, "takes 'slides'"),
        ({"path": "r.docx"}, "takes 'markdown'"),
        ({"path": "r.doc", "markdown": "# x"}, "must end in .docx"),
        ({"path": "r.pdf", "markdown": "# x"}, "must end in .docx"),
        ({"path": "notes.md", "markdown": "# x"}, "use write_file"),
        ({"path": "docx", "markdown": "# x"}, "must end in .docx"),
        ({"path": "r.docx", "markdown": "# a\x0bb"}, r"character 4 \(U\+000B\)"),
        ({"path": "r.docx", "markdown": "# x\ud800"}, "valid string"),  # pydantic's own check
        ({"path": "r.docx", "markdown": "# x", "title": "a\nb"}, "one line"),
        ({"path": "r.docx", "markdown": "|" + " a |" * 64}, "more than 63 columns"),
        ({"path": "r.docx", "markdown": "# x", "extra": 1}, "Extra inputs"),
    ],
)
def test_inconsistent_or_unsafe_arguments_are_refused(raw: dict[str, Any], message: str) -> None:
    with pytest.raises(ValueError, match=message):
        CreateDocumentInput.model_validate(raw, strict=True)


def test_upper_case_extensions_are_accepted() -> None:
    assert build(arguments(path="R.DOCX", markdown="# x"))[0] == "docx"


def test_refusals_do_not_quote_the_content(tmp_path: Path, root: Path) -> None:
    """A refusal names the field and position, never the (possibly private) text."""
    registry = build_registry(service(tmp_path / "state", root, {"filesystem": {"write": True}}))
    with pytest.raises(ToolInputError) as caught:
        registry.invoke("create_document", {"path": "r.docx", "markdown": "secret-value \x07"})
    assert "secret-value" not in str(caught.value)
    assert "character 14 (U+0007)" in str(caught.value)


# Creating the file in the workspace.


def test_the_new_file_is_created_and_verified(workspace: Workspace, root: Path) -> None:
    result = create_document(workspace, arguments(path="out/r.docx", markdown=REPORT))

    assert result.path == "out/r.docx"
    assert result.verified is True
    assert result.verification == (
        "read back: identical bytes; opens as .docx with 1 document; all 3 headings found"
    )
    data = (root / "out" / "r.docx").read_bytes()
    assert result.bytes_written == len(data)
    assert read_document(workspace, "out/r.docx", limits=DEFAULT_LIMITS).content.startswith(
        "# Quarterly report"
    )


def test_a_read_back_that_differs_is_not_verified(
    workspace: Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = Workspace.read_bytes

    def tampered(self: Workspace, target: Any, max_bytes: int) -> bytes:
        return original(self, target, max_bytes) + b"x"

    monkeypatch.setattr(Workspace, "read_bytes", tampered)
    result = create_document(workspace, arguments(path="out/r.xlsx", sheets=SHEETS))

    assert result.verified is False
    assert result.verification == "the file read back differs from what was written"


def test_a_missing_heading_is_not_verified(
    workspace: Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(document_writer, "extract_text", lambda *a: ("nothing", 3))
    result = create_document(workspace, arguments(path="out/d.pptx", slides=SLIDES))

    assert result.verified is False
    assert result.verification == "3 of 3 headings or titles not found on reading"


def test_a_wrong_section_count_is_not_verified(
    workspace: Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(document_writer, "extract_text", lambda *a: ("Findings", 2))
    result = create_document(workspace, arguments(path="out/d.pptx", slides=SLIDES))

    assert result.verified is False
    assert result.verification == "read back 2 sections, expected 3"


def test_an_existing_file_is_never_overwritten(workspace: Workspace, root: Path) -> None:
    write(root / "out" / "r.docx", b"mine")
    with pytest.raises(WorkspaceError, match="already exists"):
        create_document(workspace, arguments(path="out/r.docx", markdown=REPORT))
    assert (root / "out" / "r.docx").read_bytes() == b"mine"


def test_the_workspace_rules_apply(workspace: Workspace, root: Path, tmp_path: Path) -> None:
    def attempt(path: str) -> None:
        create_document(workspace, arguments(path=path, markdown="# x"))

    with pytest.raises(WorkspaceError, match="parent directory does not exist"):
        attempt("missing/r.docx")
    with pytest.raises(WorkspaceError, match=r"'\.\.'"):
        attempt("../r.docx")
    with pytest.raises(WorkspaceError, match="relative"):
        attempt(str(root / "out" / "r.docx"))
    (tmp_path / "elsewhere").mkdir()
    link_directory(root / "linked", tmp_path / "elsewhere")
    with pytest.raises(LinkRefusedError):
        attempt("linked/r.docx")
    (root / ".git").mkdir()
    with pytest.raises(PolicyRefusedError):
        attempt(".git/r.docx")
    assert list((tmp_path / "elsewhere").iterdir()) == []
    assert sorted(p.name for p in root.rglob("*") if p.is_file()) == []


def test_a_document_over_the_size_limit_is_not_created(
    workspace: Workspace, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(document_writer, "MAX_DOCUMENT_BYTES", 1000)
    with pytest.raises(FileTooLargeError, match="the limit is 1000"):
        create_document(workspace, arguments(path="out/r.docx", markdown=REPORT))
    assert list((root / "out").iterdir()) == []


# The approval and the record.


def test_the_approval_shows_the_complete_content() -> None:
    sheets = describe(arguments(path="out/t.xlsx", title="Prices", sheets=SHEETS[:2]))
    assert sheets.operation == "Create new Excel workbook 'out/t.xlsx' (2 sheets, 7 rows)"
    labels = [label for label, _ in sheets.details]
    assert labels == ["Path", "Title", "Content"]
    content = str(sheets.details[2][1])
    assert content.splitlines()[:3] == [
        'Sheet "Comparison" (the first row is a header), 5 rows:',
        '["Vendor", "Price", "In stock", "Note"]',
        '["Acme", 12.5, true, "=HYPERLINK(\\"http://evil.example\\",\\"click\\")"]',
    ]
    assert 'Sheet "Left out", 2 rows:' in content
    assert sheets.audit == {"path": "out/t.xlsx", "format": "xlsx", "content_chars": len(content)}

    slides = render(arguments(path="d.pptx", slides=SLIDES))
    assert slides.splitlines() == [
        'Slide 1: "Findings"',
        '  subtitle: "December 2026"',
        'Slide 2: "Key points"',
        '  - "One"',
        '    - "Detail"',
        '      - "Fine print"',
        '  - "Two & <three>"',
        'Slide 3: "Questions?"',
    ]
    word = describe(arguments(path="r.docx", markdown=REPORT))
    assert word.details == (("Path", "r.docx"), ("Content", REPORT))
    assert "no macros, formulas" in word.consequences


def _server(root: Path, tmp_path: Path, answer: str = "yes") -> tuple[Any, Dialog, Path]:
    config = service(tmp_path / "state", root, {"filesystem": {"write": True}})
    dialog = Dialog(answer)  # type: ignore[arg-type]
    return create_server(config, **dialog_server_kwargs(dialog)), dialog, tmp_path / "state"


def test_over_mcp_a_document_is_approved_created_and_audited_without_content(
    root: Path, tmp_path: Path
) -> None:
    server, dialog, state = _server(root, tmp_path)

    async def call() -> dict[str, Any]:
        async with Client(server) as client:
            result = await client.call_tool(
                "create_document", {"path": "out/t.xlsx", "sheets": SHEETS}
            )
            assert result.is_error is False
            assert result.structured_content is not None
            content: dict[str, Any] = result.structured_content
            return content

    content = anyio.run(call)
    assert content["verified"] is True
    assert content["sections"] == 3
    [question] = dialog.asked
    assert "Create new Excel workbook 'out/t.xlsx'" in question
    assert '["Bolt", 3, false, null]' in question
    records = read_records(state / "audit.jsonl")
    finished = [r for r in records if r["event"] == "finished" and r["tool"] == "create_document"]
    assert finished[-1]["status"] == "succeeded"
    shown = render(arguments(path="out/t.xlsx", sheets=SHEETS))
    assert finished[-1]["target"] == {
        "path": "out/t.xlsx",
        "format": "xlsx",
        "content_chars": len(shown),  # the size of what was approved, never the content
    }
    log = (state / "audit.jsonl").read_text()
    assert "Acme" not in log
    assert "HYPERLINK" not in log


def test_over_mcp_a_denied_document_is_not_created(root: Path, tmp_path: Path) -> None:
    server, dialog, _ = _server(root, tmp_path, answer="no")

    async def call() -> str:
        async with Client(server) as client:
            result = await client.call_tool(
                "create_document", {"path": "out/r.docx", "markdown": "# Report"}
            )
            assert result.is_error is True
            return " ".join(c.text for c in result.content if isinstance(c, TextContent))

    assert "not approved" in anyio.run(call)
    assert len(dialog.asked) == 1
    assert list((root / "out").iterdir()) == []


def test_over_mcp_bad_content_is_refused_before_anything_is_asked(
    root: Path, tmp_path: Path
) -> None:
    server, dialog, _ = _server(root, tmp_path)

    async def call() -> str:
        async with Client(server) as client:
            result = await client.call_tool(
                "create_document", {"path": "out/t.xlsx", "markdown": "# x"}
            )
            assert result.is_error is True
            return " ".join(c.text for c in result.content if isinstance(c, TextContent))

    assert "takes 'sheets'" in anyio.run(call)
    assert dialog.asked == []


# Where the tool exists.


def test_create_document_is_a_file_mode_create_tool(tmp_path: Path, root: Path) -> None:
    registry = build_registry(service(tmp_path / "state", root, {"filesystem": {"write": True}}))
    spec = registry.get("create_document")

    assert spec.risk is ToolRisk.CREATE
    assert spec.capability == "filesystem"
    assert spec.annotations.read_only_hint is False
    assert spec.annotations.destructive_hint is False
    assert spec.annotations.idempotent_hint is False
    with pytest.raises(ToolInputError):
        registry.invoke("create_document", {"path": "r.docx", "markdown": 5})
    schema = spec.input_model.model_json_schema()
    assert schema["additionalProperties"] is False
    for nested in ("SheetInput", "SlideInput"):
        assert schema["$defs"][nested]["additionalProperties"] is False


def test_create_document_needs_file_writing_and_file_mode(tmp_path: Path, root: Path) -> None:
    assert "create_document" not in build_registry(service(tmp_path / "state", root))
    environment = load_config({ENV_WORKSPACE: str(root), ENV_ENABLE_WRITE_TOOLS: "true"})
    assert "create_document" not in build_registry(environment)


def test_rendered_values_are_json_so_nothing_is_ambiguous() -> None:
    content = render(arguments(path="t.xlsx", sheets=[{"name": 'a"b', "rows": [["1", 1]]}]))
    assert content.splitlines()[:2] == [
        'Sheet "a\\"b" (the first row is a header), 1 row:',
        '["1", 1]',
    ]
    assert json.loads(content.splitlines()[1]) == ["1", 1]
