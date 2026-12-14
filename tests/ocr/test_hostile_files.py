"""Small files that try to exhaust the worker, hang it, or read its data."""

import io
import os
import resource
import struct
import subprocess
import sys
import time
import zipfile
import zlib
from collections.abc import Callable, Iterator
from pathlib import Path

import pikepdf
import pytest
from PIL import Image

from app.db.models import OutputFormat
from app.ocr.errors import DocumentError, EngineError
from app.ocr.processor import DocumentProcessor
from tests.ocr.conftest import SCAN_LINES, SECRETS, worker_settings
from tests.ocr.test_processor import assert_scan_was_read, text_of

MEGABYTE = 1024 * 1024
_RELATIONSHIPS = "http://schemas.openxmlformats.org/package/2006/relationships"
_OFFICE = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_WORD = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_START = f'<w:document xmlns:w="{_WORD}"><w:body><w:p><w:r><w:t xml:space="preserve">'
_END = "</w:t></w:r></w:p></w:body></w:document>"


def word_document(path: Path, parts: Iterator[str]) -> None:
    content_types = (
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" '
        'ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Override PartName="/word/document.xml" ContentType="application/'
        'vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/></Types>'
    )
    relationships = (
        f'<Relationships xmlns="{_RELATIONSHIPS}"><Relationship Id="r1" '
        f'Type="{_OFFICE}/officeDocument" Target="word/document.xml"/></Relationships>'
    )
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as file:
        file.writestr("[Content_Types].xml", content_types)
        file.writestr("_rels/.rels", relationships)
        with file.open("word/document.xml", "w", force_zip64=True) as document:
            for part in parts:
                document.write(part.encode())


