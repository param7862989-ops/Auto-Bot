"""The filesystem operator's document and search additions: ``read_document`` and
``list_files(name_pattern=...)``.

Documents are built here as real Office Open XML packages (zip files of XML), the way Word,
Excel, and PowerPoint save them. Each reader is checked for the text it returns, in order,
and each refusal for the reason it gives: older formats, PDF, damaged and hostile packages
(a zip bomb, a DTD, hidden encodings, too many parts), and the workspace rules every file
tool keeps (links, hard links, credential names, paths outside).
"""

from __future__ import annotations

import io
import json
import os
import zipfile
from pathlib import Path

import anyio
import pytest
from mcp import Client

from service_support import service
from support import link_file, write
from universal_ai_tools import documents
from universal_ai_tools.config import ENV_WORKSPACE, load_config
from universal_ai_tools.documents import DocumentError, read_document
from universal_ai_tools.filesystem import DEFAULT_LIMITS, FilesystemLimits, list_files
from universal_ai_tools.server import create_server
from universal_ai_tools.tools import ToolInputError, build_registry
from universal_ai_tools.workspace import (
    FileTooLargeError,
    HardLinkError,
    InvalidPathError,
    LinkRefusedError,
    PolicyRefusedError,
    Workspace,
    WorkspaceError,
)

W = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
S = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'
R = 'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"'
P = 'xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main"'
A = 'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"'
REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
HEAD = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'


def rels(*relations: tuple[str, str, str]) -> str:
    items = "".join(
        f'<Relationship Id="{rid}" Type="{REL}/{kind}" Target="{target}"/>'
        for rid, kind, target in relations
    )
    return (
        f'{HEAD}<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/'
        f'relationships">{items}</Relationships>'
    )


