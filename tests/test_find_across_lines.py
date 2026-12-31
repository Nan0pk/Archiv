"""A phrase that runs over the end of a printed line is found, with each line cited exactly."""

from __future__ import annotations

from pathlib import Path

import pytest
from openpyxl import Workbook
from reportlab.pdfbase.pdfmetrics import stringWidth
from reportlab.pdfgen import canvas
from typer.testing import CliRunner

from archiv.cli import app
from archiv.contracts import NormalizedSegment
from archiv.ingestion import ingest_file
from archiv.ingestion import normalize_pdf as reader
from archiv.ingestion.normalize_pdf import normalize_pdf
from archiv.search import (
    count_matches,
    rebuild_search_index,
    retrieve_evidence,
    search_documents,
)

LINES = [
    "The landlord shall return the security",
    "deposit to the",
    "tenant within thirty days of the end.",
    "The security guard returns the deposit box.",
]


def _library(tmp_path: Path, *files: Path) -> Path:
    home = tmp_path / "home"
    for file in files:
        ingest_file(file, home=home)
    rebuild_search_index(home=home)
    return home


def _text_file(folder: Path, name: str, lines: list[str]) -> Path:
    path = folder / name
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _found(home: Path, query: str, limit: int = 20, source: str | None = None) -> list[str]:
    return [
        result.text
        for result in search_documents(
            query, home=home, limit=limit, source_name=source, across_lines=True
        )
    ]


@pytest.mark.parametrize(
    ("query", "lines"),
    [
        ("security deposit", LINES[0:2]),
        ("Security, DEPOSIT", LINES[0:2]),
        ("the security deposit to the tenant within", LINES[0:3]),
        ("to the tenant", LINES[1:3]),
        ("deposit box", LINES[3:4]),
        ("deposit security", []),
        ("security tenant", []),
        ("security", [LINES[3], LINES[0]]),
    ],
)
def test_a_phrase_is_found_over_the_end_of_a_line(
    tmp_path: Path, query: str, lines: list[str]
) -> None:
    home = _library(tmp_path, _text_file(tmp_path, "lease.txt", LINES))

    assert sorted(_found(home, query)) == sorted(lines)
    assert count_matches(query, home=home) == len(lines)


def test_the_end_of_one_file_does_not_join_the_start_of_another(tmp_path: Path) -> None:
    home = _library(
        tmp_path,
        _text_file(tmp_path, "one.txt", ["deposit here", "ends with security"]),
        _text_file(tmp_path, "two.txt", ["deposit first", "last word security"]),
    )

    assert _found(home, "security deposit") == []


def test_spreadsheet_cells_side_by_side_are_not_one_phrase(tmp_path: Path) -> None:
    book = Workbook()
    sheet = book.active
    assert sheet is not None
    sheet.append(["security", "deposit"])
    path = tmp_path / "book.xlsx"
    book.save(path)
    home = _library(tmp_path, path)

    assert _found(home, "security") != []
    assert _found(home, "security deposit") == []


def test_filters_and_the_limit_hold_over_line_ends(tmp_path: Path) -> None:
    home = _library(
        tmp_path,
        _text_file(tmp_path, "one.txt", LINES),
        _text_file(tmp_path, "two.txt", ["A security", "deposit of 500"]),
    )

    assert _found(home, "security deposit", source="two.txt") == ["A security", "deposit of 500"]
    assert len(_found(home, "security deposit", limit=1)) == 1
    result = CliRunner().invoke(
        app, ["find", "security deposit", "--limit", "1", "--home", str(home)]
    )
    assert "Showing 1 of 4 matches" in result.stdout


def _columns_pdf(path: Path, gap_at: float) -> Path:
    """A title, two columns with the gap at ``gap_at``, and a full-width line below them."""

    page = canvas.Canvas(str(path), pagesize=(612, 792))
    page.setFont("Helvetica", 10)
    page.drawString(
        72, 740, "A title that is wide enough to run right across the middle of the page"
    )
    for row in range(4):
        page.drawRightString(gap_at - 8, 700 - 14 * row, f"the left column has running text {row}")
        page.drawString(gap_at + 8, 700 - 14 * row, f"the right column has running text {row}")
    page.drawString(72, 620, "A closing line that also runs right across the middle of the page")
    page.save()
    return path


