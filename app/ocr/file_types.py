"""Which uploads are accepted, and whether a file really is what its name says.

This only looks at file signatures and container indexes, with bounded reads. Opening a document
for real (damage, page count, passwords) is the worker's job, away from the API.
"""

import struct
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import BinaryIO

import olefile

from app.core.errors import AppError

HEAD_BYTES = 8192
MAX_FILENAME_LENGTH = 255
# Office documents have tens to hundreds of parts; this is far above any real one.
MAX_ZIP_INDEX_BYTES = 4 * 1024 * 1024
_ZIP_END_RECORD_BYTES = 22
_ZIP_MAX_COMMENT_BYTES = 65535

_OLE_SIGNATURE = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
_BINARY_SIGNATURES = (b"%PDF-", b"PK\x03\x04", _OLE_SIGNATURE, b"\x89PNG", b"\xff\xd8\xff", b"GIF8")

Check = Callable[[BinaryIO, bytes], bool]


@dataclass(frozen=True)
class FileType:
    """`name` is the canonical extension: it becomes the stored file's extension."""

    name: str
    mime_types: frozenset[str]
    matches: Check
    supports_password: bool = False


def _starts_with(*signatures: bytes) -> Check:
    return lambda _file, head: head.startswith(signatures)


def _is_pdf(_file: BinaryIO, head: bytes) -> bool:
    return b"%PDF-" in head[:1024]  # readers accept some bytes before the header


def _is_webp(_file: BinaryIO, head: bytes) -> bool:
    return head[:4] == b"RIFF" and head[8:12] == b"WEBP"


def _is_plain_text(_file: BinaryIO, head: bytes) -> bool:
    if head.startswith((b"\xff\xfe", b"\xfe\xff")):
        return True  # UTF-16 text contains NUL bytes
    return b"\x00" not in head and not head.startswith(_BINARY_SIGNATURES)


def _open_document(mime_type: str) -> Check:
    # The format requires an uncompressed first entry that names the document type.
    marker = b"mimetype" + mime_type.encode()
    return lambda _file, head: head.startswith(b"PK\x03\x04") and head[30:].startswith(marker)


def _office_xml(folder: bytes) -> Check:
    def check(file: BinaryIO, head: bytes) -> bool:
        if not head.startswith(b"PK\x03\x04"):
            return False
        names = _zip_entry_names(file)
        return b"[Content_Types].xml" in names and any(name.startswith(folder) for name in names)

    return check


def _legacy_office(*streams: str) -> Check:
    def check(file: BinaryIO, head: bytes) -> bool:
        return head.startswith(_OLE_SIGNATURE) and _has_ole_stream(file, *streams)

    return check


def _zip_entry_names(file: BinaryIO) -> set[bytes]:
    """Names in a ZIP index, or an empty set when the index is damaged or unreasonably large.

    `zipfile` loads every entry, so a small crafted upload could use a great deal of memory.
    """
    size = file.seek(0, 2)
    file.seek(max(0, size - _ZIP_END_RECORD_BYTES - _ZIP_MAX_COMMENT_BYTES))
    tail = file.read()
    end = tail.rfind(b"PK\x05\x06")
    if end < 0 or len(tail) - end < _ZIP_END_RECORD_BYTES:
        return set()
    index_size, index_offset = struct.unpack_from("<II", tail, end + 12)
    if index_size > MAX_ZIP_INDEX_BYTES or index_offset + index_size > size:
        return set()

    file.seek(index_offset)
    index = file.read(index_size)
    names: set[bytes] = set()
    position = 0
    while index[position : position + 4] == b"PK\x01\x02" and position + 46 <= len(index):
        name_size, extra_size, comment_size = struct.unpack_from("<HHH", index, position + 28)
        names.add(index[position + 46 : position + 46 + name_size])
        position += 46 + name_size + extra_size + comment_size
    return names


def _has_ole_stream(file: BinaryIO, *streams: str) -> bool:
    file.seek(0)
    try:
        with olefile.OleFileIO(file) as ole:
            return any(ole.exists(stream) for stream in streams)
    except Exception:  # a damaged container raises many different errors
        return False


_OOXML = "application/vnd.openxmlformats-officedocument"
_ODF = "application/vnd.oasis.opendocument"


