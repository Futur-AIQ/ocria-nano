from pathlib import Path

import pikepdf
import pytest
from PIL import Image

from app.core.settings import WorkerSettings
from app.ocr.errors import DocumentError
from app.ocr.prepare import PreparedDocument, prepare
from tests.conftest import SECRETS


def run(source: Path, password: str | None = None, **limits: int) -> PreparedDocument:
    work = source.parent / "work"
    work.mkdir(exist_ok=True)
    settings = WorkerSettings(_env_file=None, **{**SECRETS, **limits})
    return prepare(source, source.suffix[1:], password, work, settings)


def code(source: Path, password: str | None = None, **limits: int) -> str:
    with pytest.raises(DocumentError) as error:
        run(source, password, **limits)
    return error.value.code


def make_pdf(path: Path, pages: int = 1, **options: object) -> Path:
    with pikepdf.new() as document:
        for _ in range(pages):
            document.add_blank_page()
        document.save(path, **options)
    return path


def page_sizes(path: Path) -> list[tuple[int, int]]:
    with pikepdf.open(path) as document:
        return [
            (round(float(page.mediabox[2])), round(float(page.mediabox[3])))
            for page in document.pages
        ]


def test_pdf_limits(tmp_path: Path) -> None:
    source = make_pdf(tmp_path / "a.pdf", pages=3)
    prepared = run(source, max_pages=3)
    assert (prepared.path, prepared.page_count, prepared.is_original_pdf) == (source, 3, True)
    assert code(source, max_pages=2) == "TOO_MANY_PAGES"
    assert code(make_pdf(tmp_path / "empty.pdf", pages=0)) == "EMPTY_DOCUMENT"


def test_pdf_passwords(tmp_path: Path) -> None:
    source = make_pdf(tmp_path / "a.pdf", encryption=pikepdf.Encryption(user="user", owner="owner"))
    assert code(source) == "PASSWORD_REQUIRED"
    assert code(source, "wrong") == "PASSWORD_INCORRECT"
    for password in ("user", "owner"):
        with pikepdf.open(run(source, password).path) as decrypted:
            assert not decrypted.is_encrypted


def test_pdf_that_only_restricts_printing_needs_no_password(tmp_path: Path) -> None:
    source = make_pdf(tmp_path / "a.pdf", encryption=pikepdf.Encryption(user="", owner="owner"))
    assert run(source).page_count == 1


@pytest.mark.parametrize("name", ["a.pdf", "a.png", "a.tiff"])
def test_damaged_files(tmp_path: Path, name: str) -> None:
    source = tmp_path / name
    image = Image.effect_noise((300, 300), 50)
    if name == "a.pdf":
        make_pdf(source)
        source.write_bytes(source.read_bytes()[:100])
    else:
        image.save(source)
        source.write_bytes(source.read_bytes()[: 300 * 100])
    assert code(source) == "CORRUPT_DOCUMENT"


@pytest.mark.parametrize("name", ["a.png", "a.tiff"])
def test_image_with_too_many_pixels(tmp_path: Path, name: str) -> None:
    Image.new("1", (1000, 1000)).save(tmp_path / name)
    assert run(tmp_path / name, max_image_pixels=1_000_000).page_count == 1
    assert code(tmp_path / name, max_image_pixels=999_999) == "IMAGE_TOO_LARGE"


def test_photo_is_turned_upright(tmp_path: Path) -> None:
    photo = Image.new("RGB", (200, 100), "white")
    photo.paste("black", (0, 0, 20, 20))  # the top left corner, which belongs at the top right
    exif = Image.Exif()
    exif[0x0112] = 6
    photo.save(tmp_path / "a.jpg", exif=exif)
    with Image.open(run(tmp_path / "a.jpg").path) as upright:
        assert upright.size == (100, 200)
        assert upright.getpixel((95, 5))[0] < 50
        assert upright.getpixel((5, 5))[0] > 200


def test_tiff_pages_of_different_kinds(tmp_path: Path) -> None:
    pages = [
        Image.new("1", (300, 600), 1),
        Image.new("RGBA", (600, 300), (0, 0, 0, 0)),
        Image.new("CMYK", (300, 300)),
        Image.new("I;16", (300, 300), 40_000),
    ]
    source = tmp_path / "a.tiff"
    pages[0].save(source, save_all=True, append_images=pages[1:], dpi=(150, 150))
    prepared = run(source)
    assert prepared.page_count == 4
    assert page_sizes(prepared.path) == [(144, 288), (288, 144), (144, 144), (144, 144)]
    assert code(source, max_pages=3) == "TOO_MANY_PAGES"


def test_our_own_mistakes_are_not_blamed_on_the_document(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(*_: object, **__: object) -> None:
        raise ValueError("wrong use of Pillow")

    Image.new("L", (50, 50)).save(tmp_path / "a.tiff")
    monkeypatch.setattr("app.ocr.prepare._pdf_compatible", fail)
    with pytest.raises(ValueError, match="wrong use"):
        run(tmp_path / "a.tiff")