@pytest.mark.parametrize("gap_at", [306, 280, 330])
def test_two_columns_are_read_one_after_the_other_below_the_title(
    tmp_path: Path, gap_at: float
) -> None:
    pdf = _columns_pdf(tmp_path / "columns.pdf", gap_at)

    segments = normalize_pdf(
        pdf, "0" * 64, source_name=pdf.name, media_type="application/pdf"
    ).segments

    assert [(segment.locator.get("column"), segment.text) for segment in segments] == [
        (None, "A title that is wide enough to run right across the middle of the page"),
        *((1, f"the left column has running text {row}") for row in range(4)),
        *((2, f"the right column has running text {row}") for row in range(4)),
        (None, "A closing line that also runs right across the middle of the page"),
    ]


def test_an_ordinary_page_is_not_cut_down_the_middle(tmp_path: Path) -> None:
    """No word here is long enough to cover the middle; the page was read as two columns."""

    lines = [
        "The tenant is to pay the rent on the first day of each month to the owner of the flat",
        "and is to keep it in good order, and the owner is to fix what is out of order in it",
        "as soon as he can, and in any case in ten days from the day on which he is told of it.",
    ]
    path = tmp_path / "lease.pdf"
    page = canvas.Canvas(str(path), pagesize=(612, 792))
    for row, line in enumerate(lines):
        page.drawString(72, 700 - 14 * row, line)
    page.save()

    segments = normalize_pdf(
        path, "0" * 64, source_name=path.name, media_type="application/pdf"
    ).segments

    assert [segment.text for segment in segments] == lines
    home = _library(tmp_path, path)
    assert _found(home, "owner of the flat and is to keep it") == lines[:2]


@pytest.mark.parametrize("above", ["nothing", "a sentence", "two address blocks"])
@pytest.mark.parametrize("unit", ["", "Rs. "])
def test_an_amount_stays_beside_its_label(tmp_path: Path, above: str, unit: str) -> None:
    """Read as columns, the question below got the rent's amount for the deposit."""

    rows = {
        "Monthly rent": "45,000",
        "Security deposit": "90,000",
        "Repairs": "1,200",
        "Late fee": "500",
    }
    path = tmp_path / "statement.pdf"
    page = canvas.Canvas(str(path), pagesize=(612, 792))
    page.setFont("Helvetica", 10)
    if above == "a sentence":
        page.drawString(
            72, 660, "This is what the tenant has to pay under the lease of the flat in"
        )
    if above == "two address blocks":
        for row in range(6):
            page.drawString(72, 734 - 14 * row, f"House {row} on the long street of the owner")
            page.drawString(330, 734 - 14 * row, f"House {row} on the short road of the tenant")
    for row, (label, amount) in enumerate(rows.items()):
        page.drawString(72, 640 - 14 * row, label)
        page.drawRightString(540, 640 - 14 * row, unit + amount)
    page.save()
    home = _library(tmp_path, path)

    for label, amount in rows.items():
        assert _found(home, f"{label} {unit}{amount}") == [f"{label} {unit}{amount}"]
    evidence = retrieve_evidence("How much is the security deposit?", home=home).results
    assert f"Security deposit {unit}90,000" in [passage.text for passage in evidence]


