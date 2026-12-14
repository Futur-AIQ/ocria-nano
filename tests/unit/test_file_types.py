import io
import struct

import pytest

from app.core.errors import AppError
from app.ocr import file_types
from app.ocr.file_types import identify, sanitize_filename
from tests.samples import DOCX, JPEG, ODT, PDF, PNG, PPTX, XLSX, archive

OLE_SIGNATURE = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"


def _identify(name: str, data: bytes, mime: str | None = None) -> str:
    return identify(io.BytesIO(data), name, mime).name


def _code(name: str, data: bytes, mime: str | None = None) -> str:
    with pytest.raises(AppError) as error:
        _identify(name, data, mime)
    return error.value.code


@pytest.mark.parametrize(
    ("name", "data", "mime", "expected"),
    [
        ("a.pdf", PDF, "application/pdf", "pdf"),
        ("A.PDF", b"\n\n" + PDF, "application/pdf; charset=binary", "pdf"),
        ("a.jpeg", JPEG, "image/jpeg", "jpg"),
        ("a.png", PNG, None, "png"),
        ("a.tif", b"II*\x00rest", "image/tiff", "tiff"),
        ("a.webp", b"RIFF\x00\x00\x00\x00WEBPVP8 ", "image/webp", "webp"),
        ("a.docx", DOCX, "application/octet-stream", "docx"),
        ("a.xlsx", XLSX, None, "xlsx"),
        ("a.pptx", PPTX, None, "pptx"),
        ("a.odt", ODT, None, "odt"),
        ("a.rtf", b"{\\rtf1 hello}", "text/rtf", "rtf"),
        ("a.csv", b"a,b\n1,2\n", "application/vnd.ms-excel", "csv"),
        ("a.csv", "a,b\n1,2\n".encode("utf-16"), "text/csv", "csv"),
        ("a.csv", "naïve;é\n".encode("cp1252"), "text/csv", "csv"),
    ],
)
def test_accepted_files(name: str, data: bytes, mime: str | None, expected: str) -> None:
    assert _identify(name, data, mime) == expected


@pytest.mark.parametrize(
    ("name", "data", "mime", "code"),
    [
        ("a.exe", b"MZ", None, "UNSUPPORTED_FILE_TYPE"),
        ("noextension", PDF, None, "UNSUPPORTED_FILE_TYPE"),
        ("a.pdf.exe", PDF, None, "UNSUPPORTED_FILE_TYPE"),
        ("a.svg", b"<svg/>", None, "UNSUPPORTED_FILE_TYPE"),
        ("a.pdf", PDF, "text/html", "CONTENT_TYPE_MISMATCH"),
        ("a.pdf", b"", None, "EMPTY_FILE"),
        ("a.pdf", b"MZ executable", None, "FILE_CONTENT_MISMATCH"),
        ("a.png", PDF, None, "FILE_CONTENT_MISMATCH"),
        ("a.docx", XLSX, None, "FILE_CONTENT_MISMATCH"),
        ("a.docx", archive("word/document.xml"), None, "FILE_CONTENT_MISMATCH"),
        ("a.docx", DOCX[:-30], None, "FILE_CONTENT_MISMATCH"),
        ("a.odt", DOCX, None, "FILE_CONTENT_MISMATCH"),
        ("a.csv", PDF, None, "FILE_CONTENT_MISMATCH"),
        ("a.csv", b"a,b\x00", None, "FILE_CONTENT_MISMATCH"),
        (
            "a.doc",
            b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\xff" * 600,
            None,
            "FILE_CONTENT_MISMATCH",
        ),
    ],
)
def test_rejected_files(name: str, data: bytes, mime: str | None, code: str) -> None:
    assert _code(name, data, mime) == code


def test_encrypted_office_file_gets_its_own_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        file_types, "_has_ole_stream", lambda _file, *streams: "EncryptedPackage" in streams
    )
    assert _code("a.docx", OLE_SIGNATURE + b"rest") == "PASSWORD_PROTECTED"


def test_archive_claiming_a_huge_index_is_not_read() -> None:
    class CountingFile(io.BytesIO):
        largest_read = 0

        def read(self, size: int | None = -1, /) -> bytes:
            data = super().read(size)
            self.largest_read = max(self.largest_read, len(data))
            return data

    index_size = file_types.MAX_ZIP_INDEX_BYTES + 1
    end_record = b"PK\x05\x06" + struct.pack("<HHHHIIH", 0, 0, 1, 1, index_size, 0, 0)
    file = CountingFile(b"PK\x03\x04" + b"\x00" * index_size + end_record)
    with pytest.raises(AppError):
        identify(file, "a.docx", None)
    assert file.largest_read < 100_000


@pytest.mark.parametrize(
    ("supplied", "expected"),
    [
        ("report.pdf", "report.pdf"),
        ("../../etc/passwd.pdf", "passwd.pdf"),
        ("C:\\Users\\me\\scan.pdf", "scan.pdf"),
        ("line\r\nbreak\x00\u202e.pdf", "linebreak.pdf"),
        ("Rechnung für März.pdf", "Rechnung für März.pdf"),
        ("../", ""),
    ],
)
def test_sanitize_filename(supplied: str, expected: str) -> None:
    assert sanitize_filename(supplied) == expected


@pytest.mark.parametrize("length", [250, 251, 252, 253, 255, 300, 1000])
def test_long_filename_keeps_its_extension(length: int) -> None:
    name = sanitize_filename("x" * (length - 4) + ".pdf")
    assert name.endswith("x.pdf")
    assert len(name) == min(length, 255)
