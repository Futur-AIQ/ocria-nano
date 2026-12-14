"""Documents that are read in parts, each by its own process."""

from pathlib import Path

import pikepdf
import pytest

from app.db.models import OutputFormat
from app.ocr.engine import PAGES_PER_PROCESS
from app.ocr.errors import DocumentError
from app.ocr.processor import DocumentProcessor
from tests.documents import scanned_page
from tests.ocr.test_processor import NewProcessor, _children, json_of, text_of

PAGES = 2 * PAGES_PER_PROCESS + 5


@pytest.fixture
def long_pdf(tmp_path: Path) -> Path:
    """Pages with a text layer, which are read quickly, and a scan as the last page."""
    path = tmp_path / "input.pdf"
    scanned_page("7", PAGES).save(tmp_path / "scan.pdf", resolution=300)
    with pikepdf.new() as document:
        font = pikepdf.Dictionary(
            Type=pikepdf.Name.Font, Subtype=pikepdf.Name.Type1, BaseFont=pikepdf.Name.Helvetica
        )
        for number in range(1, PAGES):
            page = document.add_blank_page(page_size=(595, 842))
            page.Resources = pikepdf.Dictionary(Font=pikepdf.Dictionary(F=font))
            text = f"BT /F 14 Tf 72 700 Td (This is page number {number} of the contract.) Tj ET"
            page.Contents = document.make_stream(text.encode())
        with pikepdf.open(tmp_path / "scan.pdf") as scan:
            document.pages.extend(scan.pages)
        document.docinfo["/Creator"] = "Contract writer"
        roman, decimal = (pikepdf.Dictionary(S=pikepdf.Name(name)) for name in ("/r", "/D"))
        document.Root.PageLabels = pikepdf.Dictionary(Nums=[0, roman, 4, decimal])
        document.save(path)
    return path


def test_parts_are_joined_in_order(processor: DocumentProcessor, long_pdf: Path) -> None:
    document = processor.process(long_pdf, "pdf")
    assert document.page_count == PAGES
    assert document.warnings == []
    result = json_of(document)
    assert [page["page_number"] for page in result["pages"]] == list(range(1, PAGES + 1))
    assert [page["label"] for page in result["pages"]][:6] == ["i", "ii", "iii", "iv", "1", "2"]
    assert result["pages"][-1]["label"] == str(PAGES - 4)
    assert [page["used_ocr"] for page in result["pages"]] == [False] * (PAGES - 1) + [True]
    assert result["document"]["metadata"]["creator"] == "Contract writer"

    markdown = document.outputs[OutputFormat.MARKDOWN].decode()
    assert len(markdown.split("\n\n-----\n\n")) == PAGES
    for output in (text_of(document), markdown):
        positions = [output.index(f"page number {number} of") for number in range(1, PAGES)]
        assert positions == sorted(positions)
        assert output.index(f"Document 7 page {PAGES}") > positions[-1]


def test_time_limit_is_for_the_whole_document(new_processor: NewProcessor, long_pdf: Path) -> None:
    others = _children()
    processor = new_processor(ocr_timeout_seconds=0.2)
    with pytest.raises(DocumentError) as error:
        processor.process(long_pdf, "pdf")
    assert error.value.code == "PROCESSING_TIMEOUT"
    assert _children() == others


def test_damaged_part_does_not_lose_the_others(
    processor: DocumentProcessor, long_pdf: Path
) -> None:
    damaged = range(PAGES_PER_PROCESS + 1, 2 * PAGES_PER_PROCESS + 1)
    with pikepdf.open(long_pdf, allow_overwriting_input=True) as document:
        for number in damaged:
            document.pages[number - 1].obj.MediaBox = pikepdf.Array([0, 0, 0, 0])
            document.pages[number - 1].obj.Type = pikepdf.Name.Font
        document.save(long_pdf)
    document = processor.process(long_pdf, "pdf")
    assert [(warning.page_number, warning.code) for warning in document.warnings] == [
        (number, "PAGE_NOT_READ") for number in damaged
    ]
    assert len(json_of(document)["pages"]) == PAGES - len(damaged)
    assert "page number 1 of" in text_of(document)
    assert f"Document 7 page {PAGES}" in text_of(document)
