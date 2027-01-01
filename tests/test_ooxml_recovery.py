"""Office content that lives outside the plain cell or paragraph text must not be dropped.

Every document here is generated at test time, with ``python-docx``, ``openpyxl`` or
``python-pptx``. Parts those libraries cannot author (footnotes, endnotes, a hyperlink
with a missing relationship, a formula's stored result, a hidden slide) are added by
rewriting the generated package's XML.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterator
from io import BytesIO
from pathlib import Path
from typing import Any, cast
from xml.etree import ElementTree
from zipfile import ZIP_DEFLATED, ZipFile

import pytest
from docx import Document
from docx.document import Document as DocxDocument
from docx.opc.constants import RELATIONSHIP_TYPE as RT
from docx.oxml import parse_xml
from docx.oxml.ns import nsdecls
from docx.shared import Inches
from docx.text.paragraph import Paragraph
from openpyxl import Workbook
from openpyxl.chart import BarChart, Reference
from openpyxl.worksheet._read_only import ReadOnlyWorksheet
from pptx import Presentation
from pptx.chart.data import CategoryChartData
from pptx.enum.chart import XL_CHART_TYPE
from pptx.enum.shapes import MSO_CONNECTOR, PP_PLACEHOLDER
from pptx.oxml.table import CT_Table, CT_TableRow
from pptx.presentation import Presentation as PptxPresentation
from pptx.shapes.base import BaseShape
from pptx.shapes.graphfrm import GraphicFrame
from pptx.slide import Slide
from pptx.util import Inches as SlideInches
from typer.testing import CliRunner

import archiv.ingestion.normalize_docx as normalize_docx_module
import archiv.ingestion.normalize_office as normalize_pptx_module
import archiv.ingestion.normalize_xlsx as normalize_xlsx_module
from archiv.cli import app
from archiv.contracts import NormalizedDocument
from archiv.format_matrix import load_format_matrix
from archiv.hashing import sha256_file
from archiv.ingestion import ingest_file
from archiv.ingestion.normalizers import MalformedInputError, normalize
from archiv.storage.database import ArchivDatabase
from archiv.storage.layout import ArchivLayout

DIGEST = "0" * 64
MATRIX = Path(__file__).resolve().parents[1] / "docs" / "format-compatibility.json"
W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"


def _save(document: DocxDocument, path: Path) -> Path:
    document.save(str(path))
    return path


def _by_locator(result: NormalizedDocument) -> dict[str, str]:
    return {
        json.dumps(segment.locator, sort_keys=True): segment.text for segment in result.segments
    }


def _key(**locator: object) -> str:
    return json.dumps(locator, sort_keys=True)


def _add_hyperlink(paragraph: Paragraph, url: str, text: str) -> None:
    relationship_id = paragraph.part.relate_to(url, RT.HYPERLINK, is_external=True)
    link = parse_xml(
        f'<w:hyperlink xmlns:w="{W}" xmlns:r="{R}" r:id="{relationship_id}">'
        f"<w:r><w:t>{text}</w:t></w:r></w:hyperlink>"
    )
    paragraph._p.append(link)  # pyright: ignore[reportPrivateUsage, reportUnknownMemberType]


def _add_anchor_link(paragraph: Paragraph, anchor: str, text: str) -> None:
    link = parse_xml(
        f'<w:hyperlink xmlns:w="{W}" w:anchor="{anchor}"><w:r><w:t>{text}</w:t></w:r></w:hyperlink>'
    )
    paragraph._p.append(link)  # pyright: ignore[reportPrivateUsage, reportUnknownMemberType]


def _rewrite(
    path: Path, edits: dict[str, bytes], transform: dict[str, Callable[[str], str]]
) -> None:
    """Rewrite members of a generated package: replace ``edits``, apply ``transform``."""

    with ZipFile(path) as source:
        members = {info.filename: source.read(info.filename) for info in source.infolist()}
    for name, function in transform.items():
        members[name] = function(members[name].decode("utf-8")).encode("utf-8")
    members.update(edits)
    raw = BytesIO()
    with ZipFile(raw, "w", ZIP_DEFLATED) as target:
        for name, data in members.items():
            target.writestr(name, data)
    path.write_bytes(raw.getvalue())


def _note_part(tag: str, notes: dict[int, str]) -> bytes:
    """A footnotes or endnotes part with Word's two separator entries plus ``notes``."""

    entries = [
        f'<w:{tag} w:type="separator" w:id="-1"><w:p><w:r><w:separator/></w:r></w:p></w:{tag}>',
        f'<w:{tag} w:type="continuationSeparator" w:id="0"><w:p><w:r>'
        f"<w:continuationSeparator/></w:r></w:p></w:{tag}>",
    ]
    for note_id, text in notes.items():
        entries.append(
            f'<w:{tag} w:id="{note_id}"><w:p><w:r><w:t>{text}</w:t></w:r></w:p></w:{tag}>'
        )
    return (
        f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<w:{tag}s xmlns:w="{W}" xmlns:r="{R}">{"".join(entries)}</w:{tag}s>'
    ).encode()


def _add_notes(path: Path, *, footnotes: dict[int, str], endnotes: dict[int, str]) -> None:
    def relationships(xml: str) -> str:
        extra = (
            f'<Relationship Id="rIdFoot" Type="{RT.FOOTNOTES}" Target="footnotes.xml"/>'
            f'<Relationship Id="rIdEnd" Type="{RT.ENDNOTES}" Target="endnotes.xml"/>'
        )
        return xml.replace("</Relationships>", extra + "</Relationships>")

    def content_types(xml: str) -> str:
        base = "application/vnd.openxmlformats-officedocument.wordprocessingml"
        extra = (
            '<Override PartName="/word/footnotes.xml" '
            f'ContentType="{base}.footnotes+xml"/>'
            '<Override PartName="/word/endnotes.xml" '
            f'ContentType="{base}.endnotes+xml"/>'
        )
        return xml.replace("</Types>", extra + "</Types>")

    _rewrite(
        path,
        {
            "word/footnotes.xml": _note_part("footnote", footnotes),
            "word/endnotes.xml": _note_part("endnote", endnotes),
        },
        {
            "word/_rels/document.xml.rels": relationships,
            "[Content_Types].xml": content_types,
        },
    )


def test_docx_table_cells_are_extracted(tmp_path: Path) -> None:
    """The reproduction from the step: a paragraph, a table of names and dates."""

    document = Document()
    document.add_paragraph("Staff register")
    table = document.add_table(rows=3, cols=3)
    table.cell(0, 0).text = "Name"
    table.cell(0, 1).text = "Joined"
    table.cell(0, 2).text = "Office"
    table.cell(1, 0).text = "Amina Khan"
    table.cell(1, 1).text = "2021-03-04"
    table.cell(1, 2).text = "Lahore"
    # A horizontal merge across two columns keeps the first column's locator.
    merged = table.cell(2, 0).merge(table.cell(2, 1))
    merged.text = "Pending review"
    table.cell(2, 2).text = ""
    document.add_paragraph("After the table")
    path = _save(document, tmp_path / "register.docx")

    result = normalize(path, sha256_file(path))
    located = _by_locator(result)

    assert located[_key(paragraph=1)] == "Staff register"
    # The table sits between two body paragraphs but does not shift their numbers.
    assert located[_key(paragraph=2)] == "After the table"
    assert located[_key(table=1, row=1, column=1)] == "Name"
    assert located[_key(table=1, row=2, column=1)] == "Amina Khan"
    assert located[_key(table=1, row=2, column=2)] == "2021-03-04"
    assert located[_key(table=1, row=2, column=3)] == "Lahore"
    assert located[_key(table=1, row=3, column=1)] == "Pending review"
    assert _key(table=1, row=3, column=2) not in located, "merged cell reported twice"
    assert _key(table=1, row=3, column=3) not in located, "empty cell produced a segment"

    assert len(result.tables) == 1
    assert result.tables[0].locator == {"table": 1}
    assert result.tables[0].rows == [
        ["Name", "Joined", "Office"],
        ["Amina Khan", "2021-03-04", "Lahore"],
        ["Pending review", None, None],
    ]
    assert result.metadata["paragraphs"] == 2
    assert result.metadata["tables"] == 1


def test_docx_nested_table_and_vertical_merge_keep_every_word(tmp_path: Path) -> None:
    document = Document()
    table = document.add_table(rows=2, cols=2)
    table.cell(0, 0).merge(table.cell(1, 0)).text = "Spans two rows"
    table.cell(0, 1).text = "Outer"
    inner = table.cell(1, 1).add_table(rows=1, cols=1)
    inner.cell(0, 0).text = "Inside a nested table"
    path = _save(document, tmp_path / "nested.docx")

    located = _by_locator(normalize(path, sha256_file(path)))

    assert located[_key(table=1, row=1, column=1)] == "Spans two rows"
    assert _key(table=1, row=2, column=1) not in located, "vertical merge reported twice"
    assert "Inside a nested table" in located[_key(table=1, row=2, column=2)]