def test_a_page_that_cannot_be_laid_out_is_read_simply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One page that pdfplumber cannot read used to refuse the whole file."""

    path = tmp_path / "three.pdf"
    page = canvas.Canvas(str(path), pagesize=(612, 792))
    for number in (1, 2, 3):
        for x in (72, 172, 272):
            page.line(x, 600, x, 640)
        for y in (600, 620, 640):
            page.line(72, y, 272, y)
        page.drawString(76, 605, f"cell {number}")
        page.drawString(72, 700, f"Text of page {number}")
        page.showPage()
    page.save()
    read_lines = reader._extract_layout_page_segments  # pyright: ignore[reportPrivateUsage]

    def fail_on_the_second(page: object, number: int, boxes: list[object]) -> object:
        if number == 2:
            raise KeyError("damaged")
        return read_lines(page, number, boxes)  # pyright: ignore[reportArgumentType]

    monkeypatch.setattr(reader, "_extract_layout_page_segments", fail_on_the_second)
    document = normalize_pdf(path, "0" * 64, source_name=path.name, media_type="application/pdf")

    second = [segment for segment in document.segments if segment.locator["page"] == 2]
    assert [set(segment.locator) for segment in second] == [{"page"}]
    assert second[0].text.count("cell 2") == second[0].text.count("Text of page 2") == 1
    assert [table.locator["page"] for table in document.tables] == [1, 3]
    assert document.metadata["pages_read_without_layout"] == [2]
    assert {"Text of page 1", "Text of page 3"} <= {s.text for s in document.segments}


def test_words_drawn_close_together_stay_apart(tmp_path: Path) -> None:
    """Small print with narrow gaps and no blanks was stored as one long word."""

    line = "the notice must be sent by registered post to the address of the owner"
    path = tmp_path / "small.pdf"
    page = canvas.Canvas(str(path), pagesize=(612, 792))
    page.setFont("Helvetica", 8)
    x = 72.0
    for word in line.split():
        page.drawString(x, 700, word)
        x += page.stringWidth(word, "Helvetica", 8) + 1.8
    page.save()

    segments = normalize_pdf(
        path, "0" * 64, source_name=path.name, media_type="application/pdf"
    ).segments

    assert [segment.text for segment in segments] == [line]
    assert "line" in segments[0].locator


def test_a_page_that_loses_words_line_by_line_is_stored_whole(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "font.pdf"
    page = canvas.Canvas(str(path), pagesize=(612, 792))
    page.drawString(72, 700, "Security deposit")
    page.drawString(72, 680, "Monthly rent")
    page.save()

    def garbled(page: object, number: int, boxes: list[object]) -> list[NormalizedSegment]:
        return [NormalizedSegment(locator={"page": number, "line": 1}, text="(cid:3)(cid:4)")]

    monkeypatch.setattr(reader, "_extract_layout_page_segments", garbled)
    document = normalize_pdf(path, "0" * 64, source_name=path.name, media_type="application/pdf")

    assert [(s.locator, s.text) for s in document.segments] == [
        ({"page": 1}, "Security deposit\nMonthly rent")
    ]
    assert document.metadata["pages_read_without_layout"] == [1]


@pytest.mark.parametrize("margin", [54, 72, 90])
def test_the_end_of_a_paragraph_is_not_joined_to_the_other_column(
    tmp_path: Path, margin: int
) -> None:
    """A short last line beside the other column looks like a label with its amount."""

    width = (612 - 2 * margin - 18) / 2
    text = (
        "The tenant is to keep the flat in good order and is to tell the owner in ten days of "
        "anything that is broken, so that it can be put right before it gets worse in {}."
    )
    columns: list[list[str]] = [[], []]
    for column, lines in enumerate(columns):
        for paragraph in range(6):
            words = "in the year or so " * ((paragraph + column) % 3) + text.format(2024)
            line = ""
            for word in words.split():
                if stringWidth(f"{line} {word}", "Helvetica", 10) > width:
                    lines.append(line)
                    line = ""
                line = f"{line} {word}".strip()
            lines.append(line)
    path = tmp_path / "paper.pdf"
    page = canvas.Canvas(str(path), pagesize=(612, 792))
    page.setFont("Helvetica", 10)
    for column, lines in enumerate(columns):
        for row, line in enumerate(lines):
            page.drawString(margin + column * (width + 18), 720 - 12 * row, line)
    page.save()

    segments = normalize_pdf(
        path, "0" * 64, source_name=path.name, media_type="application/pdf"
    ).segments

    assert [segment.text for segment in segments] == columns[0] + columns[1]


def test_one_amount_below_two_columns_stays_beside_its_label(tmp_path: Path) -> None:
    path = tmp_path / "invoice.pdf"
    page = canvas.Canvas(str(path), pagesize=(612, 792))
    page.setFont("Helvetica", 10)
    for row in range(4):
        page.drawString(72, 734 - 14 * row, f"House {row} on the long street of the owner")
        page.drawString(330, 734 - 14 * row, f"House {row} on the short road of the tenant")
    page.drawString(72, 660, "Total to pay")
    page.drawRightString(540, 660, "Rs. 90,000")
    page.save()

    segments = normalize_pdf(
        path, "0" * 64, source_name=path.name, media_type="application/pdf"
    ).segments

    assert segments[-1].text == "Total to pay Rs. 90,000"


def test_a_figure_in_one_column_does_not_join_the_two(tmp_path: Path) -> None:
    """The many short labels of a figure hid that the text below them is a column."""

    path = tmp_path / "figure.pdf"
    page = canvas.Canvas(str(path), pagesize=(612, 792))
    page.setFont("Helvetica", 10)
    left = [f"node {row}" for row in range(30)]
    left += [f"text below the figure, which runs on in line {row}" for row in range(12)]
    right = [f"text beside the figure, which runs on in line {row}" for row in range(42)]
    for row, (figure, text) in enumerate(zip(left, right, strict=True)):
        page.drawString(72, 740 - 14 * row, figure)
        page.drawString(320, 740 - 14 * row, text)
    page.save()

    segments = normalize_pdf(
        path, "0" * 64, source_name=path.name, media_type="application/pdf"
    ).segments

    assert [segment.text for segment in segments] == left + right
