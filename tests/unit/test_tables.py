import json
from pathlib import Path

import pytest

from app.core.settings import WorkerSettings
from app.db.models import OutputFormat
from app.ocr.errors import DocumentError
from app.ocr.tables import Table, _read_sheets, build_table_outputs, read_tables
from tests.conftest import SECRETS


def read(tmp_path: Path, data: bytes, file_type: str = "csv") -> Table:
    source = tmp_path / "input"
    source.write_bytes(data)
    settings = WorkerSettings(_env_file=None, **SECRETS, max_table_cells=9)
    return read_tables(source, file_type, tmp_path, settings)[0]


def test_values_are_kept_exactly(tmp_path: Path) -> None:
    data = b'id,comment,n\n00123,"a | b\nsecond",=1+1\n\n2,,\n'
    table = read(tmp_path, data)
    assert table.rows == [
        ["id", "comment", "n"],
        ["00123", "a | b\nsecond", "=1+1"],
        ["2", "", ""],
    ]
    outputs = build_table_outputs([table], "csv")
    assert outputs[OutputFormat.TEXT] == data
    assert outputs[OutputFormat.MARKDOWN].decode() == (
        "| id | comment | n |\n|---|---|---|\n| 00123 | a \\| b<br>second | =1+1 |\n| 2 |  |  |"
    )
    result = json.loads(outputs[OutputFormat.JSON])
    assert result["engine"] is None
    assert result["pages"][0]["width"] is None
    assert result["pages"][0]["blocks"][0]["rows"][1][0]["text"] == "00123"
    assert "comment" not in outputs[OutputFormat.LAYOUT].decode()


@pytest.mark.parametrize(
    ("data", "file_type"),
    [
        (b"1,5;b\n2;c", "csv"),
        (b"1,5\tb\n2\tc", "tsv"),
        ("1,5;b\n2;c".encode("utf-16"), "csv"),
        (b"\xef\xbb\xbf1,5;b\n2;c", "csv"),
        (b'"1,5",b\n2,c', "csv"),
    ],
)
def test_delimiters_and_encodings(tmp_path: Path, data: bytes, file_type: str) -> None:
    assert read(tmp_path, data, file_type).rows == [["1,5", "b"], ["2", "c"]]


def test_windows_encoding(tmp_path: Path) -> None:
    assert read(tmp_path, "naïve,é".encode("cp1252")).rows == [["naïve", "é"]]


@pytest.mark.parametrize(
    ("data", "code"), [(b"\n\n", "EMPTY_DOCUMENT"), (b"1,2\n" * 5, "TABLE_TOO_LARGE")]
)
def test_rejected_tables(tmp_path: Path, data: bytes, code: str) -> None:
    with pytest.raises(DocumentError) as error:
        read(tmp_path, data)
    assert error.value.code == code


def sheet(tmp_path: Path, rows: str, max_cells: int = 100) -> list[list[str]]:
    path = tmp_path / "a.fods"
    path.write_text(
        '<o xmlns:table="urn:oasis:names:tc:opendocument:xmlns:table:1.0" '
        'xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0" xmlns:office="office">'
        f'<table:table table:name="S">{rows}</table:table></o>'
    )
    return _read_sheets(path, max_cells)[0].rows


def test_sheet_cells(tmp_path: Path) -> None:
    rows = (
        "<table:table-row><table:table-cell><text:p>a<text:s text:c='2'/>b</text:p>"
        "<text:p>c<text:line-break/><text:span>d</text:span>e</text:p></table:table-cell>"
        "<table:covered-table-cell table:number-columns-repeated='2'/>"
        "<table:table-cell><office:annotation><text:p>a comment</text:p></office:annotation>"
        "<text:p>f</text:p></table:table-cell>"
        "<table:table-cell table:number-columns-repeated='16000'/></table:table-row>"
        "<table:table-row table:number-rows-repeated='1000000'><table:table-cell/>"
        "</table:table-row>"
    )
    assert sheet(tmp_path, rows) == [["a  b\nc\nde", "", "", "f"]]


@pytest.mark.parametrize("repeated", ["rows", "columns", "empty"])
def test_repeated_cells_are_counted_before_they_are_created(tmp_path: Path, repeated: str) -> None:
    many = "999999999999"
    value = "<text:p>x</text:p>"
    rows = {
        "rows": f"<table:table-row table:number-rows-repeated='{many}'>"
        f"<table:table-cell>{value}</table:table-cell></table:table-row>",
        "columns": f"<table:table-row><table:table-cell table:number-columns-repeated='{many}'>"
        f"{value}</table:table-cell></table:table-row>",
        "empty": f"<table:table-row><table:table-cell table:number-columns-repeated='{many}'/>"
        f"<table:table-cell>{value}</table:table-cell></table:table-row>",
    }[repeated]
    with pytest.raises(DocumentError) as error:
        sheet(tmp_path, rows)
    assert error.value.code == "TABLE_TOO_LARGE"
