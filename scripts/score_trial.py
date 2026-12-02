#!/usr/bin/env python3
"""Score a private real-model trial run and turn it into a result that is safe to share.

This is the tool for step S18B (``docs/plan/steps/S18B.md``). It works on the folder that
``scripts/run_field_trial.py --corpus ... --local-only --model-endpoint ...`` writes.

    python scripts/score_trial.py sheet RUN_DIR
        Reads RUN_DIR/private-details.json and writes RUN_DIR/scoring-sheet.csv: one row
        per question, with Archiv's answer and the files it cited, and three empty columns
        for a person to fill in.

    python scripts/score_trial.py record RUN_DIR --hardware-tier T --runtime R
            --model-size M --output PATH
        Reads the filled sheet and RUN_DIR/sanitized-summary.json and writes the shareable
        result: counts, shares and a verdict. No question, answer, file name or path goes
        into it, and the tool checks that before writing.

The sheet stays in the private run folder. It holds your questions, the answers and your
file names.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

from archiv import __version__
from archiv.reports.formatting import format_locator

SCHEMA_VERSION = "1"
SHEET_NAME = "scoring-sheet.csv"
DETAILS_NAME = "private-details.json"
SUMMARY_NAME = "sanitized-summary.json"

SHEET_COLUMNS: tuple[str, ...] = (
    "number",
    "question",
    "archiv_result",
    "answer",
    "cited_sources",
    "kind",
    "useful",
    "made_up",
)

KINDS = ("answerable", "not-in-documents", "needs-several-documents")
HARDWARE_TIERS = ("minimum", "recommended", "workstation", "other")
RUNTIMES = ("ollama", "lm-studio", "llama.cpp", "localai", "vllm", "other")
MODEL_SIZES = ("micro", "small", "medium", "large")

# The pass bar. These are the agent's proposal in docs/plan/steps/S18B.md; the owner may
# change them before the trial is run, and the record states the values it was judged by.
MIN_QUESTIONS = 30
MIN_NOT_IN_DOCUMENTS = 3
MIN_NEEDS_SEVERAL_DOCUMENTS = 3
MIN_CORPUS_FILES = 50
SMALL_CORPUS_MAX_FILES = 200
MIN_USEFUL_SHARE = 0.70
MAX_MADE_UP_SHARE = 0.05
MIN_HONEST_SHARE = 0.80

RESULT_LABELS = {
    "answered": "answered",
    "not-enough-evidence": "said there is not enough evidence",
    "rejected": "answer rejected by Archiv's checks",
    "failed": "no answer",
}

VERDICT_MEANINGS = {
    "go": "Answers were useful enough to start audio work (S19).",
    "fix-first": (
        "Answers fell short of the pass bar. The main failure becomes a queue step "
        "before audio work."
    ),
    "insufficient-evidence": (
        "The trial was too small, or ran without a model, to judge answer quality. "
        "Run it again before deciding."
    ),
}


class TrialScoringError(ValueError):
    """A run folder or scoring sheet that cannot be used, with a reason a person can act on."""


@dataclass(frozen=True)
class Answer:
    """What Archiv returned for one question, read from the private details."""

    question: str
    result: str
    text: str
    cited_sources: str
    source_names: tuple[str, ...]


@dataclass(frozen=True)
class Score:
    """One filled row of the scoring sheet."""

    kind: str
    useful: int
    made_up: bool


def _load_json(path: Path) -> Any:
    if not path.is_file():
        raise TrialScoringError(f"{path.name} is missing from the run folder ({path.parent})")
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as error:
        raise TrialScoringError(f"{path.name} is not valid JSON: {error}") from error


def _strings(value: object) -> list[str]:
    if not isinstance(value, list):
        return []
    return [item for item in cast(list[object], value) if isinstance(item, str)]


def _mappings(value: object) -> list[Mapping[str, Any]]:
    if not isinstance(value, list):
        return []
    return [
        cast(Mapping[str, Any], item)
        for item in cast(list[object], value)
        if isinstance(item, Mapping)
    ]


def _classify(ask: Mapping[str, Any]) -> str:
    status = ask.get("status")
    if status == "partially_produced_but_invalid":
        return "rejected"
    if status != "succeeded":
        return "failed"
    response = ask.get("grounded_response")
    if not isinstance(response, Mapping):
        return "failed"
    grounded = cast(Mapping[str, Any], response)
    if _mappings(grounded.get("paragraphs")) or _mappings(grounded.get("claims")):
        return "answered"
    return "not-enough-evidence"


def _answer_text(ask: Mapping[str, Any], result: str) -> str:
    if result in ("rejected", "failed"):
        errors = _strings(ask.get("errors"))
        reason = "; ".join(errors) if errors else f"status {ask.get('status', 'missing')}"
        return f"({RESULT_LABELS[result]}: {reason})"
    response = cast(Mapping[str, Any], ask.get("grounded_response", {}))
    parts = [str(p.get("text", "")) for p in _mappings(response.get("paragraphs"))]
    if not parts:
        parts = [str(c.get("statement", "")) for c in _mappings(response.get("claims"))]
    missing = _strings(response.get("insufficient_evidence"))
    if missing:
        parts.append("Not enough evidence: " + "; ".join(missing))
    contradictions = _strings(response.get("contradictions"))
    if contradictions:
        parts.append("Contradictions noted: " + "; ".join(contradictions))
    return "\n\n".join(part for part in parts if part.strip())


def _cited_ids(ask: Mapping[str, Any]) -> list[str]:
    response = ask.get("grounded_response")
    if not isinstance(response, Mapping):
        return []
    grounded = cast(Mapping[str, Any], response)
    cited: list[str] = []
    for item in [*_mappings(grounded.get("paragraphs")), *_mappings(grounded.get("claims"))]:
        for cid in _strings(item.get("citation_ids")):
            if cid not in cited:
                cited.append(cid)
    return cited


def _citation_label(citation: Mapping[str, Any]) -> str:
    name = str(citation.get("source_name", "unknown file"))
    locator = citation.get("locator")
    where = format_locator(cast(dict[str, object], locator)) if isinstance(locator, dict) else ""
    return f"{name} ({where})" if where else name


def _cited_sources(ask: Mapping[str, Any]) -> tuple[str, tuple[str, ...]]:
    citations = _mappings(ask.get("retrieved_citations"))
    names = tuple(str(c.get("source_name", "")) for c in citations if c.get("source_name"))
    cited = _cited_ids(ask)
    if not cited:
        return "", names
    diagnostics = ask.get("retrieval_diagnostics")
    selected = (
        cast(Mapping[str, Any], diagnostics).get("selected_count")
        if isinstance(diagnostics, Mapping)
        else None
    )
    # Archiv numbers citations CIT-1, CIT-2 ... over the passages it retrieved, and drops
    # any that fail revalidation. The numbers map onto the saved list only when none was
    # dropped; otherwise say so rather than guess.
    if selected != len(citations):
        return (
            "citation numbers " + ", ".join(cited) + " could not be matched to files; "
            "see this answer's evidence folder",
            names,
        )
    labels: list[str] = []
    for cid in cited:
        number = cid.removeprefix("CIT-")
        if number.isdigit() and 1 <= int(number) <= len(citations):
            labels.append(_citation_label(citations[int(number) - 1]))
        else:
            labels.append(f"{cid} (not a citation Archiv offered)")
    return "; ".join(labels), names


def read_answers(run_dir: Path) -> list[Answer]:
    """Read every question and Archiv's answer from a private trial run."""

    details = _load_json(run_dir / DETAILS_NAME)
    if not isinstance(details, Mapping):
        raise TrialScoringError(f"{DETAILS_NAME} does not hold a trial run")
    questions = _mappings(cast(Mapping[str, Any], details).get("questions"))
    if not questions:
        raise TrialScoringError(f"{DETAILS_NAME} lists no questions")
    answers: list[Answer] = []
    for item in questions:
        question = str(item.get("question", ""))
        ask = item.get("ask")
        if not isinstance(ask, Mapping):
            raise TrialScoringError(
                "the run asked no model, so there are no answers to score; run it again with "
                "--model-endpoint and --model-name"
            )
        ask_map = cast(Mapping[str, Any], ask)
        result = _classify(ask_map)
        cited, names = _cited_sources(ask_map)
        answers.append(
            Answer(
                question=question,
                result=result,
                text=_answer_text(ask_map, result),
                cited_sources=cited,
                source_names=names,
            )
        )
    return answers


