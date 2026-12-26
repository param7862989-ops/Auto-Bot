"""New Word, Excel, and PowerPoint files in the workspace: the ``create_document`` tool.

The writing side of ``documents`` (which reads these formats): a ``.docx`` from Markdown, an
``.xlsx`` from rows of values, a ``.pptx`` from slides of a title and bullet points. Each is
an Office Open XML package (a zip of XML parts) built in memory with the standard library
and created through ``Workspace.create_file``, so the workspace boundary, the never-overwrite
rule, link refusal, and the protected names apply exactly as for ``write_file``. Nothing is
started or downloaded, and no macro, formula, or link to another file is written.

What it covers is what reports, comparison tables, and simple decks need: headings,
paragraphs with bold, italic, and code, bullet and numbered lists, tables, quotes, and code
blocks; sheets of text, numbers, and true/false with a bold, frozen header row and fitted
column widths; title slides, and slides with a title and up to three levels of bullet
points. Not covered: images, charts, formulas, comments, speaker notes, templates, and PDF.

Text that came from a web page or a file is untrusted. In a sheet it is always stored as
text: a value such as ``=HYPERLINK(...)`` stays text and is never a formula. Characters that
XML 1.0 cannot hold (control characters other than tab and line breaks, U+FFFE, U+FFFF,
unpaired surrogates) are refused with their position, before anything is asked, rather than
dropped; line breaks inside a cell are stored as ``\\n``. After writing, the file is read
back and parsed with ``documents`` (``verified``).
"""

from __future__ import annotations

import io
import json
import math
import re
import zipfile
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Annotated, Any, Literal, Self

from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field, model_validator

from universal_ai_tools.approval import DetailValue, ExactPath, ExactText, ExactValue
from universal_ai_tools.documents import (
    FORMATS,
    MAX_CHARS,
    MAX_COLUMNS,
    MAX_DOCUMENT_BYTES,
    DocumentError,
    DocumentFormat,
    extract_text,
)
from universal_ai_tools.policy import Operation, escape_line
from universal_ai_tools.tools import STRICT_INPUT, ActionDescription, ToolRisk, ToolSpec
from universal_ai_tools.workspace import FileTooLargeError, Workspace, WorkspaceError

MAX_MARKDOWN_CHARS = 500_000
MAX_TITLE_CHARS = 300
MAX_SHEETS = 50
MAX_ROWS = 10_000
MAX_CELLS = 200_000
MAX_CELL_CHARS = 32_767  # Excel's own limit for one cell
MAX_SLIDES = 200
MAX_BULLETS = 40
MAX_LINE_CHARS = 2_000
MAX_BULLET_LEVELS = 3
MAX_TABLE_COLUMNS = 63  # Word's own limit
# Excel keeps 15 significant digits; a longer whole number (an ID, a phone number) is stored
# as text so that no digit is lost.
MAX_EXACT_INTEGER = 10**15
# The largest whole number every JSON client keeps exactly. Claude Code parses arguments in
# JavaScript, where a number is a double: a larger one may arrive with other last digits
# (12345678901234567890 arrives as 12345678901234567000), and nothing here can tell. Such a
# number is refused, never written as if its digits were the original ones.
MAX_TRANSMITTED_INTEGER = 2**53 - 1

_KINDS: dict[DocumentFormat, str] = {
    "docx": "Word document",
    "xlsx": "Excel workbook",
    "pptx": "PowerPoint presentation",
}
_NOT_XML = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f￾￿\ud800-\udfff]")
_SHEET_NAME_FORBIDDEN = re.compile(r"[\[\]:*?/\\]")
_APPLICATION = "Universal AI Tools"

Cell = Annotated[str, Field(max_length=MAX_CELL_CHARS)] | int | float | bool | None


class SheetInput(BaseModel):
    model_config = STRICT_INPUT

    name: Annotated[
        str,
        Field(
            min_length=1,
            max_length=31,
            description="Sheet name: at most 31 characters, none of [ ] : * ? / \\, unique "
            "in the workbook.",
        ),
    ]
    rows: Annotated[
        list[Annotated[list[Cell], Field(max_length=MAX_COLUMNS)]],
        Field(
            max_length=MAX_ROWS,
            description="Rows of cell values, top to bottom: text, numbers, true/false, or "
            "null for an empty cell. Text is always stored as text, never as a formula. Send a "
            "whole number of more than 15 digits (an ID, an account number) as text: as a "
            "number, its last digits can change before it gets here. A whole number beyond "
            f"{MAX_TRANSMITTED_INTEGER} is refused.",
        ),
    ]
    header: Annotated[
        bool,
        Field(description="The first row is a header: bold, and kept in view when scrolling."),
    ] = True


class SlideInput(BaseModel):
    model_config = STRICT_INPUT

    title: Annotated[
        str, Field(min_length=1, max_length=MAX_TITLE_CHARS, description="The slide title.")
    ]
    bullets: Annotated[
        list[Annotated[str, Field(max_length=MAX_LINE_CHARS)]],
        Field(
            max_length=MAX_BULLETS,
            description="Bullet points, one line each. Start one with two spaces per level "
            f"to nest it (at most {MAX_BULLET_LEVELS} levels).",
        ),
    ] = []
    subtitle: Annotated[
        str | None,
        Field(
            max_length=MAX_LINE_CHARS,
            description="Makes this a title slide (centered title and subtitle, no bullets).",
        ),
    ] = None


class CreateDocumentInput(BaseModel):
    model_config = STRICT_INPUT

    path: Annotated[
        str,
        Field(
            description="New file to create, ending in .docx, .xlsx, or .pptx (that decides "
            "the format). Nothing may exist at this path yet, and its parent directory must "
            "already exist. Relative to the workspace root; absolute paths, drive letters, "
            "and '..' are rejected."
        ),
    ]
    title: Annotated[
        str | None,
        Field(
            max_length=MAX_TITLE_CHARS,
            description="The document's title in its properties (one line). Not shown on a "
            "page: put a heading or a title slide in the content for that.",
        ),
    ] = None
    markdown: Annotated[
        str | None,
        Field(
            max_length=MAX_MARKDOWN_CHARS,
            description="For .docx only: the content as Markdown. '# ' is the title, '## ' to "
            "'##### ' are headings; paragraphs; '- ' and '1. ' lists (indent to nest); "
            "'| a | b |' tables (a '|---|---|' line after the first row makes it a header); "
            "'> ' quotes; ``` code blocks; **bold**, *italic*, `code`. A link [text](url) is "
            "written as 'text (url)' so the address stays readable.",
        ),
    ] = None
    sheets: Annotated[
        list[SheetInput] | None,
        Field(min_length=1, max_length=MAX_SHEETS, description="For .xlsx only: the sheets."),
    ] = None
    slides: Annotated[
        list[SlideInput] | None,
        Field(min_length=1, max_length=MAX_SLIDES, description="For .pptx only: the slides."),
    ] = None

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        document_format = format_of(self.path)
        given = {
            name
            for name, value in (
                ("markdown", self.markdown),
                ("sheets", self.sheets),
                ("slides", self.slides),
            )
            if value is not None
        }
        wanted = {"docx": "markdown", "xlsx": "sheets", "pptx": "slides"}[document_format]
        if given != {wanted}:
            raise ValueError(
                f"a .{document_format} file takes '{wanted}' and no other content field"
            )
        _one_line(self.title, "title")
        if self.markdown is not None:
            _xml_safe(self.markdown, "markdown")
            _check_markdown(self.markdown)
        for index, sheet in enumerate(self.sheets or ()):
            _check_sheet(sheet, index, self.sheets or ())
        if self.sheets is not None:
            cells = sum(len(row) for sheet in self.sheets for row in sheet.rows)
            if cells > MAX_CELLS:
                raise ValueError(f"too many cells: {cells}; the limit is {MAX_CELLS}")
        for index, slide in enumerate(self.slides or ()):
            _check_slide(slide, index)
        return self


