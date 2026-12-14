"""Reads spreadsheets, CSV and TSV files.

They are tables already, so they skip LiteParse. Printing them on pages would cut long values at the
edge of their column and show wide numbers as ###, and recognising the table again would mix up
cells.
"""

import csv
import io
from dataclasses import dataclass
from pathlib import Path
from xml.etree import ElementTree

from app.core.settings import WorkerSettings
from app.db.models import OutputFormat
from app.ocr.errors import DocumentError
from app.ocr.office import convert
from app.schemas.result import Block, DocumentInfo, OcrResult, Page, TableCell

DELIMITED_TYPES = frozenset({"csv", "tsv"})
TABLE_TYPES = DELIMITED_TYPES | {"xls", "xlsx", "xlsm", "ods"}
PAGE_SEPARATOR = "\f"

Rows = list[list[str]]


@dataclass(frozen=True)
class Table:
    name: str | None
    rows: Rows
    text: str


def read_tables(
    source: Path, file_type: str, work_dir: Path, settings: WorkerSettings
) -> list[Table]:
    if file_type in DELIMITED_TYPES:
        tables = [_read_delimited(source, file_type, settings.max_table_cells)]
    else:
        flat = convert(source, "fods", work_dir, settings.conversion_timeout_seconds)
        tables = _read_sheets(flat, settings.max_table_cells)
    if not any(table.rows for table in tables):
        raise DocumentError("EMPTY_DOCUMENT", "The document has no content.")
    return tables


def build_table_outputs(tables: list[Table], file_type: str) -> dict[OutputFormat, bytes]:
    result = OcrResult(
        engine=None,
        document=DocumentInfo(file_type=file_type, page_count=len(tables), metadata=None),
        warnings=[],
        pages=[_page(number, table) for number, table in enumerate(tables, start=1)],
    )
    return {
        OutputFormat.TEXT: PAGE_SEPARATOR.join(table.text for table in tables).encode(),
        OutputFormat.MARKDOWN: "\n\n".join(filter(None, map(_markdown, tables))).encode(),
        OutputFormat.JSON: result.to_json(),
        OutputFormat.LAYOUT: result.to_layout_json(),
    }


def _page(number: int, table: Table) -> Page:
    block = Block(
        type="table",
        box=None,
        level=None,
        text=None,
        header=None,
        rows=[[TableCell(text=value, box=None) for value in row] for row in table.rows],
    )
    return Page(
        page_number=number,
        label=table.name,
        width=None,
        height=None,
        used_ocr=False,
        text=table.text,
        blocks=[block] if table.rows else [],
        text_items=[],
    )


class _CellCounter:
    """Stops a small file from unpacking into an enormous table."""

    def __init__(self, max_cells: int) -> None:
        self._max_cells = max_cells
        self._count = 0

    def add(self, cells: int) -> None:
        self._count += cells
        if self._count > self._max_cells:
            raise DocumentError(
                "TABLE_TOO_LARGE",
                f"The document has more cells than the maximum of {self._max_cells}.",
            )


# --- CSV and TSV ---


def _read_delimited(source: Path, file_type: str, max_cells: int) -> Table:
    text = _decode(source.read_bytes())
    delimiter = "\t" if file_type == "tsv" else _guess_delimiter(text)
    csv.field_size_limit(len(text) + 1)
    counter, rows = _CellCounter(max_cells), []
    try:
        for row in csv.reader(io.StringIO(text, newline=""), delimiter=delimiter):
            counter.add(len(row))
            if any(row):
                rows.append(row)
    except csv.Error:
        raise DocumentError("CORRUPT_DOCUMENT", "The file is not a valid table.") from None
    return Table(name=None, rows=rows, text=text)


def _decode(data: bytes) -> str:
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return data.decode("utf-16", errors="replace")
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("cp1252", errors="replace")


def _guess_delimiter(text: str) -> str:
    """Prefers one that occurs equally often in each of the first lines: in `1,5;2`, the comma is
    part of a number."""
    lines = [line for line in text[:100_000].splitlines() if line.strip()][:20]

    def score(delimiter: str) -> tuple[bool, int]:
        counts = [line.count(delimiter) for line in lines]
        return len(set(counts)) == 1 and counts[0] > 0, sum(counts)

    return max(",;\t|", key=score)


# --- Spreadsheets ---

_TABLE = "{urn:oasis:names:tc:opendocument:xmlns:table:1.0}"
_TEXT = "{urn:oasis:names:tc:opendocument:xmlns:text:1.0}"


def _read_sheets(flat: Path, max_cells: int) -> list[Table]:
    """Reads the values as the spreadsheet displays them, hidden sheets and rows included."""
    sheets: list[tuple[str, Rows]] = []
    counter = _CellCounter(max_cells)
    depth = 0
    # LibreOffice wrote this file, so it is safe to parse.
    for event, element in ElementTree.iterparse(flat, events=("start", "end")):  # noqa: S314
        if element.tag == f"{_TABLE}table":
            depth += 1 if event == "start" else -1
            # A chart or a cell can hold a table of its own, which is not a sheet.
            if event == "start" and depth == 1:
                sheets.append((element.get(f"{_TABLE}name", ""), []))
        elif element.tag == f"{_TABLE}table-row" and event == "end" and depth == 1:
            row = _row(element, counter)
            if row:
                repeated = int(element.get(f"{_TABLE}number-rows-repeated", "1"))
                counter.add(len(row) * (repeated - 1))
                sheets[-1][1].extend([row] * repeated)
            element.clear()
    return [
        Table(name=name, rows=rows, text="\n".join("\t".join(row) for row in rows))
        for name, rows in sheets
    ]


def _row(element: ElementTree.Element, counter: _CellCounter) -> list[str]:
    row: list[str] = []
    empty = 0  # added only when a value follows: rows end in thousands of empty cells
    for cell in element:
        if cell.tag not in (f"{_TABLE}table-cell", f"{_TABLE}covered-table-cell"):
            continue
        repeated = int(cell.get(f"{_TABLE}number-columns-repeated", "1"))
        # Only the cell's own paragraphs: comments and drawings have paragraphs too.
        value = "\n".join(_paragraph(p) for p in cell.findall(f"{_TEXT}p"))
        if not value:
            empty += repeated
            continue
        counter.add(empty + repeated)
        row += [""] * empty + [value] * repeated
        empty = 0
    return row


def _paragraph(element: ElementTree.Element) -> str:
    parts = [element.text or ""]
    for child in element:
        if child.tag == f"{_TEXT}s":
            parts.append(" " * min(int(child.get(f"{_TEXT}c", "1")), 1000))
        elif child.tag == f"{_TEXT}tab":
            parts.append(" ")
        elif child.tag == f"{_TEXT}line-break":
            parts.append("\n")
        else:
            parts.append(_paragraph(child))
        parts.append(child.tail or "")
    return "".join(parts)


# --- Markdown ---


def _markdown(table: Table) -> str:
    """Markdown tables need a header, so the first row is used as one."""
    if not table.rows:
        return ""
    width = max(map(len, table.rows))
    lines = [f"## {_markdown_cell(table.name)}\n"] if table.name else []
    for number, row in enumerate(table.rows):
        cells = [_markdown_cell(value) for value in row] + [""] * (width - len(row))
        lines.append(f"| {' | '.join(cells)} |")
        if number == 0:
            lines.append("|" + "---|" * width)
    return "\n".join(lines)


def _markdown_cell(value: str) -> str:
    return "<br>".join(value.replace("\\", "\\\\").replace("|", "\\|").splitlines())
