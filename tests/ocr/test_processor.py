import io
import json
import os
import signal
import subprocess
import zipfile
from collections.abc import Callable
from pathlib import Path
from xml.sax.saxutils import escape

import pikepdf
import pytest
from PIL import Image

from app.db.models import OutputFormat
from app.ocr.errors import DocumentError, EngineError
from app.ocr.file_types import identify
from app.ocr.processor import DocumentProcessor, ProcessedDocument
from tests.ocr.conftest import SCAN_LINES, draw_page

NewProcessor = Callable[..., DocumentProcessor]


def text_of(document: ProcessedDocument) -> str:
    return document.outputs[OutputFormat.TEXT].decode()


def json_of(document: ProcessedDocument, name: OutputFormat = OutputFormat.JSON) -> dict:
    return json.loads(document.outputs[name])


def assert_scan_was_read(document: ProcessedDocument) -> None:
    text = " ".join(text_of(document).split())
    for line in SCAN_LINES:
        assert line in text


# --- Images and scans ---


def test_scan_in_every_format(
    processor: DocumentProcessor, scan: Image.Image, tmp_path: Path
) -> None:
    scan.save(tmp_path / "input.png", dpi=(150, 150))
    document = processor.process(tmp_path / "input.png", "png")
    assert_scan_was_read(document)
    assert SCAN_LINES[0] in document.outputs[OutputFormat.MARKDOWN].decode()

    result = json_of(document)
    assert result["engine"] == {
        "liteparse_version": "2.23.3",
        "ocr_backend": "ocria-nano",
        "model_version": "1.5.0",
    }
    assert result["document"] == {"file_type": "png", "page_count": 1, "metadata": None}
    page = result["pages"][0]
    assert page["used_ocr"] is True
    assert (round(page["width"]), round(page["height"])) == (595, 842)
    item = next(i for i in page["text_items"] if "Invoice" in i["text"])
    assert 0 < item["confidence"] <= 1
    # 150 and 200 pixels at 150 DPI are 72 and 96 points.
    assert item["box"]["x"] == pytest.approx(72, abs=8)
    assert item["box"]["y"] == pytest.approx(96, abs=20)

    layout = json_of(document, OutputFormat.LAYOUT)
    assert layout["pages"][0]["text_items"] == page["text_items"]
    assert all(set(block) == {"type", "box", "level"} for block in layout["pages"][0]["blocks"])


@pytest.mark.parametrize("file_type", ["jpg", "gif", "bmp", "webp"])
def test_other_image_types(
    processor: DocumentProcessor, scan: Image.Image, tmp_path: Path, file_type: str
) -> None:
    source = tmp_path / f"input.{file_type}"
    scan.save(source)
    assert_scan_was_read(processor.process(source, file_type))


@pytest.mark.parametrize("angle", [90, 180, 270])
def test_turned_pages(processor: DocumentProcessor, tmp_path: Path, angle: int) -> None:
    lines = [f"Clause {i} of the agreement between both companies" for i in range(30)]
    draw_page(lines, size=24).rotate(angle, expand=True).save(tmp_path / "input.png")
    document = processor.process(tmp_path / "input.png", "png")
    assert "Clause 7 of the agreement" in text_of(document)
    assert document.warnings == []


@pytest.mark.parametrize("angle", [90, 270])
def test_turned_page_with_few_lines_is_read_or_gives_a_warning(
    processor: DocumentProcessor, scan: Image.Image, tmp_path: Path, angle: int
) -> None:
    """LiteParse 2.23.3 loses the text of these pages (issue 771)."""
    scan.rotate(angle, expand=True).save(tmp_path / "input.png")
    document = processor.process(tmp_path / "input.png", "png")
    if SCAN_LINES[0] not in text_of(document):
        assert [w.code for w in document.warnings] == ["LITTLE_TEXT_FOUND"]


def test_every_page_of_a_fax_is_read(
    processor: DocumentProcessor, scan: Image.Image, tmp_path: Path
) -> None:
    pages = [scan.convert("1")] * 3
    pages[0].save(
        tmp_path / "input.tiff", save_all=True, append_images=pages[1:], compression="group4"
    )
    document = processor.process(tmp_path / "input.tiff", "tiff")
    assert document.page_count == 3
    assert text_of(document).count(SCAN_LINES[0]) == 3


