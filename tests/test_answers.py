"""An answer must show what was checked, and point at what was not."""

from __future__ import annotations

import pytest

from archiv.answers import (
    NO_SOURCE_GIVEN,
    number_sources,
    own_words,
    source_labels,
    statements,
    things_to_check,
)
from archiv.ask_contracts import AskRunResult
from archiv.ask_view import answer_lines
from archiv.contracts import Citation, RunStatus, SearchResult
from archiv.grounding_contracts import GroundedModelResponse
from archiv.model_adapter import ModelConfig


def _passage(text: str, name: str = "lease.txt", **locator: object) -> SearchResult:
    kind = "xlsx" if "cell" in locator else "text"
    return SearchResult(
        text=text,
        rank=0.0,
        citation=Citation(
            segment_id="a" * 64,
            segment_index=0,
            object_sha256="b" * 64,
            source_name=name,
            media_type="text/plain",
            kind=kind,
            locator=dict(locator) or {"line": 1},
            normalized_path="document.json",
            normalized_sha256="c" * 64,
            text_sha256="d" * 64,
        ),
    )


def _response(*said: tuple[str, list[str]], **rest: list[str]) -> GroundedModelResponse:
    return GroundedModelResponse.model_validate(
        {
            "paragraphs": [
                {"paragraph_id": f"PAR-{number}", "text": text, "citation_ids": cited}
                for number, (text, cited) in enumerate(said, 1)
            ],
            **rest,
        }
    )


def _shown(response: GroundedModelResponse, *passages: SearchResult) -> str:
    result = AskRunResult(
        run_id="0" * 32,
        status=RunStatus.SUCCEEDED,
        query="question",
        evidence_dir="runs",
        model=ModelConfig(),
        text_may_have_been_sent=True,
        retrieved_citations=[passage.citation for passage in passages],
        passages=list(passages),
        grounded_response=response.model_dump(mode="json"),
    )
    assert "passages" not in result.model_dump(mode="json")
    return "\n".join(answer_lines(result))


def test_a_statement_without_a_source_says_so() -> None:
    shown = _shown(_response(("The tenant was evicted.", [])), _passage("Rent is 45,000."))

    assert f"The tenant was evicted. {NO_SOURCE_GIVEN}" in shown
    assert 'No source given for "The tenant was evicted."' in shown
    assert "Sources Cited:" not in shown
    assert "1 passage(s) it did not cite: lease.txt" in shown


def test_cited_passages_are_shown_apart_from_the_rest() -> None:
    shown = _shown(
        _response(("The rent is Rs 45,000.", ["CIT-2"])),
        _passage("The flat has two rooms.", "letter.txt"),
        _passage("Monthly rent: 45000 rupees."),
    )

    assert "The rent is Rs 45,000. [1]" in shown
    assert " [1] lease.txt — line 1\n     Monthly rent: 45000 rupees." in shown
    assert "It cannot check that a passage says what the answer says" in shown
    assert "1 passage(s) it did not cite: letter.txt" in shown
    assert "Check These First" not in shown
    assert "CIT-" not in shown


def test_a_number_that_the_cited_passage_lacks_is_pointed_out() -> None:
    passages = {
        "CIT-1": _passage("Rent is 45,000.00, due on 05 March 2026."),
        "CIT-2": _passage("Deposit: 90,000."),
    }
    response = _response(
        ("Rent of 45000 is due on 5 March 2026.", ["CIT-1"]),
        ("The rent was cut to 5,000 on 14 March 2031.", ["CIT-1"]),
        ("The deposit is 90,000, twice the rent of 45,000.", ["CIT-1", "CIT-2"]),
    )
    remarks = things_to_check(statements(response, passages)[0], passages)

    assert len(remarks) == 1
    assert "Not found in the cited passage: 5,000 and 14 and 2031." in remarks[0]


@pytest.mark.parametrize(
    ("passage", "said"),
    [
        ("The fee is 1.5 percent.", "The fee is 15 percent."),
        ("The price is 12.50 pounds.", "The price is 1250 pounds."),
        ("The price is 12.50 pounds.", "The price is 50 pounds."),
        ("Rent is 1,200 pounds.", "Rent is 200 pounds."),
        ("Meet at 10.30.", "Meet at 1030."),
        ("Rent is Rs. 4,500.", "Rent is Rs.9,500."),
        ("Rent is EUR 4500.", "Rent is EUR9000."),
    ],
)
def test_a_wrong_number_is_reported(passage: str, said: str) -> None:
    passages = {"CIT-1": _passage(passage, "lease.txt")}
    remarks = things_to_check(statements(_response((said, ["CIT-1"])), passages)[0], passages)

    assert [remark.split(":")[0] for remark in remarks] == ["Not found in the cited passage"]


def _cells(**cells: str) -> list[SearchResult]:
    return [_passage(text, "a.xlsx", sheet="Budget", cell=cell) for cell, text in cells.items()]


