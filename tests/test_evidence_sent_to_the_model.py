"""The model must be sent enough of each document to answer, and not more than fits."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path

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