def test_blank_scan_gives_a_warning(processor: DocumentProcessor, tmp_path: Path) -> None:
    Image.new("RGB", (1240, 1754), "white").save(tmp_path / "input.png")
    document = processor.process(tmp_path / "input.png", "png")
    assert [(w.code, w.page_number) for w in document.warnings] == [("LITTLE_TEXT_FOUND", 1)]
    assert json_of(document)["warnings"][0]["code"] == "LITTLE_TEXT_FOUND"


# --- Office documents ---

_NAMESPACES = " ".join(
    f'xmlns:{prefix}="urn:oasis:names:tc:opendocument:xmlns:{name}:1.0"'
    for prefix, name in {
        "office": "office",
        "style": "style",
        "text": "text",
        "table": "table",
        "draw": "drawing",
        "svg": "svg-compatible",
        "presentation": "presentation",
    }.items()
)


def open_document(path: Path, kind: str, body: str, master: str = "", picture: bytes = b"") -> Path:
    mime = f"application/vnd.oasis.opendocument.{kind}"
    entries = {"/": mime, "content.xml": "text/xml", "styles.xml": "text/xml"}
    if picture:
        entries["Pictures/a.png"] = "image/png"
    manifest = "".join(
        f'<manifest:file-entry manifest:full-path="{name}" manifest:media-type="{media_type}"/>'
        for name, media_type in entries.items()
    )
    with zipfile.ZipFile(path, "w") as file:
        file.writestr("mimetype", mime)
        file.writestr(
            "META-INF/manifest.xml",
            "<manifest:manifest "
            'xmlns:manifest="urn:oasis:names:tc:opendocument:xmlns:manifest:1.0">'
            f"{manifest}</manifest:manifest>",
        )
        file.writestr(
            "content.xml",
            f'<office:document-content {_NAMESPACES} xmlns:xlink="http://www.w3.org/1999/xlink" '
            f'office:version="1.3"><office:body><office:{kind}>{body}</office:{kind}></office:body>'
            "</office:document-content>",
        )
        file.writestr(
            "styles.xml",
            f'<office:document-styles {_NAMESPACES} office:version="1.3">{master}'
            "</office:document-styles>",
        )
        if picture:
            file.writestr("Pictures/a.png", picture)
    return path


def text_document(path: Path, *paragraphs: str, extra: str = "", picture: bytes = b"") -> Path:
    body = "".join(f"<text:p>{escape(paragraph)}</text:p>" for paragraph in paragraphs)
    return open_document(path, "text", body + extra, picture=picture)


def save_as(source: Path, file_type: str) -> Path:
    """Saves a document as another type with LibreOffice."""
    subprocess.run(  # noqa: S603
        ["soffice", "--headless", "--convert-to", file_type, "--outdir", source.parent, source],  # noqa: S607
        check=True,
        capture_output=True,
    )
    return source.with_suffix(f".{file_type}")


@pytest.mark.parametrize(
    ("kind", "file_type"),
    [
        *(("text", t) for t in ("odt", "doc", "docx", "docm", "rtf")),
        *(("presentation", t) for t in ("odp", "ppt", "pptx", "pptm")),
    ],
)
def test_office_documents(
    processor: DocumentProcessor, tmp_path: Path, kind: str, file_type: str
) -> None:
    original = tmp_path / ("input.odt" if kind == "text" else "input.odp")
    if kind == "text":
        text_document(original, "Quarterly report", "Revenue rose")
    else:
        boxes = "".join(
            f'<draw:frame svg:width="20cm" svg:height="3cm" svg:x="2cm" svg:y="{y}cm">'
            f"<draw:text-box><text:p>{value}</text:p></draw:text-box></draw:frame>"
            for y, value in ((2, "Quarterly report"), (8, "Revenue rose"))
        )
        master = '<office:master-styles><style:master-page style:name="m"/></office:master-styles>'
        page = f'<draw:page draw:name="1" draw:master-page-name="m">{boxes}</draw:page>'
        open_document(original, kind, page, master)
    source = original if file_type == original.suffix[1:] else save_as(original, file_type)

    with source.open("rb") as file:
        assert identify(file, source.name, None).name == file_type
    document = processor.process(source, file_type)
    text = " ".join(text_of(document).split())
    assert "Quarterly report" in text
    assert "Revenue rose" in text
    assert document.page_count == 1
    assert json_of(document)["pages"][0]["used_ocr"] is False