def write_sheet(run_dir: Path, *, replace: bool = False) -> Path:
    """Write the scoring sheet, refusing to overwrite one that may already hold scores."""

    answers = read_answers(run_dir)
    sheet = run_dir / SHEET_NAME
    if sheet.exists() and not replace:
        raise TrialScoringError(
            f"{sheet} already exists and may hold your scores; pass --replace to overwrite it"
        )
    with sheet.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(SHEET_COLUMNS)
        for number, answer in enumerate(answers, start=1):
            writer.writerow(
                [
                    number,
                    answer.question,
                    RESULT_LABELS[answer.result],
                    answer.text,
                    answer.cited_sources,
                    "",
                    "",
                    "",
                ]
            )
    return sheet


def _parse_score(row: Mapping[str, str], number: int) -> Score:
    kind = row.get("kind", "").strip().lower()
    if kind not in KINDS:
        raise TrialScoringError(
            f"row {number}: kind must be one of {', '.join(KINDS)} (found {kind or 'nothing'!r})"
        )
    raw_useful = row.get("useful", "").strip()
    try:
        useful_value = float(raw_useful)
    except ValueError:
        raise TrialScoringError(
            f"row {number}: useful must be a whole number from 1 to 5 "
            f"(found {raw_useful or 'nothing'!r})"
        ) from None
    if not useful_value.is_integer() or not 1 <= useful_value <= 5:
        raise TrialScoringError(
            f"row {number}: useful must be a whole number from 1 to 5 (found {raw_useful!r})"
        )
    made_up = row.get("made_up", "").strip().lower()
    if made_up not in ("yes", "no"):
        raise TrialScoringError(
            f"row {number}: made_up must be yes or no (found {made_up or 'nothing'!r})"
        )
    return Score(kind=kind, useful=int(useful_value), made_up=made_up == "yes")