def _types() -> dict[str, FileType]:
    def make(name: str, matches: Check, *mimes: str, password: bool = False) -> FileType:
        return FileType(name, frozenset(mimes), matches, password)

    jpeg = make("jpg", _starts_with(b"\xff\xd8\xff"), "image/jpeg", "image/jpg", "image/pjpeg")
    tiff = make("tiff", _starts_with(b"II*\x00", b"MM\x00*", b"II+\x00", b"MM\x00+"), "image/tiff")
    word, excel, powerpoint = (_office_xml(f) for f in (b"word/", b"xl/", b"ppt/"))
    types = [
        make("pdf", _is_pdf, "application/pdf", "application/x-pdf", password=True),
        jpeg,
        make("png", _starts_with(b"\x89PNG\r\n\x1a\n"), "image/png", "image/x-png"),
        tiff,
        make("gif", _starts_with(b"GIF87a", b"GIF89a"), "image/gif"),
        make("bmp", _starts_with(b"BM"), "image/bmp", "image/x-ms-bmp", "image/x-bmp"),
        make("webp", _is_webp, "image/webp"),
        make("docx", word, f"{_OOXML}.wordprocessingml.document"),
        make("docm", word, "application/vnd.ms-word.document.macroenabled.12"),
        make("xlsx", excel, f"{_OOXML}.spreadsheetml.sheet"),
        make("xlsm", excel, "application/vnd.ms-excel.sheet.macroenabled.12"),
        make("pptx", powerpoint, f"{_OOXML}.presentationml.presentation"),
        make("pptm", powerpoint, "application/vnd.ms-powerpoint.presentation.macroenabled.12"),
        make("doc", _legacy_office("WordDocument"), "application/msword"),
        make("xls", _legacy_office("Workbook", "Book"), "application/vnd.ms-excel"),
        make("ppt", _legacy_office("PowerPoint Document"), "application/vnd.ms-powerpoint"),
        make("odt", _open_document(f"{_ODF}.text"), f"{_ODF}.text"),
        make("ods", _open_document(f"{_ODF}.spreadsheet"), f"{_ODF}.spreadsheet"),
        make("odp", _open_document(f"{_ODF}.presentation"), f"{_ODF}.presentation"),
        make("rtf", _starts_with(b"{\\rtf"), "application/rtf", "text/rtf", "application/msword"),
        # Windows browsers send CSV files as Excel.
        make("csv", _is_plain_text, "text/csv", "text/plain", "application/vnd.ms-excel"),
        make("tsv", _is_plain_text, "text/tab-separated-values", "text/plain"),
    ]
    return {t.name: t for t in types} | {"jpeg": jpeg, "tif": tiff}


FILE_TYPES = _types()
_GENERIC_MIME_TYPES = frozenset({"", "application/octet-stream", "binary/octet-stream"})


def sanitize_filename(filename: str) -> str:
    """A display name without any path or invisible characters. It is never used as a path."""
    name = unicodedata.normalize("NFC", filename).replace("\\", "/").rsplit("/", 1)[-1]
    name = "".join(c for c in name if unicodedata.category(c)[0] != "C").strip()
    suffix = PurePosixPath(name).suffix
    stem = name.removesuffix(suffix)
    return (stem[: max(0, MAX_FILENAME_LENGTH - len(suffix))] + suffix)[:MAX_FILENAME_LENGTH]


def identify(file: BinaryIO, filename: str, content_type: str | None) -> FileType:
    """The file's type, once its extension, declared MIME type and content all agree."""
    extension = PurePosixPath(filename).suffix.removeprefix(".").lower()
    file_type = FILE_TYPES.get(extension)
    if file_type is None:
        raise AppError(
            "UNSUPPORTED_FILE_TYPE",
            "This file type is not supported.",
            status_code=415,
            details={"supported_extensions": sorted(FILE_TYPES)},
        )
    declared = (content_type or "").split(";")[0].strip().lower()
    if declared not in _GENERIC_MIME_TYPES | file_type.mime_types:
        raise AppError(
            "CONTENT_TYPE_MISMATCH",
            "The declared content type does not match the file extension.",
            status_code=415,
        )

    file.seek(0)
    head = file.read(HEAD_BYTES)
    if not head:
        raise AppError("EMPTY_FILE", "The file is empty.", status_code=422)
    if file_type.matches(file, head):
        return file_type
    # Office encrypts a document by wrapping it in an OLE container.
    if head.startswith(_OLE_SIGNATURE) and _has_ole_stream(file, "EncryptedPackage"):
        raise AppError(
            "PASSWORD_PROTECTED",
            "Password-protected Office documents are not supported. Remove the password first.",
            status_code=422,
        )
    raise AppError(
        "FILE_CONTENT_MISMATCH",
        "The file's content does not match its extension, or the file is damaged.",
        status_code=415,
    )
