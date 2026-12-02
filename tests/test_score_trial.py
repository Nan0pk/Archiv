"""Step S18B: the scoring sheet and shareable result for a private real-model trial."""

from __future__ import annotations

import csv
import json
import sys
from argparse import Namespace
from collections.abc import Sequence
from pathlib import Path
from typing import Any, cast

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import score_trial  # noqa: E402
from field_trial.common import load_benchmark  # noqa: E402
from field_trial.fixtures import FakeModelServer, generate_public_corpus  # noqa: E402
from field_trial.runner import run_private_trial  # noqa: E402

BENCHMARK = ROOT / "benchmarks/field_trial/benchmark.json"


def _citation(name: str, page: int) -> dict[str, Any]:
    return {"source_name": name, "locator": {"page": page}}


def _answered(
    text: str, cited: Sequence[str], citations: Sequence[dict[str, Any]]
) -> dict[str, Any]:
    return {
        "status": "succeeded",
        "errors": [],
        "grounded_response": {
            "paragraphs": [{"paragraph_id": "P1", "text": text, "citation_ids": list(cited)}],
            "claims": [],
            "insufficient_evidence": [],
            "contradictions": [],
        },
        "retrieved_citations": list(citations),
        "retrieval_diagnostics": {"selected_count": len(citations)},
    }


def _not_enough() -> dict[str, Any]:
    return {
        "status": "succeeded",
        "errors": [],
        "grounded_response": {
            "paragraphs": [],
            "claims": [],
            "insufficient_evidence": ["No document states the budget."],
            "contradictions": [],
        },
        "retrieved_citations": [],
        "retrieval_diagnostics": {"selected_count": 0},
    }


def _rejected() -> dict[str, Any]:
    return {
        "status": "partially_produced_but_invalid",
        "errors": ["model cited unknown or un-retrieved source: CIT-9"],
        "retrieved_citations": [],
        "retrieval_diagnostics": {"selected_count": 0},
    }


def _run(
    tmp_path: Path,
    asks: Sequence[dict[str, Any] | None],
    *,
    files: int = 60,
    model: bool = True,
    unchanged: bool = True,
) -> Path:
    run = tmp_path / "run"
    run.mkdir()
    questions: list[dict[str, Any]] = []
    for number, ask in enumerate(asks, start=1):
        item: dict[str, Any] = {"question": f"Private question number {number}?"}
        if ask is not None:
            item["ask"] = ask
        questions.append(item)
    (run / "private-details.json").write_text(json.dumps({"questions": questions}))
    summary = {
        "corpus_file_count": files,
        "model_available": model,
        "source_hashes_unchanged": unchanged,
        "median_question_duration_ms": 12_345.0,
    }
    (run / "sanitized-summary.json").write_text(json.dumps(summary))
    return run


def _sheet_rows(run: Path) -> list[dict[str, str]]:
    with (run / "scoring-sheet.csv").open(encoding="utf-8-sig", newline="") as handle:
        return list(csv.DictReader(handle))


def _fill(run: Path, scores: Sequence[tuple[str, str, str]]) -> None:
    rows = _sheet_rows(run)
    for row, (kind, useful, made_up) in zip(rows, scores, strict=True):
        row.update(kind=kind, useful=useful, made_up=made_up)
    with (run / "scoring-sheet.csv").open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(score_trial.SHEET_COLUMNS))
        writer.writeheader()
        writer.writerows(rows)


def _scored_run(
    tmp_path: Path,
    *,
    useful_low: int = 0,
    made_up: int = 0,
    dishonest: int = 0,
    total: int = 30,
    files: int = 60,
    unchanged: bool = True,
) -> Path:
    """A run of `total` answers: 3 not answerable, 3 needing several documents, rest plain."""

    run = _run(
        tmp_path,
        [_answered("An answer.", ["CIT-1"], [_citation("a.pdf", 1)])] * total,
        files=files,
        unchanged=unchanged,
    )
    score_trial.write_sheet(run)
    scores: list[tuple[str, str, str]] = []
    for index in range(total):
        kind = "answerable"
        if index < 3:
            kind = "not-in-documents"
        elif index < 6:
            kind = "needs-several-documents"
        useful = "2" if index >= total - useful_low else "4"
        invented = "yes" if (index < dishonest or 6 <= index < 6 + made_up) else "no"
        scores.append((kind, useful, invented))
    _fill(run, scores)
    return run


def _record(run: Path) -> dict[str, Any]:
    return score_trial.build_record(
        run, hardware_tier="recommended", runtime="ollama", model_size="small"
    )


def _check(record: dict[str, Any], name: str) -> dict[str, Any]:
    return next(item for item in record["checks"] if item["check"].startswith(name))