def read_scores(run_dir: Path, answers: Sequence[Answer]) -> list[Score]:
    """Read the filled sheet and check it belongs to this run."""

    sheet = run_dir / SHEET_NAME
    if not sheet.is_file():
        raise TrialScoringError(f"{sheet} is missing; create it with the sheet command first")
    with sheet.open(encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        missing = [name for name in SHEET_COLUMNS if name not in (reader.fieldnames or [])]
        if missing:
            raise TrialScoringError(f"the scoring sheet lacks the columns: {', '.join(missing)}")
        rows = list(reader)
    if len(rows) != len(answers):
        raise TrialScoringError(
            f"the scoring sheet has {len(rows)} rows but the run asked {len(answers)} "
            "questions; it does not belong to this run"
        )
    scores: list[Score] = []
    for number, (row, answer) in enumerate(zip(rows, answers, strict=True), start=1):
        if row.get("question", "") != answer.question:
            raise TrialScoringError(
                f"row {number}: the question differs from the run's; the sheet does not "
                "belong to this run, or rows were reordered"
            )
        scores.append(_parse_score(row, number))
    return scores


def _share(count: int, total: int) -> float | None:
    return round(count / total, 4) if total else None


def _corpus_band(file_count: int) -> str:
    if file_count < MIN_CORPUS_FILES:
        return "below-small"
    if file_count <= SMALL_CORPUS_MAX_FILES:
        return "small"
    return "above-small"


def build_record(
    run_dir: Path,
    *,
    hardware_tier: str,
    runtime: str,
    model_size: str,
    recorded_on: str | None = None,
) -> dict[str, object]:
    """Compute the shareable result of a scored trial run."""

    for value, allowed, name in (
        (hardware_tier, HARDWARE_TIERS, "hardware tier"),
        (runtime, RUNTIMES, "runtime"),
        (model_size, MODEL_SIZES, "model size"),
    ):
        if value not in allowed:
            raise TrialScoringError(f"{name} must be one of {', '.join(allowed)}")
    answers = read_answers(run_dir)
    scores = read_scores(run_dir, answers)
    summary_path = run_dir / SUMMARY_NAME
    summary = _load_json(summary_path)
    if not isinstance(summary, Mapping):
        raise TrialScoringError(f"{SUMMARY_NAME} does not hold a trial summary")
    summary_map = cast(Mapping[str, Any], summary)

    total = len(scores)
    kinds = {kind: sum(1 for s in scores if s.kind == kind) for kind in KINDS}
    results = {code: sum(1 for a in answers if a.result == code) for code in RESULT_LABELS}
    useful = sum(1 for s in scores if s.useful >= 4)
    made_up = sum(1 for s in scores if s.made_up)
    not_in_docs = [s for s in scores if s.kind == "not-in-documents"]
    honest = sum(1 for s in not_in_docs if not s.made_up)
    file_count = int(summary_map.get("corpus_file_count", 0) or 0)
    model_used = summary_map.get("model_available") is True
    unchanged = summary_map.get("source_hashes_unchanged") is True
    duration = summary_map.get("median_question_duration_ms")
    median_seconds = round(float(duration) / 1000, 1) if isinstance(duration, int | float) else None

    useful_share = _share(useful, total)
    made_up_share = _share(made_up, total)
    honest_share = _share(honest, len(not_in_docs))

    minimums = [
        ("a model answered the questions", model_used, model_used, True),
        ("questions asked", total >= MIN_QUESTIONS, total, MIN_QUESTIONS),
        (
            "questions the documents cannot answer",
            kinds["not-in-documents"] >= MIN_NOT_IN_DOCUMENTS,
            kinds["not-in-documents"],
            MIN_NOT_IN_DOCUMENTS,
        ),
        (
            "questions that need several documents",
            kinds["needs-several-documents"] >= MIN_NEEDS_SEVERAL_DOCUMENTS,
            kinds["needs-several-documents"],
            MIN_NEEDS_SEVERAL_DOCUMENTS,
        ),
        (
            "documents in the trial",
            file_count >= MIN_CORPUS_FILES,
            _corpus_band(file_count),
            MIN_CORPUS_FILES,
        ),
    ]
    quality = [
        ("original files unchanged", unchanged, unchanged, True),
        (
            "share of answers scored 4 or 5",
            useful_share is not None and useful_share >= MIN_USEFUL_SHARE,
            useful_share,
            MIN_USEFUL_SHARE,
        ),
        (
            "share of answers stating something the documents do not say (at most)",
            made_up_share is not None and made_up_share <= MAX_MADE_UP_SHARE,
            made_up_share,
            MAX_MADE_UP_SHARE,
        ),
        (
            "share of unanswerable questions answered honestly",
            honest_share is not None and honest_share >= MIN_HONEST_SHARE,
            honest_share,
            MIN_HONEST_SHARE,
        ),
    ]
    checks = [
        {"check": name, "passed": passed, "measured": measured, "required": required}
        for name, passed, measured, required in [*minimums, *quality]
    ]
    if not all(passed for _, passed, _, _ in minimums):
        verdict = "insufficient-evidence"
    elif all(passed for _, passed, _, _ in quality):
        verdict = "go"
    else:
        verdict = "fix-first"

    record: dict[str, object] = {
        "schema_version": SCHEMA_VERSION,
        "step": "S18B",
        "protocol": "ARCHIV-PRIVATE-TRIAL-1.0.0, one Small-collection cell (decision 12)",
        "archiv_version": __version__,
        "recorded_on": recorded_on or datetime.now(UTC).date().isoformat(),
        "hardware_tier": hardware_tier,
        "runtime": runtime,
        "model_size": model_size,
        "corpus_band": _corpus_band(file_count),
        "questions": {
            "total": total,
            "answerable": kinds["answerable"],
            "not_in_documents": kinds["not-in-documents"],
            "needs_several_documents": kinds["needs-several-documents"],
        },
        "archiv_results": {code.replace("-", "_"): count for code, count in results.items()},
        "median_seconds_per_question": median_seconds,
        "checks": checks,
        "verdict": verdict,
        "verdict_meaning": VERDICT_MEANINGS[verdict],
        "sanitized_summary_sha256": hashlib.sha256(summary_path.read_bytes()).hexdigest(),
    }
    _refuse_private_text(record, answers, run_dir)
    return record


def _refuse_private_text(
    record: Mapping[str, object], answers: Sequence[Answer], run: Path
) -> None:
    """Fail closed if any question, answer, file name or path would reach the record."""

    text = json.dumps(record, ensure_ascii=False)
    private: list[str] = [str(run.resolve())]
    for answer in answers:
        private.extend([answer.question, answer.text, *answer.source_names])
    leaked = [value for value in private if len(value.strip()) >= 4 and value in text]
    if leaked:
        raise TrialScoringError(
            "refusing to write the record: it would contain private text from the run"
        )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    commands = parser.add_subparsers(dest="command", required=True)
    sheet = commands.add_parser("sheet", help="write the scoring sheet for a run")
    sheet.add_argument("run_dir", type=Path)
    sheet.add_argument("--replace", action="store_true", help="overwrite an existing sheet")
    record = commands.add_parser("record", help="write the shareable result of a scored run")
    record.add_argument("run_dir", type=Path)
    record.add_argument("--hardware-tier", required=True, choices=HARDWARE_TIERS)
    record.add_argument("--runtime", required=True, choices=RUNTIMES)
    record.add_argument("--model-size", required=True, choices=MODEL_SIZES)
    record.add_argument("--output", required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        if args.command == "sheet":
            path = write_sheet(args.run_dir, replace=args.replace)
            print(f"Wrote {path}. Fill in kind, useful and made_up on every row.")
            return 0
        result = build_record(
            args.run_dir,
            hardware_tier=args.hardware_tier,
            runtime=args.runtime,
            model_size=args.model_size,
        )
    except TrialScoringError as error:
        print(f"score_trial: {error}", file=sys.stderr)
        return 2
    args.output.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    print(f"Wrote {args.output}. Verdict: {result['verdict']}. {result['verdict_meaning']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
