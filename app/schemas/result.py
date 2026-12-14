"""The structured OCR result that clients download.

Positions are in points (1/72 inch) from the top left corner of the page. A value that is not known
is null.
"""

from typing import Any, Literal

from pydantic import BaseModel, Field

SCHEMA_VERSION = "1.0"


class Box(BaseModel):
    x: float
    y: float
    width: float
    height: float


class TextItem(BaseModel):
    text: str
    box: Box
    rotation: float
    confidence: float | None = Field(
        description="From 0 to 1 for text read by OCR. Null for text stored in the document."
    )


class TableCell(BaseModel):
    """A cell that spans several rows or columns appears once, in the row where it starts. The spans
    are only in the Markdown output: LiteParse does not report them here."""

    text: str
    box: Box | None


class Block(BaseModel):
    """A part of the page, in reading order."""

    type: str = Field(
        description=(
            "heading, paragraph, list_item, code, table, merged_table (a table with cells that "
            "span rows or columns), grid_fallback (columns that could not be read as a table), "
            "page_header, page_footer, rule or figure"
        )
    )
    box: Box | None
    level: int | None = Field(description="Heading level, or nesting depth of a list item.")
    text: str | None = Field(description="Null for tables, rules and figures.")
    header: list[TableCell] | None = Field(description="If the table has a separate header.")
    rows: list[list[TableCell]] | None = Field(description="Tables only.")


class Page(BaseModel):
    page_number: int
    label: str | None = Field(
        description="The page number printed in a PDF, such as iv, or a sheet's name."
    )
    width: float | None = Field(description="Null for spreadsheets, CSV and TSV.")
    height: float | None
    used_ocr: bool = Field(description="Whether any text on the page was read by OCR.")
    text: str
    blocks: list[Block] = Field(
        description="Text inside pictures and diagrams is only in text and text_items."
    )
    text_items: list[TextItem]


class ResultWarning(BaseModel):
    code: Literal["LITTLE_TEXT_FOUND", "PAGE_NOT_READ"]
    page_number: int
    message: str


class DocumentMetadata(BaseModel):
    creator: str | None
    producer: str | None
    created: str | None = Field(description="As written in the PDF.")
    modified: str | None = Field(description="As written in the PDF.")


class DocumentInfo(BaseModel):
    file_type: str
    page_count: int
    metadata: DocumentMetadata | None = Field(description="Only for PDF files.")


class EngineInfo(BaseModel):
    liteparse_version: str
    ocr_backend: str
    model_version: str | None


# The layout format has types and positions. Its text is only in the text items.
_LAYOUT_BLOCK_EXCLUDES = {"text": True, "header": True, "rows": True}
_LAYOUT_EXCLUDES: dict[str, Any] = {
    "pages": {"__all__": {"text": True, "blocks": {"__all__": _LAYOUT_BLOCK_EXCLUDES}}}
}


class OcrResult(BaseModel):
    schema_version: Literal["1.0"] = SCHEMA_VERSION
    engine: EngineInfo | None = Field(
        description="Null for spreadsheets, CSV and TSV, which are read without OCR."
    )
    document: DocumentInfo
    warnings: list[ResultWarning]
    pages: list[Page]

    def to_json(self) -> bytes:
        return self.model_dump_json().encode()

    def to_layout_json(self) -> bytes:
        return self.model_dump_json(exclude=_LAYOUT_EXCLUDES).encode()
