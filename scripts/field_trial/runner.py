"""Public and private field-trial orchestration."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import tempfile
from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

from archiv.contracts import RetrievalDiagnostics
from archiv.search import retrieve_evidence
from field_trial.common import (
    PRIVATE_KEYS,
    PRIVATE_ROOT,
    SCHEMA_VERSION,
    SUPPORTED_SUFFIXES,
    load_benchmark,
    sha256_file,
)
from field_trial.everyday import run_everyday_trial
from field_trial.fixtures import FakeModelServer, generate_public_corpus, source_maps
from field_trial.scoring import (
    aggregate_results,
    calculate_retrieval_metrics,
    copy_report_artifacts,
    count_needed_facts,
    facts_exist,
    failure_category,
    json_output,
    list_defects,
    normalized_text,
    render_markdown,
    run_command,
    scan_safe_artifacts,
    score_answer,
    sent_texts,
    validate_structural_citations,
)


def run_public_trial(args: argparse.Namespace) -> dict[str, object]:
    benchmark = load_benchmark(args.benchmark)
    output = args.output.resolve()
    shutil.rmtree(output, ignore_errors=True)
    output.mkdir(parents=True)
    workspace = Path(tempfile.mkdtemp(prefix="archiv-public-field-trial-"))
    corpus = workspace / "corpus"
    home = workspace / "archiv-home"
    manifest = generate_public_corpus(benchmark, corpus)
    before = {str(item["filename"]): str(item["sha256"]) for item in manifest}
    source_files, by_filename = source_maps(benchmark)
    command = args.archiv_command.split()
    add = run_command([*command, "add", str(corpus), "--home", str(home), "--json"])
    if add["returncode"] != 0:
        raise RuntimeError(f"public indexing failed: {add['stderr']}")
    results: list[dict[str, object]] = []
    with FakeModelServer(benchmark) as server:
        configure = run_command(
            [
                *command,
                "model",
                "configure",
                "--endpoint",
                server.endpoint,
                "--model",
                "archiv-field-trial-fixture",
                "--timeout",
                "10",
                "--home",
                str(home),
                "--json",
            ]
        )
        if configure["returncode"] != 0:
            raise RuntimeError(f"fake model configuration failed: {configure['stderr']}")
        model_test = run_command([*command, "model", "test", "--home", str(home), "--json"])
        if model_test["returncode"] != 0:
            raise RuntimeError(f"fake model test failed: {model_test['stderr']}")
        normalized = normalized_text(home)
        limit = int(cast(int, benchmark["evidence_limit"]))
        for question in cast(Sequence[Mapping[str, object]], benchmark["questions"]):
            text = str(question["question"])
            package = retrieve_evidence(text, home=home, evidence_limit=limit)
            selected = package.results
            source_ids = list(
                dict.fromkeys(
                    by_filename.get(item.citation.source_name, "UNKNOWN") for item in selected
                )
            )
            retrieval = calculate_retrieval_metrics(
                cast(Sequence[str], question["expected_sources"]), source_ids, limit
            )
            present, needed = count_needed_facts(question, sent_texts(package))
            retrieval.update(
                {
                    "needed_facts_present": present,
                    "needed_fact_count": needed,
                    "derived_query": [
                        variant.query for variant in package.diagnostics.query_variants
                    ],
                    "query_strategy": package.diagnostics.strategy_version,
                    "derived_terms": package.diagnostics.derived_terms,
                    "triggered_concepts": package.diagnostics.triggered_concepts,
                    "retrieved_passage_count": package.diagnostics.candidate_count,
                    "selected_passage_count": len(selected),
                    "retrieval_ranks": [round(float(item.rank), 6) for item in selected],
                    "selection_scores": [
                        round(selection.score, 6) for selection in package.diagnostics.selections
                    ],
                    "normalized_evidence_contains_required_facts": facts_exist(
                        question, normalized, source_files
                    ),
                    "duplicate_passage_count": len(selected)
                    - len({hashlib.sha256(item.text.encode()).hexdigest() for item in selected}),
                }
            )
            ask = run_command(
                [
                    *command,
                    "ask",
                    text,
                    "--home",
                    str(home),
                    "--max-sources",
                    str(limit),
                    "--json",
                ]
            )
            payload = json_output(ask)
            grounded = payload.get("grounded_response")
            response = cast(dict[str, object], grounded) if isinstance(grounded, dict) else None
            citations_raw = payload.get("retrieved_citations", [])
            count = len(cast(list[object], citations_raw)) if isinstance(citations_raw, list) else 0
            citations = validate_structural_citations(
                response, {f"CIT-{index}" for index in range(1, count + 1)}
            )
            answer = score_answer(question, response)
            results.append(
                {
                    "question_id": question["id"],
                    "category": question["category"],
                    "status": payload.get("status"),
                    "retrieval": retrieval,
                    "citation_integrity": citations,
                    "answer_quality": answer,
                    "duration_ms": ask["duration_ms"],
                    "failure_category": failure_category(retrieval, citations, answer),
                }
            )
        report = run_command(
            [
                *command,
                "report",
                "Project status evidence",
                "--title",
                "Archiv Public Field-Trial Evidence Report",
                "--deterministic",
                "--home",
                str(home),
                "--json",
                "--render" if args.render_report else "--no-render",
            ]
        )
        report_payload = json_output(report) if report["returncode"] == 0 else {"status": "failed"}
    after = {path.name: sha256_file(path) for path in corpus.iterdir() if path.is_file()}
    aggregate = aggregate_results(results, float(cast(float, add["duration_ms"])))
    artifacts = copy_report_artifacts(report_payload, home, output)
    everyday = run_everyday_trial(command, workspace)
    summary: dict[str, object] = {
        "schema_version": SCHEMA_VERSION,
        "mode": "public",
        "benchmark_id": benchmark["benchmark_id"],
        "corpus_document_count": len(manifest),
        "question_count": len(results),
        "evidence_limit": benchmark["evidence_limit"],
        "model": {
            "adapter": "openai-compatible-loopback",
            "identity": "archiv-field-trial-fixture",
            "purpose": "isolate retrieval and deterministic validators",
        },
        "aggregate": aggregate,
        "everyday": everyday,
        "defects": list_defects(aggregate),
        "source_navigation": {
            "source_name_available": True,
            "native_locator_available": True,
            "safe_open_command_available": False,
        },
        "report": {
            "status": report_payload.get("status", "unknown"),
            "artifacts": artifacts,
            "visual_inspection": "pending manual inspection of rendered pages",
        },
        "privacy": {
            "public_safe_fixture_only": True,
            "original_hashes_unchanged": before == after,
            "private_data_present": False,
        },
        "known_limitations": [
            "The deterministic fixture model does not measure real-model synthesis quality.",
            "Private local results are intentionally excluded from public artifacts.",
        ],
        "questions": results,
    }
    (output / "corpus-manifest.json").write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    (output / "public-results.json").write_text(
        json.dumps(summary, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    (output / "public-report.md").write_text(render_markdown(summary), encoding="utf-8")
    safety = scan_safe_artifacts(output, [str(workspace), str(Path.home())])
    if safety:
        raise RuntimeError("public artifact safety scan failed: " + "; ".join(safety))
    shutil.rmtree(workspace)
    return summary


def redact_private(value: object, private_values: Iterable[str] = ()) -> object:
    forbidden = [item for item in private_values if item]
    if isinstance(value, dict):
        value = cast(dict[str, object], value)
        return {
            key: "[redacted]"
            if key.casefold() in PRIVATE_KEYS
            else redact_private(child, forbidden)
            for key, child in value.items()
        }
    if isinstance(value, list):
        value = cast(list[object], value)
        return [redact_private(item, forbidden) for item in value]
    if isinstance(value, str):
        result = value
        for item in forbidden:
            result = result.replace(item, "[redacted]")
        return re.sub(r"/(home|Users)/[^/\s]+/[^\s]*", "[redacted-path]", result)
    return value


def validate_private_request(corpus: Path | None, local_only: bool) -> None:
    if corpus is not None and not local_only:
        raise ValueError("private corpus processing requires explicit --local-only opt-in")


def copy_private_corpus(source: Path, destination: Path) -> tuple[list[Path], dict[str, str]]:
    candidates = [source] if source.is_file() else sorted(source.rglob("*"))
    files = [
        path
        for path in candidates
        if path.is_file() and path.suffix.casefold() in SUPPORTED_SUFFIXES
    ]
    if not files:
        raise ValueError("no supported files found in selected private corpus")
    destination.mkdir(parents=True)
    hashes: dict[str, str] = {}
    copied: list[Path] = []
    for index, path in enumerate(files, start=1):
        hashes[str(path)] = sha256_file(path)
        target = destination / f"source-{index:04d}{path.suffix.casefold()}"
        shutil.copy2(path, target)
        copied.append(target)
    return copied, hashes


def _private_questions(path: Path | None) -> list[str]:
    if path is None:
        return [
            "What decisions have been made about the project architecture?",
            "Which decisions remain unresolved?",
            "What work is described as complete?",
            "What remains unfinished?",
            "Which documents contradict one another?",
            "Which source appears to contain the latest approved position?",
            "What dates or deadlines are established?",
            "Which numerical claims appear, and where?",
            "What risks are explicitly documented?",
            "What assumptions are repeated without supporting evidence?",
            "What is not established by the available documents?",
            "Which actions have named owners?",
            "Which actions lack owners?",
            "Which statements are marked as superseded?",
            "Which documents appear duplicated?",
            "What evidence supports the current status?",
            "What evidence is missing for key claims?",
            "Which source is most recent?",
            "What should be independently verified?",
            (
                "Prepare a cited current-status report separating completed work, unresolved "
                "decisions, risks, contradictions and missing evidence."
            ),
        ]
    value = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(value, list):
        value = cast(list[Any], value)
        if all(isinstance(item, str) and item.strip() for item in value):
            return cast(list[str], value)
    raise ValueError("private questions must be a JSON list of non-empty strings")


def run_private_trial(args: argparse.Namespace) -> dict[str, object]:
    validate_private_request(args.corpus, args.local_only)
    if args.corpus is None:
        raise ValueError("private mode requires --corpus")
    corpus = args.corpus.resolve()
    if not corpus.exists():
        raise ValueError("selected private corpus does not exist")
    output = (
        args.output.resolve()
        if args.output
        else PRIVATE_ROOT.resolve() / datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    )
    output.mkdir(parents=True, exist_ok=False)
    disposable = output / "disposable-corpus"
    home = output / "archiv-home"
    copied, hashes = copy_private_corpus(corpus, disposable)
    questions = _private_questions(args.questions)
    command = args.archiv_command.split()
    add = run_command([*command, "add", str(disposable), "--home", str(home), "--json"])
    if add["returncode"] != 0:
        raise RuntimeError("private corpus indexing failed; inspect local details")
    if bool(args.model_endpoint) != bool(args.model_name):
        raise ValueError("--model-endpoint and --model-name must be provided together")
    model_available = bool(args.model_endpoint and args.model_name)
    if model_available:
        configured = run_command(
            [
                *command,
                "model",
                "configure",
                "--endpoint",
                args.model_endpoint,
                "--model",
                args.model_name,
                "--home",
                str(home),
                "--json",
            ]
        )
        if configured["returncode"] != 0:
            raise RuntimeError("explicit local model configuration failed")
    details: list[dict[str, object]] = []
    durations: list[float] = []
    candidate_counts: list[int] = []
    selected_counts: list[int] = []
    for question in questions:
        package = retrieve_evidence(
            question,
            home=home,
            evidence_limit=args.evidence_limit,
        )
        candidate_counts.append(package.diagnostics.candidate_count)
        selected_counts.append(package.diagnostics.selected_count)
        item: dict[str, object] = {
            "question": question,
            "retrieval_diagnostics": package.diagnostics.model_dump(mode="json"),
            "retrieved_passages": package.diagnostics.candidate_count,
            "source_names": [result.citation.source_name for result in package.results],
        }
        if model_available:
            ask = run_command(
                [
                    *command,
                    "ask",
                    question,
                    "--home",
                    str(home),
                    "--max-sources",
                    str(args.evidence_limit),
                    "--json",
                ]
            )
            item["ask"] = json_output(ask) if ask["stdout"] else {"status": "failed"}
            item["duration_ms"] = ask["duration_ms"]
            durations.append(float(cast(float, ask["duration_ms"])))
        details.append(item)
    unchanged = all(sha256_file(Path(path)) == digest for path, digest in hashes.items())
    (output / "private-details.json").write_text(
        json.dumps(
            {
                "schema_version": SCHEMA_VERSION,
                "mode": "private-local",
                "corpus_path": str(corpus),
                "questions": details,
                "model_name": args.model_name,
                "source_hashes_unchanged": unchanged,
            },
            indent=2,
            sort_keys=True,
        )
        + "\n",
        encoding="utf-8",
    )
    summary = {
        "schema_version": SCHEMA_VERSION,
        "mode": "private-local-sanitized",
        "retrieval_strategy": RetrievalDiagnostics.model_fields["strategy_version"].default,
        "question_count": len(questions),
        "corpus_file_count": len(copied),
        "model_available": model_available,
        "median_candidate_count": (
            sorted(candidate_counts)[len(candidate_counts) // 2] if candidate_counts else 0
        ),
        "median_selected_count": (
            sorted(selected_counts)[len(selected_counts) // 2] if selected_counts else 0
        ),
        "median_question_duration_ms": (
            sorted(durations)[len(durations) // 2] if durations else None
        ),
        "source_hashes_unchanged": unchanged,
        "external_blocker": (
            None
            if model_available
            else (
                "No explicit suitable local model endpoint was supplied; "
                "answer-quality testing was not attempted."
            )
        ),
        "privacy": {
            "filenames_included": False,
            "paths_included": False,
            "questions_included": False,
            "excerpts_included": False,
            "derived_queries_included": False,
            "source_identifiers_included": False,
        },
    }
    sanitized = cast(dict[str, object], redact_private(summary, [str(corpus), *hashes]))
    (output / "sanitized-summary.json").write_text(
        json.dumps(sanitized, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    return sanitized