def package(parts: dict[str, str | bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, content in parts.items():
            archive.writestr(name, content)
    return buffer.getvalue()


def docx(body: str) -> bytes:
    return package(
        {
            "[Content_Types].xml": f"{HEAD}<Types/>",
            "_rels/.rels": rels(("rId1", "officeDocument", "word/document.xml")),
            "word/document.xml": f"{HEAD}<w:document {W}><w:body>{body}</w:body></w:document>",
        }
    )


def para(text: str, style: str | None = None, listed: bool = False) -> str:
    properties = ""
    if style or listed:
        inner = (f'<w:pStyle w:val="{style}"/>' if style else "") + (
            "<w:numPr><w:numId w:val='1'/></w:numPr>" if listed else ""
        )
        properties = f"<w:pPr>{inner}</w:pPr>"
    return f"<w:p>{properties}<w:r><w:t xml:space='preserve'>{text}</w:t></w:r></w:p>"


WORD_BODY = (
    para("Quarterly report", "Title")
    + para("Summary", "Heading1")
    + "<w:p><w:r><w:t>Sales grew</w:t><w:tab/><w:t>12%</w:t><w:br/><w:t>this quarter.</w:t>"
    "</w:r></w:p>"
    + para("First point", listed=True)
    + "<w:tbl><w:tr><w:tc>"
    + para("Region")
    + "</w:tc><w:tc>"
    + para("Total")
    + "</w:tc></w:tr><w:tr><w:tc>"
    + para("North")
    + "</w:tc><w:tc>"
    + para("40")
    + "</w:tc></w:tr></w:tbl>"
    + para("Details", "Heading2")
)


def xlsx() -> bytes:
    workbook = (
        f'{HEAD}<workbook {S} {R}><sheets><sheet name="Budget" sheetId="1" r:id="rId1"/>'
        '<sheet name="Old" sheetId="2" state="hidden" r:id="rId2"/></sheets></workbook>'
    )
    shared = (
        f"{HEAD}<sst {S}><si><t>Item</t></si><si><r><t>Co</t></r><r><t>st</t></r></si>"
        "<si><t>Rent</t><rPh><t>renuto</t></rPh></si></sst>"
    )
    sheet1 = (
        f"{HEAD}<worksheet {S}><sheetData>"
        '<row r="1"><c r="A1" t="s"><v>0</v></c><c r="C1" t="s"><v>1</v></c></row>'
        '<row r="2"><c r="A2" t="s"><v>2</v></c><c r="C2"><v>1200.5</v></c>'
        '<c r="D2" t="b"><v>1</v></c></row>'
        '<row r="4"><c r="A4" t="inlineStr"><is><t>Total</t></is></c>'
        '<c r="C4"><f>SUM(C2:C3)</f><v>1200.5</v></c></row>'
        "</sheetData></worksheet>"
    )
    sheet2 = (
        f'{HEAD}<worksheet {S}><sheetData><row r="1"><c r="A1"><v>7</v></c></row>'
        "</sheetData></worksheet>"
    )
    return package(
        {
            "_rels/.rels": rels(("rId1", "officeDocument", "xl/workbook.xml")),
            "xl/workbook.xml": workbook,
            "xl/_rels/workbook.xml.rels": rels(
                ("rId1", "worksheet", "worksheets/sheet1.xml"),
                ("rId2", "worksheet", "/xl/worksheets/sheet2.xml"),
                ("rId3", "sharedStrings", "sharedStrings.xml"),
            ),
            "xl/sharedStrings.xml": shared,
            "xl/worksheets/sheet1.xml": sheet1,
            "xl/worksheets/sheet2.xml": sheet2,
        }
    )


def slide(*paragraphs: str) -> str:
    texts = "".join(f"<a:p><a:r><a:t>{text}</a:t></a:r></a:p>" for text in paragraphs)
    return (
        f"{HEAD}<p:sld {P} {A}><p:cSld><p:spTree><p:sp><p:txBody>{texts}</p:txBody></p:sp>"
        "</p:spTree></p:cSld></p:sld>"
    )


def pptx() -> bytes:
    # The slide order is the presentation's list, not the part names: slide2.xml comes first.
    presentation = (
        f'{HEAD}<p:presentation {P} {R}><p:sldIdLst><p:sldId id="256" r:id="rId2"/>'
        '<p:sldId id="257" r:id="rId1"/></p:sldIdLst></p:presentation>'
    )
    return package(
        {
            "_rels/.rels": rels(("rId1", "officeDocument", "ppt/presentation.xml")),
            "ppt/presentation.xml": presentation,
            "ppt/_rels/presentation.xml.rels": rels(
                ("rId1", "slide", "slides/slide1.xml"), ("rId2", "slide", "slides/slide2.xml")
            ),
            "ppt/slides/slide1.xml": slide("Second slide", "Closing words"),
            "ppt/slides/slide2.xml": slide("Welcome", "Agenda"),
            "ppt/slides/_rels/slide2.xml.rels": rels(
                ("rId1", "notesSlide", "../notesSlides/notesSlide1.xml")
            ),
            "ppt/notesSlides/notesSlide1.xml": slide("Speak slowly"),
        }
    )


@pytest.fixture
def root(tmp_path: Path) -> Path:
    path = tmp_path / "workspace"
    path.mkdir()
    return path.resolve()


@pytest.fixture
def workspace(root: Path) -> Workspace:
    return Workspace(load_config({ENV_WORKSPACE: str(root)}).workspace_root)


def read(workspace: Workspace, path: str, **options: int) -> documents.ReadDocumentResult:
    return read_document(workspace, path, limits=DEFAULT_LIMITS, **options)


# Reading documents.


def test_a_word_document_keeps_headings_lists_tables_and_order(
    workspace: Workspace, root: Path
) -> None:
    write(root / "report.docx", docx(WORD_BODY))

    result = read(workspace, "report.docx")

    assert result.format == "docx"
    assert result.sections == 1
    assert result.content.splitlines() == [
        "# Quarterly report",
        "## Summary",
        "Sales grew\t12%",
        "this quarter.",
        "- First point",
        "Region | Total",
        "North | 40",
        "",
        "### Details",
    ]
    assert result.truncated is False
    assert result.size_bytes == (root / "report.docx").stat().st_size


def test_a_workbook_gives_every_sheet_with_rows_in_place(workspace: Workspace, root: Path) -> None:
    write(root / "budget.xlsx", xlsx())

    result = read(workspace, "budget.xlsx")

    assert result.format == "xlsx"
    assert result.sections == 2
    assert result.content.splitlines() == [
        "## Sheet 'Budget'",
        "1\tItem\t\tCost",  # column B is empty; rich text runs are joined
        "2\tRent\t\t1200.5\tTRUE",  # the phonetic guide is left out
        "4\tTotal\t\t1200.5",  # a formula gives its saved value
        "",
        "## Sheet 'Old' (hidden)",  # found through an absolute target
        "1\t7",
    ]


def test_excel_character_escapes_are_decoded(workspace: Workspace, root: Path) -> None:
    sheet = (
        f"{HEAD}<worksheet {S}><sheetData>"
        '<row r="1"><c r="A1" t="inlineStr"><is><t>a_x0041_b</t></is></c>'
        '<c r="B1" t="str"><v>_x005F_x0041_</v></c>'
        '<c r="C1" t="inlineStr"><is><r><t>_x00</t></r><r><t>41_</t></r></is></c>'
        '<c r="D1" t="inlineStr"><is><t>one_x000D_\ntwo</t></is></c>'
        '<c r="E1" t="inlineStr"><is><t>_xD83D_</t></is></c></row>'
        "</sheetData></worksheet>"
    )
    write(
        root / "escapes.xlsx",
        package(
            {
                "_rels/.rels": rels(("rId1", "officeDocument", "xl/workbook.xml")),
                "xl/workbook.xml": f'{HEAD}<workbook {S} {R}><sheets><sheet name="S" '
                'sheetId="1" r:id="rId1"/></sheets></workbook>',
                "xl/_rels/workbook.xml.rels": rels(("rId1", "worksheet", "worksheets/s.xml")),
                "xl/worksheets/s.xml": sheet,
            }
        ),
    )

    content = read(workspace, "escapes.xlsx").content

    # Separate runs do not join into an escape; half a surrogate pair is not a character.
    assert content.splitlines()[1] == "1\taAb\t_x0041_\t_x0041_\tone two\t_xD83D_"


def test_a_presentation_follows_the_slide_list_and_includes_notes(
    workspace: Workspace, root: Path
) -> None:
    write(root / "deck.pptx", pptx())

    result = read(workspace, "deck.pptx")

    assert result.format == "pptx"
    assert result.sections == 2
    assert result.content.splitlines() == [
        "## Slide 1",
        "Welcome",
        "Agenda",
        "Notes:",
        "Speak slowly",
        "",
        "## Slide 2",
        "Second slide",
        "Closing words",
    ]


def test_long_text_is_cut_at_max_chars(workspace: Workspace, root: Path) -> None:
    write(root / "long.docx", docx("".join(para(f"Paragraph {n}") for n in range(2000))))

    result = read(workspace, "long.docx", max_chars=100)

    assert result.truncated is True
    assert len(result.content) == 100
    assert result.content.startswith("Paragraph 0\nParagraph 1\n")


def test_control_characters_in_a_document_are_escaped(workspace: Workspace, root: Path) -> None:
    write(root / "odd.docx", docx(para("before&#x9b;31mred&#x202e;after")))

    result = read(workspace, "odd.docx")

    assert "\x9b" not in result.content
    assert "\u202e" not in result.content
    assert result.escaped_characters == 2


def test_upper_case_extensions_are_read(workspace: Workspace, root: Path) -> None:
    write(root / "MEMO.DOCX", docx(para("Hello")))
    assert read(workspace, "MEMO.DOCX").content == "Hello"


# What is refused, and why.


@pytest.mark.parametrize(
    ("name", "content", "message"),
    [
        ("old.doc", b"\xd0\xcf\x11\xe0", "older binary Word file"),
        ("old.xls", b"\xd0\xcf\x11\xe0", "older binary Excel file"),
        ("paper.pdf", b"%PDF-1.7", "Read tool reads PDF"),
        ("notes.txt", b"text", "use read_file"),
        ("renamed.docx", b"just text", "not an Office Open XML file"),
        ("locked.docx", b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1", "password-protected"),
        ("broken.docx", b"PK\x03\x04 then nothing useful", "damaged"),
        ("empty.docx", package({"other.xml": "<x/>"}), "no Word document part"),
        ("bad.xlsx", package({"xl/workbook.xml": "<workbook"}), "not valid XML"),
    ],
)
def test_files_that_are_not_readable_documents_are_refused(
    workspace: Workspace, root: Path, name: str, content: bytes, message: str
) -> None:
    write(root / name, content)
    with pytest.raises(WorkspaceError, match=message):
        read(workspace, name)


def test_a_dtd_is_refused_before_parsing(workspace: Workspace, root: Path) -> None:
    """A billion-laughs or external-entity attack needs a DTD; Office XML never has one."""
    laughs = (
        '<?xml version="1.0"?><!DOCTYPE w:document [<!ENTITY a "aaaaaaaaaa">'
        '<!ENTITY b "&a;&a;&a;&a;&a;&a;&a;&a;&a;&a;">]>'
        f"<w:document {W}><w:body><w:p><w:r><w:t>&b;</w:t></w:r></w:p></w:body></w:document>"
    )
    external = (
        '<?xml version="1.0"?><!DOCTYPE d [<!ENTITY x SYSTEM "file:///etc/passwd">]>'
        f"<w:document {W}><w:body><w:p><w:r><w:t>&x;</w:t></w:r></w:p></w:body></w:document>"
    )
    for index, xml in enumerate((laughs, external)):
        write(root / f"dtd{index}.docx", package({"word/document.xml": xml}))
        with pytest.raises(DocumentError, match="declares a DTD"):
            read(workspace, f"dtd{index}.docx")


@pytest.mark.parametrize("encoding", ["utf-16", "utf-32"])
def test_a_dtd_hidden_in_another_encoding_is_refused(
    workspace: Workspace, root: Path, encoding: str
) -> None:
    xml = (
        f'<?xml version="1.0" encoding="{encoding}"?><!DOCTYPE d [<!ENTITY x "y">]>'
        f"<w:document {W}><w:body/></w:document>"
    ).encode(encoding)
    write(root / "wide.docx", package({"word/document.xml": xml}))
    with pytest.raises(DocumentError, match="not UTF-8 XML"):
        read(workspace, "wide.docx")


def test_a_declared_encoding_other_than_utf8_is_refused(workspace: Workspace, root: Path) -> None:
    """UTF-7 can spell '<!DOCTYPE' without those bytes."""
    xml = f'<?xml version="1.0" encoding="UTF-7"?>+ADw-!DOCTYPE d+AD4-<w:document {W}/>'
    write(root / "seven.docx", package({"word/document.xml": xml}))
    with pytest.raises(DocumentError, match="not UTF-8 XML"):
        read(workspace, "seven.docx")


def test_a_zip_bomb_stops_at_the_part_limit(
    workspace: Workspace, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(documents, "MAX_PART_BYTES", 10_000)
    body = para("x" * 50_000)  # compresses to almost nothing
    write(root / "bomb.docx", docx(body))
    assert (root / "bomb.docx").stat().st_size < 2_000
    with pytest.raises(DocumentError, match="over 10000 bytes unpacked"):
        read(workspace, "bomb.docx")


def test_many_parts_together_stop_at_the_total_limit(
    workspace: Workspace, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(documents, "MAX_UNPACKED_BYTES", 1_000)
    write(root / "deck.pptx", pptx())
    with pytest.raises(DocumentError, match="unpacks to more than 1000 bytes"):
        read(workspace, "deck.pptx")


def test_too_many_parts_are_refused(
    workspace: Workspace, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(documents, "MAX_MEMBERS", 3)
    write(root / "budget.xlsx", xlsx())
    with pytest.raises(DocumentError, match="more than 3 parts"):
        read(workspace, "budget.xlsx")


def test_a_file_over_the_size_limit_is_not_read(
    workspace: Workspace, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(documents, "MAX_DOCUMENT_BYTES", 100)
    write(root / "report.docx", docx(WORD_BODY))
    with pytest.raises(FileTooLargeError):
        read(workspace, "report.docx")


def test_relationships_cannot_point_outside_the_package(workspace: Workspace, root: Path) -> None:
    """Targets are names inside the zip, never files on disk; '..' past the top is ignored."""
    data = package(
        {
            "_rels/.rels": rels(("rId1", "officeDocument", "../../../../etc/passwd")),
            "word/document.xml": (
                f"{HEAD}<w:document {W}><w:body>{para('Inside')}</w:body></w:document>"
            ),
        }
    )
    write(root / "escape.docx", data)
    assert read(workspace, "escape.docx").content == "Inside"


def test_a_response_over_the_limit_is_refused(workspace: Workspace, root: Path) -> None:
    write(root / "report.docx", docx(WORD_BODY))
    small = FilesystemLimits(max_response_bytes=200)
    with pytest.raises(FileTooLargeError, match="max_chars"):
        read_document(workspace, "report.docx", limits=small)


def test_the_workspace_rules_apply(workspace: Workspace, root: Path, tmp_path: Path) -> None:
    write(tmp_path / "outside.docx", docx(para("secret")))
    link_file(root / "link.docx", tmp_path / "outside.docx")
    with pytest.raises(LinkRefusedError):
        read(workspace, "link.docx")
    write(root / "real.docx", docx(para("x")))
    os.link(root / "real.docx", root / "second-name.docx")
    with pytest.raises(HardLinkError):
        read(workspace, "real.docx")
    with pytest.raises(WorkspaceError, match=r"'\.\.'"):
        read(workspace, "../outside.docx")
    with pytest.raises(InvalidPathError, match="relative"):
        read(workspace, str(tmp_path / "outside.docx"))
    write(root / ".git" / "config.docx", docx(para("x")))
    with pytest.raises(PolicyRefusedError, match="repository metadata"):
        read(workspace, ".git/config.docx")
    (root / "folder.docx").mkdir()
    with pytest.raises(WorkspaceError, match="not a regular file"):
        read(workspace, "folder.docx")


# Registered in file mode, read-only, audited.


def test_read_document_is_a_read_only_file_mode_tool(tmp_path: Path, root: Path) -> None:
    write(root / "report.docx", docx(WORD_BODY))
    registry = build_registry(service(tmp_path / "state", root))
    spec = registry.get("read_document")

    assert spec.annotations.read_only_hint is True
    result = registry.invoke("read_document", {"path": "report.docx", "max_chars": 50})
    assert isinstance(result, documents.ReadDocumentResult)
    assert result.content.startswith("# Quarterly report")
    for bad in ({"path": "report.docx", "max_chars": 0}, {"path": "x.docx", "extra": 1}):
        with pytest.raises(ToolInputError):
            registry.invoke("read_document", bad)


def test_the_environment_mode_has_no_read_document(root: Path) -> None:
    """The legacy server's surface is frozen (tests/snapshots/mcp_surface.json)."""
    assert "read_document" not in build_registry(load_config({ENV_WORKSPACE: str(root)}))


def test_read_document_over_mcp_is_audited_without_content(tmp_path: Path, root: Path) -> None:
    write(root / "report.docx", docx(WORD_BODY))
    config = service(tmp_path / "state", root)

    async def call() -> str:
        async with Client(create_server(config)) as client:
            result = await client.call_tool("read_document", {"path": "report.docx"})
            assert result.structured_content is not None
            return str(result.structured_content["content"])

    assert anyio.run(call).startswith("# Quarterly report")
    assert config.audit_path is not None
    log = config.audit_path.read_text().splitlines()
    record = next(json.loads(line) for line in log if '"read_document"' in line)
    assert record["target"] == {"path": "report.docx"}
    assert "Quarterly" not in "\n".join(log)


# Finding files by name.


@pytest.fixture
def downloads(root: Path) -> Path:
    for name in (
        "Invoice-2026.PDF",
        "notes.txt",
        "scans/receipt.pdf",
        "scans/photo.jpg",
        "scans/old/contract.pdf",
        ".venv/lib/vendored.pdf",
        "Reports.pdf/inside.txt",
    ):
        write(root / "Downloads" / name, b"x")
    return root / "Downloads"


@pytest.mark.usefixtures("downloads")
def test_a_name_pattern_finds_matching_files_anywhere_below(workspace: Workspace) -> None:
    result = list_files(workspace, "Downloads", recursive=True, name_pattern="*.pdf")

    assert [(entry.path, entry.type) for entry in result.entries] == [
        ("Downloads/Invoice-2026.PDF", "file"),  # case does not matter
        ("Downloads/Reports.pdf", "directory"),  # a folder's name can match too
        ("Downloads/scans/old/contract.pdf", "file"),
        ("Downloads/scans/receipt.pdf", "file"),
    ]
    assert result.truncated is False
    assert result.skipped_directories == 1  # .venv is not searched


@pytest.mark.usefixtures("downloads")
def test_a_name_pattern_without_recursion_stays_in_the_folder(workspace: Workspace) -> None:
    result = list_files(workspace, "Downloads", name_pattern="INVOICE-*")
    assert [entry.path for entry in result.entries] == ["Downloads/Invoice-2026.PDF"]


@pytest.mark.usefixtures("downloads")
def test_max_entries_counts_matches_only(workspace: Workspace) -> None:
    result = list_files(workspace, "Downloads", recursive=True, name_pattern="*.pdf", max_entries=2)
    assert len(result.entries) == 2
    assert result.truncation_reason == "max_entries"


@pytest.mark.usefixtures("downloads")
def test_a_name_pattern_search_is_bounded(workspace: Workspace) -> None:
    limits = FilesystemLimits(max_list_examined=3)
    result = list_files(workspace, "Downloads", recursive=True, name_pattern="*.pdf", limits=limits)
    assert result.truncated is True
    assert result.truncation_reason == "max_entries_examined"


@pytest.mark.parametrize("pattern", ["scans/*.pdf", "..\\x", "a\x00b", "", "x" * 101])
def test_a_name_pattern_matches_one_name_only(workspace: Workspace, pattern: str) -> None:
    with pytest.raises(WorkspaceError, match="name_pattern"):
        list_files(workspace, ".", name_pattern=pattern)


def test_a_name_pattern_keeps_the_listing_rules(
    workspace: Workspace, root: Path, tmp_path: Path
) -> None:
    write(tmp_path / "outside" / "secret.pdf", b"x")
    os.symlink(tmp_path / "outside", root / "linked")
    write(root / ".git" / "objects" / "pack.pdf", b"x")

    result = list_files(workspace, ".", recursive=True, name_pattern="*")

    paths = [entry.path for entry in result.entries]
    assert "linked" in paths
    assert not any("secret" in path for path in paths)
    assert not any(path.startswith(".git/") for path in paths)
    with pytest.raises(WorkspaceError):
        list_files(workspace, "../", name_pattern="*.pdf")