class CreateDocumentResult(BaseModel):
    path: str = Field(description="The new file, relative to the workspace root.")
    format: DocumentFormat
    bytes_written: int
    sections: int = Field(description="Sheets, slides, or 1 for a Word document.")
    verified: bool = Field(
        description="True when the file was read back, was byte for byte what was written, "
        "opened as its format, and showed the expected sections and headings."
    )
    verification: str = Field(description="What the read-back found.")


# Checks, before anything is asked.


def format_of(path: str) -> DocumentFormat:
    """The format a path's extension names. Raises ValueError for any other extension."""
    name = path.replace("\\", "/").rsplit("/", 1)[-1]
    suffix = name[name.rfind(".") :].casefold() if "." in name else ""
    document_format = FORMATS.get(suffix)
    if document_format is None:
        raise ValueError(
            "path must end in .docx, .xlsx, or .pptx; use write_file for text formats such "
            "as .md, .csv, or .html"
        )
    return document_format


def _xml_safe(text: str, where: str) -> None:
    found = _NOT_XML.search(text)
    if found is not None:
        raise ValueError(
            f"{where}: character {found.start() + 1} (U+{ord(found.group()):04X}) cannot be "
            "stored in an Office document; remove it"
        )


def _one_line(text: str | None, where: str) -> None:
    if text is None:
        return
    _xml_safe(text, where)
    if "\n" in text or "\r" in text:
        raise ValueError(f"{where} must be one line")


def _check_sheet(sheet: SheetInput, index: int, sheets: Sequence[SheetInput]) -> None:
    where = f"sheets[{index}]"
    _one_line(sheet.name, f"{where}.name")
    if _SHEET_NAME_FORBIDDEN.search(sheet.name):
        raise ValueError(f"{where}.name may not contain [ ] : * ? / or \\")
    if sheet.name.startswith("'") or sheet.name.endswith("'"):
        raise ValueError(f"{where}.name may not start or end with an apostrophe")
    if sheet.name.casefold() == "history":
        raise ValueError(f"{where}.name 'History' is reserved by Excel")
    if any(other.name.casefold() == sheet.name.casefold() for other in sheets[:index]):
        raise ValueError(f"{where}.name repeats an earlier sheet's name (case is ignored)")
    for row_number, row in enumerate(sheet.rows):
        for column, value in enumerate(row):
            if isinstance(value, str):
                _xml_safe(value, f"{where}.rows[{row_number}][{column}]")
            elif (
                isinstance(value, int)
                and not isinstance(value, bool)
                and abs(value) > MAX_TRANSMITTED_INTEGER
            ):
                raise ValueError(
                    f"{where}.rows[{row_number}][{column}] is a whole number beyond "
                    f"{MAX_TRANSMITTED_INTEGER}: a client such as Claude Code may already have "
                    "changed its last digits, and the server cannot tell; send it as text "
                    "(in quotes) to keep its digits"
                )
            elif isinstance(value, float) and not math.isfinite(value):
                raise ValueError(
                    f"{where}.rows[{row_number}][{column}] is not a finite number; write it as text"
                )


def _check_slide(slide: SlideInput, index: int) -> None:
    where = f"slides[{index}]"
    _one_line(slide.title, f"{where}.title")
    _one_line(slide.subtitle, f"{where}.subtitle")
    if slide.subtitle is not None and slide.bullets:
        raise ValueError(f"{where}: a title slide (with a subtitle) has no bullets")
    for number, bullet in enumerate(slide.bullets):
        _one_line(bullet, f"{where}.bullets[{number}]")
        if _bullet_level(bullet) >= MAX_BULLET_LEVELS:
            raise ValueError(
                f"{where}.bullets[{number}] is nested deeper than {MAX_BULLET_LEVELS} levels"
            )


def _check_markdown(markdown: str) -> None:
    blocks = _blocks(markdown)
    if not blocks:
        raise ValueError("markdown has no content")
    for block in blocks:
        if block.kind == "table" and max(len(row) for row in block.rows) > MAX_TABLE_COLUMNS:
            raise ValueError(f"a table has more than {MAX_TABLE_COLUMNS} columns, Word's limit")


def _bullet_level(bullet: str) -> int:
    return (len(bullet) - len(bullet.lstrip(" "))) // 2


# Shared package parts.

_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_PACKAGE_REL = "http://schemas.openxmlformats.org/package/2006/relationships"
_HEAD = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
_CT = "application/vnd.openxmlformats-officedocument"


def _x(text: str) -> str:
    """Text escaped for XML element content and attribute values."""
    return (
        text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")
    )


def _content_types(overrides: Sequence[tuple[str, str]]) -> str:
    items = "".join(
        f'<Override PartName="/{name}" ContentType="{kind}"/>' for name, kind in overrides
    )
    return (
        f'{_HEAD}<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.'
        'relationships+xml"/><Default Extension="xml" ContentType="application/xml"/>'
        f'<Override PartName="/docProps/core.xml" ContentType="application/vnd.openxmlformats-'
        'package.core-properties+xml"/><Override PartName="/docProps/app.xml" '
        f'ContentType="{_CT}.extended-properties+xml"/>{items}</Types>'
    )


def _relationships(items: Sequence[tuple[str, str, str]]) -> str:
    """``items``: (id, type, target); a type without '/' is in the Office namespace."""
    body = "".join(
        f'<Relationship Id="{rid}" Type="{kind if "/" in kind else f"{_REL}/{kind}"}" '
        f'Target="{_x(target)}"/>'
        for rid, kind, target in items
    )
    return f'{_HEAD}<Relationships xmlns="{_PACKAGE_REL}">{body}</Relationships>'


def _package_relationships(main: str) -> str:
    return _relationships(
        [
            ("rId1", "officeDocument", main),
            ("rId2", f"{_PACKAGE_REL}/metadata/core-properties", "docProps/core.xml"),
            ("rId3", "extended-properties", "docProps/app.xml"),
        ]
    )


def _core(title: str | None) -> str:
    now = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    title_xml = f"<dc:title>{_x(title)}</dc:title>" if title else ""
    return (
        f"{_HEAD}<cp:coreProperties xmlns:cp="
        '"http://schemas.openxmlformats.org/package/2006/metadata/core-properties" '
        'xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:dcterms="http://purl.org/dc/terms/" '
        'xmlns:dcmitype="http://purl.org/dc/dcmitype/" '
        'xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">'
        f"{title_xml}<dc:creator>{_APPLICATION}</dc:creator>"
        f'<dcterms:created xsi:type="dcterms:W3CDTF">{now}</dcterms:created>'
        f'<dcterms:modified xsi:type="dcterms:W3CDTF">{now}</dcterms:modified>'
        "</cp:coreProperties>"
    )


def _app() -> str:
    return (
        f"{_HEAD}<Properties xmlns="
        '"http://schemas.openxmlformats.org/officeDocument/2006/extended-properties" '
        'xmlns:vt="http://schemas.openxmlformats.org/officeDocument/2006/docPropsVTypes">'
        f"<Application>{_APPLICATION}</Application></Properties>"
    )