def test_docx_headers_footers_and_footnotes_are_extracted(tmp_path: Path) -> None:
    document = Document()
    document.add_paragraph("Body text")
    first = document.sections[0]
    first.header.paragraphs[0].text = "Confidential header"
    first.footer.paragraphs[0].text = "Page footer text"
    first.different_first_page_header_footer = True
    first.first_page_header.paragraphs[0].text = "Cover page header"
    footer_table = first.footer.add_table(rows=1, cols=2, width=Inches(6))
    footer_table.cell(0, 1).text = "Footer cell"
    # A second section that inherits the header must not repeat it.
    document.add_section()
    document.add_paragraph("Second section body")
    path = _save(document, tmp_path / "stories.docx")
    _add_notes(
        path,
        footnotes={1: "Source: archive ledger 1998"},
        endnotes={1: "Closing endnote"},
    )

    result = normalize(path, sha256_file(path))
    located = _by_locator(result)

    assert located[_key(section=1, header="default", paragraph=1)] == "Confidential header"
    assert located[_key(section=1, footer="default", paragraph=1)] == "Page footer text"
    assert located[_key(section=1, header="first", paragraph=1)] == "Cover page header"
    assert located[_key(section=1, footer="default", table=1, row=1, column=2)] == "Footer cell"
    assert not any('"section": 2' in key for key in located), "linked header was repeated"
    assert located[_key(footnote=1, paragraph=1)] == "Source: archive ledger 1998"
    assert located[_key(endnote=1, paragraph=1)] == "Closing endnote"
    # Word's separator entries are layout, not content.
    assert not any('"footnote": -1' in key or '"footnote": 0' in key for key in located)
    assert [segment.text for segment in result.segments].count("Confidential header") == 1


def test_docx_hyperlink_targets_are_preserved(tmp_path: Path) -> None:
    document = Document()
    paragraph = document.add_paragraph("Read the ")
    _add_hyperlink(paragraph, "https://example.org/policy", "policy")
    paragraph.add_run(" and the ")
    _add_anchor_link(paragraph, "appendix_b", "appendix")
    cell_paragraph = document.add_table(rows=1, cols=1).cell(0, 0).paragraphs[0]
    _add_hyperlink(cell_paragraph, "https://example.org/cell", "cell link")
    path = _save(document, tmp_path / "links.docx")

    result = normalize(path, sha256_file(path))
    located = _by_locator(result)

    # The visible link text stays in the paragraph, as before.
    assert located[_key(paragraph=1)] == "Read the policy and the appendix"
    # The targets, which were silently lost, now each have a segment.
    assert located[_key(paragraph=1, hyperlink=1)] == "https://example.org/policy"
    assert located[_key(paragraph=1, hyperlink=2)] == "#appendix_b"
    assert located[_key(table=1, row=1, column=1)] == "cell link"
    assert located[_key(table=1, row=1, column=1, hyperlink=1)] == "https://example.org/cell"


def test_docx_hyperlink_with_missing_relationship_is_skipped_not_guessed(
    tmp_path: Path,
) -> None:
    document = Document()
    paragraph = document.add_paragraph("See ")
    _add_hyperlink(paragraph, "https://example.org/gone", "here")
    path = _save(document, tmp_path / "broken-link.docx")
    _rewrite(
        path,
        {},
        {
            "word/_rels/document.xml.rels": lambda xml: re.sub(
                r'<Relationship [^>]*Target="https://example.org/gone"[^>]*/>', "", xml
            )
        },
    )

    located = _by_locator(normalize(path, sha256_file(path)))

    assert located[_key(paragraph=1)] == "See here"
    assert not any("hyperlink" in key for key in located)


def test_docx_comments_are_extracted(tmp_path: Path) -> None:
    document = Document()
    paragraph = document.add_paragraph("Disputed figure: 4,200")
    document.add_comment(paragraph.runs, text="Check against the 2019 audit", author="Reviewer")
    path = _save(document, tmp_path / "comments.docx")

    located = _by_locator(normalize(path, sha256_file(path)))

    assert located[_key(paragraph=1)] == "Disputed figure: 4,200"
    comment_keys = [key for key in located if '"comment"' in key]
    assert len(comment_keys) == 1
    assert located[comment_keys[0]] == "Check against the 2019 audit"


def test_docx_heading_levels_are_recorded(tmp_path: Path) -> None:
    document = Document()
    document.add_heading("Findings", level=1)
    document.add_paragraph("Plain body")
    document.add_heading("Method", level=2)
    path = _save(document, tmp_path / "headings.docx")

    located = _by_locator(normalize(path, sha256_file(path)))

    assert located[_key(paragraph=1, heading_level=1)] == "Findings"
    assert located[_key(paragraph=2)] == "Plain body"
    assert located[_key(paragraph=3, heading_level=2)] == "Method"


def test_docx_body_text_and_numbering_are_unchanged_from_python_docx(tmp_path: Path) -> None:
    """Citations made by the paragraphs-only reader must still point at the same text."""

    document = Document()
    document.add_paragraph("First")
    document.add_paragraph("")
    run_paragraph = document.add_paragraph("Tab\tand")
    run_paragraph.add_run().add_break()
    run_paragraph.add_run("line break")
    document.add_table(rows=1, cols=1).cell(0, 0).text = "cell"
    document.add_paragraph("Last")
    path = _save(document, tmp_path / "compat.docx")

    result = normalize(path, sha256_file(path))
    reopened = Document(str(path))
    expected = {
        _key(paragraph=index): paragraph.text
        for index, paragraph in enumerate(reopened.paragraphs, 1)
        if paragraph.text
    }

    body = {key: text for key, text in _by_locator(result).items() if '"table"' not in key}
    assert body == expected
    assert result.metadata["paragraphs"] == len(reopened.paragraphs)


