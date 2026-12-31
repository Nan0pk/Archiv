"""A phrase that runs over the end of a printed line is found, with each line cited exactly."""

from __future__ import annotations

from pathlib import Path

import pytest
from openpyxl import Workbook
from reportlab.pdfgen import canvas
from typer.testing import CliRunner

from archiv.cli import app
from archiv.ingestion import ingest_file
from archiv.ingestion.normalize_pdf import normalize_pdf
from archiv.search import count_matches, rebuild_search_index, search_documents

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
        page.drawRightString(gap_at - 8, 700 - 14 * row, f"left column line {row} is here")
        page.drawString(gap_at + 8, 700 - 14 * row, f"right column line {row} is here")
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
        *((1, f"left column line {row} is here") for row in range(4)),
        *((2, f"right column line {row} is here") for row in range(4)),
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