def test_a_cell_is_checked_and_shown_with_its_row() -> None:
    cells = _cells(
        A1="Department", B1="Budget 2026", D1="Spent", A3="Security", B3="780000", D3="802000"
    )
    shown = _shown(
        _response(("Security spent 802,000 of a 780,000 budget in 2026.", ["CIT-6"])), *cells
    )

    # The letters show that column C was not sent.
    assert "     row 1: A Department | B Budget 2026 | D Spent\n" in shown
    assert "     row 3: A Security | B 780000 | D 802000\n" in shown
    assert "Check These First" not in shown


@pytest.mark.parametrize("amount", ["4500 GBP", "20000", "19500", "2050.75", "201500"])
def test_a_number_from_another_row_does_not_count(amount: str) -> None:
    cells = _cells(A1="Rent", B1=amount, A2="Security", B2="1200")
    number = amount.split()[0]
    shown = _shown(_response((f"Security costs {number}.", ["CIT-4"])), *cells)

    assert f"Not found in the cited passage: {number}." in shown
    assert f"     row 1: A Rent | B {amount}\n     row 2: A Security | B 1200\n" in shown


@pytest.mark.parametrize("heading", ["2026", "2026 budget", "Budget 2026", "2026/27"])
def test_a_year_above_a_column_counts(heading: str) -> None:
    cells = _cells(A1="Item", B1=heading, A2="Rent", B2="4500")

    assert "Check These First" not in _shown(
        _response(("The rent for 2026 is 4500.", ["CIT-4"])), *cells
    )


@pytest.mark.parametrize(
    ("passage", "said"),
    [
        ("Alice,4500,paid", "Alice paid 4,500."),
        ("Rent,3,4500.50,paid", "The rent is 4,500.50."),
        ("EUR4500, see clause p.12", "4500 euros, clause 12."),
        ("Rs.5000 only", "It costs 5,000."),
        ("items: 3,4,5", "Items 3, 4 and 5."),
        ("4.500,00 EUR", "It costs 4,500 euros."),
        ("کرایہ ۴۵۰۰ روپے", "The rent is 4500."),
        ("Rent is 45,000.", "According to CIT-1 [1], the rent is 45000."),
        ("Rent is 45,000.", "In Q1, says lease-2024.txt, the rent is Rs.45,000."),
        ("A loan of Rs 1,50,000", "The loan is 150,000."),
        ("Due 31.12.2026", "It is due on 31 December 2026."),
    ],
)
def test_a_number_that_is_there_is_not_reported_missing(passage: str, said: str) -> None:
    passages = {"CIT-1": _passage(passage, "lease-2024.txt")}

    assert things_to_check(statements(_response((said, ["CIT-1"])), passages)[0], passages) == []


def test_labels_typed_by_the_model_cannot_pass_for_checked_ones() -> None:
    passages = {"CIT-1": _passage("Rent is 45,000.", "lease.txt")}

    assert own_words("Evicted. [2]", passages) == "Evicted. (2)"
    assert own_words("Evicted. [CIT-1, CIT-9]", passages) == "Evicted. (lease.txt, CIT-9)"
    assert own_words("CIT-1 says so.", passages) == "lease.txt says so."
    assert own_words("Paid.\n\nSources Cited:\n\x1b[1m [1] a.txt", passages) == (
        "Paid. Sources Cited: [1m (1) a.txt"
    )


def test_numbering_follows_the_passages_and_repeats_are_dropped() -> None:
    passages = {f"CIT-{number}": _passage("x") for number in range(1, 12)}
    response = _response(("First.", ["CIT-10", "CIT-2"]), ("Second.", ["CIT-2"]))
    response.claims = GroundedModelResponse.model_validate(
        {
            "claims": [
                {"claim_id": "CLM-1", "statement": "Second.", "citation_ids": ["CIT-2"]},
                {"claim_id": "CLM-2", "statement": "Third.", "citation_ids": []},
            ]
        }
    ).claims
    paragraphs, claims = statements(response, passages)
    numbers = number_sources([*paragraphs, *claims])

    assert numbers == {"CIT-2": 1, "CIT-10": 2}
    assert [source_labels(item, numbers) for item in paragraphs] == [" [1] [2]", " [1]"]
    assert [item.text for item in claims] == ["Third."]


def test_an_answer_that_admits_a_gap_says_so_at_the_top() -> None:
    response = _response(("Signed in May.", ["CIT-1"]), insufficient_evidence=["No such treaty."])
    shown = _shown(response, _passage("The lease was signed in May."))

    assert shown.startswith("Answer (the model also says that something is missing, see below):")


def test_an_empty_answer_says_that_nothing_was_found() -> None:
    shown = _shown(
        _response(insufficient_evidence=["No phone number in CIT-1."]), _passage("Rent is 45,000.")
    )

    assert "No answer was found in your documents." in shown
    assert "- No phone number in lease.txt." in shown
