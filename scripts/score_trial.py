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

    python scripts/score_trial.py check PATH
        Checks a result file. Exits 0 only when it is well formed and its verdict is "go";
        this is how the plan queue decides that S18B is complete. It needs only the
        standard library, so it runs under any Python 3.11 or later.

The sheet stays in the private run folder. It holds your questions, the answers and your
file names.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import re
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, cast

SCHEMA_VERSION = "1"
TRIAL_NAME = "S18B real-model trial (decision 12), docs/plan/steps/S18B.md"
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
# A run where most questions got no response at all is a broken setup, not a measurement.
MIN_MODEL_RESPONSE_SHARE = 0.5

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
        "before this trial, which is then run again."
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


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def original_names(run_dir: Path, corpus: object) -> dict[str, str]:
    """Map each renamed copy (``source-0001.pdf``) back to the original file's own path.

    The runner copies the corpus under neutral names so its own outputs never carry a file
    name. The scoring sheet is private, and a person cannot judge a citation to
    ``source-0007.pdf``, so the sheet matches each copy to the original with the same
    content. A copy with no match keeps its neutral name.
    """

    copies_dir = run_dir / "disposable-corpus"
    if not isinstance(corpus, str) or not copies_dir.is_dir():
        return {}
    root = Path(corpus)
    if not root.exists():
        return {}
    copies = {copy.name: copy for copy in sorted(copies_dir.iterdir()) if copy.is_file()}
    sizes = {copy.stat().st_size for copy in copies.values()}
    originals: dict[str, str] = {}
    candidates = [root] if root.is_file() else sorted(root.rglob("*"))
    for path in candidates:
        if path.is_file() and path.stat().st_size in sizes:
            shown = path.name if root.is_file() else str(path.relative_to(root))
            originals.setdefault(_sha256(path), shown)
    names: dict[str, str] = {}
    for name, copy in copies.items():
        original = originals.get(_sha256(copy))
        if original is not None:
            names[name] = original
    return names


def _citation_label(citation: Mapping[str, Any], names: Mapping[str, str]) -> str:
    from archiv.reports.formatting import format_locator

    copy_name = str(citation.get("source_name", "unknown file"))
    name = names.get(copy_name, copy_name)
    locator = citation.get("locator")
    where = format_locator(cast(dict[str, object], locator)) if isinstance(locator, dict) else ""
    return f"{name} ({where})" if where else name


def _cited_sources(
    ask: Mapping[str, Any], originals: Mapping[str, str]
) -> tuple[str, tuple[str, ...]]:
    citations = _mappings(ask.get("retrieved_citations"))
    copies = [str(c.get("source_name", "")) for c in citations if c.get("source_name")]
    names = (*copies, *(originals[name] for name in copies if name in originals))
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
            labels.append(_citation_label(citations[int(number) - 1], originals))
        else:
            labels.append(f"{cid} (not a citation Archiv offered)")
    return "; ".join(labels), names


def read_answers(run_dir: Path) -> list[Answer]:
    """Read every question and Archiv's answer from a private trial run."""

    details = _load_json(run_dir / DETAILS_NAME)
    if not isinstance(details, Mapping):
        raise TrialScoringError(f"{DETAILS_NAME} does not hold a trial run")
    details_map = cast(Mapping[str, Any], details)
    questions = _mappings(details_map.get("questions"))
    if not questions:
        raise TrialScoringError(f"{DETAILS_NAME} lists no questions")
    originals = original_names(run_dir, details_map.get("corpus_path"))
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
        cited, names = _cited_sources(ask_map, originals)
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


@dataclass(frozen=True)
class CheckRule:
    """One check in the result, and how its pass or fail follows from what it measured."""

    name: str
    role: str  # "enough-evidence" or "pass-bar"
    rule: str  # "share-at-least", "share-at-most", "count-at-least", "is-true" or "band"
    required: float | int | bool


CHECK_RULES: tuple[CheckRule, ...] = (
    CheckRule(
        "share of questions the model responded to",
        "enough-evidence",
        "share-at-least",
        MIN_MODEL_RESPONSE_SHARE,
    ),
    CheckRule("questions asked", "enough-evidence", "count-at-least", MIN_QUESTIONS),
    CheckRule(
        "questions the documents cannot answer",
        "enough-evidence",
        "count-at-least",
        MIN_NOT_IN_DOCUMENTS,
    ),
    CheckRule(
        "questions that need several documents",
        "enough-evidence",
        "count-at-least",
        MIN_NEEDS_SEVERAL_DOCUMENTS,
    ),
    CheckRule("documents in the trial", "enough-evidence", "band", MIN_CORPUS_FILES),
    CheckRule("original files unchanged", "pass-bar", "is-true", True),
    CheckRule("share of answers scored 4 or 5", "pass-bar", "share-at-least", MIN_USEFUL_SHARE),
    CheckRule(
        "share of answers stating something the documents do not say (at most)",
        "pass-bar",
        "share-at-most",
        MAX_MADE_UP_SHARE,
    ),
    CheckRule(
        "share of unanswerable questions answered honestly",
        "pass-bar",
        "share-at-least",
        MIN_HONEST_SHARE,
    ),
)
CORPUS_BANDS = ("below-small", "small", "above-small")


