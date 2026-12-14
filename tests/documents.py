"""Generated scans. Every page carries its document's name, so that mixed-up results are noticed."""

import io
import random
from functools import lru_cache

from PIL import Image, ImageDraw, ImageFont

LINES_PER_PAGE = 40
_WORDS = [
    "account",
    "amount",
    "approved",
    "balance",
    "before",
    "board",
    "building",
    "cannot",
    "capital",
    "change",
    "city",
    "company",
    "contract",
    "customer",
    "date",
    "delivery",
    "department",
    "different",
    "during",
    "effect",
    "every",
    "following",
    "general",
    "important",
    "increase",
    "information",
    "interest",
    "invoice",
    "large",
    "letter",
    "management",
    "market",
    "material",
    "member",
    "money",
    "month",
    "number",
    "office",
    "order",
    "other",
    "payment",
    "people",
    "period",
    "place",
    "policy",
    "present",
    "price",
    "product",
    "program",
    "project",
    "public",
    "quality",
    "question",
    "receive",
    "record",
    "report",
    "request",
    "result",
    "section",
    "service",
    "should",
    "small",
    "standard",
    "state",
    "supply",
    "system",
    "their",
    "these",
    "through",
    "total",
    "under",
    "value",
    "water",
    "where",
    "which",
    "without",
    "work",
    "would",
    "written",
    "year",
]


def marker(name: str, page: int) -> str:
    return f"Document {name} page {page}"


@lru_cache(maxsize=1)
def _font() -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    return ImageFont.load_default(size=46)


def page_lines(name: str, page: int) -> list[str]:
    words = random.Random(f"{name}-{page}")  # noqa: S311 - the same text each time
    lines = [marker(name, page)]
    lines += [
        f"{number}. {' '.join(words.choices(_WORDS, k=10))}"
        for number in range(2, LINES_PER_PAGE + 1)
    ]
    return lines


def scanned_page(name: str, page: int) -> Image.Image:
    """A full A4 page of text at 300 DPI, black on white."""
    image = Image.new("L", (2480, 3508), 255)
    draw = ImageDraw.Draw(image)
    for number, line in enumerate(page_lines(name, page)):
        draw.text((200, 200 + number * 78), line, fill=0, font=_font())
    return image.convert("1")


def scanned_pdf(name: str, pages: int) -> bytes:
    buffer = io.BytesIO()
    first, *others = (scanned_page(name, page) for page in range(1, pages + 1))
    first.save(buffer, "PDF", save_all=True, append_images=others, resolution=300)
    return buffer.getvalue()


def table(name: str, rows: int = 50) -> bytes:
    """A CSV file. The worker reads it without OCR, in a few milliseconds."""
    return "".join(f"{name},{row},value {row}\n" for row in range(rows)).encode()