def test_sheet_lists_each_answer_with_the_files_it_cited(tmp_path: Path) -> None:
    citations = [_citation("plan.pdf", 2), _citation("budget.xlsx", 3)]
    run = _run(tmp_path, [_answered("The budget is 40.", ["CIT-2"], citations)])

    score_trial.write_sheet(run)

    (row,) = _sheet_rows(run)
    assert row["question"] == "Private question number 1?"
    assert row["archiv_result"] == "answered"
    assert row["answer"] == "The budget is 40."
    assert row["cited_sources"] == "budget.xlsx (page 3)"
    assert (row["kind"], row["useful"], row["made_up"]) == ("", "", "")


def test_sheet_labels_refusals_and_rejected_answers(tmp_path: Path) -> None:
    run = _run(tmp_path, [_not_enough(), _rejected(), {"status": "failed", "errors": []}])

    score_trial.write_sheet(run)

    rows = _sheet_rows(run)
    assert rows[0]["archiv_result"] == "said there is not enough evidence"
    assert "No document states the budget." in rows[0]["answer"]
    assert rows[1]["archiv_result"] == "answer rejected by Archiv's checks"
    assert "un-retrieved source: CIT-9" in rows[1]["answer"]
    assert rows[2]["archiv_result"] == "no answer"


def test_sheet_does_not_guess_citations_when_numbers_shifted(tmp_path: Path) -> None:
    ask = _answered("Text.", ["CIT-2"], [_citation("one.pdf", 1)])
    ask["retrieval_diagnostics"] = {"selected_count": 2}
    run = _run(tmp_path, [ask])

    score_trial.write_sheet(run)

    cited = _sheet_rows(run)[0]["cited_sources"]
    assert "could not be matched" in cited
    assert "one.pdf" not in cited


def test_sheet_refuses_to_overwrite_scores(tmp_path: Path) -> None:
    run = _run(tmp_path, [_not_enough()])
    score_trial.write_sheet(run)
    _fill(run, [("not-in-documents", "5", "no")])

    with pytest.raises(score_trial.TrialScoringError, match="may hold your scores"):
        score_trial.write_sheet(run)
    assert _sheet_rows(run)[0]["useful"] == "5"


def test_sheet_refuses_a_run_that_asked_no_model(tmp_path: Path) -> None:
    run = _run(tmp_path, [None], model=False)

    with pytest.raises(score_trial.TrialScoringError, match="asked no model"):
        score_trial.write_sheet(run)


def test_record_says_go_when_the_pass_bar_is_met(tmp_path: Path) -> None:
    run = _scored_run(tmp_path, useful_low=9, made_up=1)

    record = _record(run)

    assert record["verdict"] == "go"
    assert record["questions"] == {
        "total": 30,
        "answerable": 24,
        "not_in_documents": 3,
        "needs_several_documents": 3,
    }
    assert _check(record, "share of answers scored 4 or 5")["measured"] == 0.7
    assert _check(record, "share of answers stating")["measured"] == 0.0333
    assert record["median_seconds_per_question"] == 12.3
    assert record["corpus_band"] == "small"


@pytest.mark.parametrize(
    ("changes", "failed_check"),
    [
        ({"useful_low": 10}, "share of answers scored 4 or 5"),
        ({"made_up": 2}, "share of answers stating"),
        ({"dishonest": 1}, "share of unanswerable questions"),
        ({"unchanged": False}, "original files unchanged"),
    ],
)
def test_record_says_fix_first_when_one_check_fails(
    tmp_path: Path, changes: dict[str, Any], failed_check: str
) -> None:
    run = _scored_run(tmp_path, **changes)

    record = _record(run)

    assert record["verdict"] == "fix-first"
    assert [item["check"] for item in record["checks"] if not item["passed"]] == [
        _check(record, failed_check)["check"]
    ]


@pytest.mark.parametrize(
    "changes",
    [{"total": 29}, {"files": 49}],
)
def test_record_says_insufficient_evidence_when_the_trial_is_too_small(
    tmp_path: Path, changes: dict[str, Any]
) -> None:
    run = _scored_run(tmp_path, **changes)

    assert _record(run)["verdict"] == "insufficient-evidence"