def _zip(parts: dict[str, str]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, content in parts.items():
            archive.writestr(name, content.encode("utf-8"))
    return buffer.getvalue()


# Word: Markdown in, WordprocessingML out.

_W = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
_HEADING = re.compile(r"^ {0,3}(#{1,6})[ \t]+(.*?)(?:[ \t]+#+)?[ \t]*$")
_ITEM = re.compile(
    r"^(?P<indent>[ \t]*)(?:(?P<bullet>[-*+])|(?P<number>[0-9]{1,9})[.)])[ \t]+(?P<text>.*)$"
)
_TABLE_ROW = re.compile(r"^[ \t]*\|.*\|[ \t]*$")
_TABLE_RULE_CELL = re.compile(r"^:?-+:?$")
_RULE = re.compile(r"^ {0,3}([-*_])(?:[ \t]*\1){2,}[ \t]*$")
_QUOTE = re.compile(r"^ {0,3}>[ \t]?(.*)$")
_INLINE = re.compile(
    r"(?P<ticks>`+)(?P<code>.+?)(?P=ticks)"
    r"|\*\*(?P<strong>[^\s*](?:.*?[^\s])?)\*\*"
    r"|(?<![\w_])__(?P<strong2>[^\s_](?:.*?[^\s])?)__(?![\w_])"
    r"|(?<![\w*])\*(?P<em>[^\s*](?:.*?[^\s*])?)\*(?![\w*])"
    r"|(?<![\w_])_(?P<em2>[^\s_](?:.*?[^\s_])?)_(?![\w_])"
    r"|\[(?P<label>[^\]\n]+)\]\((?P<url>[^)\s]+)\)"
    r"|<(?P<auto>https?://[^>\s]+)>"
)
_ESCAPED = re.compile(r"\\([\\`*_{}\[\]()#+\-.!|>~])")
_PRIVATE = 0xE000  # escaped characters are parked at U+E000 + their code while parsing


@dataclass(frozen=True)
class _Run:
    text: str
    bold: bool = False
    italic: bool = False
    code: bool = False


@dataclass
class _Item:
    level: int
    ordered: bool
    text: str


@dataclass
class _Block:
    kind: Literal["heading", "paragraph", "list", "table", "code", "quote"]
    text: str = ""
    level: int = 0
    items: list[_Item] = field(default_factory=list)
    rows: list[list[str]] = field(default_factory=list)
    header: bool = False
    lines: list[str] = field(default_factory=list)


def _inline(text: str) -> list[_Run]:
    """Runs of plain, bold, italic, and code text. Backslash escapes are honoured unless the
    text already holds characters from the private range they are parked in."""
    parked = not any(_PRIVATE <= ord(c) < _PRIVATE + 128 for c in text)
    if parked:
        text = _ESCAPED.sub(lambda found: chr(_PRIVATE + ord(found.group(1))), text)

    def plain(value: str) -> str:
        if not parked:
            return value
        return "".join(
            chr(ord(c) - _PRIVATE) if _PRIVATE <= ord(c) < _PRIVATE + 128 else c for c in value
        )

    def literal(value: str) -> str:
        # Escapes mean nothing inside code: give back the backslash too.
        if not parked:
            return value
        return "".join(
            "\\" + chr(ord(c) - _PRIVATE) if _PRIVATE <= ord(c) < _PRIVATE + 128 else c
            for c in value
        )

    runs: list[_Run] = []
    position = 0
    for found in _INLINE.finditer(text):
        if found.start() > position:
            runs.append(_Run(plain(text[position : found.start()])))
        if found["code"] is not None:
            inner = found["code"]
            if inner.startswith(" ") and inner.endswith(" ") and inner.strip():
                inner = inner[1:-1]
            runs.append(_Run(literal(inner), code=True))
        elif found["strong"] is not None or found["strong2"] is not None:
            runs.append(_Run(plain(found["strong"] or found["strong2"]), bold=True))
        elif found["em"] is not None or found["em2"] is not None:
            runs.append(_Run(plain(found["em"] or found["em2"]), italic=True))
        elif found["label"] is not None:
            label, url = plain(found["label"]), plain(found["url"])
            runs.append(_Run(label if label == url else f"{label} ({url})"))
        else:
            runs.append(_Run(found["auto"]))
        position = found.end()
    if position < len(text):
        runs.append(_Run(plain(text[position:])))
    return [run for run in runs if run.text]


def _starts_block(line: str) -> bool:
    return bool(
        _FENCE.match(line)
        or _HEADING.match(line)
        or _TABLE_ROW.match(line)
        or _QUOTE.match(line)
        or _RULE.match(line)
    )


def _table_cells(line: str) -> list[str]:
    inner = line.strip()[1:-1]
    cells: list[str] = []
    current = ""
    escaped = False
    for character in inner:
        if escaped:
            current += character if character == "|" else "\\" + character
            escaped = False
        elif character == "\\":
            escaped = True
        elif character == "|":
            cells.append(current.strip())
            current = ""
        else:
            current += character
    cells.append((current + ("\\" if escaped else "")).strip())
    return cells


def _blocks(markdown: str) -> list[_Block]:
    lines = markdown.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    blocks: list[_Block] = []
    paragraph: list[str] = []
    count = len(lines)

    def flush() -> None:
        if paragraph:
            blocks.append(_Block("paragraph", text=" ".join(paragraph)))
            paragraph.clear()

    index = 0
    while index < count:
        line = lines[index]
        if not line.strip():
            flush()
            index += 1
            continue
        fence = _FENCE.match(line)
        if fence:
            flush()
            marker = fence.group(1)
            code: list[str] = []
            index += 1
            while index < count and not lines[index].strip().startswith(marker):
                code.append(lines[index])
                index += 1
            blocks.append(_Block("code", lines=code))
            index += 1
            continue
        heading = _HEADING.match(line)
        if heading:
            flush()
            if heading.group(2).strip():
                blocks.append(_Block("heading", text=heading.group(2), level=len(heading.group(1))))
            index += 1
            continue
        if _TABLE_ROW.match(line):
            flush()
            rows: list[list[str]] = []
            while index < count and _TABLE_ROW.match(lines[index]):
                rows.append(_table_cells(lines[index]))
                index += 1
            header = len(rows) > 1 and all(
                _TABLE_RULE_CELL.match(cell.replace(" ", "")) for cell in rows[1]
            )
            if header:
                del rows[1]
            blocks.append(_Block("table", rows=rows, header=header))
            continue
        if _ITEM.match(line):
            flush()
            index = _list(lines, index, blocks)
            continue
        if _RULE.match(line):
            flush()
            index += 1
            continue
        quote = _QUOTE.match(line)
        if quote:
            flush()
            quoted: list[str] = []
            while index < count and (found := _QUOTE.match(lines[index])):
                if found.group(1).strip():
                    quoted.append(found.group(1).strip())
                index += 1
            blocks.append(_Block("quote", text=" ".join(quoted)))
            continue
        paragraph.append(line.strip())
        index += 1
    flush()
    return blocks


def _list(lines: list[str], index: int, blocks: list[_Block]) -> int:
    """Collect one list starting at ``index``; return the index after it."""
    items: list[_Item] = []
    indents: list[int] = []
    count = len(lines)
    while index < count:
        line = lines[index]
        if not line.strip():
            following = index + 1
            while following < count and not lines[following].strip():
                following += 1
            if following < count and _ITEM.match(lines[following]):
                index = following
                continue
            break
        item = _ITEM.match(line)
        if item:
            indent = len(item.group("indent").expandtabs(4))
            while indents and indent < indents[-1]:
                indents.pop()
            if not indents or indent > indents[-1]:
                indents.append(indent)
            level = min(len(indents) - 1, MAX_BULLET_LEVELS - 1)
            items.append(_Item(level, item.group("number") is not None, item.group("text")))
            index += 1
            continue
        if _starts_block(line):
            break
        items[-1].text += " " + line.strip()  # a continuation of the item above
        index += 1
    blocks.append(_Block("list", items=items))
    return index


def _w_text(text: str) -> str:
    pieces: list[str] = []
    for number, piece in enumerate(text.split("\t")):
        if number:
            pieces.append("<w:tab/>")
        if piece:
            pieces.append(f'<w:t xml:space="preserve">{_x(piece)}</w:t>')
    return "".join(pieces)


def _w_runs(runs: Sequence[_Run], *, bold: bool = False) -> str:
    out: list[str] = []
    for run in runs:
        properties = (
            (
                '<w:rFonts w:ascii="Courier New" w:hAnsi="Courier New" w:cs="Courier New"/>'
                if run.code
                else ""
            )
            + ("<w:b/>" if run.bold or bold else "")
            + ("<w:i/>" if run.italic else "")
        )
        rpr = f"<w:rPr>{properties}</w:rPr>" if properties else ""
        out.append(f"<w:r>{rpr}{_w_text(run.text)}</w:r>")
    return "".join(out)


def _w_paragraph(
    runs: str, style: str | None = None, numbering: tuple[int, int] | None = None
) -> str:
    properties = (f'<w:pStyle w:val="{style}"/>' if style else "") + (
        f'<w:numPr><w:ilvl w:val="{numbering[0]}"/><w:numId w:val="{numbering[1]}"/></w:numPr>'
        if numbering
        else ""
    )
    ppr = f"<w:pPr>{properties}</w:pPr>" if properties else ""
    return f"<w:p>{ppr}{runs}</w:p>"


_TEXT_WIDTH = 9026  # A4 (11906 twips) less two 1-inch margins


def _w_table(block: _Block) -> str:
    columns = max(len(row) for row in block.rows)
    width = _TEXT_WIDTH // columns
    border = '<w:{0} w:val="single" w:sz="4" w:space="0" w:color="A6A6A6"/>'
    borders = "".join(
        border.format(side) for side in ("top", "left", "bottom", "right", "insideH", "insideV")
    )
    rows: list[str] = []
    for number, row in enumerate(block.rows):
        head = block.header and number == 0
        cells = []
        for cell in [*row, *[""] * (columns - len(row))]:
            shade = '<w:shd w:val="clear" w:color="auto" w:fill="F2F2F2"/>' if head else ""
            cells.append(
                f'<w:tc><w:tcPr><w:tcW w:w="{width}" w:type="dxa"/>{shade}</w:tcPr>'
                f"{_w_paragraph(_w_runs(_inline(cell), bold=head), 'TableText')}</w:tc>"
            )
        properties = "<w:trPr><w:tblHeader/></w:trPr>" if head else ""
        rows.append(f"<w:tr>{properties}{''.join(cells)}</w:tr>")
    grid = "".join(f'<w:gridCol w:w="{width}"/>' for _ in range(columns))
    return (
        '<w:tbl><w:tblPr><w:tblW w:w="5000" w:type="pct"/>'
        f'<w:tblBorders>{borders}</w:tblBorders><w:tblLook w:val="04A0" w:firstRow="1" '
        'w:lastRow="0" w:firstColumn="0" w:lastColumn="0" w:noHBand="0" w:noVBand="1"/>'
        f"</w:tblPr><w:tblGrid>{grid}</w:tblGrid>{''.join(rows)}</w:tbl>"
    )


@dataclass
class _Word:
    body: str
    ordered_lists: int
    headings: list[str]
    title: str | None


def _word_body(markdown: str) -> _Word:
    out: list[str] = []
    headings: list[str] = []
    ordered_lists = 0
    previous = ""
    for block in _blocks(markdown):
        if block.kind == "table" and previous == "table":
            out.append(_w_paragraph(""))  # Word would join two adjacent tables
        if block.kind == "heading":
            runs = _inline(block.text)
            style = "Title" if block.level == 1 else f"Heading{min(block.level - 1, 4)}"
            out.append(_w_paragraph(_w_runs(runs), style))
            headings.append("".join(run.text for run in runs))
        elif block.kind == "paragraph":
            out.append(_w_paragraph(_w_runs(_inline(block.text))))
        elif block.kind == "quote":
            out.append(_w_paragraph(_w_runs(_inline(block.text)), "Quote"))
        elif block.kind == "code":
            for line in block.lines or [""]:
                out.append(_w_paragraph(_w_runs([_Run(line)]) if line else "", "Code"))
        elif block.kind == "list":
            ordered = 0
            if any(item.ordered for item in block.items):
                ordered_lists += 1
                ordered = ordered_lists + 1  # numId 1 is the bullets
            for item in block.items:
                number = ordered if item.ordered else 1
                out.append(
                    _w_paragraph(_w_runs(_inline(item.text)), "ListParagraph", (item.level, number))
                )
        else:
            out.append(_w_table(block))
        previous = block.kind
    if previous == "table":
        out.append(_w_paragraph(""))  # a document must not end with a table
    section = (
        '<w:sectPr><w:pgSz w:w="11906" w:h="16838"/><w:pgMar w:top="1440" w:right="1440" '
        'w:bottom="1440" w:left="1440" w:header="708" w:footer="708" w:gutter="0"/></w:sectPr>'
    )
    body = f"{_HEAD}<w:document {_W}><w:body>{''.join(out)}{section}</w:body></w:document>"
    title = headings[0] if headings else None
    return _Word(body, ordered_lists, headings, title)


def _style(
    style_id: str, name: str, ppr: str = "", rpr: str = "", *, next_normal: bool = True
) -> str:
    following = '<w:next w:val="Normal"/>' if next_normal else ""
    return (
        f'<w:style w:type="paragraph" w:styleId="{style_id}"><w:name w:val="{name}"/>'
        f'<w:basedOn w:val="Normal"/>{following}<w:qFormat/>'
        + (f"<w:pPr>{ppr}</w:pPr>" if ppr else "")
        + (f"<w:rPr>{rpr}</w:rPr>" if rpr else "")
        + "</w:style>"
    )


def _word_styles() -> str:
    headings = "".join(
        _style(
            f"Heading{level}",
            f"heading {level}",
            f'<w:keepNext/><w:spacing w:before="{280 - 40 * level}" w:after="80"/>'
            f'<w:outlineLvl w:val="{level - 1}"/>',
            f'<w:b/><w:color w:val="1F3864"/><w:sz w:val="{34 - 4 * level}"/>'
            f'<w:szCs w:val="{34 - 4 * level}"/>',
        )
        for level in range(1, 5)
    )
    return (
        f"{_HEAD}<w:styles {_W}><w:docDefaults><w:rPrDefault><w:rPr><w:rFonts w:ascii="
        '"Calibri" w:eastAsia="Calibri" w:hAnsi="Calibri" w:cs="Calibri"/><w:sz w:val="22"/>'
        '<w:szCs w:val="22"/></w:rPr></w:rPrDefault><w:pPrDefault><w:pPr><w:spacing '
        'w:after="160" w:line="259" w:lineRule="auto"/></w:pPr></w:pPrDefault></w:docDefaults>'
        '<w:style w:type="paragraph" w:default="1" w:styleId="Normal"><w:name w:val="Normal"/>'
        "<w:qFormat/></w:style>"
        + _style(
            "Title", "Title", '<w:spacing w:after="240"/>', '<w:sz w:val="56"/><w:szCs w:val="56"/>'
        )
        + headings
        + _style(
            "ListParagraph",
            "List Paragraph",
            '<w:ind w:left="720"/><w:contextualSpacing/>',
            next_normal=False,
        )
        + _style(
            "Quote",
            "Quote",
            '<w:ind w:left="720" w:right="720"/>',
            '<w:i/><w:color w:val="404040"/>',
        )
        + _style(
            "Code",
            "Code",
            '<w:spacing w:after="0" w:line="240" w:lineRule="auto"/>',
            '<w:rFonts w:ascii="Courier New" w:hAnsi="Courier New" w:cs="Courier New"/>'
            '<w:sz w:val="20"/><w:szCs w:val="20"/>',
            next_normal=False,
        )
        + _style(
            "TableText",
            "Table Text",
            '<w:spacing w:after="0" w:line="240" w:lineRule="auto"/>',
            next_normal=False,
        )
        + "</w:styles>"
    )


def _word_numbering(ordered_lists: int) -> str:
    """Bullets are list 1. Each numbered list gets its own definition, so that every one
    starts at 1 in every reader (some ignore Word's restart override)."""

    def level(number: int, kind: str, text: str) -> str:
        indent = 720 * (number + 1)
        return (
            f'<w:lvl w:ilvl="{number}"><w:start w:val="1"/><w:numFmt w:val="{kind}"/>'
            f'<w:lvlText w:val="{text}"/><w:lvlJc w:val="left"/><w:pPr><w:ind '
            f'w:left="{indent}" w:hanging="360"/></w:pPr></w:lvl>'
        )

    def definition(number: int, levels: str) -> str:
        return (
            f'<w:abstractNum w:abstractNumId="{number}"><w:multiLevelType '
            f'w:val="hybridMultilevel"/>{levels}</w:abstractNum>'
        )

    bullets = "".join(level(n, "bullet", c) for n, c in enumerate(("•", "◦", "▪")))
    numbers = "".join(
        level(n, kind, f"%{n + 1}.")
        for n, kind in enumerate(("decimal", "lowerLetter", "lowerRoman"))
    )
    definitions = definition(0, bullets) + "".join(
        definition(n, numbers) for n in range(1, ordered_lists + 1)
    )
    lists = "".join(
        f'<w:num w:numId="{n + 1}"><w:abstractNumId w:val="{n}"/></w:num>'
        for n in range(ordered_lists + 1)
    )
    return f"{_HEAD}<w:numbering {_W}>{definitions}{lists}</w:numbering>"


def _docx(markdown: str, title: str | None) -> tuple[bytes, int, list[str]]:
    word = _word_body(markdown)
    wordml = f"{_CT}.wordprocessingml"
    parts = {
        "[Content_Types].xml": _content_types(
            [
                ("word/document.xml", f"{wordml}.document.main+xml"),
                ("word/styles.xml", f"{wordml}.styles+xml"),
                ("word/numbering.xml", f"{wordml}.numbering+xml"),
            ]
        ),
        "_rels/.rels": _package_relationships("word/document.xml"),
        "docProps/core.xml": _core(title or word.title),
        "docProps/app.xml": _app(),
        "word/document.xml": word.body,
        "word/_rels/document.xml.rels": _relationships(
            [("rId1", "styles", "styles.xml"), ("rId2", "numbering", "numbering.xml")]
        ),
        "word/styles.xml": _word_styles(),
        "word/numbering.xml": _word_numbering(word.ordered_lists),
    }
    return _zip(parts), 1, word.headings


# Excel.

_S = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'
_R = f'xmlns:r="{_REL}"'
_WRAP_AT = 60
# Cell formats (cellXfs): 0 plain, 1 bold, 2 wrapped, 3 bold and wrapped.
_BOLD, _WRAPPED = 1, 2


def column_letters(index: int) -> str:
    """A zero-based column number as Excel letters: 0 -> A, 26 -> AA."""
    letters = ""
    index += 1
    while index:
        index, remainder = divmod(index - 1, 26)
        letters = chr(65 + remainder) + letters
    return letters


_LIKE_AN_ESCAPE = re.compile(r"_(?=x[0-9A-Fa-f]{4}_)")


def _xstring(text: str) -> str:
    """Text for a cell or sheet name, where Excel reads _xHHHH_ as one character: the
    underscore of anything that looks like that is written as its own escape, _x005F_."""
    return _x(_LIKE_AN_ESCAPE.sub("_x005F_", text))


class _Strings:
    def __init__(self) -> None:
        self.index: dict[str, int] = {}
        self.uses = 0

    def add(self, text: str) -> int:
        self.uses += 1
        return self.index.setdefault(text, len(self.index))

    def xml(self) -> str:
        items = "".join(
            f'<si><t xml:space="preserve">{_xstring(text)}</t></si>' for text in self.index
        )
        return f'{_HEAD}<sst {_S} count="{self.uses}" uniqueCount="{len(self.index)}">{items}</sst>'


def _shown_width(value: Any) -> int:
    if isinstance(value, str):
        return max((len(line) for line in value.split("\n")), default=0)
    return 0 if value is None else len(str(value))


def _sheet(sheet: SheetInput, strings: _Strings, first: bool) -> str:
    rows: list[str] = []
    widths: dict[int, int] = {}
    last_column = 0
    for number, row in enumerate(sheet.rows, start=1):
        head = sheet.header and number == 1
        cells: list[str] = []
        for column, value in enumerate(row):
            if value is None:
                continue
            reference = f"{column_letters(column)}{number}"
            widths[column] = max(widths.get(column, 0), _shown_width(value))
            last_column = max(last_column, column)
            style = _BOLD if head else 0
            if isinstance(value, bool):
                body, kind = f"<v>{int(value)}</v>", ' t="b"'
            elif isinstance(value, int) and abs(value) < MAX_EXACT_INTEGER:
                body, kind = f"<v>{value}</v>", ""
            elif isinstance(value, float):
                body, kind = f"<v>{value!r}</v>", ""
            else:
                text = str(value).replace("\r\n", "\n").replace("\r", "\n")
                if "\n" in text or len(text) > _WRAP_AT:
                    style += _WRAPPED
                body, kind = f"<v>{strings.add(text)}</v>", ' t="s"'
            attribute = f' s="{style}"' if style else ""
            cells.append(f'<c r="{reference}"{attribute}{kind}>{body}</c>')
        if cells:
            rows.append(f'<row r="{number}">{"".join(cells)}</row>')
    size = len(sheet.rows)
    dimension = f"A1:{column_letters(last_column)}{size}" if rows else "A1"
    selected = ' tabSelected="1"' if first else ""
    if sheet.header and size > 1:
        pane = (
            '<pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" state="frozen"/>'
            '<selection pane="bottomLeft" activeCell="A2" sqref="A2"/>'
        )
    else:
        pane = ""
    columns = "".join(
        f'<col min="{c + 1}" max="{c + 1}" width="{min(max(w + 2, 8), _WRAP_AT)}" customWidth="1"/>'
        for c, w in sorted(widths.items())
    )
    return (
        f'{_HEAD}<worksheet {_S} {_R}><dimension ref="{dimension}"/><sheetViews>'
        f'<sheetView workbookViewId="0"{selected}>{pane}</sheetView></sheetViews>'
        '<sheetFormatPr defaultRowHeight="15"/>'
        + (f"<cols>{columns}</cols>" if columns else "")
        + (f"<sheetData>{''.join(rows)}</sheetData>" if rows else "<sheetData/>")
        + "</worksheet>"
    )


def _excel_styles() -> str:
    def xf(font: int, wrap: bool) -> str:
        alignment = '<alignment wrapText="1" vertical="top"/>' if wrap else ""
        applied = (' applyFont="1"' if font else "") + (' applyAlignment="1"' if wrap else "")
        return (
            f'<xf numFmtId="0" fontId="{font}" fillId="0" borderId="0" xfId="0"{applied}>'
            f"{alignment}</xf>"
        )

    return (
        f'{_HEAD}<styleSheet {_S}><fonts count="2"><font><sz val="11"/><name val="Calibri"/>'
        '<family val="2"/></font><font><b/><sz val="11"/><name val="Calibri"/><family val="2"/>'
        '</font></fonts><fills count="2"><fill><patternFill patternType="none"/></fill><fill>'
        '<patternFill patternType="gray125"/></fill></fills><borders count="1"><border><left/>'
        '<right/><top/><bottom/><diagonal/></border></borders><cellStyleXfs count="1"><xf '
        'numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs><cellXfs count="4">'
        f"{xf(0, False)}{xf(1, False)}{xf(0, True)}{xf(1, True)}</cellXfs>"
        '<cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles>'
        "</styleSheet>"
    )


def _xlsx(sheets: Sequence[SheetInput], title: str | None) -> tuple[bytes, int, list[str]]:
    strings = _Strings()
    worksheets = {
        f"xl/worksheets/sheet{n}.xml": _sheet(sheet, strings, n == 1)
        for n, sheet in enumerate(sheets, start=1)
    }
    spreadsheet = f"{_CT}.spreadsheetml"
    listed = "".join(
        f'<sheet name="{_xstring(sheet.name)}" sheetId="{n}" r:id="rId{n}"/>'
        for n, sheet in enumerate(sheets, start=1)
    )
    relations = [
        (f"rId{n}", "worksheet", f"worksheets/sheet{n}.xml") for n in range(1, len(sheets) + 1)
    ]
    relations.append((f"rId{len(sheets) + 1}", "styles", "styles.xml"))
    overrides = [
        ("xl/workbook.xml", f"{spreadsheet}.sheet.main+xml"),
        ("xl/styles.xml", f"{spreadsheet}.styles+xml"),
        *[(name, f"{spreadsheet}.worksheet+xml") for name in worksheets],
    ]
    parts = {
        "[Content_Types].xml": "",
        "_rels/.rels": _package_relationships("xl/workbook.xml"),
        "docProps/core.xml": _core(title),
        "docProps/app.xml": _app(),
        "xl/workbook.xml": (
            f"{_HEAD}<workbook {_S} {_R}><bookViews><workbookView/></bookViews>"
            f"<sheets>{listed}</sheets></workbook>"
        ),
        "xl/styles.xml": _excel_styles(),
        **worksheets,
    }
    if strings.index:
        parts["xl/sharedStrings.xml"] = strings.xml()
        relations.append((f"rId{len(sheets) + 2}", "sharedStrings", "sharedStrings.xml"))
        overrides.append(("xl/sharedStrings.xml", f"{spreadsheet}.sharedStrings+xml"))
    parts["xl/_rels/workbook.xml.rels"] = _relationships(relations)
    parts["[Content_Types].xml"] = _content_types(overrides)
    return _zip(parts), len(sheets), [sheet.name for sheet in sheets]


# PowerPoint.

_NS = (
    'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
    f'xmlns:r="{_REL}" xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main"'
)
_GROUP = (
    '<p:nvGrpSpPr><p:cNvPr id="1" name=""/><p:cNvGrpSpPr/><p:nvPr/></p:nvGrpSpPr><p:grpSpPr>'
    '<a:xfrm><a:off x="0" y="0"/><a:ext cx="0" cy="0"/><a:chOff x="0" y="0"/>'
    '<a:chExt cx="0" cy="0"/></a:xfrm></p:grpSpPr>'
)
_MAP = "<p:clrMapOvr><a:masterClrMapping/></p:clrMapOvr>"


def _a_paragraph(text: str, level: int = 0) -> str:
    properties = f'<a:pPr lvl="{level}"/>' if level else ""
    run = f'<a:r><a:rPr dirty="0"/><a:t>{_x(text)}</a:t></a:r>' if text else ""
    return f"<a:p>{properties}{run}</a:p>"


def _shape(
    shape_id: int,
    name: str,
    placeholder: str,
    paragraphs: str,
    *,
    frame: str = "",
    body: str = "<a:bodyPr/>",
    styles: str = "<a:lstStyle/>",
) -> str:
    return (
        f'<p:sp><p:nvSpPr><p:cNvPr id="{shape_id}" name="{name}"/><p:cNvSpPr><a:spLocks '
        f'noGrp="1"/></p:cNvSpPr><p:nvPr>{placeholder}</p:nvPr></p:nvSpPr>'
        + (f"<p:spPr>{frame}</p:spPr>" if frame else "<p:spPr/>")
        + f"<p:txBody>{body}{styles}{paragraphs}</p:txBody></p:sp>"
    )


def _frame(x: int, y: int, cx: int, cy: int) -> str:
    return f'<a:xfrm><a:off x="{x}" y="{y}"/><a:ext cx="{cx}" cy="{cy}"/></a:xfrm>'


def _slide(slide: SlideInput) -> tuple[str, int]:
    """A slide's XML and the layout it uses (1: title slide, 2: title and content)."""
    if slide.subtitle is not None:
        shapes = _shape(2, "Title 1", '<p:ph type="ctrTitle"/>', _a_paragraph(slide.title))
        shapes += _shape(
            3, "Subtitle 2", '<p:ph type="subTitle" idx="1"/>', _a_paragraph(slide.subtitle)
        )
        layout = 1
    else:
        shapes = _shape(2, "Title 1", '<p:ph type="title"/>', _a_paragraph(slide.title))
        if slide.bullets:
            paragraphs = "".join(
                _a_paragraph(bullet.strip(), _bullet_level(bullet)) for bullet in slide.bullets
            )
            shapes += _shape(
                3,
                "Content Placeholder 2",
                '<p:ph idx="1"/>',
                paragraphs,
                body="<a:bodyPr><a:normAutofit/></a:bodyPr>",
            )
        layout = 2
    return (
        f"{_HEAD}<p:sld {_NS}><p:cSld><p:spTree>{_GROUP}{shapes}</p:spTree></p:cSld>{_MAP}</p:sld>",
        layout,
    )


def _text_level(number: int, margin: int, before: str, size: int, bullet: bool) -> str:
    marks = '<a:buFont typeface="Arial"/><a:buChar char="•"/>' if bullet else "<a:buNone/>"
    indent = ' indent="-228600"' if bullet else ""
    return (
        f'<a:lvl{number}pPr marL="{margin}"{indent} algn="l" defTabSz="914400" rtl="0" '
        'eaLnBrk="1" latinLnBrk="0" hangingPunct="1"><a:lnSpc><a:spcPct val="90000"/></a:lnSpc>'
        f'<a:spcBef>{before}</a:spcBef>{marks}<a:defRPr sz="{size}" kern="1200"><a:solidFill>'
        '<a:schemeClr val="tx1"/></a:solidFill><a:latin typeface="+mn-lt"/><a:ea '
        'typeface="+mn-ea"/><a:cs typeface="+mn-cs"/></a:defRPr>'
        f"</a:lvl{number}pPr>"
    )


def _master() -> str:
    title = _shape(
        2,
        "Title Placeholder 1",
        '<p:ph type="title"/>',
        _a_paragraph("Title"),
        frame=_frame(838200, 365125, 10515600, 1325563)
        + '<a:prstGeom prst="rect"><a:avLst/></a:prstGeom>',
        body='<a:bodyPr vert="horz" lIns="91440" tIns="45720" rIns="91440" bIns="45720" '
        'rtlCol="0" anchor="ctr"><a:normAutofit/></a:bodyPr>',
    )
    body = _shape(
        3,
        "Text Placeholder 2",
        '<p:ph type="body" idx="1"/>',
        _a_paragraph("Text") + _a_paragraph("Second level", 1) + _a_paragraph("Third level", 2),
        frame=_frame(838200, 1825625, 10515600, 4351338)
        + '<a:prstGeom prst="rect"><a:avLst/></a:prstGeom>',
        body='<a:bodyPr vert="horz" lIns="91440" tIns="45720" rIns="91440" bIns="45720" '
        'rtlCol="0"><a:normAutofit/></a:bodyPr>',
    )
    title_style = (
        '<p:titleStyle><a:lvl1pPr algn="l" defTabSz="914400" rtl="0" eaLnBrk="1" '
        'latinLnBrk="0" hangingPunct="1"><a:lnSpc><a:spcPct val="90000"/></a:lnSpc><a:spcBef>'
        '<a:spcPct val="0"/></a:spcBef><a:buNone/><a:defRPr sz="4400" kern="1200"><a:solidFill>'
        '<a:schemeClr val="tx1"/></a:solidFill><a:latin typeface="+mj-lt"/><a:ea '
        'typeface="+mj-ea"/><a:cs typeface="+mj-cs"/></a:defRPr></a:lvl1pPr></p:titleStyle>'
    )
    body_style = (
        "<p:bodyStyle>"
        + _text_level(1, 228600, '<a:spcPts val="1000"/>', 2800, True)
        + _text_level(2, 685800, '<a:spcPts val="500"/>', 2400, True)
        + _text_level(3, 1143000, '<a:spcPts val="500"/>', 2000, True)
        + "</p:bodyStyle>"
    )
    other_style = (
        "<p:otherStyle><a:defPPr><a:defRPr/></a:defPPr>"
        + _text_level(1, 0, '<a:spcPts val="0"/>', 1800, False)
        + "</p:otherStyle>"
    )
    return (
        f'{_HEAD}<p:sldMaster {_NS}><p:cSld><p:bg><p:bgRef idx="1001"><a:schemeClr val="bg1"/>'
        f"</p:bgRef></p:bg><p:spTree>{_GROUP}{title}{body}</p:spTree></p:cSld>"
        '<p:clrMap bg1="lt1" tx1="dk1" bg2="lt2" tx2="dk2" accent1="accent1" '
        'accent2="accent2" accent3="accent3" accent4="accent4" accent5="accent5" '
        'accent6="accent6" hlink="hlink" folHlink="folHlink"/><p:sldLayoutIdLst>'
        '<p:sldLayoutId id="2147483649" r:id="rId1"/><p:sldLayoutId id="2147483650" '
        f'r:id="rId2"/></p:sldLayoutIdLst><p:txStyles>{title_style}{body_style}{other_style}'
        "</p:txStyles></p:sldMaster>"
    )


def _layouts() -> tuple[str, str]:
    centered = (
        '<a:lstStyle><a:lvl1pPr marL="0" indent="0" algn="ctr"><a:buNone/>'
        '<a:defRPr sz="2400"/></a:lvl1pPr></a:lstStyle>'
    )
    title_slide = _shape(
        2,
        "Title 1",
        '<p:ph type="ctrTitle"/>',
        _a_paragraph("Title"),
        frame=_frame(1524000, 1122363, 9144000, 2387600),
        body='<a:bodyPr anchor="b"><a:normAutofit/></a:bodyPr>',
        styles='<a:lstStyle><a:lvl1pPr algn="ctr"><a:defRPr sz="6000"/></a:lvl1pPr></a:lstStyle>',
    ) + _shape(
        3,
        "Subtitle 2",
        '<p:ph type="subTitle" idx="1"/>',
        _a_paragraph("Subtitle"),
        frame=_frame(1524000, 3602038, 9144000, 1655762),
        body="<a:bodyPr><a:normAutofit/></a:bodyPr>",
        styles=centered,
    )
    content = _shape(2, "Title 1", '<p:ph type="title"/>', _a_paragraph("Title")) + _shape(
        3, "Content Placeholder 2", '<p:ph idx="1"/>', _a_paragraph("Text")
    )

    def layout(kind: str, name: str, shapes: str) -> str:
        return (
            f'{_HEAD}<p:sldLayout {_NS} type="{kind}" preserve="1"><p:cSld name="{name}">'
            f"<p:spTree>{_GROUP}{shapes}</p:spTree></p:cSld>{_MAP}</p:sldLayout>"
        )

    return layout("title", "Title Slide", title_slide), layout("obj", "Title and Content", content)


def _theme() -> str:
    colors = "".join(
        f'<a:{name}><a:srgbClr val="{value}"/></a:{name}>'
        for name, value in (
            ("dk2", "44546A"),
            ("lt2", "E7E6E6"),
            ("accent1", "4472C4"),
            ("accent2", "ED7D31"),
            ("accent3", "A5A5A5"),
            ("accent4", "FFC000"),
            ("accent5", "5B9BD5"),
            ("accent6", "70AD47"),
            ("hlink", "0563C1"),
            ("folHlink", "954F72"),
        )
    )

    def fills(first: str, second: str) -> str:
        return (
            '<a:solidFill><a:schemeClr val="phClr"/></a:solidFill>'
            f'<a:solidFill><a:schemeClr val="phClr">{first}</a:schemeClr></a:solidFill>'
            f'<a:solidFill><a:schemeClr val="phClr">{second}</a:schemeClr></a:solidFill>'
        )

    lines = "".join(
        f'<a:ln w="{width}" cap="flat" cmpd="sng" algn="ctr"><a:solidFill><a:schemeClr '
        'val="phClr"/></a:solidFill><a:prstDash val="solid"/><a:miter lim="800000"/></a:ln>'
        for width in (6350, 12700, 19050)
    )
    fonts = "".join(
        f'<a:{kind}><a:latin typeface="{face}"/><a:ea typeface=""/><a:cs typeface=""/></a:{kind}>'
        for kind, face in (("majorFont", "Calibri Light"), ("minorFont", "Calibri"))
    )
    return (
        f'{_HEAD}<a:theme xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
        'name="Office Theme"><a:themeElements><a:clrScheme name="Office"><a:dk1><a:sysClr '
        'val="windowText" lastClr="000000"/></a:dk1><a:lt1><a:sysClr val="window" '
        f'lastClr="FFFFFF"/></a:lt1>{colors}</a:clrScheme><a:fontScheme name="Office">{fonts}'
        '</a:fontScheme><a:fmtScheme name="Office"><a:fillStyleLst>'
        + fills('<a:tint val="50000"/>', '<a:shade val="80000"/>')
        + f"</a:fillStyleLst><a:lnStyleLst>{lines}</a:lnStyleLst><a:effectStyleLst>"
        + "<a:effectStyle><a:effectLst/></a:effectStyle>" * 3
        + "</a:effectStyleLst><a:bgFillStyleLst>"
        + fills('<a:tint val="95000"/>', '<a:shade val="90000"/>')
        + "</a:bgFillStyleLst></a:fmtScheme></a:themeElements><a:objectDefaults/>"
        "<a:extraClrSchemeLst/></a:theme>"
    )


def _pptx(slides: Sequence[SlideInput], title: str | None) -> tuple[bytes, int, list[str]]:
    presentation = f"{_CT}.presentationml"
    count = len(slides)
    parts: dict[str, str] = {
        "[Content_Types].xml": _content_types(
            [
                ("ppt/presentation.xml", f"{presentation}.presentation.main+xml"),
                ("ppt/slideMasters/slideMaster1.xml", f"{presentation}.slideMaster+xml"),
                ("ppt/slideLayouts/slideLayout1.xml", f"{presentation}.slideLayout+xml"),
                ("ppt/slideLayouts/slideLayout2.xml", f"{presentation}.slideLayout+xml"),
                ("ppt/theme/theme1.xml", f"{_CT}.theme+xml"),
                ("ppt/presProps.xml", f"{presentation}.presProps+xml"),
                ("ppt/viewProps.xml", f"{presentation}.viewProps+xml"),
                ("ppt/tableStyles.xml", f"{presentation}.tableStyles+xml"),
                *[
                    (f"ppt/slides/slide{n}.xml", f"{presentation}.slide+xml")
                    for n in range(1, count + 1)
                ],
            ]
        ),
        "_rels/.rels": _package_relationships("ppt/presentation.xml"),
        "docProps/core.xml": _core(title or slides[0].title),
        "docProps/app.xml": _app(),
    }
    slide_ids = "".join(f'<p:sldId id="{255 + n}" r:id="rId{n + 1}"/>' for n in range(1, count + 1))
    parts["ppt/presentation.xml"] = (
        f'{_HEAD}<p:presentation {_NS} saveSubsetFonts="1"><p:sldMasterIdLst><p:sldMasterId '
        f'id="2147483648" r:id="rId1"/></p:sldMasterIdLst><p:sldIdLst>{slide_ids}</p:sldIdLst>'
        '<p:sldSz cx="12192000" cy="6858000"/><p:notesSz cx="6858000" cy="9144000"/>'
        "</p:presentation>"
    )
    parts["ppt/_rels/presentation.xml.rels"] = _relationships(
        [
            ("rId1", "slideMaster", "slideMasters/slideMaster1.xml"),
            *[(f"rId{n + 1}", "slide", f"slides/slide{n}.xml") for n in range(1, count + 1)],
            (f"rId{count + 2}", "presProps", "presProps.xml"),
            (f"rId{count + 3}", "viewProps", "viewProps.xml"),
            (f"rId{count + 4}", "theme", "theme/theme1.xml"),
            (f"rId{count + 5}", "tableStyles", "tableStyles.xml"),
        ]
    )
    parts["ppt/presProps.xml"] = f"{_HEAD}<p:presentationPr {_NS}/>"
    parts["ppt/viewProps.xml"] = f"{_HEAD}<p:viewPr {_NS}/>"
    parts["ppt/tableStyles.xml"] = (
        f'{_HEAD}<a:tblStyleLst xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
        'def="{5C22544A-7EE6-4342-B048-85BDC9FD1C3A}"/>'
    )
    parts["ppt/theme/theme1.xml"] = _theme()
    parts["ppt/slideMasters/slideMaster1.xml"] = _master()
    parts["ppt/slideMasters/_rels/slideMaster1.xml.rels"] = _relationships(
        [
            ("rId1", "slideLayout", "../slideLayouts/slideLayout1.xml"),
            ("rId2", "slideLayout", "../slideLayouts/slideLayout2.xml"),
            ("rId3", "theme", "../theme/theme1.xml"),
        ]
    )
    for number, layout in enumerate(_layouts(), start=1):
        parts[f"ppt/slideLayouts/slideLayout{number}.xml"] = layout
        parts[f"ppt/slideLayouts/_rels/slideLayout{number}.xml.rels"] = _relationships(
            [("rId1", "slideMaster", "../slideMasters/slideMaster1.xml")]
        )
    for number, slide in enumerate(slides, start=1):
        xml, layout_number = _slide(slide)
        parts[f"ppt/slides/slide{number}.xml"] = xml
        parts[f"ppt/slides/_rels/slide{number}.xml.rels"] = _relationships(
            [("rId1", "slideLayout", f"../slideLayouts/slideLayout{layout_number}.xml")]
        )
    return _zip(parts), count, [slide.title for slide in slides]


# The tool.


def build(arguments: CreateDocumentInput) -> tuple[DocumentFormat, bytes, int, list[str]]:
    """The package for validated ``arguments``: format, bytes, sections, and the headings,
    sheet names, or slide titles the read-back must find."""
    document_format = format_of(arguments.path)
    if arguments.markdown is not None:
        data, sections, expected = _docx(arguments.markdown, arguments.title)
    elif arguments.sheets is not None:
        data, sections, expected = _xlsx(arguments.sheets, arguments.title)
    elif arguments.slides is not None:
        data, sections, expected = _pptx(arguments.slides, arguments.title)
    else:  # the input model allows no other combination
        raise WorkspaceError("no content to write")
    if len(data) > MAX_DOCUMENT_BYTES:
        raise FileTooLargeError(
            f"the document would be {len(data)} bytes; the limit is {MAX_DOCUMENT_BYTES}"
        )
    return document_format, data, sections, expected


def _normal(text: str) -> str:
    return " ".join(text.casefold().split())


def _verify(
    workspace: Workspace,
    relative: str,
    document_format: DocumentFormat,
    data: bytes,
    sections: int,
    expected: Sequence[str],
) -> tuple[bool, str]:
    try:
        target = workspace.resolve(relative, operation=Operation.READ)
        found = workspace.read_bytes(target, MAX_DOCUMENT_BYTES)
        text, counted = extract_text(found, document_format, escape_line(relative), MAX_CHARS)
    except (WorkspaceError, DocumentError) as exc:
        return False, f"the new file could not be read back: {exc}"
    if found != data:
        return False, "the file read back differs from what was written"
    if counted != sections:
        return False, f"read back {counted} sections, expected {sections}"
    haystack = _normal(text)
    missing = [item for item in expected if _normal(item) not in haystack]
    if missing:
        return False, f"{len(missing)} of {len(expected)} headings or titles not found on reading"
    what = {"docx": "headings", "xlsx": "sheet names", "pptx": "slide titles"}[document_format]
    unit = {"docx": "document", "xlsx": "sheet", "pptx": "slide"}[document_format]
    return True, (
        f"read back: identical bytes; opens as .{document_format} with {counted} {unit}"
        f"{'s' if counted != 1 else ''}; all {len(expected)} {what} found"
    )


def create_document(workspace: Workspace, arguments: CreateDocumentInput) -> CreateDocumentResult:
    """Create a new .docx, .xlsx, or .pptx file. Never overwrites anything."""
    document_format, data, sections, expected = build(arguments)
    relative = workspace.create_file(arguments.path, data)
    verified, verification = _verify(workspace, relative, document_format, data, sections, expected)
    return CreateDocumentResult(
        path=escape_line(relative),
        format=document_format,
        bytes_written=len(data),
        sections=sections,
        verified=verified,
        verification=verification,
    )


def render(arguments: CreateDocumentInput) -> str:
    """The content exactly, for the human asked to approve it."""
    if arguments.markdown is not None:
        return arguments.markdown
    lines: list[str] = []
    if arguments.sheets is not None:
        for sheet in arguments.sheets:
            header = " (the first row is a header)" if sheet.header and sheet.rows else ""
            rows = len(sheet.rows)
            lines.append(f"Sheet {_quoted(sheet.name)}{header}, {rows} row{_s(rows)}:")
            lines += [json.dumps(row, ensure_ascii=False) for row in sheet.rows]
            lines.append("")
    for number, slide in enumerate(arguments.slides or (), start=1):
        lines.append(f"Slide {number}: {_quoted(slide.title)}")
        if slide.subtitle is not None:
            lines.append(f"  subtitle: {_quoted(slide.subtitle)}")
        lines += [f"  {'  ' * _bullet_level(b)}- {_quoted(b.strip())}" for b in slide.bullets]
    return "\n".join(lines).rstrip("\n")


def _s(count: int) -> str:
    return "" if count == 1 else "s"


def _quoted(text: str) -> str:
    return json.dumps(text, ensure_ascii=False)


def _summary(arguments: CreateDocumentInput) -> str:
    if arguments.markdown is not None:
        return f"{len(arguments.markdown)} characters of Markdown"
    if arguments.sheets is not None:
        sheets, rows = len(arguments.sheets), sum(len(s.rows) for s in arguments.sheets)
        return f"{sheets} sheet{_s(sheets)}, {rows} row{_s(rows)}"
    slides = len(arguments.slides or ())
    return f"{slides} slide{_s(slides)}"


def describe(arguments: CreateDocumentInput) -> ActionDescription:
    document_format = format_of(arguments.path)
    details: list[tuple[str, DetailValue]] = [("Path", ExactPath(arguments.path))]
    if arguments.title is not None:
        details.append(("Title", ExactValue(arguments.title)))
    content = render(arguments)
    details.append(("Content", ExactText(content)))
    return ActionDescription(
        operation=f"Create new {_KINDS[document_format]} '{arguments.path}' "
        f"({_summary(arguments)})",
        consequences="A new file is created in the workspace with the content shown. Nothing "
        "that exists is overwritten, renamed, or deleted. The file holds no macros, formulas, "
        "or links to other files.",
        details=tuple(details),
        audit={"path": arguments.path, "format": document_format, "content_chars": len(content)},
    )


def spec(workspace: Workspace) -> ToolSpec[Any, Any]:
    """The tool; documents have their own bounds (the input limits and MAX_DOCUMENT_BYTES)."""
    return ToolSpec(
        name="create_document",
        title="Create document",
        description=(
            "Create a NEW Word (.docx), Excel (.xlsx), or PowerPoint (.pptx) file in the "
            "authorized workspace; the path's extension decides the format. Give exactly one "
            "content field: markdown for .docx (headings, paragraphs, lists, tables, quotes, "
            "code, bold and italic), sheets for .xlsx (rows of text, numbers, true/false, or "
            "null; text is never turned into a formula), or slides for .pptx (a title with "
            "bullet points, or a title slide with a subtitle). Never overwrites: if anything "
            "exists at the path it fails, and the parent directory must already exist. Needs "
            "the user's approval, which shows the complete content, so keep each document to "
            "what fits one review. The new file is read back and checked ('verified'). No "
            "images, charts, formulas, speaker notes, or PDF; for text formats (.md, .csv, "
            "html) use write_file."
        ),
        input_model=CreateDocumentInput,
        output_model=CreateDocumentResult,
        handler=lambda arguments: create_document(workspace, arguments),
        risk=ToolRisk.CREATE,
        capability="filesystem",
        describe=describe,
        precheck=lambda a: workspace.check_change(
            a.path, Operation.CREATE, exists=False, new_file=True
        ),
        operation="create_document",
        annotations=ToolAnnotations(
            title="Create document",
            read_only_hint=False,
            destructive_hint=False,
            idempotent_hint=False,
            open_world_hint=False,
        ),
    )


__all__ = [
    "CreateDocumentInput",
    "CreateDocumentResult",
    "SheetInput",
    "SlideInput",
    "build",
    "column_letters",
    "create_document",
    "describe",
    "format_of",
    "render",
    "spec",
]