def test_docx_table_cell_limit_refuses_the_document(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    document = Document()
    document.add_table(rows=2, cols=2)
    path = _save(document, tmp_path / "large.docx")
    monkeypatch.setattr(normalize_docx_module, "MAX_TABLE_CELLS", 3)

    with pytest.raises(MalformedInputError, match="table cell limit"):
        normalize(path, sha256_file(path))


def test_docx_wide_column_span_counts_against_the_table_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One cell claiming a huge span must not build a huge grid from a tiny file."""

    document = Document()
    table = document.add_table(rows=3, cols=1)
    for row in table.rows:
        row.cells[0].text = "x"
    path = _save(document, tmp_path / "wide.docx")
    _rewrite(
        path,
        {},
        {
            "word/document.xml": lambda xml: xml.replace(
                "<w:tcPr>", '<w:tcPr><w:gridSpan w:val="900"/>', 1
            )
        },
    )
    # Three cells, but 900 + 900 + 900 grid positions once the rows are padded.
    monkeypatch.setattr(normalize_docx_module, "MAX_TABLE_CELLS", 2_000)

    with pytest.raises(MalformedInputError, match="table cell limit"):
        normalize(path, sha256_file(path))


def test_docx_span_beyond_the_column_ceiling_refuses_the_document(tmp_path: Path) -> None:
    document = Document()
    document.add_table(rows=1, cols=1).cell(0, 0).text = "x"
    path = _save(document, tmp_path / "too-wide.docx")
    _rewrite(
        path,
        {},
        {
            "word/document.xml": lambda xml: xml.replace(
                "<w:tcPr>", '<w:tcPr><w:gridSpan w:val="200000"/>', 1
            )
        },
    )

    with pytest.raises(MalformedInputError, match="gridSpan"):
        normalize(path, sha256_file(path))


def test_docx_entity_declaration_in_footnotes_refuses_the_document(tmp_path: Path) -> None:
    document = Document()
    document.add_paragraph("Body")
    path = _save(document, tmp_path / "entity.docx")
    _add_notes(path, footnotes={1: "&big;"}, endnotes={})
    with ZipFile(path) as archive:
        footnotes = archive.read("word/footnotes.xml").decode("utf-8")
    declaration = '<!DOCTYPE w:footnotes [<!ENTITY big "' + "A" * 64 + '">]>'
    footnotes = footnotes.replace("?>", "?>" + declaration, 1)
    _rewrite(path, {"word/footnotes.xml": footnotes.encode("utf-8")}, {})

    with pytest.raises(MalformedInputError, match="declarations and entities"):
        normalize(path, sha256_file(path))


def test_docx_entity_declaration_in_utf16_footnotes_refuses_the_document(
    tmp_path: Path,
) -> None:
    """A byte search misses UTF-16; the refusal must not depend on the encoding."""

    document = Document()
    document.add_paragraph("Body")
    path = _save(document, tmp_path / "entity-utf16.docx")
    _add_notes(path, footnotes={1: "&big;"}, endnotes={})
    with ZipFile(path) as archive:
        footnotes = archive.read("word/footnotes.xml").decode("utf-8")
    declaration = '<!DOCTYPE w:footnotes [<!ENTITY big "' + "A" * 64 + '">]>'
    footnotes = footnotes.replace('encoding="UTF-8"', 'encoding="UTF-16"', 1)
    footnotes = footnotes.replace("?>", "?>" + declaration, 1)
    encoded = footnotes.encode("utf-16")
    assert b"<!DOCTYPE" not in encoded.upper()
    _rewrite(path, {"word/footnotes.xml": encoded}, {})

    with pytest.raises(MalformedInputError, match="declarations and entities"):
        normalize(path, sha256_file(path))


def test_docx_malformed_note_identifier_is_kept_not_refused(tmp_path: Path) -> None:
    document = Document()
    document.add_paragraph("Body")
    path = _save(document, tmp_path / "note-id.docx")
    _add_notes(path, footnotes={1: "Odd note"}, endnotes={})
    with ZipFile(path) as archive:
        footnotes = archive.read("word/footnotes.xml").decode("utf-8")
    _rewrite(
        path,
        {"word/footnotes.xml": footnotes.replace('w:id="1"', 'w:id="--5"').encode("utf-8")},
        {},
    )

    located = _by_locator(normalize(path, sha256_file(path)))

    assert located[_key(paragraph=1)] == "Body"
    assert located[_key(footnote="--5", paragraph=1)] == "Odd note"


def test_docx_outline_level_nine_marks_body_text_under_a_heading_style(tmp_path: Path) -> None:
    document = Document()
    heading = document.add_heading("Styled as a heading", level=1)
    properties = heading._p.get_or_add_pPr()  # pyright: ignore[reportPrivateUsage]
    properties.append(parse_xml(f'<w:outlineLvl xmlns:w="{W}" w:val="9"/>'))  # pyright: ignore[reportUnknownMemberType]
    path = _save(document, tmp_path / "outline.docx")

    located = _by_locator(normalize(path, sha256_file(path)))

    assert located[_key(paragraph=1)] == "Styled as a heading"


def test_docx_invalid_grid_span_refuses_the_document(tmp_path: Path) -> None:
    document = Document()
    document.add_table(rows=1, cols=1).cell(0, 0).text = "x"
    path = _save(document, tmp_path / "span.docx")
    _rewrite(
        path,
        {},
        {
            "word/document.xml": lambda xml: xml.replace(
                "<w:tcPr>", '<w:tcPr><w:gridSpan w:val="two"/>', 1
            )
        },
    )

    with pytest.raises(MalformedInputError, match="gridSpan"):
        normalize(path, sha256_file(path))


def test_docx_table_cell_is_found_by_search_with_its_table_locator(tmp_path: Path) -> None:
    document = Document()
    document.add_paragraph("Register")
    document.add_table(rows=1, cols=2).cell(0, 1).text = "ARCHIV-TABLE-MARKER-2026"
    path = _save(document, tmp_path / "cited.docx")
    home = tmp_path / "home"
    runner = CliRunner()

    ingested = runner.invoke(app, ["ingest", str(path), "--home", str(home)])
    assert ingested.exit_code == 0, ingested.output
    rebuilt = runner.invoke(app, ["rebuild-search-index", "--home", str(home)])
    assert rebuilt.exit_code == 0, rebuilt.output
    found = runner.invoke(app, ["search", "ARCHIV-TABLE-MARKER-2026", "--home", str(home)])

    assert found.exit_code == 0, found.output
    payload = json.loads(found.output)
    assert [hit["citation"]["locator"] for hit in payload] == [{"table": 1, "row": 1, "column": 2}]


# --- Excel workbooks -----------------------------------------------------------------
#
# ``openpyxl`` writes a formula with an empty result, as if never calculated. A file
# saved by a spreadsheet application stores the last calculated result beside the
# formula, so the tests write that result into the generated package's XML.

XLSX_SHEET = "xl/worksheets/sheet1.xml"


def _save_workbook(workbook: Workbook, path: Path) -> Path:
    workbook.save(str(path))
    return path


def _store_result(path: Path, formula: str, result: str, *, part: str = XLSX_SHEET) -> None:
    written = f"<f>{formula}</f><v></v>"

    def store(xml: str) -> str:
        assert written in xml, xml
        return xml.replace(written, f"<f>{formula}</f><v>{result}</v>")

    _rewrite(path, {}, {part: store})


def _budget_workbook() -> Workbook:
    workbook = Workbook()
    sheet = workbook.active
    assert sheet is not None
    sheet.title = "Budget"
    sheet["A2"] = "Salaries"
    sheet["B2"] = 750000
    sheet["A3"] = "Rent"
    sheet["B3"] = 500000
    sheet["A4"] = "Total"
    sheet["B4"] = "=SUM(B2:B3)"
    return workbook


def _search(path: Path, home: Path, query: str) -> list[dict[str, object]]:
    runner = CliRunner()
    ingested = runner.invoke(app, ["ingest", str(path), "--home", str(home)])
    assert ingested.exit_code == 0, ingested.output
    rebuilt = runner.invoke(app, ["rebuild-search-index", "--home", str(home)])
    assert rebuilt.exit_code == 0, rebuilt.output
    found = runner.invoke(app, ["search", query, "--home", str(home)])
    assert found.exit_code == 0, found.output
    return json.loads(found.output)


def test_formula_cell_indexes_the_computed_value(tmp_path: Path) -> None:
    path = _save_workbook(_budget_workbook(), tmp_path / "budget.xlsx")
    _store_result(path, "SUM(B2:B3)", "1250000")

    located = _by_locator(normalize(path, sha256_file(path)))

    assert located[_key(sheet="Budget", cell="B4", formula="=SUM(B2:B3)")] == "1250000"
    assert "=SUM(B2:B3)" not in located.values()


def test_formula_text_is_preserved_in_the_locator(tmp_path: Path) -> None:
    path = _save_workbook(_budget_workbook(), tmp_path / "budget.xlsx")
    _store_result(path, "SUM(B2:B3)", "1250000")

    result = normalize(path, sha256_file(path))

    total = next(segment for segment in result.segments if segment.locator.get("cell") == "B4")
    assert total.locator["formula"] == "=SUM(B2:B3)"
    assert "computed_value" not in total.locator
    # Plain cells gain no formula key, and the table carries the result, not the formula.
    assert _by_locator(result)[_key(sheet="Budget", cell="B2")] == "750000"
    assert result.tables[0].rows[-1] == ["Total", 1250000]


def test_computed_value_is_found_by_search_with_its_formula(tmp_path: Path) -> None:
    path = _save_workbook(_budget_workbook(), tmp_path / "budget.xlsx")
    _store_result(path, "SUM(B2:B3)", "1250000")

    hits = _search(path, tmp_path / "home", "1250000")

    assert [hit["citation"]["locator"] for hit in hits] == [  # pyright: ignore[reportIndexIssue]
        {"sheet": "Budget", "cell": "B4", "formula": "=SUM(B2:B3)"}
    ]


def test_formula_without_a_stored_result_indexes_its_text_and_says_so(tmp_path: Path) -> None:
    path = _save_workbook(_budget_workbook(), tmp_path / "never-calculated.xlsx")

    located = _by_locator(normalize(path, sha256_file(path)))

    key = _key(sheet="Budget", cell="B4", formula="=SUM(B2:B3)", computed_value="not saved in file")
    assert located[key] == "=SUM(B2:B3)"
    assert "1250000" not in located.values()


def test_hidden_sheet_content_is_retrievable_and_marked_hidden(tmp_path: Path) -> None:
    workbook = Workbook()
    visible = workbook.active
    assert visible is not None
    visible.title = "Summary"
    visible["A1"] = "Nothing to see"
    hidden = workbook.create_sheet("Workings")
    hidden.sheet_state = "hidden"
    hidden["C3"] = "ARCHIV-HIDDEN-SHEET-MARKER"
    path = _save_workbook(workbook, tmp_path / "hidden.xlsx")

    result = normalize(path, sha256_file(path))
    hits = _search(path, tmp_path / "home", "ARCHIV-HIDDEN-SHEET-MARKER")

    assert _by_locator(result)[_key(sheet="Summary", cell="A1")] == "Nothing to see"
    assert [hit["citation"]["locator"] for hit in hits] == [  # pyright: ignore[reportIndexIssue]
        {"sheet": "Workings", "cell": "C3", "hidden": "sheet"}
    ]
    assert result.metadata["hidden_sheets"] == ["Workings"]


def test_hidden_rows_and_columns_are_marked(tmp_path: Path) -> None:
    workbook = Workbook()
    sheet = workbook.active
    assert sheet is not None
    sheet.title = "Grid"
    sheet["A1"] = "shown"
    sheet["A2"] = "row hidden"
    sheet["B1"] = "column hidden"
    sheet["B2"] = "both hidden"
    sheet.row_dimensions[2].hidden = True
    sheet.column_dimensions["B"].hidden = True
    path = _save_workbook(workbook, tmp_path / "grid.xlsx")

    located = _by_locator(normalize(path, sha256_file(path)))

    assert located[_key(sheet="Grid", cell="A1")] == "shown"
    assert located[_key(sheet="Grid", cell="A2", hidden="row")] == "row hidden"
    assert located[_key(sheet="Grid", cell="B1", hidden="column")] == "column hidden"
    assert located[_key(sheet="Grid", cell="B2", hidden="row and column")] == "both hidden"


def test_merged_header_reaches_its_whole_span(tmp_path: Path) -> None:
    workbook = Workbook()
    sheet = workbook.active
    assert sheet is not None
    sheet.title = "Quarters"
    sheet["A1"] = "Revenue"
    sheet.merge_cells("A1:C1")
    for column, amount in zip("ABC", (10, 20, 30), strict=True):
        sheet[f"{column}2"] = amount
    path = _save_workbook(workbook, tmp_path / "merged.xlsx")

    result = normalize(path, sha256_file(path))

    located = _by_locator(result)
    assert located[_key(sheet="Quarters", cell="A1", merged="A1:C1")] == "Revenue"
    # One segment for the header, not one per covered cell.
    assert list(located.values()).count("Revenue") == 1
    assert result.tables[0].rows == [["Revenue", "Revenue", "Revenue"], [10, 20, 30]]


def test_merge_across_a_whole_row_is_clipped_to_the_cells_in_use(tmp_path: Path) -> None:
    workbook = Workbook()
    sheet = workbook.active
    assert sheet is not None
    sheet["A1"] = "Banner"
    sheet["A2"] = "x"
    sheet["B2"] = "y"
    sheet.merge_cells("A1:XFD1")
    path = _save_workbook(workbook, tmp_path / "banner.xlsx")

    result = normalize(path, sha256_file(path))

    assert result.tables[0].rows == [["Banner", "Banner"], ["x", "y"]]


def test_xlsx_hyperlink_targets_are_preserved(tmp_path: Path) -> None:
    workbook = Workbook()
    sheet = workbook.active
    assert sheet is not None
    sheet.title = "Links"
    sheet["A1"] = "Supplier site"
    sheet["A1"].hyperlink = "https://example.org/supplier"
    sheet["A2"] = "Jump to totals"
    sheet["A2"].hyperlink = "#Links!B9"
    path = _save_workbook(workbook, tmp_path / "links.xlsx")

    located = _by_locator(normalize(path, sha256_file(path)))

    assert located[_key(sheet="Links", cell="A1")] == "Supplier site"
    assert located[_key(sheet="Links", cell="A1", hyperlink=1)] == "https://example.org/supplier"
    assert located[_key(sheet="Links", cell="A2", hyperlink=1)] == "#Links!B9"


def test_xlsx_hyperlink_with_a_missing_relationship_is_skipped(tmp_path: Path) -> None:
    workbook = Workbook()
    sheet = workbook.active
    assert sheet is not None
    sheet["A1"] = "Broken link"
    sheet["A1"].hyperlink = "https://example.org/gone"
    path = _save_workbook(workbook, tmp_path / "broken.xlsx")
    _rewrite(
        path,
        {},
        {
            "xl/worksheets/_rels/sheet1.xml.rels": lambda xml: re.sub(
                r"<Relationship [^>]*hyperlink[^>]*/>", "", xml
            )
        },
    )

    result = normalize(path, sha256_file(path))

    assert [segment.text for segment in result.segments] == ["Broken link"]


def test_xlsx_chart_titles_and_series_names_are_extracted(tmp_path: Path) -> None:
    workbook = _budget_workbook()
    sheet = workbook.active
    assert sheet is not None
    chart = BarChart()
    chart.title = "Spending by category"
    chart.y_axis.title = "Euros"
    chart.add_data(Reference(sheet, min_col=2, min_row=2, max_row=3))  # pyright: ignore[reportUnknownMemberType]
    chart.anchor = "D2"
    sheet.add_chart(chart)  # pyright: ignore[reportUnknownMemberType]
    path = _save_workbook(workbook, tmp_path / "chart.xlsx")
    _rewrite(
        path,
        {},
        {
            # openpyxl names a series only by reference; an application also saves
            # the name it last read from that reference.
            "xl/charts/chart1.xml": lambda xml: xml.replace(
                "<ser><idx",
                "<ser><tx><strRef><f>'Budget'!A1</f><strCache><ptCount val=\"1\"/>"
                '<pt idx="0"><v>Annual costs</v></pt></strCache></strRef></tx><idx',
                1,
            )
        },
    )

    result = normalize(path, sha256_file(path))

    located = _by_locator(result)
    assert located[_key(sheet="Budget", chart=1)] == "Spending by category\nEuros\nAnnual costs"
    assert result.metadata["charts"] == 1


def test_xlsx_entity_declaration_refuses_the_workbook(tmp_path: Path) -> None:
    path = _save_workbook(_budget_workbook(), tmp_path / "entity.xlsx")
    _rewrite(
        path,
        {},
        {
            XLSX_SHEET: lambda xml: (
                '<?xml version="1.0"?><!DOCTYPE worksheet [<!ENTITY boom "boom">]>'
                + xml.split("?>", 1)[-1]
            )
        },
    )

    with pytest.raises(MalformedInputError, match="declarations and entities"):
        normalize(path, sha256_file(path))


def test_xlsx_declared_dimension_cannot_force_unbounded_iteration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(normalize_xlsx_module, "MAX_CELL_POSITIONS", 1_000)
    workbook = Workbook()
    sheet = workbook.active
    assert sheet is not None
    sheet["A1"] = "top"
    path = _save_workbook(workbook, tmp_path / "dimension.xlsx")
    _rewrite(
        path,
        {},
        {
            XLSX_SHEET: lambda xml: re.sub(
                r'<dimension ref="[^"]*"/>', '<dimension ref="A1:XFD1048576"/>', xml
            )
        },
    )

    with pytest.raises(MalformedInputError, match="cell position limit"):
        normalize(path, sha256_file(path))


def _declare_dimensions(path: Path, reference: str | None) -> None:
    replacement = "" if reference is None else f'<dimension ref="{reference}"/>'
    _rewrite(
        path,
        {},
        {XLSX_SHEET: lambda xml: re.sub(r'<dimension ref="[^"]*"/>', replacement, xml)},
    )


def test_xlsx_cells_beyond_declared_dimensions_are_recovered(tmp_path: Path) -> None:
    for number, reference in enumerate(("A1:A1", "A1:A9", "C9:C9", None)):
        workbook = Workbook()
        sheet = workbook.active
        assert sheet is not None
        sheet["A1"] = "first"
        sheet["C9"] = "ARCHIV-OUTSIDE-DIMENSION"
        path = _save_workbook(workbook, tmp_path / f"dimensions-{number}.xlsx")
        _declare_dimensions(path, reference)

        result = normalize(path, sha256_file(path))

        assert _by_locator(result) == {
            _key(sheet="Sheet", cell="A1"): "first",
            _key(sheet="Sheet", cell="C9"): "ARCHIV-OUTSIDE-DIMENSION",
        }
        assert result.tables[0].rows == [
            ["first", None, None],
            [None, None, "ARCHIV-OUTSIDE-DIMENSION"],
        ]


def test_xlsx_recovered_cells_keep_formula_values_and_locators(tmp_path: Path) -> None:
    workbook = _budget_workbook()
    sheet = workbook.active
    assert sheet is not None
    sheet.row_dimensions[4].hidden = True
    sheet.column_dimensions["B"].hidden = True
    sheet["C9"] = "=B4*2"
    sheet.merge_cells("A2:A3")
    sheet["C10"] = "=B4*3"
    path = _save_workbook(workbook, tmp_path / "formula-dimensions.xlsx")
    _store_result(path, "SUM(B2:B3)", "1250000")
    _store_result(path, "B4*2", "2500000")
    _declare_dimensions(path, "A1:A1")

    result = normalize(path, sha256_file(path))
    located = _by_locator(result)

    assert (
        located[_key(sheet="Budget", cell="B4", formula="=SUM(B2:B3)", hidden="row and column")]
        == "1250000"
    )
    assert located[_key(sheet="Budget", cell="C9", formula="=B4*2")] == "2500000"
    assert (
        located[
            _key(sheet="Budget", cell="C10", formula="=B4*3", computed_value="not saved in file")
        ]
        == "=B4*3"
    )
    assert located[_key(sheet="Budget", cell="A2", merged="A2:A3")] == "Salaries"
    assert result.tables[0].rows[-2:] == [[None, None, 2500000], [None, None, "=B4*3"]]


def test_xlsx_dimension_recovery_preserves_search_citations_and_source(tmp_path: Path) -> None:
    workbook = Workbook()
    sheet = workbook.active
    assert sheet is not None
    sheet["C9"] = "ARCHIV-DIMENSION-CITATION"
    path = _save_workbook(workbook, tmp_path / "search-dimensions.xlsx")
    _declare_dimensions(path, "A1:A1")
    digest = sha256_file(path)
    home = tmp_path / "home"

    hits = _search(path, home, "ARCHIV-DIMENSION-CITATION")

    assert [hit["citation"]["locator"] for hit in hits] == [{"sheet": "Sheet", "cell": "C9"}]  # pyright: ignore[reportIndexIssue]
    assert sha256_file(path) == digest
    assert sha256_file(ArchivLayout.resolve(home).original_path(digest)) == digest


def test_xlsx_sparse_actual_coordinates_are_bounded_before_iteration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(normalize_xlsx_module, "MAX_CELL_POSITIONS", 1_000)
    workbook = Workbook()
    sheet = workbook.active
    assert sheet is not None
    sheet["A1"] = "first"
    path = _save_workbook(workbook, tmp_path / "sparse.xlsx")
    _declare_dimensions(path, "A1:A1")

    # A tiny XML part must not allocate an oversized padded row or iterate a billion
    # missing rows. Refusal must happen before openpyxl gets an iterator.
    def no_iteration(*_: object, **__: object) -> None:
        pytest.fail("oversized bounds reached openpyxl iteration")

    monkeypatch.setattr(ReadOnlyWorksheet, "iter_rows", no_iteration)
    for coordinate, row in (("A1000000000", "1000000000"), ("XFD1", "1")):

        def replace_cells(xml: str, coordinate: str = coordinate, row: str = row) -> str:
            return re.sub(
                r"<sheetData>.*?</sheetData>",
                f'<sheetData><row r="{row}"><c r="{coordinate}" t="inlineStr">'
                "<is><t>x</t></is></c></row></sheetData>",
                xml,
            )

        _rewrite(
            path,
            {},
            {XLSX_SHEET: replace_cells},
        )
        # The iterator spy belongs in this process, so exercise the internal reader
        # directly. Public-process refusal is covered by the storage test below.
        with pytest.raises(ValueError, match="cell position limit"):
            normalize_xlsx_module.read_xlsx(
                path,
                DIGEST,
                source_name=path.name,
                media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            )


def test_xlsx_oversized_actual_bounds_refuse_before_storage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(normalize_xlsx_module, "MAX_CELL_POSITIONS", 50)
    workbook = Workbook()
    sheet = workbook.active
    assert sheet is not None
    sheet["C99"] = "too sparse"
    path = _save_workbook(workbook, tmp_path / "refused-dimensions.xlsx")
    _declare_dimensions(path, "A1:A1")
    digest = sha256_file(path)
    home = tmp_path / "home"
    layout = ArchivLayout.resolve(home)
    layout.ensure()
    ArchivDatabase(layout.database).initialize()

    with pytest.raises(MalformedInputError, match="cell position limit"):
        ingest_file(path, home=home)

    assert sha256_file(path) == digest
    assert not layout.original_path(digest).exists()
    assert not layout.derived_root(digest).exists()
    with ArchivDatabase(layout.database).connect() as connection:
        failure = connection.execute("SELECT error FROM ingestion_failures").fetchone()
    assert failure is not None and "cell position limit" in failure[0]


def test_xlsx_missing_coordinates_use_sequential_positions(tmp_path: Path) -> None:
    workbook = Workbook()
    sheet = workbook.active
    assert sheet is not None
    sheet["A1"] = "first"
    sheet["B2"] = "second"
    path = _save_workbook(workbook, tmp_path / "implicit.xlsx")
    _declare_dimensions(path, None)
    _rewrite(
        path,
        {},
        {
            XLSX_SHEET: lambda xml: xml.replace('<row r="2">', "<row>").replace(
                '<c r="B2"', '<c t="n"><v></v></c><c'
            )
        },
    )

    located = _by_locator(normalize(path, sha256_file(path)))

    assert located[_key(sheet="Sheet", cell="A1")] == "first"
    assert located[_key(sheet="Sheet", cell="B2")] == "second"


def test_xlsx_inconsistent_coordinates_refuse_instead_of_dropping_cells(tmp_path: Path) -> None:
    for number, cell_data in enumerate(
        (
            '<row r="1"><c r="C9"><v>1</v></c></row>',
            '<row r="2"><c r="A2"><v>1</v></c></row><row r="1"><c r="A1"><v>2</v></c></row>',
            '<row r="1"><c r="B1"><v>1</v></c><c r="A1"><v>2</v></c></row>',
        )
    ):
        path = _save_workbook(Workbook(), tmp_path / f"inconsistent-{number}.xlsx")

        def replace_cells(xml: str, data: str = cell_data) -> str:
            return re.sub(r"<sheetData>.*?</sheetData>", f"<sheetData>{data}</sheetData>", xml)

        _rewrite(
            path,
            {},
            {XLSX_SHEET: replace_cells},
        )
        with pytest.raises(MalformedInputError, match="coordinate|increasing"):
            normalize(path, sha256_file(path))


def test_xlsx_empty_sparse_rows_are_bounded(tmp_path: Path) -> None:
    path = _save_workbook(Workbook(), tmp_path / "empty-sparse.xlsx")
    _declare_dimensions(path, None)
    _rewrite(
        path,
        {},
        {
            XLSX_SHEET: lambda xml: xml.replace(
                "<sheetData></sheetData>", '<sheetData><row r="1000000000"/></sheetData>'
            )
        },
    )

    with pytest.raises(MalformedInputError, match="cell position limit"):
        normalize(path, sha256_file(path))


def test_xlsx_chart_sheet_and_very_hidden_sheet_are_read(tmp_path: Path) -> None:
    workbook = Workbook()
    data = workbook.active
    assert data is not None
    data.title = "Data"
    data["A1"] = 1
    chart_sheet = workbook.create_chartsheet("Plot")
    chart = BarChart()
    chart.title = "Plotted on its own sheet"
    chart.add_data(Reference(data, min_col=1, min_row=1, max_row=1))  # pyright: ignore[reportUnknownMemberType]
    chart_sheet.add_chart(chart)  # pyright: ignore[reportUnknownMemberType]
    secret = workbook.create_sheet("Secret")
    secret.sheet_state = "veryHidden"
    secret["A1"] = "deep"
    path = _save_workbook(workbook, tmp_path / "chartsheet.xlsx")

    located = _by_locator(normalize(path, sha256_file(path)))

    assert located[_key(sheet="Plot", chart=1)] == "Plotted on its own sheet"
    assert located[_key(sheet="Secret", cell="A1", hidden="sheet")] == "deep"


def test_xlsx_repeated_drawing_and_chart_references_are_read_once(tmp_path: Path) -> None:
    # A sheet naming one drawing 300 times, whose drawing anchors one chart 300 times,
    # must not cost 90,000 chart reads or produce 90,000 segments.
    workbook = _budget_workbook()
    sheet = workbook.active
    assert sheet is not None
    chart = BarChart()
    chart.title = "Anchored many times"
    chart.add_data(Reference(sheet, min_col=2, min_row=2, max_row=3))  # pyright: ignore[reportUnknownMemberType]
    chart.anchor = "D2"
    sheet.add_chart(chart)  # pyright: ignore[reportUnknownMemberType]
    path = _save_workbook(workbook, tmp_path / "repeated.xlsx")

    def repeat_drawing(xml: str) -> str:
        reference = re.search(r"<drawing [^>]*/>", xml)
        assert reference is not None, xml
        return xml.replace(reference.group(0), reference.group(0) * 300)

    def repeat_anchor(xml: str) -> str:
        anchor = re.search(r"<oneCellAnchor>.*</oneCellAnchor>", xml)
        assert anchor is not None, xml
        return xml.replace(anchor.group(0), anchor.group(0) * 300)

    _rewrite(
        path,
        {},
        {XLSX_SHEET: repeat_drawing, "xl/drawings/drawing1.xml": repeat_anchor},
    )

    result = normalize(path, sha256_file(path))

    charts = [segment for segment in result.segments if "chart" in segment.locator]
    assert [segment.text for segment in charts] == ["Anchored many times"]
    assert result.metadata["charts"] == 1


def test_xlsx_entity_in_a_part_only_openpyxl_reads_refuses_the_workbook(tmp_path: Path) -> None:
    # The styles part is parsed by openpyxl, not by this reader's own XML pass, and
    # must be checked for declarations all the same.
    path = _save_workbook(_budget_workbook(), tmp_path / "styles-entity.xlsx")
    _rewrite(
        path,
        {},
        {
            "xl/styles.xml": lambda xml: (
                '<?xml version="1.0"?><!DOCTYPE styleSheet [<!ENTITY boom "boom">]>'
                + xml.split("?>", 1)[-1]
            )
        },
    )

    with pytest.raises(MalformedInputError, match=r"declarations and entities.*styles\.xml"):
        normalize(path, sha256_file(path))


def test_xlsx_binary_member_is_not_mistaken_for_a_declaration(tmp_path: Path) -> None:
    path = _save_workbook(_budget_workbook(), tmp_path / "image.xlsx")
    image = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16 + b"<!DOCTYPE x [<!ENTITY y 'z'>]>"
    _rewrite(path, {"xl/media/image1.png": image}, {})

    located = _by_locator(normalize(path, sha256_file(path)))

    assert located[_key(sheet="Budget", cell="A4")] == "Total"


def test_xlsx_sheet_listed_many_times_parses_its_drawing_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # One sheet part listed 150 times, whose drawing anchors a chart 300 times. Each
    # part this reader parses itself must be parsed once, not once per listing.
    workbook = _budget_workbook()
    sheet = workbook.active
    assert sheet is not None
    chart = BarChart()
    chart.title = "Shared drawing"
    chart.add_data(Reference(sheet, min_col=2, min_row=2, max_row=3))  # pyright: ignore[reportUnknownMemberType]
    chart.anchor = "D2"
    sheet.add_chart(chart)  # pyright: ignore[reportUnknownMemberType]
    path = _save_workbook(workbook, tmp_path / "listed.xlsx")

    def list_many_times(xml: str) -> str:
        entry = re.search(r"<sheet [^>]*/>", xml)
        assert entry is not None, xml
        copies = "".join(
            entry.group(0)
            .replace('name="Budget"', f'name="Copy {number}"')
            .replace('sheetId="1"', f'sheetId="{number + 1}"')
            for number in range(1, 150)
        )
        return xml.replace(entry.group(0), entry.group(0) + copies)

    def repeat_anchor(xml: str) -> str:
        anchor = re.search(r"<oneCellAnchor>.*</oneCellAnchor>", xml)
        assert anchor is not None, xml
        return xml.replace(anchor.group(0), anchor.group(0) * 300)

    _rewrite(
        path,
        {},
        {"xl/workbook.xml": list_many_times, "xl/drawings/drawing1.xml": repeat_anchor},
    )
    parsed: list[str] = []
    real_iterparse = normalize_xlsx_module._Package.iterparse  # pyright: ignore[reportPrivateUsage]

    def counting_iterparse(
        self: normalize_xlsx_module._Package,  # pyright: ignore[reportPrivateUsage]
        part: str,
        data: bytes,
    ) -> Iterator[ElementTree.Element]:
        parsed.append(part)
        return real_iterparse(self, part, data)

    monkeypatch.setattr(normalize_xlsx_module._Package, "iterparse", counting_iterparse)  # pyright: ignore[reportPrivateUsage]
    # This is a unit check of the package cache. Public normalization now refuses
    # repeated worksheet parts before handing the workbook to openpyxl.
    charts: list[str] = []
    with ZipFile(path) as archive:
        package = normalize_xlsx_module._Package(archive)  # pyright: ignore[reportPrivateUsage]
        package.refuse_declarations_everywhere()
        sheets = normalize_xlsx_module._workbook_sheets(package)  # pyright: ignore[reportPrivateUsage]
        for listed_sheet in sheets:
            normalize_xlsx_module._read_sheet_structure(package, listed_sheet)  # pyright: ignore[reportPrivateUsage]
            charts.extend(listed_sheet.charts)

    assert len(parsed) == len(set(parsed)), sorted(p for p in set(parsed) if parsed.count(p) > 1)
    assert len(charts) == 150
    assert set(charts) == {"Shared drawing"}


# --- PowerPoint presentations --------------------------------------------------------
#
# ``python-pptx`` cannot mark a slide or a shape hidden, so those tests set the
# attribute PowerPoint writes on the generated element before saving.

PPTX_SLIDE = "ppt/slides/slide1.xml"
# Where a generated shape sits does not matter to any test here.
_PLACE = (SlideInches(1), SlideInches(1), SlideInches(4), SlideInches(1))


def _save_deck(presentation: PptxPresentation, path: Path) -> Path:
    presentation.save(str(path))
    return path


def _blank_slide(presentation: PptxPresentation) -> Slide:
    return presentation.slides.add_slide(presentation.slide_layouts[6])


def _textbox(slide: Slide, text: str) -> BaseShape:
    box = slide.shapes.add_textbox(*_PLACE)
    box.text_frame.text = text
    return box


def _set_hidden(shape: BaseShape) -> None:
    properties = shape.element.xpath("./*[1]/p:cNvPr")  # pyright: ignore[reportUnknownMemberType]
    properties[0].set("hidden", "1")  # pyright: ignore[reportUnknownMemberType]


def _review_deck() -> PptxPresentation:
    """The reproduced slide: a title, a 3x2 table with six cells, and a speaker note."""

    presentation = Presentation()
    slide = presentation.slides.add_slide(presentation.slide_layouts[5])
    title = slide.shapes.title
    assert title is not None
    title.text = "Quarterly review"
    table = slide.shapes.add_table(3, 2, *_PLACE).table
    for row in range(3):
        for column in range(2):
            table.cell(row, column).text = f"Row {row + 1} column {column + 1}"
    notes = slide.notes_slide.notes_text_frame
    assert notes is not None
    notes.text = "Revenue grew because of the Lahore office"
    return presentation


def test_slide_table_cells_are_extracted(tmp_path: Path) -> None:
    path = _save_deck(_review_deck(), tmp_path / "review.pptx")

    result = normalize(path, sha256_file(path))

    located = _by_locator(result)
    assert located[_key(slide=1, shape=1, placeholder="title")] == "Quarterly review"
    for row in range(1, 4):
        for column in range(1, 3):
            assert (
                located[_key(slide=1, shape=2, row=row, column=column)]
                == f"Row {row} column {column}"
            )
    assert located[_key(slide=1, speaker_notes=1)] == "Revenue grew because of the Lahore office"
    # Title, six cells and the note: nothing on the slide is dropped.
    assert len(result.segments) == 8
    assert [table.locator for table in result.tables] == [{"slide": 1, "shape": 2}]
    assert result.tables[0].rows[2] == ["Row 3 column 1", "Row 3 column 2"]
    assert result.metadata["table_cells"] == 6


def test_merged_slide_table_cell_yields_its_text_once(tmp_path: Path) -> None:
    presentation = Presentation()
    slide = _blank_slide(presentation)
    table = slide.shapes.add_table(2, 3, *_PLACE).table
    table.cell(0, 0).merge(table.cell(0, 2))
    table.cell(0, 0).text = "Merged heading"
    table.cell(1, 2).text = "Last cell"
    path = _save_deck(presentation, tmp_path / "merged.pptx")

    result = normalize(path, sha256_file(path))

    assert [(segment.locator, segment.text) for segment in result.segments] == [
        ({"slide": 1, "shape": 1, "row": 1, "column": 1}, "Merged heading"),
        ({"slide": 1, "shape": 1, "row": 2, "column": 3}, "Last cell"),
    ]
    assert result.tables[0].rows == [["Merged heading", None, None], [None, None, "Last cell"]]


def test_speaker_notes_are_extracted(tmp_path: Path) -> None:
    presentation = Presentation()
    first = _blank_slide(presentation)
    _textbox(first, "Opening")
    notes = first.notes_slide.notes_text_frame
    assert notes is not None
    notes.text = "Thank the hosts first"
    numbered = 0
    for shape in first.notes_slide.placeholders:
        if shape.placeholder_format.type == PP_PLACEHOLDER.SLIDE_NUMBER:
            # The notes page's slide number is not a note.
            shape.text_frame.text = "7"  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType]
            numbered += 1
    assert numbered == 1
    second = _blank_slide(presentation)
    _textbox(second, "No notes here")
    path = _save_deck(presentation, tmp_path / "notes.pptx")

    result = normalize(path, sha256_file(path))

    notes_segments = [
        (segment.locator, segment.text)
        for segment in result.segments
        if "speaker_notes" in segment.locator
    ]
    assert notes_segments == [({"slide": 1, "speaker_notes": 1}, "Thank the hosts first")]
    assert "7" not in [segment.text for segment in result.segments]


def test_grouped_shapes_are_recursed(tmp_path: Path) -> None:
    presentation = Presentation()
    slide = _blank_slide(presentation)
    _textbox(slide, "Outside the group")
    group = slide.shapes.add_group_shape()
    group.shapes.add_textbox(*_PLACE).text_frame.text = "First in group"
    inner = group.shapes.add_group_shape()
    inner.shapes.add_textbox(*_PLACE).text_frame.text = "Nested deeper"
    path = _save_deck(presentation, tmp_path / "groups.pptx")

    result = normalize(path, sha256_file(path))

    assert [(segment.locator, segment.text) for segment in result.segments] == [
        ({"slide": 1, "shape": 1}, "Outside the group"),
        ({"slide": 1, "shape": 2, "grouped_shape": "1"}, "First in group"),
        ({"slide": 1, "shape": 2, "grouped_shape": "2.1"}, "Nested deeper"),
    ]


def test_groups_nested_past_the_ceiling_refuse_the_presentation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    presentation = Presentation()
    group = _blank_slide(presentation).shapes.add_group_shape()
    for _ in range(3):
        group = group.shapes.add_group_shape()
    group.shapes.add_textbox(*_PLACE).text_frame.text = "Deep"
    path = _save_deck(presentation, tmp_path / "deep.pptx")
    monkeypatch.setattr(normalize_pptx_module, "MAX_GROUP_DEPTH", 3)

    with pytest.raises(MalformedInputError, match="group nesting limit"):
        normalize(path, sha256_file(path))


def test_hidden_slides_are_flagged(tmp_path: Path) -> None:
    presentation = Presentation()
    _textbox(_blank_slide(presentation), "Shown slide")
    hidden = _blank_slide(presentation)
    _textbox(hidden, "Backup figures")
    notes = hidden.notes_slide.notes_text_frame
    assert notes is not None
    notes.text = "Only if asked"
    hidden.element.set("show", "0")  # pyright: ignore[reportUnknownMemberType]
    path = _save_deck(presentation, tmp_path / "hidden.pptx")

    result = normalize(path, sha256_file(path))

    assert [(segment.locator, segment.text) for segment in result.segments] == [
        ({"slide": 1, "shape": 1}, "Shown slide"),
        ({"slide": 2, "shape": 1, "hidden": "slide"}, "Backup figures"),
        ({"slide": 2, "speaker_notes": 1, "hidden": "slide"}, "Only if asked"),
    ]
    assert result.metadata["hidden_slides"] == 1


def test_hidden_shape_and_hidden_group_contents_are_marked(tmp_path: Path) -> None:
    presentation = Presentation()
    slide = _blank_slide(presentation)
    _set_hidden(_textbox(slide, "Hidden box"))
    group = slide.shapes.add_group_shape()
    group.shapes.add_textbox(*_PLACE).text_frame.text = "Inside hidden group"
    _set_hidden(group)
    _textbox(slide, "Visible box")
    path = _save_deck(presentation, tmp_path / "hidden-shapes.pptx")

    result = normalize(path, sha256_file(path))

    assert [(segment.locator, segment.text) for segment in result.segments] == [
        ({"slide": 1, "shape": 1, "hidden": "shape"}, "Hidden box"),
        (
            {"slide": 1, "shape": 2, "grouped_shape": "1", "hidden": "shape"},
            "Inside hidden group",
        ),
        ({"slide": 1, "shape": 3}, "Visible box"),
    ]


def test_slide_placeholder_roles_are_recorded(tmp_path: Path) -> None:
    presentation = Presentation()
    slide = presentation.slides.add_slide(presentation.slide_layouts[0])
    title = slide.shapes.title
    assert title is not None
    title.text = "Annual report"
    slide.placeholders[1].text_frame.text = "Prepared for the board"  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType]
    body = presentation.slides.add_slide(presentation.slide_layouts[1])
    body.placeholders[1].text_frame.text = "First point"  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType]
    _textbox(body, "Free text")
    path = _save_deck(presentation, tmp_path / "roles.pptx")

    result = normalize(path, sha256_file(path))

    assert [(segment.locator, segment.text) for segment in result.segments] == [
        ({"slide": 1, "shape": 1, "placeholder": "title"}, "Annual report"),
        ({"slide": 1, "shape": 2, "placeholder": "subtitle"}, "Prepared for the board"),
        ({"slide": 2, "shape": 2, "placeholder": "content"}, "First point"),
        ({"slide": 2, "shape": 3}, "Free text"),
    ]


def _chart_deck() -> PptxPresentation:
    presentation = Presentation()
    slide = _blank_slide(presentation)
    data = CategoryChartData()
    data.categories = ["North", "South"]
    data.add_series("Units sold", (10, 20))  # pyright: ignore[reportUnknownMemberType]
    # python-pptx annotates add_chart as returning the chart; it returns the frame.
    frame = cast(
        GraphicFrame,
        slide.shapes.add_chart(XL_CHART_TYPE.COLUMN_CLUSTERED, *_PLACE, data),  # pyright: ignore[reportArgumentType]
    )
    chart = frame.chart
    chart.has_title = True
    chart.chart_title.text_frame.text = "Sales by region"
    chart.value_axis.has_title = True
    chart.value_axis.axis_title.text_frame.text = "Units"
    return presentation


def test_pptx_chart_titles_and_series_names_are_extracted(tmp_path: Path) -> None:
    path = _save_deck(_chart_deck(), tmp_path / "chart.pptx")

    result = normalize(path, sha256_file(path))

    assert [(segment.locator, segment.text) for segment in result.segments] == [
        ({"slide": 1, "shape": 1, "chart": 1}, "Sales by region\nUnits\nUnits sold"),
    ]


def test_pptx_chart_with_a_missing_part_is_skipped_not_guessed(tmp_path: Path) -> None:
    presentation = _chart_deck()
    _textbox(presentation.slides[0], "Still here")
    path = _save_deck(presentation, tmp_path / "broken-chart.pptx")
    _rewrite(
        path,
        {},
        {
            "ppt/slides/_rels/slide1.xml.rels": lambda xml: re.sub(
                r'<Relationship [^>]*relationships/chart"[^>]*/>', "", xml
            )
        },
    )

    result = normalize(path, sha256_file(path))

    assert [segment.text for segment in result.segments] == ["Still here"]


def test_pptx_chart_referenced_many_times_spends_the_node_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One chart shown many times is counted every time, so it cannot multiply work."""

    path = _save_deck(_chart_deck(), tmp_path / "chart.pptx")
    with ZipFile(path) as archive:
        chart_nodes = sum(
            1 for _ in ElementTree.fromstring(archive.read("ppt/charts/chart1.xml")).iter()
        )
    monkeypatch.setattr(normalize_pptx_module, "MAX_XML_NODES", chart_nodes * 3)
    assert len(normalize(path, sha256_file(path)).segments) == 1

    def repeat_frame(xml: str) -> str:
        frame = re.search(r"<p:graphicFrame>.*?</p:graphicFrame>", xml, re.DOTALL)
        assert frame is not None
        return xml.replace(frame.group(0), frame.group(0) * 10)

    _rewrite(path, {}, {PPTX_SLIDE: repeat_frame})

    with pytest.raises(MalformedInputError, match="node limit"):
        normalize(path, sha256_file(path))


def test_pptx_table_cell_limit_refuses_the_presentation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    presentation = Presentation()
    _blank_slide(presentation).shapes.add_table(2, 2, *_PLACE)
    path = _save_deck(presentation, tmp_path / "table.pptx")
    monkeypatch.setattr(normalize_pptx_module, "MAX_TABLE_CELLS", 3)

    with pytest.raises(MalformedInputError, match="table cell limit"):
        normalize(path, sha256_file(path))


def test_pptx_short_rows_padded_to_a_long_row_spend_the_cell_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Padding counts, so one long row cannot turn many short rows into a huge grid."""

    presentation = Presentation()
    table = _blank_slide(presentation).shapes.add_table(3, 1, *_PLACE)
    table.table.cell(0, 0).text = "x"
    path = _save_deck(presentation, tmp_path / "ragged.pptx")

    def widen_first_row(xml: str) -> str:
        cell = re.search(r"<a:tc>.*?</a:tc>", xml, re.DOTALL)
        assert cell is not None
        return xml.replace(cell.group(0), cell.group(0) * 40, 1)

    _rewrite(path, {}, {PPTX_SLIDE: widen_first_row})
    # 42 cells, but 3 rows of 40 positions once the short rows are padded.
    monkeypatch.setattr(normalize_pptx_module, "MAX_TABLE_CELLS", 100)

    with pytest.raises(MalformedInputError, match="table cell limit"):
        normalize(path, sha256_file(path))


def test_pptx_entity_declaration_in_notes_refuses_the_presentation(tmp_path: Path) -> None:
    presentation = Presentation()
    slide = _blank_slide(presentation)
    notes = slide.notes_slide.notes_text_frame
    assert notes is not None
    notes.text = "ENTITY-HERE"
    path = _save_deck(presentation, tmp_path / "entity.pptx")
    part = "ppt/notesSlides/notesSlide1.xml"
    with ZipFile(path) as archive:
        xml = archive.read(part).decode("utf-8")
    declaration = '<!DOCTYPE p:notes [<!ENTITY big "' + "A" * 64 + '">]>'
    xml = xml.replace("?>", "?>" + declaration, 1).replace("ENTITY-HERE", "&big;")
    _rewrite(path, {part: xml.encode("utf-8")}, {})

    with pytest.raises(MalformedInputError, match="declarations and entities"):
        normalize(path, sha256_file(path))


def test_pptx_shape_numbering_and_text_are_unchanged(tmp_path: Path) -> None:
    """Every segment the old top-level reader produced is still produced, unchanged."""

    presentation = _review_deck()
    slide = _blank_slide(presentation)
    box = _textbox(slide, "Line one")
    paragraph = box.text_frame.add_paragraph()  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType, reportUnknownVariableType]
    paragraph.add_run().text = "Line two"  # pyright: ignore[reportUnknownMemberType]
    box.text_frame.paragraphs[0].add_line_break()  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType]
    slide.shapes.add_connector(MSO_CONNECTOR.STRAIGHT, *_PLACE)
    _textbox(slide, "After the connector")
    path = _save_deck(presentation, tmp_path / "unchanged.pptx")

    old: list[tuple[int, int, str]] = []
    for slide_number, old_slide in enumerate(Presentation(str(path)).slides, 1):
        for shape_number, shape in enumerate(old_slide.shapes, 1):
            text = getattr(shape, "text", "")
            if text:
                old.append((slide_number, shape_number, text))

    result = normalize(path, sha256_file(path))

    new = {
        (segment.locator.get("slide"), segment.locator.get("shape"), segment.text)
        for segment in result.segments
    }
    assert old
    assert set(old) <= new
    assert (2, 3, "After the connector") in new


def test_pptx_table_cell_is_found_by_search_with_its_slide_locator(tmp_path: Path) -> None:
    presentation = Presentation()
    slide = _blank_slide(presentation)
    _textbox(slide, "Register")
    table = slide.shapes.add_table(1, 2, *_PLACE).table
    table.cell(0, 1).text = "ARCHIV-SLIDE-TABLE-MARKER-2026"
    path = _save_deck(presentation, tmp_path / "cited.pptx")

    payload = _search(path, tmp_path / "home", "ARCHIV-SLIDE-TABLE-MARKER-2026")

    assert [hit["citation"]["locator"] for hit in payload] == [  # pyright: ignore[reportIndexIssue]
        {"slide": 1, "shape": 2, "row": 1, "column": 2}
    ]


def test_pptx_chart_linked_outside_the_package_is_skipped(tmp_path: Path) -> None:
    presentation = _chart_deck()
    _textbox(presentation.slides[0], "Still here")
    path = _save_deck(presentation, tmp_path / "external-chart.pptx")

    def point_outside(xml: str) -> str:
        link = re.search(r'<Relationship [^>]*relationships/chart"[^>]*/>', xml)
        assert link is not None
        outside = re.sub(r'Target="[^"]*"', 'Target="https://example.invalid/chart.xml"', link[0])
        return xml.replace(link[0], outside.replace("/>", ' TargetMode="External"/>'))

    _rewrite(path, {}, {"ppt/slides/_rels/slide1.xml.rels": point_outside})

    result = normalize(path, sha256_file(path))

    assert [segment.text for segment in result.segments] == ["Still here"]


def test_pptx_table_is_read_in_one_pass(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Each row's cell list is built once, so reading time grows with the table's size.

    python-pptx rebuilds a row's cell list on every indexed lookup; indexing every cell
    would take time proportional to the square of the table's size.
    """

    presentation = Presentation()
    table = _blank_slide(presentation).shapes.add_table(3, 40, *_PLACE).table
    for row in range(3):
        for column in range(40):
            table.cell(row, column).text = f"{row}.{column}"
    path = _save_deck(presentation, tmp_path / "wide.pptx")
    lookups = {"rows": 0, "cells": 0}
    rows_property = CT_Table.tr_lst
    cells_property = CT_TableRow.tc_lst

    def count_rows(table_element: CT_Table) -> object:
        lookups["rows"] += 1
        return rows_property.fget(table_element)  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType, reportUnknownVariableType]

    def count_cells(row_element: CT_TableRow) -> object:
        lookups["cells"] += 1
        return cells_property.fget(row_element)  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType, reportUnknownVariableType]

    monkeypatch.setattr(CT_Table, "tr_lst", property(count_rows))
    monkeypatch.setattr(CT_TableRow, "tc_lst", property(count_cells))

    result = normalize(path, sha256_file(path))

    assert len(result.segments) == 120
    assert lookups["rows"] <= 2
    assert lookups["cells"] <= 3 * 2