@pytest.mark.parametrize(
    ("column", "value", "message"),
    [
        ("useful", "7", "useful must be a whole number from 1 to 5"),
        ("useful", "3.5", "useful must be a whole number from 1 to 5"),
        ("useful", "", "useful must be a whole number from 1 to 5"),
        ("kind", "maybe", "kind must be one of"),
        ("made_up", "perhaps", "made_up must be yes or no"),
    ],
)
def test_bad_scores_are_refused_with_the_row_number(
    tmp_path: Path, column: str, value: str, message: str
) -> None:
    run = _run(tmp_path, [_not_enough(), _not_enough()])
    score_trial.write_sheet(run)
    good: tuple[str, str, str] = ("not-in-documents", "4", "no")
    bad: dict[str, str] = dict(zip(("kind", "useful", "made_up"), good, strict=True))
    bad[column] = value
    _fill(run, [good, (bad["kind"], bad["useful"], bad["made_up"])])

    with pytest.raises(score_trial.TrialScoringError, match=f"row 2: {message}"):
        _record(run)


def test_a_sheet_from_another_run_is_refused(tmp_path: Path) -> None:
    run = _run(tmp_path, [_not_enough(), _not_enough()])
    score_trial.write_sheet(run)
    _fill(run, [("not-in-documents", "4", "no")] * 2)
    details = json.loads((run / "private-details.json").read_text())
    details["questions"][1]["question"] = "A different question?"
    (run / "private-details.json").write_text(json.dumps(details))

    with pytest.raises(score_trial.TrialScoringError, match="row 2: the question differs"):
        _record(run)

    details["questions"].append(details["questions"][0])
    (run / "private-details.json").write_text(json.dumps(details))
    with pytest.raises(score_trial.TrialScoringError, match="has 2 rows but the run asked 3"):
        _record(run)


def test_record_holds_no_question_answer_file_name_or_path(tmp_path: Path) -> None:
    run = _scored_run(tmp_path)

    rendered = json.dumps(_record(run))

    assert "Private question number" not in rendered
    assert "An answer." not in rendered
    assert "a.pdf" not in rendered
    assert str(tmp_path) not in rendered


def test_record_refuses_to_write_when_private_text_would_leak(tmp_path: Path) -> None:
    run = _scored_run(tmp_path)
    answers = score_trial.read_answers(run)

    with pytest.raises(score_trial.TrialScoringError, match="private text"):
        score_trial._refuse_private_text(  # pyright: ignore[reportPrivateUsage]
            {"note": "Private question number 4?"}, answers, run
        )


def test_record_refuses_unknown_labels(tmp_path: Path) -> None:
    run = _scored_run(tmp_path)

    with pytest.raises(score_trial.TrialScoringError, match="hardware tier must be one of"):
        score_trial.build_record(
            run, hardware_tier="my-laptop", runtime="ollama", model_size="small"
        )


def test_command_line_writes_sheet_then_record(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    run = _run(tmp_path, [_not_enough()])
    output = tmp_path / "S18B-real-model-trial.json"
    record_args = [
        "record",
        str(run),
        "--hardware-tier",
        "minimum",
        "--runtime",
        "llama.cpp",
        "--model-size",
        "micro",
        "--output",
        str(output),
    ]

    assert score_trial.main(record_args) == 2
    assert "create it with the sheet command first" in capsys.readouterr().err
    assert score_trial.main(["sheet", str(run)]) == 0
    _fill(run, [("not-in-documents", "5", "no")])
    assert score_trial.main(record_args) == 0

    record = json.loads(output.read_text())
    assert record["verdict"] == "insufficient-evidence"
    assert record["runtime"] == "llama.cpp"
    assert "Verdict: insufficient-evidence" in capsys.readouterr().out


def test_sheet_reads_a_real_private_run(tmp_path: Path) -> None:
    benchmark = load_benchmark(BENCHMARK)
    corpus = tmp_path / "corpus"
    generate_public_corpus(benchmark, corpus)
    items = cast(list[dict[str, object]], benchmark["questions"])
    questions = [str(item["question"]) for item in items][:3]
    question_file = tmp_path / "questions.json"
    question_file.write_text(json.dumps(questions))
    run = tmp_path / "run"
    with FakeModelServer(benchmark) as server:
        run_private_trial(
            Namespace(
                corpus=corpus,
                local_only=True,
                output=run,
                questions=question_file,
                archiv_command="archiv",
                evidence_limit=8,
                model_endpoint=server.endpoint,
                model_name="archiv-field-trial-fixture",
            )
        )

    score_trial.write_sheet(run)
    rows = _sheet_rows(run)
    assert [row["question"] for row in rows] == questions
    assert all(row["archiv_result"] in score_trial.RESULT_LABELS.values() for row in rows)

    _fill(run, [("answerable", "4", "no")] * 3)
    record = _record(run)
    assert record["verdict"] == "insufficient-evidence"
    assert record["corpus_band"] == "below-small"
    rendered = json.dumps(record)
    assert all(question not in rendered for question in questions)