@pytest.mark.parametrize("file_type", ["ods", "xls", "xlsx", "xlsm"])
def test_spreadsheets_keep_every_value(
    processor: DocumentProcessor, tmp_path: Path, file_type: str
) -> None:
    def cell(value: str, attributes: str = "") -> str:
        return (
            f"<table:table-cell {attributes or 'office:value-type="string"'}>"
            f"<text:p>{value}</text:p></table:table-cell>"
        )

    # Printed, the first value would be cut at its column's edge and the number shown as ###.
    long_value = "Quarterly report with a long title"
    number = cell("", 'office:value-type="float" office:value="123456789012"')
    sheets = (
        f"<table:table-row>{cell(long_value)}{cell('Revenue')}</table:table-row>"
        f'<table:table-row table:number-rows-repeated="5"><table:table-cell/></table:table-row>'
        f"<table:table-row><table:table-cell/>{number}{cell('=1+1')}"
        '<table:table-cell table:number-columns-repeated="900"/></table:table-row>',
        f"<table:table-row>{cell('second sheet')}</table:table-row>",
    )
    body = "".join(
        f'<table:table table:name="Sheet {i}">{rows}</table:table>' for i, rows in enumerate(sheets)
    )
    source = open_document(tmp_path / "input.ods", "spreadsheet", body)
    if file_type != "ods":
        source = save_as(source, file_type)

    with source.open("rb") as file:
        assert identify(file, source.name, None).name == file_type
    document = processor.process(source, file_type)
    assert document.page_count == 2
    assert text_of(document) == f"{long_value}\tRevenue\n\t123456789012\t=1+1\fsecond sheet"
    result = json_of(document)
    assert [page["label"] for page in result["pages"]] == ["Sheet 0", "Sheet 1"]
    assert result["engine"] is None
    markdown = document.outputs[OutputFormat.MARKDOWN].decode()
    assert "## Sheet 1\n\n| second sheet |" in markdown


def test_spreadsheet_that_unpacks_into_too_many_cells(
    processor: DocumentProcessor, tmp_path: Path
) -> None:
    row = (
        '<table:table-row table:number-rows-repeated="1000000"><table:table-cell '
        'office:value-type="string" table:number-columns-repeated="50"><text:p>x</text:p>'
        "</table:table-cell></table:table-row>"
    )
    body = f'<table:table table:name="S">{row}</table:table>'
    source = open_document(tmp_path / "input.ods", "spreadsheet", body)
    with pytest.raises(DocumentError) as error:
        processor.process(source, "ods")
    assert error.value.code in ("TABLE_TOO_LARGE", "CONVERSION_TIMEOUT")


def test_text_in_other_scripts_is_kept(processor: DocumentProcessor, tmp_path: Path) -> None:
    """Text without a matching font in the image would disappear."""
    lines = ("データ処理", "简体中文", "한국어", "Привет мир", "Καλημέρα", "Tiếng Việt", "नमस्ते")
    source = text_document(tmp_path / "input.odt", *lines)
    document = processor.process(source, "odt")
    for line in lines:
        assert line in text_of(document)
        assert line in document.outputs[OutputFormat.MARKDOWN].decode()


def _picture(href: str) -> str:
    return (
        '<text:p><draw:frame text:anchor-type="as-char" svg:width="16cm" svg:height="22cm">'
        f'<draw:image xlink:href="{href}" xlink:type="simple"/></draw:frame></text:p>'
    )


def test_documents_cannot_read_files_on_the_worker(
    processor: DocumentProcessor, scan: Image.Image, tmp_path: Path
) -> None:
    buffer = io.BytesIO()
    scan.save(buffer, "PNG")
    secret_image, secret_text = tmp_path / "secret.png", tmp_path / "secret.txt"
    secret_image.write_bytes(buffer.getvalue())
    secret_text.write_text("Invoice secret")

    embedded = text_document(
        tmp_path / "embedded.odt",
        "Visible",
        extra=_picture("Pictures/a.png"),
        picture=buffer.getvalue(),
    )
    assert "Invoice" in text_of(processor.process(embedded, "odt"))  # the same picture, inside

    linked_section = (
        '<text:section text:name="s"><text:section-source xlink:type="simple" '
        f'xlink:href="{secret_text.as_uri()}" text:filter-name="Text"/><text:p>old</text:p>'
        "</text:section>"
    )
    for extra in (_picture(secret_image.as_uri()), linked_section):
        linked = text_document(tmp_path / "linked.odt", "Visible", extra=extra)
        text = text_of(processor.process(linked, "odt"))
        assert "Visible" in text
        assert "Invoice" not in text


def test_conversion_that_takes_too_long(new_processor: NewProcessor, tmp_path: Path) -> None:
    source = text_document(tmp_path / "input.odt", "Hello")
    with pytest.raises(DocumentError) as error:
        new_processor(conversion_timeout_seconds=0.2).process(source, "odt")
    assert error.value.code == "CONVERSION_TIMEOUT"
    assert not [c for c in _processes() if b"soffice" in c]