def test_pptx_locators_are_all_claimed_by_the_format_matrix(tmp_path: Path) -> None:
    """Every locator shape the reader produces is listed for the presentation family."""

    presentation = Presentation()
    slide = presentation.slides.add_slide(presentation.slide_layouts[5])
    title = slide.shapes.title
    assert title is not None
    title.text = "Title"
    slide.shapes.add_table(1, 1, *_PLACE).table.cell(0, 0).text = "Cell"
    group = slide.shapes.add_group_shape()
    group.shapes.add_textbox(*_PLACE).text_frame.text = "Grouped"
    _set_hidden(_textbox(slide, "Hidden"))
    notes = slide.notes_slide.notes_text_frame
    assert notes is not None
    notes.text = "Note"
    hidden = _blank_slide(presentation)
    _textbox(hidden, "On a hidden slide")
    hidden_notes = hidden.notes_slide.notes_text_frame
    assert hidden_notes is not None
    hidden_notes.text = "Hidden note"
    hidden.element.set("show", "0")  # pyright: ignore[reportUnknownMemberType]
    path = _save_deck(presentation, tmp_path / "labels.pptx")
    chart_path = _save_deck(_chart_deck(), tmp_path / "chart.pptx")

    produced = {
        frozenset(segment.locator)
        for deck in (path, chart_path)
        for segment in normalize(deck, sha256_file(deck)).segments
    }

    family = load_format_matrix(MATRIX).family_for_suffix(".pptx")
    claimed = {frozenset(shape) for shape in family.locator_shapes}
    assert len(produced) >= 7
    assert produced <= claimed