def docx_that_unpacks_to_400_megabytes(path: Path) -> None:
    paragraph = f"</w:t></w:r></w:p><w:p><w:r><w:t>{'a' * 60}"
    megabyte = paragraph * (MEGABYTE // len(paragraph))
    word_document(path, iter([_START, *[megabyte] * 400, _END]))


def docx_with_nested_entities(path: Path) -> None:
    entities = '<!ENTITY a "lol">' + "".join(
        f'<!ENTITY {chr(98 + i)} "{f"&{chr(97 + i)};" * 10}">' for i in range(9)
    )
    word_document(path, iter([f"<!DOCTYPE d [{entities}]>{_START}&j;{_END}"]))


def rtf_with_deep_nesting(path: Path) -> None:
    depth = 3_000_000
    path.write_bytes(b"{\\rtf1 " + b"{" * depth + b"x" + b"}" * depth + b"}")


def pdf_with_endless_drawing(path: Path) -> None:
    with pikepdf.new() as document:
        page = document.add_blank_page()
        commands = zlib.compress(b"0 0 m 100 100 l S\n" * (300 * MEGABYTE // 18), 9)
        page.Contents = pikepdf.Stream(document, commands, Filter=pikepdf.Name.FlateDecode)
        document.save(path)


def pdf_with_a_form_that_contains_itself(path: Path) -> None:
    with pikepdf.new() as document:
        page = document.add_blank_page()
        form = document.make_indirect(document.make_stream(b"/F Do /F Do"))
        form.Type, form.Subtype = pikepdf.Name.XObject, pikepdf.Name.Form
        form.BBox = [0, 0, 10, 10]
        resources = pikepdf.Dictionary(XObject=pikepdf.Dictionary(F=form))
        form.Resources = page.Resources = resources
        page.Contents = document.make_stream(b"/F Do")
        document.save(path)


def pdf_with_endless_script(path: Path) -> None:
    with pikepdf.new() as document:
        document.add_blank_page()
        document.Root.OpenAction = pikepdf.Dictionary(S=pikepdf.Name.JavaScript, JS="while(1){}")
        document.save(path)


def pdf_with_a_deep_page_tree(path: Path) -> None:
    with pikepdf.new() as document:
        document.add_blank_page()
        node = document.Root.Pages
        for _ in range(5000):
            node = document.make_indirect(
                pikepdf.Dictionary(Type=pikepdf.Name.Pages, Kids=[node], Count=1)
            )
        document.Root.Pages = node
        document.save(path)


def tiff_whose_pages_never_end(path: Path) -> None:
    tags = {256: 10, 257: 10, 258: 8, 259: 1, 262: 1, 273: 200, 277: 1, 279: 100}
    entries = b"".join(struct.pack("<HHII", tag, 3, 1, value) for tag, value in tags.items())
    first_page = struct.pack("<I", 8)
    path.write_bytes(
        b"II*\0" + first_page + struct.pack("<H", len(tags)) + entries + first_page + b"\0" * 300
    )


@pytest.mark.parametrize(
    ("make", "file_type"),
    [
        (docx_that_unpacks_to_400_megabytes, "docx"),
        (docx_with_nested_entities, "docx"),
        (rtf_with_deep_nesting, "rtf"),
        (pdf_with_endless_drawing, "pdf"),
        (pdf_with_a_form_that_contains_itself, "pdf"),
        (pdf_with_endless_script, "pdf"),
        (pdf_with_a_deep_page_tree, "pdf"),
        (tiff_whose_pages_never_end, "tiff"),
    ],
    ids=lambda value: getattr(value, "__name__", value),
)
def test_file_cannot_exhaust_the_worker(
    processor: DocumentProcessor,
    scan: Image.Image,
    tmp_path: Path,
    make: Callable[[Path], None],
    file_type: str,
) -> None:
    source = tmp_path / f"input.{file_type}"
    make(source)
    assert source.stat().st_size < 7 * MEGABYTE
    started = time.monotonic()
    try:
        document = processor.process(source, file_type)
    except (DocumentError, EngineError):
        pass
    else:
        assert len(text_of(document)) < 100
    assert time.monotonic() - started < 60
    largest_process = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss * 1024
    assert largest_process < worker_settings().process_memory_bytes * 1.1

    # And the next document is read normally.
    scan.save(tmp_path / "next.png", dpi=(150, 150))
    assert_scan_was_read(processor.process(tmp_path / "next.png", "png"))


def test_external_entities_are_not_loaded(processor: DocumentProcessor, tmp_path: Path) -> None:
    (tmp_path / "secret").write_text("SECRET-VALUE")
    entity = f'<!DOCTYPE d [<!ENTITY x SYSTEM "{(tmp_path / "secret").as_uri()}">]>'
    source = tmp_path / "input.docx"
    word_document(source, iter([f"{entity}{_START}&x;{_END}"]))
    try:
        document = processor.process(source, "docx")
    except DocumentError as error:
        assert error.code == "CORRUPT_DOCUMENT"
    else:
        assert "SECRET" not in text_of(document)


@pytest.mark.parametrize("inches", [47, 100, 200])
def test_very_large_pages_are_still_read(
    processor: DocumentProcessor, scan: Image.Image, tmp_path: Path, inches: int
) -> None:
    """The memory limit must not turn a large drawing into a blank page."""
    picture = io.BytesIO()
    scan.save(picture, "PDF", resolution=scan.height / inches)
    (tmp_path / "input.pdf").write_bytes(picture.getvalue())
    document = processor.process(tmp_path / "input.pdf", "pdf")
    assert SCAN_LINES[0] in document.outputs[OutputFormat.TEXT].decode()


def test_worker_processes_start_with_the_limit() -> None:
    script = (
        "import resource\n"
        "from celery.signals import worker_process_init\n"
        "import app.worker.celery_app\n"
        "worker_process_init.send(None)\n"
        "print(resource.getrlimit(resource.RLIMIT_DATA)[0])\n"
    )
    secrets = {name.upper(): str(value) for name, value in SECRETS.items()}
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-c", script],
        env={**os.environ, **secrets, "PROCESS_MEMORY_BYTES": "1000000000"},
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stdout.split()[-1] == "1000000000"