def _is_number(value: object) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


def _measured_is_valid(rule: CheckRule, measured: object) -> bool:
    if rule.rule == "is-true":
        return isinstance(measured, bool)
    if rule.rule == "band":
        return measured in CORPUS_BANDS
    if rule.rule == "count-at-least":
        return isinstance(measured, int) and not isinstance(measured, bool) and measured >= 0
    return measured is None or (_is_number(measured) and 0 <= cast(float, measured) <= 1)


def _passes(rule: CheckRule, measured: object) -> bool:
    if rule.rule == "is-true":
        return measured is True
    if rule.rule == "band":
        return measured in ("small", "above-small")
    if not _is_number(measured):
        return False
    value, required = float(cast(float, measured)), float(rule.required)
    return value <= required if rule.rule == "share-at-most" else value >= required


def _verdict(checks: Sequence[Mapping[str, Any]]) -> str:
    if not all(row["passed"] for row in checks if row["role"] == "enough-evidence"):
        return "insufficient-evidence"
    if all(row["passed"] for row in checks if row["role"] == "pass-bar"):
        return "go"
    return "fix-first"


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
    # Whether a model really answered is read from the answers, not from the run's settings:
    # the runner records a model as available whenever an address and name were given, even
    # if nothing was listening there.
    responded = total - results["failed"]
    response_share = _share(responded, total)
    unchanged = summary_map.get("source_hashes_unchanged") is True
    duration = summary_map.get("median_question_duration_ms")
    median_seconds = round(float(duration) / 1000, 1) if isinstance(duration, int | float) else None

    measured: dict[str, object] = {
        "share of questions the model responded to": response_share,
        "questions asked": total,
        "questions the documents cannot answer": kinds["not-in-documents"],
        "questions that need several documents": kinds["needs-several-documents"],
        "documents in the trial": _corpus_band(file_count),
        "original files unchanged": unchanged,
        "share of answers scored 4 or 5": _share(useful, total),
        "share of answers stating something the documents do not say (at most)": _share(
            made_up, total
        ),
        "share of unanswerable questions answered honestly": _share(honest, len(not_in_docs)),
    }
    checks: list[dict[str, Any]] = [
        {
            "check": rule.name,
            "role": rule.role,
            "passed": _passes(rule, measured[rule.name]),
            "measured": measured[rule.name],
            "required": rule.required,
        }
        for rule in CHECK_RULES
    ]
    verdict = _verdict(checks)

    from archiv import __version__

    record: dict[str, object] = {
        "schema_version": SCHEMA_VERSION,
        "step": "S18B",
        "trial": TRIAL_NAME,
        # Section 8 of the beta protocol forbids relabelling other results as its evidence.
        "counts_as_beta_trial_evidence": False,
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


RECORD_KEYS = frozenset(
    {
        "schema_version",
        "step",
        "trial",
        "counts_as_beta_trial_evidence",
        "archiv_version",
        "recorded_on",
        "hardware_tier",
        "runtime",
        "model_size",
        "corpus_band",
        "questions",
        "archiv_results",
        "median_seconds_per_question",
        "checks",
        "verdict",
        "verdict_meaning",
        "sanitized_summary_sha256",
    }
)


def record_problems(value: object) -> list[str]:
    """Say what is wrong with a result file, or return nothing when it is well formed."""

    if not isinstance(value, Mapping):
        return ["the result is not a JSON object"]
    record = cast(Mapping[str, Any], value)
    problems: list[str] = []
    keys = frozenset(record)
    if keys != RECORD_KEYS:
        missing, extra = sorted(RECORD_KEYS - keys), sorted(keys - RECORD_KEYS)
        if missing:
            problems.append("missing fields: " + ", ".join(missing))
        if extra:
            problems.append("fields that do not belong: " + ", ".join(extra))
    expected = {
        "schema_version": SCHEMA_VERSION,
        "step": "S18B",
        "trial": TRIAL_NAME,
        "counts_as_beta_trial_evidence": False,
    }
    for key, wanted in expected.items():
        if key in record and record[key] != wanted:
            problems.append(f"{key} must be {wanted!r}")
    for key, allowed in (
        ("hardware_tier", HARDWARE_TIERS),
        ("runtime", RUNTIMES),
        ("model_size", MODEL_SIZES),
    ):
        if key in record and record[key] not in allowed:
            problems.append(f"{key} must be one of {', '.join(allowed)}")
    if record.get("corpus_band") not in CORPUS_BANDS:
        problems.append(f"corpus_band must be one of {', '.join(CORPUS_BANDS)}")
    if not isinstance(record.get("archiv_version"), str) or not record.get("archiv_version"):
        problems.append("archiv_version must be a version string")
    try:
        date.fromisoformat(str(record.get("recorded_on")))
    except ValueError:
        problems.append("recorded_on must be a date such as 2026-12-02")
    median = record.get("median_seconds_per_question")
    if median is not None and not (_is_number(median) and cast(float, median) >= 0):
        problems.append("median_seconds_per_question must be a number of seconds or null")
    digest = record.get("sanitized_summary_sha256")
    if not (isinstance(digest, str) and re.fullmatch(r"[0-9a-f]{64}", digest)):
        problems.append("sanitized_summary_sha256 must be a SHA-256 in lowercase hexadecimal")

    questions = _counts(record.get("questions"), QUESTION_KEYS)
    results = _counts(record.get("archiv_results"), RESULT_KEYS)
    if questions is None:
        problems.append("questions must hold whole-number counts: " + ", ".join(QUESTION_KEYS))
    elif questions["total"] != sum(questions[key] for key in QUESTION_KEYS[1:]):
        problems.append("questions.total is not the sum of the three kinds of question")
    if results is None:
        problems.append("archiv_results must hold whole-number counts: " + ", ".join(RESULT_KEYS))
    elif questions is not None and sum(results.values()) != questions["total"]:
        problems.append("archiv_results do not add up to questions.total")

    checks = record.get("checks")
    rows = _mappings(checks)
    names = [row.get("check") for row in rows]
    if (
        not isinstance(checks, list)
        or len(rows) != len(cast(list[object], checks))
        or names != [rule.name for rule in CHECK_RULES]
    ):
        problems.append(
            "checks must be exactly the tool's checks, in its order: "
            + "; ".join(rule.name for rule in CHECK_RULES)
        )
        return problems
    for rule, row in zip(CHECK_RULES, rows, strict=True):
        if set(row) != {"check", "role", "passed", "measured", "required"}:
            problems.append(
                f"check {rule.name!r} must have exactly check, role, passed, measured, required"
            )
            continue
        if row["role"] != rule.role:
            problems.append(f"check {rule.name!r} must have role {rule.role!r}")
        if type(row["required"]) is not type(rule.required) or row["required"] != rule.required:
            problems.append(f"check {rule.name!r} must require {rule.required!r}, the tool's bar")
        if not _measured_is_valid(rule, row["measured"]):
            problems.append(f"check {rule.name!r} has a measured value of the wrong kind")
        elif row["passed"] is not _passes(rule, row["measured"]):
            problems.append(f"check {rule.name!r}: passed does not follow from what it measured")
    if problems:
        return problems

    measured = {rule.name: row["measured"] for rule, row in zip(CHECK_RULES, rows, strict=True)}
    if questions is not None and results is not None:
        expected_measures = {
            "questions asked": questions["total"],
            "questions the documents cannot answer": questions["not_in_documents"],
            "questions that need several documents": questions["needs_several_documents"],
            "share of questions the model responded to": _share(
                questions["total"] - results["failed"], questions["total"]
            ),
        }
        for name, wanted in expected_measures.items():
            if measured[name] != wanted:
                problems.append(f"check {name!r} disagrees with the counts in the result")
    if measured["documents in the trial"] != record.get("corpus_band"):
        problems.append("check 'documents in the trial' disagrees with corpus_band")
    if problems:
        return problems

    verdict = _verdict(rows)
    if record.get("verdict") != verdict:
        problems.append(f"the verdict does not follow from the checks, which give {verdict!r}")
    elif record.get("verdict_meaning") != VERDICT_MEANINGS[verdict]:
        problems.append("verdict_meaning does not match the verdict")
    return problems


QUESTION_KEYS = ("total", "answerable", "not_in_documents", "needs_several_documents")
RESULT_KEYS = tuple(code.replace("-", "_") for code in RESULT_LABELS)


def _counts(value: object, keys: Sequence[str]) -> dict[str, int] | None:
    if not isinstance(value, Mapping):
        return None
    counts = cast(Mapping[str, object], value)
    if set(counts) != set(keys):
        return None
    result: dict[str, int] = {}
    for key in keys:
        item = counts[key]
        if not isinstance(item, int) or isinstance(item, bool) or item < 0:
            return None
        result[key] = item
    return result


def check_record(path: Path) -> tuple[int, str]:
    """Exit status and message for the plan queue: 0 only for a well-formed "go" result."""

    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return 1, f"{path} does not exist yet: the trial has not been recorded"
    except (OSError, json.JSONDecodeError) as error:
        return 2, f"{path} cannot be read as JSON: {error}"
    problems = record_problems(value)
    if problems:
        return 2, f"{path} is not a valid trial result: " + "; ".join(problems)
    record = cast(Mapping[str, Any], value)
    if record["verdict"] != "go":
        return 1, f"verdict {record['verdict']}: {record['verdict_meaning']}"
    return 0, f"verdict go: {record['verdict_meaning']}"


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
    check = commands.add_parser("check", help="check a result file; exits 0 only for go")
    check.add_argument("path", type=Path)
    args = parser.parse_args(argv)
    if args.command == "check":
        status, message = check_record(args.path)
        print(message, file=sys.stdout if status == 0 else sys.stderr)
        return status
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
