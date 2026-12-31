"""One question reads each stored file once, and still notices anything that changed.

Before this, every match read and hashed the original and its extracted text again. A
question over a 5,000-row spreadsheet spent most of its 38 seconds doing that.
"""

from __future__ import annotations

import sqlite3
from collections import Counter
from collections.abc import Callable
from contextlib import closing
from pathlib import Path

import pytest
from openpyxl import Workbook

from archiv.contracts import NormalizedDocument
from archiv.hashing import sha256_file
from archiv.ingestion import ingest_file
from archiv.search import (
    CitationChecker,
    read_source_excerpt,
    rebuild_search_index,
    retrieve_evidence,
    search_documents,
    service,
    validate_citation,
)
from archiv.search.index import search_index_path
from archiv.storage.layout import ArchivLayout

QUESTION = "How much was paid for repair and training in March?"


@pytest.fixture
def home(tmp_path: Path) -> Path:
    workbook = Workbook()
    sheet = workbook.active
    assert sheet is not None
    sheet.append(["Month", "Category", "Amount"])
    for row in range(60):
        sheet.append(["March" if row % 2 else "April", ("repair", "training")[row % 2], row])
    ledger = tmp_path / "ledger.xlsx"
    workbook.save(ledger)
    note = tmp_path / "note.txt"
    note.write_text("Repair costs rose in March.\nTraining was free.\n", encoding="utf-8")
    archive = tmp_path / "home"
    for source in (ledger, note):
        ingest_file(source, home=archive)
    rebuild_search_index(home=archive)
    return archive


def test_a_question_reads_each_file_once(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    reads: Counter[Path] = Counter()

    def counted[Result](read: Callable[[Path], Result]) -> Callable[[Path], Result]:
        def wrapper(path: Path) -> Result:
            reads[path] += 1
            return read(path)

        return wrapper

    monkeypatch.setattr(service, "sha256_file", counted(sha256_file))
    monkeypatch.setattr(service, "_read_document", counted(service._read_document))  # pyright: ignore[reportPrivateUsage]
    found = retrieve_evidence(QUESTION, home=home)

    assert found.diagnostics.candidate_count > 20
    assert len(reads) == 4  # two originals, and the extracted text of each
    assert set(reads.values()) == {1}


def test_a_file_changed_between_two_questions_is_noticed(home: Path) -> None:
    result = search_documents("Repair costs", home=home)[0]
    normalized = Path(result.citation.normalized_path)
    normalized.write_text(normalized.read_text(encoding="utf-8") + "\n", encoding="utf-8")

    with pytest.raises(RuntimeError, match="normalized document hash mismatch"):
        retrieve_evidence(QUESTION, home=home)


def test_text_that_is_not_the_cited_text_is_refused(home: Path) -> None:
    """The index holds a copy of the text. A copy that was altered must not be shown."""

    index = search_index_path(ArchivLayout.resolve(home))
    with closing(sqlite3.connect(index)) as connection, connection:
        connection.execute(
            "UPDATE segments SET text = 'Repair costs fell in March.' WHERE text LIKE 'Repair c%'"
        )

    with pytest.raises(RuntimeError, match="text is not the cited text"):
        search_documents("Repair costs", home=home)


def test_a_shared_checker_agrees_with_checking_one_at_a_time(home: Path) -> None:
    result = search_documents("Training was free", home=home)[0]
    citation = result.citation
    wrong = {
        "good": citation,
        "missing original": citation.model_copy(update={"object_sha256": "0" * 64}),
        "wrong file name": citation.model_copy(update={"source_name": "other.txt"}),
        "wrong place": citation.model_copy(update={"locator": {"line": 9}}),
        "wrong text": citation.model_copy(update={"text_sha256": "0" * 64}),
        "no such segment": citation.model_copy(update={"segment_index": 999}),
        "wrong identifier": citation.model_copy(update={"segment_id": "0" * 64}),
        "wrong path": citation.model_copy(update={"normalized_path": str(home / "x.json")}),
    }
    checker = CitationChecker(home)
    for name, case in wrong.items():
        together = checker.check(case)
        assert together == validate_citation(case, home=home), name
        assert together.valid is (name == "good"), name
    assert checker.check(citation, result.text).valid
    assert checker.check(citation, "something else").errors == ["text is not the cited text"]


def test_the_excerpt_is_still_the_exact_text_of_the_file(home: Path) -> None:
    result = search_documents("Training was free", home=home)[0]
    document = NormalizedDocument.model_validate_json(
        Path(result.citation.normalized_path).read_text(encoding="utf-8")
    )
    expected = document.segments[result.citation.segment_index].text
    assert read_source_excerpt(result.citation, home=home) == result.text == expected