def test_pptx_decoy_table_elsewhere_in_the_frame_does_not_shift_cells(tmp_path: Path) -> None:
    """Row lengths come from the table that is read, not any table under the frame."""

    presentation = Presentation()
    table = _blank_slide(presentation).shapes.add_table(2, 2, *_PLACE).table
    for row in range(2):
        for column in range(2):
            table.cell(row, column).text = f"R{row + 1}C{column + 1}"
    path = _save_deck(presentation, tmp_path / "decoy.pptx")
    decoy = (
        '<p:extLst><p:ext uri="{00000000-0000-0000-0000-000000000000}">'
        "<a:tbl><a:tr><a:tc/><a:tc/><a:tc/></a:tr></a:tbl></p:ext></p:extLst>"
    )

    def add_decoy(xml: str) -> str:
        # The frame's own properties, not the slide shape tree's, which come first.
        frame_properties = "</p:cNvGraphicFramePr><p:nvPr/>"
        assert frame_properties in xml
        return xml.replace(frame_properties, f"</p:cNvGraphicFramePr><p:nvPr>{decoy}</p:nvPr>", 1)

    _rewrite(path, {}, {PPTX_SLIDE: add_decoy})

    result = normalize(path, sha256_file(path))

    assert [(segment.locator, segment.text) for segment in result.segments] == [
        ({"slide": 1, "shape": 1, "row": row, "column": column}, f"R{row}C{column}")
        for row in (1, 2)
        for column in (1, 2)
    ]


