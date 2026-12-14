"""Builds the four output formats from a single LiteParse result."""

from typing import Any

from liteparse import LayoutBlock, LayoutCell, ParsedPage, ParseResult

from app.db.models import OutputFormat
from app.ocr.engine import OcrEngine
from app.ocr.errors import DocumentError
from app.ocr.prepare import PreparedDocument
from app.ocr.tables import PAGE_SEPARATOR
from app.schemas.result import (
    Block,
    Box,
    DocumentInfo,
    DocumentMetadata,
    EngineInfo,
    OcrResult,
    Page,
    ResultWarning,
    TableCell,
    TextItem,
)

MIN_EXPECTED_CHARACTERS = 10


def build_outputs(
    parsed: ParseResult, prepared: PreparedDocument, file_type: str, engine: OcrEngine
) -> tuple[dict[OutputFormat, bytes], list[ResultWarning]]:
    if not parsed.pages:
        raise DocumentError("CORRUPT_DOCUMENT", "No page of the document could be read.")
    result = OcrResult(
        engine=EngineInfo(
            liteparse_version=engine.liteparse_version,
            ocr_backend=engine.backend,
            model_version=engine.model_version,
        ),
        document=DocumentInfo(
            file_type=file_type,
            page_count=prepared.page_count,
            metadata=_metadata(parsed) if prepared.is_original_pdf else None,
        ),
        warnings=_warnings(parsed),
        pages=[_page(page) for page in parsed.pages],
    )
    outputs = {
        OutputFormat.TEXT: PAGE_SEPARATOR.join(page.text for page in parsed.pages).encode(),
        OutputFormat.MARKDOWN: parsed.text.encode(),
        OutputFormat.JSON: result.to_json(),
        OutputFormat.LAYOUT: result.to_layout_json(),
    }
    return outputs, result.warnings


def _warnings(parsed: ParseResult) -> list[ResultWarning]:
    unread = [
        ResultWarning(
            code="PAGE_NOT_READ",
            page_number=error.page_num,
            message="The page is damaged and was skipped.",
        )
        for error in parsed.page_errors
    ]
    # OCR can miss a page without an error. Known case: a sideways scan with only a few lines, which
    # comes back empty or as a stray character. The page may also be blank, or just a picture.
    little_text = [
        ResultWarning(
            code="LITTLE_TEXT_FOUND",
            page_number=page.page_num,
            message="The page is an image on which almost no text was found. "
            "If it is sideways, turn it upright and submit it again.",
        )
        for page in parsed.pages
        if page.complexity
        and page.complexity.full_page_image
        and len(page.text.strip()) < MIN_EXPECTED_CHARACTERS
    ]
    return sorted(unread + little_text, key=lambda warning: warning.page_number)


def _metadata(parsed: ParseResult) -> DocumentMetadata:
    details = parsed.doc_meta
    return DocumentMetadata(
        creator=parsed.creator,
        producer=parsed.producer,
        created=details.creation_date if details else None,
        modified=details.mod_date if details else None,
    )


def _page(page: ParsedPage) -> Page:
    return Page(
        page_number=page.page_num,
        label=page.page_label,
        width=page.width,
        height=page.height,
        used_ocr=any(item.confidence is not None for item in page.text_items),
        text=page.text,
        blocks=[_block(block) for block in page.blocks or []],
        text_items=[
            TextItem(
                text=item.text, box=_box(item), rotation=item.rotation, confidence=item.confidence
            )
            for item in page.text_items
        ],
    )


def _block(block: LayoutBlock) -> Block:
    return Block(
        type=block.kind,
        box=_box(block.bbox) if block.bbox else None,
        level=block.level,
        text="\n".join(block.lines) if block.lines is not None else block.text,
        header=[_cell(cell) for cell in block.header] if block.header is not None else None,
        rows=[[_cell(cell) for cell in row] for row in block.rows]
        if block.rows is not None
        else None,
    )


def _cell(cell: LayoutCell) -> TableCell:
    return TableCell(text=cell.text, box=_box(cell.bbox) if cell.bbox else None)


def _box(shape: Any) -> Box:
    return Box(
        x=round(shape.x, 2),
        y=round(shape.y, 2),
        width=round(shape.width, 2),
        height=round(shape.height, 2),
    )
