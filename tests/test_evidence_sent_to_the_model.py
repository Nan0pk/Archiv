"""The model must be sent enough of each document to answer, and not more than fits."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path

import pytest
from docx import Document
from openpyxl import Workbook

from archiv.contracts import EvidenceRetrieval
from archiv.grounding import build_grounding_prompt
from archiv.ingestion import ingest_file
from archiv.search import rebuild_search_index, retrieve_evidence, validate_citation
from archiv.search.evidence import EVIDENCE_BYTES

FILLER = "The committee discussed several ordinary matters and moved on without a vote. "


def _add(tmp_path: Path, files: Mapping[str, str | Sequence[Sequence[object]]]) -> Path:
    home = tmp_path / "home"
    for name, content in files.items():
        path = tmp_path / name
        if isinstance(content, str):
            path.write_text(content, encoding="utf-8")
        else:
            workbook = Workbook()
            sheet = workbook.active
            assert sheet is not None
            for row in content:
                sheet.append(list(row))
            workbook.save(path)
        ingest_file(path, home=home)
    rebuild_search_index(home=home)
    return home


def _question(query: str, evidence: EvidenceRetrieval) -> str:
    citations = {f"CIT-{number}": result for number, result in enumerate(evidence.results, 1)}
    return build_grounding_prompt(query, citations, evidence.diagnostics.selections)


def test_the_lines_after_a_matching_heading_are_sent(tmp_path: Path) -> None:
    home = _add(
        tmp_path,
        {"contract.txt": "Services contract\n\nNotice\n\nEither side may end it.\n\n90 days.\n"},
    )
    query = "What notice does the contract need?"
    evidence = retrieve_evidence(query, home=home, evidence_limit=8)

    assert "90 days." in _question(query, evidence)
    assert {item.role for item in evidence.diagnostics.selections} >= {"best", "context"}
    assert all(validate_citation(item.citation, home=home).valid for item in evidence.results)


def test_a_matching_cell_is_sent_with_its_row_and_headings(tmp_path: Path) -> None:
    rows: list[Sequence[object]] = [["Household spending 2026"], ["Department", "Budget", "Spent"]]
    rows += [[f"Department {number}", number * 1000, number * 900] for number in range(1, 300)]
    rows.insert(200, ["Security", 780000, 802000])
    home = _add(tmp_path, {"budget.xlsx": rows})
    query = "How much did Security spend?"
    text = _question(query, retrieve_evidence(query, home=home, evidence_limit=8))

    row = next(line for line in text.splitlines() if "Security" in line and "row 201" in line)
    assert "780000" in row and "802000" in row
    headings = next(line for line in text.splitlines() if "Department" in line and "row 2" in line)
    assert "Budget" in headings and "Spent" in headings


def test_a_long_passage_is_cut_to_the_part_that_matters(tmp_path: Path) -> None:
    page = (FILLER * 60 + "The roof repair cost 4,150 pounds in total. " + FILLER * 60).strip()
    home = _add(tmp_path, {"minutes.txt": page})
    query = "What did the roof repair cost?"
    evidence = retrieve_evidence(query, home=home, evidence_limit=8)
    text = _question(query, evidence)

    assert "The roof repair cost 4,150 pounds in total." in text
    assert "… " in text and " …" in text
    assert len(text) < len(page)
    # The citation is still for the whole passage, so it can be checked against the file.
    assert evidence.results[0].text == page
    assert validate_citation(evidence.results[0].citation, home=home).valid


def test_eight_long_documents_all_fit(tmp_path: Path) -> None:
    home = _add(
        tmp_path,
        {
            f"notes-{number}.txt": f"{FILLER * 40}The roof repair in block {number} is done. "
            for number in range(8)
        },
    )
    query = "What happened with the roof repair?"
    evidence = retrieve_evidence(query, home=home, evidence_limit=8)
    text = _question(query, evidence)

    assert evidence.diagnostics.sources_left_out == []
    for number in range(8):
        assert f"The roof repair in block {number} is done." in text
    assert len(text) < EVIDENCE_BYTES + 2500  # the rest is the fixed instructions


def test_a_document_that_does_not_fit_is_named(tmp_path: Path) -> None:
    home = _add(
        tmp_path,
        {f"notes-{number:02}.txt": f"{FILLER * 40}Roof repair {number}. " for number in range(14)},
    )
    evidence = retrieve_evidence("roof repair", home=home, evidence_limit=14)
    sent = {item.citation.source_name for item in evidence.results}
    left_out = set(evidence.diagnostics.sources_left_out)

    assert left_out and not left_out & sent
    assert len(sent | left_out) == 14


def test_wide_tables_stay_within_the_limit(tmp_path: Path) -> None:
    rows: list[Sequence[object]] = [[f"Heading {column}" for column in range(80)]]
    rows += [[f"roof repair {row}", *(f"value {row} {c}" for c in range(79))] for row in range(5)]
    home = _add(tmp_path, {f"wide-{number}.xlsx": rows for number in range(8)})
    query = "roof repair"
    text = _question(query, retrieve_evidence(query, home=home, evidence_limit=8))

    assert len(text) < EVIDENCE_BYTES + 3500


def test_passages_come_document_by_document_in_reading_order(tmp_path: Path) -> None:
    home = _add(
        tmp_path,
        {
            "one.txt": "Roof repair one.\n\nMiddle.\n\nRoof repair two.\n",
            "two.txt": "Roof repair three.\n\nEnd.\n",
        },
    )
    results = retrieve_evidence("roof repair", home=home, evidence_limit=8).results
    places = [(item.citation.source_name, item.citation.segment_index) for item in results]

    assert len(set(places)) == len(places)
    documents = [name for name, _ in places]
    assert documents == sorted(documents, key=documents.index)
    for name in set(documents):
        indexes = [index for document, index in places if document == name]
        assert indexes == sorted(indexes)


def _scattered_words(tmp_path: Path) -> Path:
    """Sixty documents hold the three words in unrelated places; one holds them together."""
    files = {
        f"decoy-{number:02}.txt": (
            f"The amber marker {number}.\n\n{FILLER}\n\nThe basalt marker {number}.\n\n"
            f"{FILLER}\n\nThe cobalt marker {number}.\n"
        )
        for number in range(60)
    }
    files["target.txt"] = (
        "Inspectors recorded that the cobalt valve beside the amber tank was sealed with "
        "basalt dust before the trial ended.\n"
    )
    return _add(tmp_path, files)


def test_a_passage_with_all_the_words_beats_documents_that_scatter_them(tmp_path: Path) -> None:
    home = _scattered_words(tmp_path)
    for query in (
        "amber basalt cobalt",
        "How did the cobalt valve and the amber tank come to have basalt on them?",
    ):
        evidence = retrieve_evidence(query, home=home, evidence_limit=8)
        first = evidence.results[0]
        assert first.citation.source_name == "target.txt", query
        assert validate_citation(first.citation, home=home).valid
        variant = next(
            item for item in evidence.diagnostics.query_variants if item.kind == "words-together"
        )
        assert variant.result_count >= 1


def test_one_word_has_nothing_to_look_for_together(tmp_path: Path) -> None:
    home = _scattered_words(tmp_path)
    evidence = retrieve_evidence("amber", home=home, evidence_limit=8)

    assert evidence.results
    assert all(item.kind != "words-together" for item in evidence.diagnostics.query_variants)


def _word_table(path: Path, rows: Sequence[Sequence[str]]) -> None:
    document = Document()
    table = document.add_table(rows=len(rows), cols=len(rows[0]))
    for row, values in zip(table.rows, rows, strict=True):
        for cell, value in zip(row.cells, values, strict=True):
            cell.text = value
    document.save(str(path))


@pytest.mark.parametrize("others", [4, 8, 20])
@pytest.mark.parametrize("kind", ["xlsx", "docx", "txt"])
def test_an_answer_in_a_table_row_or_on_nearby_lines_is_not_pushed_out(
    tmp_path: Path, kind: str, others: int
) -> None:
    rows = [["Place", "Fuel", "Litres"], ["Harbour", "Diesel", "4310"], ["Depot", "Petrol", "75"]]
    files: dict[str, str | Sequence[Sequence[object]]] = {
        f"note-{number:02}.txt": f"The harbour office wrote about diesel prices, letter {number}.\n"
        for number in range(others)
    }
    if kind == "xlsx":
        files["fuel.xlsx"] = rows
    elif kind == "txt":
        files["fuel.txt"] = "Harbour\nFuel: diesel\nLitres: 4310\n"
    else:
        _word_table(tmp_path / "fuel.docx", rows)
        ingest_file(tmp_path / "fuel.docx", home=tmp_path / "home")
    home = _add(tmp_path, files)

    query = "How many litres of diesel did the harbour use?"
    evidence = retrieve_evidence(query, home=home, evidence_limit=8)

    assert evidence.results[0].citation.source_name == f"fuel.{kind}"
    assert any("4310" in item.text for item in evidence.results)


def test_all_words_together_beat_two_together_and_one_elsewhere(tmp_path: Path) -> None:
    files = {
        f"decoy-{number:02}.txt": (
            f"Amber and basalt, note {number}.\n" + f"{FILLER}\n" * 9 + "Cobalt is listed.\n"
        )
        for number in range(60)
    }
    files["target.txt"] = "The amber lamp on the basalt step has a cobalt shade.\n"
    home = _add(tmp_path, files)
    results = retrieve_evidence("amber basalt cobalt", home=home, evidence_limit=8).results

    assert results[0].citation.source_name == "target.txt"


def test_the_us_is_a_subject_and_not_a_filler_word(tmp_path: Path) -> None:
    files = {
        f"embassy-{number:02}.txt": f"The embassy budget of country {number} was agreed.\n"
        for number in range(20)
    }
    files["target.txt"] = "The US embassy budget was agreed.\n"
    home = _add(tmp_path, files)
    results = retrieve_evidence("What is the US embassy budget?", home=home).results

    assert results[0].citation.source_name == "target.txt"


@pytest.mark.parametrize("others", [4, 8, 20])
@pytest.mark.parametrize(("kind", "fillers"), [("docx", 26), ("txt", 40)])
def test_long_paragraphs_and_pages_are_not_neighbouring_lines(
    tmp_path: Path, kind: str, fillers: int, others: int
) -> None:
    def write(name: str, passages: Sequence[str]) -> None:
        path = tmp_path / f"{name}.{kind}"
        if kind == "txt":  # one passage per line, here as long as a page
            path.write_text("\n".join(passages), encoding="utf-8")
        else:
            document = Document()
            for passage in passages:
                document.add_paragraph(passage)
            document.save(str(path))
        ingest_file(path, home=tmp_path / "home")

    for number in range(others):
        write(
            f"other-{number:02}",
            [
                f"{FILLER * fillers}Something about the {word} came up in meeting {number}."
                for word in ("rental", "price", "harbour", "warehouse")
            ],
        )
    write("target", ["Harbour warehouse: the rental was 4310 per month."])
    home = _add(tmp_path, {})
    query = "What was the rental price of the harbour warehouse?"
    results = retrieve_evidence(query, home=home, evidence_limit=8).results

    assert results[0].citation.source_name == f"target.{kind}"