def test_pptx_decoy_chart_elsewhere_in_the_frame_does_not_replace_the_chart(
    tmp_path: Path,
) -> None:
    """The chart reference comes from graphicData, not from non-visual properties."""

    presentation = Presentation()
    slide = _blank_slide(presentation)
    for title, series in (("First chart", "First series"), ("Second chart", "Second series")):
        data = CategoryChartData()
        data.categories = ["A"]
        data.add_series(series, (1,))  # pyright: ignore[reportUnknownMemberType]
        frame = cast(
            GraphicFrame,
            slide.shapes.add_chart(XL_CHART_TYPE.COLUMN_CLUSTERED, *_PLACE, data),  # pyright: ignore[reportArgumentType]
        )
        chart = frame.chart
        chart.has_title = True
        chart.chart_title.text_frame.text = title
    path = _save_deck(presentation, tmp_path / "decoy-chart.pptx")

    with ZipFile(path) as archive:
        slide_xml = archive.read(PPTX_SLIDE).decode("utf-8")
    chart_relationships = re.findall(r'<c:chart\b[^>]*\br:id="([^"]+)"', slide_xml)
    assert len(chart_relationships) == 2

    decoy = (
        '<p:extLst><p:ext uri="{00000000-0000-0000-0000-000000000000}">'
        '<c:chart xmlns:c="http://schemas.openxmlformats.org/drawingml/2006/chart" '
        f'r:id="{chart_relationships[1]}"/>'
        "</p:ext></p:extLst>"
    )

    def add_decoy(xml: str) -> str:
        frame_properties = "</p:cNvGraphicFramePr><p:nvPr/>"
        assert frame_properties in xml
        return xml.replace(frame_properties, f"</p:cNvGraphicFramePr><p:nvPr>{decoy}</p:nvPr>", 1)

    _rewrite(path, {}, {PPTX_SLIDE: add_decoy})

    result = normalize(path, sha256_file(path))

    assert [(segment.locator, segment.text) for segment in result.segments] == [
        ({"slide": 1, "shape": 1, "chart": 1}, "First chart\nFirst series"),
        ({"slide": 1, "shape": 2, "chart": 2}, "Second chart\nSecond series"),
    ]


def test_visible_text_in_direction_and_smart_tag_wrappers_is_read(tmp_path: Path) -> None:
    def wrap(tag: str, inner: str) -> str:
        return f"<w:{tag}>{inner}</w:{tag}>"

    def run(text: str) -> str:
        return f'<w:r><w:t xml:space="preserve">{text}</w:t></w:r>'

    inner = (
        run("one ")
        + wrap("dir", run("two ") + wrap("smartTag", run("three ")))
        + wrap("bdo", wrap("hyperlink", run("four ")))
        + wrap("ins", run("tracked "))
        + run("five")
    )
    document = Document()
    paragraph = document.add_paragraph()
    wrapped = cast(list[Any], list(parse_xml(f"<w:p {nsdecls('w')}>{inner}</w:p>")))
    cast(Any, paragraph)._p.extend(wrapped)
    path = tmp_path / "wrapped.docx"
    document.save(str(path))

    normalized = normalize_docx_module.normalize_docx(
        path, "0" * 64, source_name=path.name, media_type="x/y"
    )

    assert [segment.text for segment in normalized.segments] == ["one two three four five"]
