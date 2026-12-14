"""Turns an uploaded file into something LiteParse reads completely and correctly.

Limits are checked here, because LiteParse skips what does not fit without an error: pages beyond
its maximum, and every TIFF page after the first.
"""

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

import pikepdf
from PIL import Image, ImageOps, UnidentifiedImageError

from app.core.settings import WorkerSettings
from app.ocr.errors import DocumentError
from app.ocr.office import convert

IMAGE_TYPES = frozenset({"jpg", "png", "gif", "bmp", "webp"})
DEFAULT_IMAGE_DPI = 150.0  # what LiteParse assumes for an image without a resolution
_EXIF_ORIENTATION = 0x0112


@dataclass(frozen=True)
class PreparedDocument:
    path: Path
    page_count: int
    # False for a PDF made here, whose metadata would describe the conversion, not the document.
    is_original_pdf: bool


def prepare(
    source: Path, file_type: str, password: str | None, work_dir: Path, settings: WorkerSettings
) -> PreparedDocument:
    """`source` must have `file_type` as its extension."""
    if file_type == "pdf":
        return _prepare_pdf(source, password, work_dir, settings.max_pages)
    if file_type in IMAGE_TYPES:
        path = _prepare_image(source, work_dir, settings.max_image_pixels)
        return PreparedDocument(path, page_count=1, is_original_pdf=False)
    if file_type == "tiff":
        pdf = _tiff_to_pdf(source, work_dir, settings)
    else:
        pdf = convert(source, "pdf", work_dir, settings.conversion_timeout_seconds)
    with _open_pdf(pdf) as document:
        page_count = len(document.pages)
    _check_page_count(page_count, settings.max_pages)
    return PreparedDocument(pdf, page_count, is_original_pdf=False)


def _check_page_count(page_count: int, max_pages: int) -> None:
    if page_count == 0:
        raise DocumentError("EMPTY_DOCUMENT", "The document has no pages.")
    if page_count > max_pages:
        raise DocumentError(
            "TOO_MANY_PAGES",
            f"The document has more pages than the maximum of {max_pages}.",
        )


# --- PDF ---


def _prepare_pdf(
    source: Path, password: str | None, work_dir: Path, max_pages: int
) -> PreparedDocument:
    with _open_pdf(source, password) as document:
        page_count = len(document.pages)
        _check_page_count(page_count, max_pages)
        if not document.is_encrypted:
            return PreparedDocument(source, page_count, is_original_pdf=True)
        # LiteParse takes a password only when its process starts, so it gets a decrypted copy.
        decrypted = work_dir / "decrypted.pdf"
        document.save(decrypted, encryption=False)
    return PreparedDocument(decrypted, page_count, is_original_pdf=True)


@contextmanager
def _open_pdf(path: Path, password: str | None = None) -> Iterator[pikepdf.Pdf]:
    try:
        with pikepdf.open(path, password=password or "") as document:
            yield document
    except pikepdf.PasswordError:
        if password:
            raise DocumentError("PASSWORD_INCORRECT", "The password is not correct.") from None
        raise DocumentError(
            "PASSWORD_REQUIRED", "The document is protected. Submit it with its password."
        ) from None
    except pikepdf.PdfError:
        raise _corrupt() from None


# --- Images ---


@contextmanager
def _decoding() -> Iterator[None]:
    """Reports a file that Pillow cannot decode as damaged.

    Keep only decoding inside it: Pillow raises the same errors when it is used wrongly, and that
    must not be blamed on the document.
    """
    try:
        yield
    except Image.DecompressionBombError:
        raise _image_too_large() from None
    except (UnidentifiedImageError, OSError, SyntaxError, ValueError, EOFError):
        raise _corrupt() from None


def _prepare_image(source: Path, work_dir: Path, max_pixels: int) -> Path:
    with _decoding():
        image = Image.open(source)
    with image:
        _check_pixels(image, max_pixels)
        with _decoding():
            image.load()  # finds damage that the header does not show
            orientation = image.getexif().get(_EXIF_ORIENTATION, 1)
        # Cameras store photos unrotated with a note on how to turn them, which LiteParse ignores.
        if orientation == 1:
            return source
        upright = work_dir / "upright.png"
        ImageOps.exif_transpose(image).convert("RGB").save(upright, dpi=_resolution(image))
        return upright


def _tiff_to_pdf(source: Path, work_dir: Path, settings: WorkerSettings) -> Path:
    target = work_dir / "pages.pdf"
    with _decoding():
        image = Image.open(source)
    # One file per page keeps a single page in memory, however long the document is.
    page_files = []
    with image:
        with _decoding():
            page_count = getattr(image, "n_frames", 1)
        _check_page_count(page_count, settings.max_pages)
        for number in range(page_count):
            with _decoding():
                image.seek(number)
            _check_pixels(image, settings.max_image_pixels)
            with _decoding():
                image.load()
            page = _pdf_compatible(image)
            page_file = work_dir / f"frame-{number}.pdf"
            # 1-bit pages are stored without loss, and Pillow refuses a JPEG quality for them.
            quality = {} if page.mode == "1" else {"quality": 95}
            page.save(page_file, "PDF", dpi=_resolution(image), **quality)
            page_files.append(page_file)

    with pikepdf.new() as document:
        pages = [pikepdf.open(page_file) for page_file in page_files]
        for page_pdf in pages:
            document.pages.extend(page_pdf.pages)
        document.save(target)
        for page_pdf in pages:
            page_pdf.close()
    return target


def _pdf_compatible(frame: Image.Image) -> Image.Image:
    upright = ImageOps.exif_transpose(frame)
    if upright.mode in ("1", "L", "RGB"):
        return upright
    if upright.mode.startswith("I;16") or upright.mode in ("I", "F"):
        # Scale to 8 bits: converting directly would cut every brighter value to white.
        low, high = upright.convert("F").getextrema()
        scale = 255 / (high - low) if high > low else 0
        return upright.convert("F").point(lambda v: (v * scale) + (-low * scale)).convert("L")
    if "A" in upright.getbands() or "transparency" in upright.info:
        page = Image.new("RGB", upright.size, "white")
        rgba = upright.convert("RGBA")
        page.paste(rgba, mask=rgba.getchannel("A"))
        return page
    return upright.convert("RGB")


def _resolution(image: Image.Image) -> tuple[float, float]:
    x, y = (float(value) for value in image.info.get("dpi", (0, 0)))
    # Files often hold 0 or 1 here, which would make a page metres wide.
    return (x, y) if x >= 10 and y >= 10 else (DEFAULT_IMAGE_DPI, DEFAULT_IMAGE_DPI)


def _check_pixels(image: Image.Image, max_pixels: int) -> None:
    if image.width * image.height > max_pixels:
        raise _image_too_large()


def _image_too_large() -> DocumentError:
    return DocumentError("IMAGE_TOO_LARGE", "The image has more pixels than allowed.")


def _corrupt() -> DocumentError:
    return DocumentError("CORRUPT_DOCUMENT", "The document is damaged and cannot be read.")