def _processes() -> list[bytes]:
    commands = []
    for entry in Path("/proc").glob("[0-9]*/cmdline"):
        try:
            commands.append(entry.read_bytes())
        except OSError:
            continue  # it has ended
    return commands


@pytest.mark.parametrize("cut", [300, 400, -60, -1])
def test_damaged_office_document(processor: DocumentProcessor, tmp_path: Path, cut: int) -> None:
    """LibreOffice would open some of these as text and return their raw bytes."""
    source = text_document(tmp_path / "input.odt", "Hello")
    intact = source.read_bytes()
    for _ in range(4):  # it does not decide the same way each time
        source.write_bytes(intact[:cut])
        with pytest.raises(DocumentError) as error:
            processor.process(source, "odt")
        assert error.value.code == "CORRUPT_DOCUMENT"


# --- PDF ---


@pytest.fixture(scope="session")
def pdf(tmp_path_factory: pytest.TempPathFactory) -> Path:
    folder = tmp_path_factory.mktemp("pdf")
    return save_as(text_document(folder / "file.odt", "Contract 2026", "Signed by both"), "pdf")


def test_pdf_with_text_needs_no_ocr(processor: DocumentProcessor, pdf: Path) -> None:
    document = processor.process(pdf, "pdf")
    result = json_of(document)
    assert "Contract 2026" in text_of(document)
    assert result["pages"][0]["used_ocr"] is False
    assert {item["confidence"] for item in result["pages"][0]["text_items"]} == {None}
    assert "LibreOffice" in result["document"]["metadata"]["producer"]


def test_scanned_pdf(processor: DocumentProcessor, scan: Image.Image, tmp_path: Path) -> None:
    scan.save(tmp_path / "input.pdf", resolution=150)
    document = processor.process(tmp_path / "input.pdf", "pdf")
    assert_scan_was_read(document)
    assert json_of(document)["pages"][0]["used_ocr"] is True


def test_protected_pdf(processor: DocumentProcessor, pdf: Path, tmp_path: Path) -> None:
    source = tmp_path / "input.pdf"
    with pikepdf.open(pdf) as document:
        document.save(source, encryption=pikepdf.Encryption(user="opén", owner="owner"))
    assert "Contract 2026" in text_of(processor.process(source, "pdf", "opén"))


# --- Failures of the OCR process ---


def test_ocr_that_takes_too_long(
    new_processor: NewProcessor, scan: Image.Image, tmp_path: Path
) -> None:
    scan.save(tmp_path / "input.png")
    with pytest.raises(DocumentError) as error:
        new_processor(ocr_timeout_seconds=0.05).process(tmp_path / "input.png", "png")
    assert error.value.code == "PROCESSING_TIMEOUT"


def test_worker_recovers_when_the_ocr_process_dies(
    new_processor: NewProcessor, scan: Image.Image, tmp_path: Path
) -> None:
    scan.save(tmp_path / "input.png")
    others = _children()
    processor = new_processor()
    assert_scan_was_read(processor.process(tmp_path / "input.png", "png"))
    for pid in _children() - others:
        os.kill(pid, signal.SIGKILL)
    with pytest.raises(EngineError):
        processor.process(tmp_path / "input.png", "png")
    assert_scan_was_read(processor.process(tmp_path / "input.png", "png"))


def _children() -> set[int]:
    return {
        int(entry.parent.name)
        for entry in Path("/proc").glob("[0-9]*/stat")
        if entry.read_text().rsplit(")", 1)[1].split()[1] == str(os.getpid())
    }


def test_no_files_are_left_behind(
    processor: DocumentProcessor, scan: Image.Image, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.setattr("tempfile.tempdir", str(work))
    scan.save(tmp_path / "input.tiff")
    processor.process(tmp_path / "input.tiff", "tiff")
    (tmp_path / "bad.pdf").write_bytes(b"%PDF-1.7 nothing")
    with pytest.raises(DocumentError):
        processor.process(tmp_path / "bad.pdf", "pdf")
    assert list(work.iterdir()) == []


def test_tesseract_backend(new_processor: NewProcessor, scan: Image.Image, tmp_path: Path) -> None:
    scan.save(tmp_path / "input.png", dpi=(150, 150))
    document = new_processor(ocr_backend="tesseract").process(tmp_path / "input.png", "png")
    assert_scan_was_read(document)
    assert json_of(document)["engine"]["model_version"] is None
