"""Human-facing commands built on Archiv's verified core primitives."""

from __future__ import annotations

import functools
import json
import multiprocessing
import os
import re
import sqlite3
import time
from collections.abc import Callable
from concurrent.futures import FIRST_COMPLETED, Future, ProcessPoolExecutor, wait
from contextlib import ExitStack
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Annotated, Any, cast
from uuid import uuid4

import typer
from pydantic import BaseModel

from archiv.contracts import (
    IngestionResult,
    NormalizedDocument,
    ProcessingEvidence,
    RetrievalDiagnostics,
    RunStatus,
    SearchIndexBuild,
)
from archiv.cost_control import SpendLedgerUnreadableError, load_ledger, load_spend_policy
from archiv.evaluation_config import ENV_OVERRIDE as EVALUATION_ENV_OVERRIDE
from archiv.grounding import AskEvidenceUnwritableError, run_grounded_ask
from archiv.images.index import update_image_index
from archiv.ingestion import (
    PreparedCandidate,
    commit_candidate,
    ingest_file,
    prepare_candidate,
    record_ingestion_failure,
    scheduling,
)
from archiv.ingestion.formats import UnsupportedFormatError, suffix_for
from archiv.ingestion.ledger import now_iso, record_processing
from archiv.ingestion.summary import IngestionCounts, write_summary
from archiv.ingestion.visual_ocr import VisualOcrError, pdf_pages_without_text, run_visual_ocr
from archiv.model_adapter import ModelConfig, load_model_config
from archiv.search import (
    count_matches,
    rebuild_search_index,
    search_documents,
    update_search_index,
)
from archiv.search.index import search_index_path
from archiv.search.schema import connect_index
from archiv.storage.database import ArchivDatabase
from archiv.storage.integrity import inspect_home
from archiv.storage.layout import ArchivLayout
from archiv.storage.queue import fetch_pending_jobs, get_queue_depth, update_job
from archiv.task_contracts import TaskRunResult
from archiv.tasks import run_task, verify_task_run


def _json_value(value: object) -> object:
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json")
    return value


def _emit_json(value: object) -> None:
    typer.echo(json.dumps(_json_value(value), indent=2, sort_keys=True))


def _is_supported_path(path: Path) -> bool:
    try:
        suffix_for(path.name)
        return True
    except UnsupportedFormatError:
        return False


def _candidates(source: Path) -> tuple[list[Path], list[Path]]:
    """Split a folder into files Archiv reads and files whose kind it does not read."""

    if source.is_file():
        return [source], []
    files = sorted(path for path in source.rglob("*") if path.is_file())
    supported = [path for path in files if _is_supported_path(path)]
    return supported, [path for path in files if not _is_supported_path(path)]


@dataclass(frozen=True)
class AddProblem:
    """One file from an `add` that was not added, or was added but only in part."""

    path: Path
    kind: str  # "unsupported", "unreadable" or "partial"
    reason: str


_ERROR_NAME_PREFIX = re.compile(r"^(?:[A-Za-z_.]*(?:Error|Exception): )+")


def _error_reason(error: Exception) -> str:
    """The error's own message, without the programming names of the errors that carried it."""

    text = _ERROR_NAME_PREFIX.sub("", str(error).strip())
    return text or type(error).__name__


def _unsupported_reason(path: Path) -> str:
    suffix = path.suffix.casefold()
    return f"Archiv does not read {suffix} files" if suffix else "the file has no extension"


def _json_object(path: str | None) -> dict[str, object]:
    if path is None:
        return {}
    try:
        value = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return cast(dict[str, object], value) if isinstance(value, dict) else {}


def _normalized_document(result: IngestionResult) -> NormalizedDocument | None:
    for item in result.processing:
        if item.output_kind in {"normalized-document", "derived-existing"} and item.output_path:
            try:
                text = Path(item.output_path).read_text(encoding="utf-8")
                return NormalizedDocument.model_validate_json(text)
            except (OSError, ValueError):
                return None
    return None


def _pdf_pages_unread(manifest: dict[str, object], result: IngestionResult) -> int | None:
    """How many PDF pages have no text layer, or None when that cannot be told."""

    pages = manifest.get("pages_requiring_ocr")
    if isinstance(pages, list):
        return len(cast(list[object], pages))
    # Picture reading stopped before it looked at the pages (Tesseract missing, turned off,
    # file too large), so look now, the same way it would have.
    document = _normalized_document(result)
    if document is None:
        return None
    try:
        return len(pdf_pages_without_text(document)[1])
    except VisualOcrError:
        return None


def _visual_text_lost(item: ProcessingEvidence, result: IngestionResult) -> str | None:
    manifest = _json_object(item.output_path)
    reason = item.error or manifest.get("reason")
    detail = f" ({reason})" if isinstance(reason, str) and reason else ""
    is_pdf = manifest.get("source_kind") == "pdf"
    if item.status == "succeeded":
        if manifest.get("complete") is not False:
            return None
        pages = [
            cast(dict[str, object], page)
            for page in cast(list[object], manifest.get("pages") or [])
            if isinstance(page, dict) and cast(dict[str, object], page).get("status") == "failed"
        ]
        error = pages[0].get("error") if pages else None
        why = f" ({error})" if isinstance(error, str) and error else ""
        return f"{len(pages)} page(s) of pictures or scans could not be read{why}"
    if item.status not in {"failed", "skipped"}:
        return None
    verb = "could not be read" if item.status == "failed" else "were not read"
    if is_pdf:
        # Failed or skipped before or after looking at the pages, only pages with no text
        # layer lose anything; a PDF with text on every page lost nothing.
        unread = _pdf_pages_unread(manifest, result)
        if unread is None:
            return f"pages without a text layer may not have been read{detail}"
        return f"{unread} page(s) with no text layer {verb}{detail}" if unread else None
    if item.status == "failed":
        return f"text in the picture could not be read{detail}"
    if isinstance(reason, str) and reason.startswith("visual OCR is not applicable"):
        return None
    return f"text in the picture was not read{detail}"


def _lost_text(item: ProcessingEvidence, result: IngestionResult) -> str | None:
    """Plain words for searchable text a processing step left out, or None when it lost none.

    "Skipped" covers very different things: reading pictures not needed because every PDF
    page has text, a duplicate reusing results already made, a preview image not drawn. Only
    a step that was skipped, failed or stopped part-way in a way that leaves text
    unsearchable makes a file "only partly searchable".
    """

    if item.processor == "archiv.visual-ocr":
        return _visual_text_lost(item, result)
    if item.processor == "archiv.transcription" and item.status in {"skipped", "failed"}:
        reason = item.error or _json_object(item.output_path).get("reason")
        detail = f" ({reason})" if isinstance(reason, str) and reason else ""
        return f"the speech in the recording was not transcribed{detail}"
    if item.processor == "archiv.archive-extract" and item.status == "skipped":
        return "the files inside were not read" + (f" ({item.error})" if item.error else "")
    # A duplicate reusing earlier results, or a preview image not drawn: no text is lost.
    return None


def _partial_reason(result: IngestionResult) -> str:
    """Why an added file is only partly searchable, or "" when nothing searchable was lost."""

    return "; ".join(lost for item in result.processing if (lost := _lost_text(item, result)))


def _left_out(path: Path, result: IngestionResult) -> list[AddProblem]:
    """The files inside an added ZIP, tar or PDF that were not added, as `add` reports them."""

    problems: list[AddProblem] = []
    for member in result.skipped_members:
        inside = path / member.name
        if member.kind == "unsupported" and not _is_supported_path(inside):
            reason = _unsupported_reason(inside)
        else:
            reason = _ERROR_NAME_PREFIX.sub("", member.reason)
        problems.append(AddProblem(inside, member.kind, reason))
    return problems


def _partial_reasons(result: IngestionResult) -> str:
    """Everything an added file is missing: unsearched text and files left out of it."""

    inside = len(result.skipped_members)
    reasons = [_partial_reason(result)]
    if inside:
        reasons.append(f"{inside} file(s) inside it were not added")
    return "; ".join(reason for reason in reasons if reason)


def _prepare_candidate_task(
    candidate: Path,
    home: Path | None,
    rebuild_derived: bool,
) -> tuple[Path, PreparedCandidate | None, Exception | None]:
    layout = ArchivLayout.resolve(home)
    try:
        prepared = prepare_candidate(candidate, layout, rebuild_derived=rebuild_derived)
        # The text and tables are already written under derived/. Committing needs only what
        # kind of file it is and its metadata, so they are not sent back to this process:
        # for a big spreadsheet that copy was 2.7 to 4.3 GB here.
        light = prepared.normalized.model_copy(update={"segments": [], "tables": []})
        return candidate, replace(prepared, normalized=light), None
    except Exception as error:
        return candidate, None, error


def _add_sources(
    source: Path,
    *,
    home: Path | None,
    rebuild_derived: bool,
    full_index: bool = False,
) -> tuple[list[IngestionResult], SearchIndexBuild | None, IngestionCounts, list[AddProblem]]:
    candidates, unsupported = _candidates(source)
    rejected = len(unsupported)
    problems = [AddProblem(path, "unsupported", _unsupported_reason(path)) for path in unsupported]
    layout = ArchivLayout.resolve(home)
    layout.ensure()
    database = ArchivDatabase(layout.database)
    database.initialize()
    results: list[IngestionResult] = []
    failed = 0
    degraded = 0
    skipped = 0

    if len(candidates) <= 1:
        for active in candidates:
            try:
                result = ingest_file(active, home=home, rebuild_derived=rebuild_derived)
                results.append(result)
                skipped += any(item.status == "skipped" for item in result.processing)
                if lost := _partial_reasons(result):
                    degraded += 1
                    problems.append(AddProblem(active, "partial", lost))
                problems.extend(_left_out(active, result))
            except UnsupportedFormatError as error:
                rejected += 1
                problems.append(AddProblem(active, "unsupported", _error_reason(error)))
            except (OSError, RuntimeError, ValueError) as error:
                failed += 1
                problems.append(AddProblem(active, "unreadable", _error_reason(error)))
    else:
        num_workers = min(os.cpu_count() or 4, 8, len(candidates))
        candidate_order = {p: i for i, p in enumerate(candidates)}
        ordered_results: list[tuple[int, IngestionResult]] = []
        # The biggest files start first and only a few big ones run at once; nothing new
        # starts while memory is short (see archiv.ingestion.scheduling for why).
        pending = scheduling.rank_for_start(candidates)
        in_flight: dict[
            Future[tuple[Path, PreparedCandidate | None, Exception | None]], tuple[bool, int]
        ] = {}
        scheduling.STATS.update(held_back_seconds=0.0, max_in_flight=0, max_big_in_flight=0)

        # Records are saved one file at a time, but without waiting for the disk after each
        # one; everything is synced once when this block ends (see ArchivDatabase.bulk_write).
        # Forked on purpose, and said so: Python 3.14 stops forking by default, and a spawned
        # worker runs the program's main module again before it starts its task.
        fork = multiprocessing.get_context("fork")
        with database.bulk_write(), ExitStack() as pools:
            small_files = pools.enter_context(
                ProcessPoolExecutor(max_workers=num_workers, mp_context=fork)
            )
            # A file of 1 MB or more gets a pool, and so a process, of its own that is shut down
            # when the file is done: a long-lived worker keeps the memory of the biggest file it
            # ever read. A forked process costs about 3 ms and, unlike a spawned one, does not
            # run the program's main module again.
            single_use: dict[Future[Any], ProcessPoolExecutor] = {}
            pools.callback(lambda: [pool.shutdown(wait=True) for pool in single_use.values()])
            while pending or in_flight:
                held_back = False
                while pending and len(in_flight) < num_workers:
                    big_running = sum(big for big, _reserve in in_flight.values())
                    reserved = sum(reserve for _big, reserve in in_flight.values())
                    index = scheduling.pick_next(
                        pending,
                        len(in_flight),
                        big_running,
                        scheduling.available_memory_mb(),
                        reserved,
                    )
                    if index is None:
                        held_back = True
                        break
                    cand, cost = pending.pop(index)
                    if scheduling.is_sizable(cost):
                        executor = ProcessPoolExecutor(max_workers=1, mp_context=fork)
                        future = executor.submit(
                            _prepare_candidate_task, cand, home, rebuild_derived
                        )
                        single_use[future] = executor
                    else:
                        future = small_files.submit(
                            _prepare_candidate_task, cand, home, rebuild_derived
                        )
                    in_flight[future] = (scheduling.is_big(cost), scheduling.reserve_mb(cost))
                    scheduling.STATS["max_in_flight"] = max(
                        scheduling.STATS["max_in_flight"], len(in_flight)
                    )
                    scheduling.STATS["max_big_in_flight"] = max(
                        scheduling.STATS["max_big_in_flight"],
                        sum(big for big, _reserve in in_flight.values()),
                    )
                waited = time.perf_counter()
                done, _ = wait(
                    in_flight, timeout=0.25 if pending else None, return_when=FIRST_COMPLETED
                )
                if held_back:
                    scheduling.STATS["held_back_seconds"] += time.perf_counter() - waited
                for future in done:
                    del in_flight[future]
                    finished_pool = single_use.pop(future, None)
                    if finished_pool is not None:
                        finished_pool.shutdown(wait=True)
                    cand, prepared, error = future.result()
                    if error is not None:
                        if isinstance(error, UnsupportedFormatError):
                            rejected += 1
                            problems.append(AddProblem(cand, "unsupported", _error_reason(error)))
                        else:
                            failed += 1
                            problems.append(AddProblem(cand, "unreadable", _error_reason(error)))
                            record_ingestion_failure(
                                database,
                                source=cand,
                                digest=None,
                                error=error,
                            )
                        continue

                    assert prepared is not None
                    try:
                        result = commit_candidate(
                            database,
                            layout,
                            prepared,
                            rebuild_derived=rebuild_derived,
                        )
                        ordered_results.append((candidate_order[cand], result))
                        skipped += any(item.status == "skipped" for item in result.processing)
                        if lost := _partial_reasons(result):
                            degraded += 1
                            problems.append(AddProblem(cand, "partial", lost))
                        problems.extend(_left_out(cand, result))
                    except UnsupportedFormatError as error:
                        rejected += 1
                        problems.append(AddProblem(cand, "unsupported", _error_reason(error)))
                    except (OSError, RuntimeError, ValueError) as error:
                        failed += 1
                        problems.append(AddProblem(cand, "unreadable", _error_reason(error)))

        ordered_results.sort(key=lambda item: item[0])
        results = [res for _, res in ordered_results]

    # Files left out of a container count with the files left out of a folder.
    for member in (member for result in results for member in result.skipped_members):
        rejected += member.kind == "unsupported"
        failed += member.kind == "unreadable"

    if results:
        index = (
            rebuild_search_index(home=home)
            if full_index
            else update_search_index([r.object_sha256 for r in results], home=home)
        )
        image_digests = [r.object_sha256 for r in results if r.media_type.startswith("image/")]
        if image_digests or full_index:
            update_image_index(image_digests or None, home=home, full=full_index)
        # The entity graph is not rebuilt here: it is rebuilt, if the documents changed, the
        # next time a graph command asks for it (see archiv.graph.freshness).
    else:
        index = None

    return (
        results,
        index,
        IngestionCounts(
            supported=len(results),
            rejected=rejected,
            skipped=skipped,
            degraded=degraded,
            failed=failed,
        ),
        sorted(problems, key=lambda problem: str(problem.path)),
    )


PROBLEM_HEADINGS = {
    "unreadable": "Not added, because the file could not be read:",
    "unsupported": "Not added, because Archiv does not read this kind of file:",
    "partial": "Added, but only partly searchable:",
}
PROBLEMS_LISTED = 10


def _shown_path(path: Path, source: Path) -> str:
    # For a single file, relative to its folder keeps "papers.zip/inside.txt" whole.
    try:
        return str(path.relative_to(source if source.is_dir() else source.parent))
    except ValueError:
        return path.name


def _echo_problems(problems: list[AddProblem], source: Path, *, err: bool) -> None:
    """Name each file that was not added, or added only in part, and say why."""

    for kind, heading in PROBLEM_HEADINGS.items():
        group = [problem for problem in problems if problem.kind == kind]
        if not group:
            continue
        typer.echo(heading, err=err)
        for problem in group[:PROBLEMS_LISTED]:
            typer.echo(f"  {_shown_path(problem.path, source)}: {problem.reason}", err=err)
        rest = group[PROBLEMS_LISTED:]
        if rest:
            by_suffix: dict[str, int] = {}
            for problem in rest:
                key = problem.path.suffix.casefold() or "no extension"
                by_suffix[key] = by_suffix.get(key, 0) + 1
            kinds = ", ".join(f"{count} {key}" for key, count in sorted(by_suffix.items()))
            typer.echo(f"  …and {len(rest)} more ({kinds}). `--json` lists every one.", err=err)


def _model_words(model: dict[str, object]) -> str:
    """The configured model as a person would say it, not as the settings file stores it."""

    name, endpoint = model.get("model"), model.get("endpoint")
    if model.get("adapter") == "openai-compatible-loopback":
        return f"{name} on this computer ({endpoint})"
    if model.get("adapter") == "remote-evaluation":
        return f"{name} off this computer, at {endpoint} (evaluation archives only)"
    return "none chosen; search works without one, and `archiv setup` chooses one"


def _provenance_phrase(provenance: str, *, a_model_ran: bool) -> str:
    """Plain words for where this answer came from, for a reader who knows no jargon.

    `a_model_ran` is not optional and has no default on purpose. An earlier version of
    this line claimed "a model running on ... answered this" on the ending that finds no
    evidence and never calls a model -- the same false-statement defect the banner above
    had, one line lower, and missed by the test written to catch it. A caller that cannot
    say whether a model ran has no business printing a sentence about one.

    It also says only that no model was called, never why. An earlier version said
    "Archiv found no evidence to answer from", which was true on the only path that
    reaches it today and would have become the same defect again the moment a second
    path did. This function is told whether a model ran; it is not told the reason, so
    it does not state one.
    """

    if not a_model_ran:
        return "no model — none was called for this answer"
    if provenance == "remote-evaluation":
        return "a model running on computers you do not control (evaluation mode)"
    return "a model running on this machine"


def _echo_provenance_banner(
    model: ModelConfig, home: Path | None = None, *, to_stderr: bool = False
) -> None:
    """Say, before the answer, when answers in this archive do not come from this machine.

    Only shown for a non-local model. Printing a banner on every local answer would
    train people to skip it, which would make it useless on the one run that matters.

    The wording describes the archive's configuration, not what this particular run did.
    That is deliberate. An earlier version asserted "the text of the sources below was
    sent to ..." as a fact, and printed it unchanged on the run that finds no evidence
    and never calls a model at all -- announcing a privacy event that had not happened,
    directly above an empty source list. A standing statement about how this archive is
    configured is true on every ending, which is the only way this text can be trusted.
    """

    if model.provenance != "remote-evaluation":
        return
    say = functools.partial(typer.echo, err=True) if to_stderr else typer.echo
    disable = "archiv model evaluation disable"
    if home is not None:
        disable = f"{disable} --home {home}"
    say("=" * 72)
    say("NOT A LOCAL ANSWER")
    say(
        "This archive is in evaluation mode: answers come from "
        f"{model.model or 'a remote model'} running at "
        f"{model.endpoint or 'a remote service'}, on computers you do not control, and "
        "the text of any source used to answer is sent there."
    )
    say(f"Turn it off with:  {disable}")
    policy = load_spend_policy(home)
    if policy is None:
        say("Spending: no policy set, so a paid request will be refused.")
    else:
        try:
            spent = f"${load_ledger(home).spent_usd:.4f}"
        except SpendLedgerUnreadableError:
            spent = "an unreadable amount"
        say(
            f"Spending: {spent} of ${policy.ceiling_usd:.2f} used so far; each reply "
            f"capped at {policy.max_output_tokens} tokens."
        )
    if os.environ.get(EVALUATION_ENV_OVERRIDE):
        say(
            f"Note: {EVALUATION_ENV_OVERRIDE} is set in this environment, which turns "
            "evaluation mode on for this process regardless of the archive's own mark. "
            "Unset it as well."
        )
    say("=" * 72)
    say("")


def _locator_text(locator: dict[str, object]) -> str:
    return ", ".join(f"{key} {value}" for key, value in sorted(locator.items())) or "source"


def _excerpt(text: str, *, limit: int = 180) -> str:
    compact = " ".join(text.split())
    return compact if len(compact) <= limit else compact[: limit - 1].rstrip() + "…"


def _emit_retrieval_explanation(diagnostics: RetrievalDiagnostics | None) -> None:
    typer.echo("")
    typer.echo("Retrieval explanation:")
    if diagnostics is None:
        typer.echo("  Not available for this run.")
        return
    terms = ", ".join(diagnostics.derived_terms) or "none"
    concepts = ", ".join(diagnostics.triggered_concepts) or "none"
    typer.echo(f"  Strategy: {diagnostics.strategy_version}")
    typer.echo(f"  Derived terms: {terms}")
    typer.echo(f"  Triggered concepts: {concepts}")
    documents = len({selection.object_sha256 for selection in diagnostics.selections})
    typer.echo(
        f"  Candidates: {diagnostics.candidate_count}; "
        f"selected: {diagnostics.selected_count} passage(s) from {documents} document(s), "
        f"at most {diagnostics.evidence_limit} documents"
    )
    reasons = {"best": "best match", "match": "also matches", "context": "next to a match"}
    for selection in diagnostics.selections:
        typer.echo(
            f"  - {selection.source_name} — {_locator_text(selection.locator)} "
            f"({reasons[selection.role]}; document score {selection.score:.3f})"
        )
    for name in diagnostics.sources_left_out:
        typer.echo(f"  - {name} — left out, because the question would have become too long")


def _status_payload(home: Path | None) -> dict[str, object]:
    layout = ArchivLayout.resolve(home)
    counts = {
        "objects": 0,
        "successful_ingestions": 0,
        "duplicate_ingestions": 0,
        "failed_ingestions": 0,
        "degraded_objects": 0,
        "skipped_objects": 0,
    }
    errors: list[str] = []
    if layout.database.is_file():
        try:
            with sqlite3.connect(layout.database) as connection:
                connection.row_factory = sqlite3.Row
                row = connection.execute(
                    """
                    SELECT
                        (SELECT COUNT(*) FROM objects) AS objects,
                        (SELECT COUNT(*) FROM ingestions WHERE status = 'succeeded')
                            AS successful_ingestions,
                        (SELECT COUNT(*) FROM ingestions
                            WHERE status = 'succeeded' AND duplicate = 1)
                            AS duplicate_ingestions,
                        (SELECT COUNT(*) FROM ingestions WHERE status = 'failed')
                            + (SELECT COUNT(*) FROM ingestion_failures)
                            AS failed_ingestions,
                        -- "degraded" here still means "at least one processing step was
                        -- skipped", identical to skipped_objects below. `add` now counts only
                        -- files whose skipped step left text unsearchable (_lost_text); this
                        -- count does not, because that needs each file's manifest and text.
                        -- See "status counts a file as partly searchable when nothing was
                        -- lost" in docs/known-issues.md.
                        (SELECT COUNT(DISTINCT object_sha256) FROM processing_runs
                            WHERE status = 'skipped') AS degraded_objects,
                        (SELECT COUNT(DISTINCT object_sha256) FROM processing_runs
                            WHERE status = 'skipped') AS skipped_objects
                    """
                ).fetchone()
            if row is not None:
                for key in counts:
                    counts[key] = int(row[key])
        except sqlite3.Error as error:
            errors.append(f"metadata database: {error}")

    index_objects = 0
    index_segments = 0
    index_path = search_index_path(layout)
    if index_path.is_file():
        try:
            with connect_index(index_path) as connection:
                metadata = {
                    str(row["key"]): str(row["value"])
                    for row in connection.execute(
                        "SELECT key, value FROM index_metadata"
                    ).fetchall()
                }
            index_objects = int(metadata.get("object_count", "0"))
            index_segments = int(metadata.get("segment_count", "0"))
        except (sqlite3.Error, ValueError) as error:
            errors.append(f"search index: {error}")

    run_counts: dict[str, int] = {}
    task_root = layout.runs / "tasks"
    if task_root.is_dir():
        for result_path in sorted(task_root.glob("*/result.json")):
            try:
                result = TaskRunResult.model_validate_json(result_path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as error:
                errors.append(f"task result {result_path.parent.name}: {error}")
                continue
            status = str(result.status)
            run_counts[status] = run_counts.get(status, 0) + 1

    ask_counts: dict[str, int] = {}
    ask_root = layout.runs / "ask"
    if ask_root.is_dir():
        for result_path in sorted(ask_root.glob("*/result.json")):
            try:
                ask_data = json.loads(result_path.read_text(encoding="utf-8"))
                status = str(ask_data.get("status", "unknown"))
                ask_counts[status] = ask_counts.get(status, 0) + 1
            except (OSError, ValueError):
                continue

    model = load_model_config(layout.root)
    integrity = inspect_home(layout.root)
    errors.extend(integrity["errors"])

    queue_counts = {"pending": 0, "processing": 0, "completed": 0, "failed": 0}
    if layout.database.is_file():
        try:
            database = ArchivDatabase(layout.database)
            queue_counts = get_queue_depth(database)
        except Exception:
            pass

    return {
        "schema_version": "1",
        "home": str(layout.root),
        "documents": counts["objects"],
        "ingestions": {
            "successful": counts["successful_ingestions"],
            "duplicates": counts["duplicate_ingestions"],
            "failed": counts["failed_ingestions"],
            "degraded": counts["degraded_objects"],
            "skipped": counts["skipped_objects"],
        },
        "queue": queue_counts,
        "search_index": {
            "available": index_path.is_file(),
            "documents": index_objects,
            "passages": index_segments,
        },
        "reports": run_counts,
        "ask_runs": ask_counts,
        "model": model.model_dump(mode="json"),
        "integrity": integrity,
        "errors": errors,
    }


def register_user_commands(app: typer.Typer) -> tuple[Callable[..., None], ...]:
    """Attach the small everyday command surface to the root CLI."""

    @app.command("add")
    def add_command(
        source: Annotated[
            Path,
            typer.Argument(
                exists=True,
                file_okay=True,
                dir_okay=True,
                readable=True,
                resolve_path=True,
                help="File or folder to preserve and make searchable.",
            ),
        ],
        home: Annotated[
            Path | None,
            typer.Option("--home", file_okay=False, resolve_path=True),
        ] = None,
        rebuild_derived: Annotated[
            bool,
            typer.Option(
                "--rebuild-derived",
                help="Rebuild normalized data even when the content already exists.",
            ),
        ] = False,
        json_output: Annotated[bool, typer.Option("--json")] = False,
        summary_out: Annotated[
            Path | None,
            typer.Option("--summary-out", help="Write local aggregate counts only as JSON."),
        ] = None,
        full_index: Annotated[
            bool,
            typer.Option(
                "--full-index",
                help="Rebuild the search index from scratch rather than incrementally updating.",
            ),
        ] = False,
    ) -> None:
        """Add supported files and immediately refresh the local search index."""

        try:
            results, index, counts, problems = _add_sources(
                source,
                home=home,
                rebuild_derived=rebuild_derived,
                full_index=full_index,
            )
        except (OSError, RuntimeError, ValueError) as error:
            typer.echo(f"add failed: {error}", err=True)
            raise typer.Exit(code=1) from error

        rejected = counts.rejected
        failed = counts.failed
        degraded = counts.degraded
        if summary_out is not None:
            write_summary(summary_out, counts)

        succeeded = bool(results)
        payload = {
            "schema_version": "1",
            "status": "succeeded" if succeeded else "failed",
            "source": str(source),
            "added": [result.model_dump(mode="json") for result in results],
            "new_originals": sum(not result.duplicate for result in results),
            "duplicates": sum(result.duplicate for result in results),
            "rejected_unsupported": rejected,
            # Deprecated alias, kept for compatibility with existing readers of this
            # field name; always equal to "rejected_unsupported" above. New code
            # should read "rejected_unsupported" or "ingestion_summary.rejected".
            "skipped_unsupported": rejected,
            "failed": failed,
            "problems": [
                {"path": str(problem.path), "kind": problem.kind, "reason": problem.reason}
                for problem in problems
            ],
            "search_index": None if index is None else index.model_dump(mode="json"),
            "ingestion_summary": counts.model_dump(mode="json"),
        }
        if json_output:
            _emit_json(payload)
            if not succeeded:
                raise typer.Exit(code=1)
            return

        if not succeeded:
            typer.echo("add failed: no supported valid files could be ingested", err=True)
            if rejected:
                typer.echo(f"Rejected unsupported: {rejected}", err=True)
            if failed:
                typer.echo(f"Failed validation or extraction: {failed}", err=True)
            _echo_problems(problems, source, err=True)
            if summary_out is not None:
                typer.echo(f"Private aggregate summary: {summary_out}")
            raise typer.Exit(code=1)
        assert index is not None

        typer.echo(
            f"Added: {len(results)} file(s) "
            f"({payload['new_originals']} new, {payload['duplicates']} duplicate)"
        )
        if rejected:
            typer.echo(f"Rejected unsupported: {rejected}")
        if failed:
            typer.echo(f"Failed validation or extraction: {failed}")
        if degraded:
            typer.echo(f"Partially searchable (degraded): {degraded}")
        _echo_problems(problems, source, err=False)
        if summary_out is not None:
            typer.echo(f"Private aggregate summary: {summary_out}")
        typer.echo(f"Indexed: {index.object_count} document(s), {index.segment_count} passage(s)")
        typer.echo(f"Archiv home: {ArchivLayout.resolve(home).root}")

    @app.command("find")
    def find_command(
        query: Annotated[str, typer.Argument(help="Exact words or phrase to find.")],
        home: Annotated[
            Path | None,
            typer.Option("--home", file_okay=False, resolve_path=True),
        ] = None,
        limit: Annotated[int, typer.Option("--limit", min=1, max=100)] = 20,
        json_output: Annotated[bool, typer.Option("--json")] = False,
    ) -> None:
        """Find exact text and show readable, independently validated citations."""

        try:
            results = search_documents(query, home=home, limit=limit)
            total = count_matches(query, home=home) if len(results) == limit else len(results)
        except (OSError, RuntimeError, ValueError) as error:
            typer.echo(f"find failed: {type(error).__name__}: {error}", err=True)
            raise typer.Exit(code=1) from error
        cut = ""
        if total > len(results):
            narrow = "--limit (up to 100) or a" if limit < 100 else "a"
            cut = (
                f"Showing {len(results):,} of {total:,} matches. "
                f"Use {narrow} more exact phrase to narrow it down."
            )
        if json_output:
            _emit_json([result.model_dump(mode="json") for result in results])
            if cut:
                typer.echo(cut, err=True)
            return
        if not results:
            typer.echo(f"No verified matches found for: {query}")
            return

        typer.echo(cut or f"Found {len(results)} verified match(es)")
        for number, result in enumerate(results, start=1):
            citation = result.citation
            typer.echo(f"{number}. {citation.source_name} — {_locator_text(citation.locator)}")
            typer.echo(f"   {_excerpt(result.text)}")

    @app.command("ask")
    def ask_command(
        query: Annotated[
            str, typer.Argument(help="Natural-language question over ingested evidence.")
        ],
        home: Annotated[
            Path | None,
            typer.Option("--home", file_okay=False, resolve_path=True),
        ] = None,
        max_sources: Annotated[int, typer.Option("--max-sources", min=1, max=50)] = 8,
        explain_retrieval: Annotated[
            bool,
            typer.Option(
                "--explain-retrieval",
                help="Show deterministic query and source-selection diagnostics.",
            ),
        ] = False,
        json_output: Annotated[bool, typer.Option("--json")] = False,
    ) -> None:
        """Ask a grounded question over ingested evidence and receive a citation-verified answer."""

        try:
            run_result = run_grounded_ask(query, home=home, max_sources=max_sources)
        except AskEvidenceUnwritableError as error:
            # The one failure with no record to drive the warning, so the warning is
            # driven from the error instead. This is the case where saying nothing would
            # be worst: the archive's text has already been sent and nothing on disk
            # says so.
            if error.text_may_have_been_sent:
                _echo_provenance_banner(error.model, home, to_stderr=True)
            typer.echo(f"ask failed: {error}", err=True)
            if error.text_may_have_been_sent:
                typer.echo(
                    "The request had already been started when this failed, so the "
                    "sources may have been sent. There is no run record, so nothing on "
                    "disk states either way.",
                    err=True,
                )
            raise typer.Exit(code=1) from error
        except (OSError, RuntimeError, ValueError) as error:
            typer.echo(f"ask failed: {type(error).__name__}: {error}", err=True)
            raise typer.Exit(code=1) from error

        if json_output:
            _emit_json(run_result)
            if run_result.status is not RunStatus.SUCCEEDED:
                raise typer.Exit(code=1)
            return

        if run_result.status is not RunStatus.SUCCEEDED:
            # Keyed on whether the text was actually sent, not on how the run ended.
            # Keying it on the ending suppressed the warning for every refusal, on the
            # premise that a refusal means nothing was sent -- which is true of a run
            # refused before its first attempt and false of one refused on its second,
            # after the first had already been sent and billed. That is the one run that
            # most needs to say so, and it was the one saying nothing.
            if run_result.text_may_have_been_sent:
                # To stderr, matching the error it accompanies. On stdout, redirecting
                # one stream would show a warning with no error or an error with no
                # warning.
                _echo_provenance_banner(run_result.model, home, to_stderr=True)
            err_msg = "; ".join(run_result.errors) or str(run_result.status)
            typer.echo(f"ask failed: {err_msg}", err=True)
            raise typer.Exit(code=1)

        # Above the answer, not below it. A warning that documents left the machine is
        # not a footnote -- by the time a reader reaches the bottom they have already
        # read and believed the answer.
        _echo_provenance_banner(run_result.model, home)

        typer.echo(f"Question: {query}")
        typer.echo("")
        grounded = run_result.grounded_response
        if grounded:
            paragraphs = cast(list[dict[str, object]], grounded.get("paragraphs", []))
            claims = cast(list[dict[str, object]], grounded.get("claims", []))
            if paragraphs:
                typer.echo("Answer:")
                for p in paragraphs:
                    cids_raw = cast(list[str], p.get("citation_ids", []))
                    cids = ", ".join(cids_raw)
                    cid_str = f" [{cids}]" if cids else ""
                    typer.echo(f"  {p.get('text', '')}{cid_str}")
                typer.echo("")

            if claims:
                typer.echo("Key Claims:")
                for c in claims:
                    cids_raw = cast(list[str], c.get("citation_ids", []))
                    cids = ", ".join(cids_raw)
                    cid_str = f" [{cids}]" if cids else ""
                    typer.echo(f"  - {c.get('statement', '')}{cid_str}")
                typer.echo("")

            insufficient = cast(list[str], grounded.get("insufficient_evidence", []))
            if insufficient:
                typer.echo("Missing / Insufficient Evidence:")
                for item in insufficient:
                    typer.echo(f"  - {item}")
                typer.echo("")

            contradictions = cast(list[str], grounded.get("contradictions", []))
            if contradictions:
                typer.echo("Contradictions Between Sources:")
                for item in contradictions:
                    typer.echo(f"  - {item}")
                typer.echo("")

        typer.echo("Verified Sources:")
        for idx, citation in enumerate(run_result.retrieved_citations, start=1):
            typer.echo(f" [{idx}] {citation.source_name} — {_locator_text(citation.locator)}")

        if explain_retrieval:
            _emit_retrieval_explanation(run_result.retrieval_diagnostics)

        typer.echo("")
        model_name = run_result.model.model or run_result.model.adapter
        typer.echo(f"Model: {run_result.model.adapter} ({model_name})")
        typer.echo(
            "Answered by: "
            + _provenance_phrase(
                run_result.model.provenance,
                a_model_ran=run_result.raw_model_response is not None,
            )
        )
        typer.echo(f"Run ID: {run_result.run_id}")

    @app.command("report")
    def report_command(
        query: Annotated[str, typer.Argument(help="Question or real user objective.")],
        home: Annotated[
            Path | None,
            typer.Option("--home", file_okay=False, resolve_path=True),
        ] = None,
        title: Annotated[str, typer.Option("--title")] = "Archiv Evidence Report",
        max_sources: Annotated[int, typer.Option("--max-sources", min=1, max=50)] = 8,
        render: Annotated[bool, typer.Option("--render/--no-render")] = True,
        deterministic: Annotated[
            bool,
            typer.Option(
                "--deterministic", help="Bypass model synthesis and generate excerpt report."
            ),
        ] = False,
        explain_retrieval: Annotated[
            bool,
            typer.Option(
                "--explain-retrieval",
                help="Show deterministic query and source-selection diagnostics.",
            ),
        ] = False,
        json_output: Annotated[bool, typer.Option("--json")] = False,
    ) -> None:
        """Create and independently verify a cited DOCX report for a user objective."""

        layout = ArchivLayout.resolve(home)
        layout.ensure()

        model_policy = "disabled" if deterministic else "configured-local"

        task_path = layout.temporary / f"user-report-{uuid4().hex}.json"
        task_path.write_text(
            json.dumps(
                {
                    "schema_version": "1",
                    "task": "cross-file-report",
                    "query": query,
                    "title": title,
                    "output_name": "archiv-report.docx",
                    "max_sources": max_sources,
                    "render": render,
                    "model_policy": model_policy,
                },
                indent=2,
                sort_keys=True,
            )
            + "\n",
            encoding="utf-8",
        )
        try:
            result = run_task(task_path, home=layout.root)
            if result.status is not RunStatus.SUCCEEDED:
                detail = "; ".join(result.errors) or str(result.status)
                raise RuntimeError(detail)
            verification = verify_task_run(result.run_id, home=layout.root, render=render)
            if not verification.valid:
                raise RuntimeError("; ".join(verification.errors) or "verification failed")
            if result.output_path is None:
                raise RuntimeError("successful report run did not record an output path")
        except (OSError, RuntimeError, ValueError) as error:
            typer.echo(f"report failed: {error}", err=True)
            raise typer.Exit(code=1) from error
        finally:
            task_path.unlink(missing_ok=True)

        payload = {
            "schema_version": "1",
            "status": "succeeded",
            "run": result.model_dump(mode="json"),
            "verification": verification.model_dump(mode="json"),
        }
        if json_output:
            _emit_json(payload)
            return
        typer.echo(f"Report: {result.output_path}")
        typer.echo(f"Citations: {result.citation_count}")
        typer.echo("Verified: yes")
        if explain_retrieval:
            _emit_retrieval_explanation(result.retrieval_diagnostics)
        typer.echo(f"Run: {result.run_id}")

    @app.command("status")
    def status_command(
        home: Annotated[
            Path | None,
            typer.Option("--home", file_okay=False, resolve_path=True),
        ] = None,
        json_output: Annotated[bool, typer.Option("--json")] = False,
        summary_out: Annotated[
            Path | None,
            typer.Option("--summary-out", help="Write local aggregate ingestion counts as JSON."),
        ] = None,
    ) -> None:
        """Show the useful state of the local archive without changing it."""

        payload = _status_payload(home)
        ingestion_values = cast(dict[str, object], payload["ingestions"])
        counts = IngestionCounts(
            supported=cast(int, ingestion_values["successful"]),
            skipped=cast(int, ingestion_values["skipped"]),
            failed=cast(int, ingestion_values["failed"]),
            degraded=cast(int, ingestion_values["degraded"]),
        )
        payload["ingestion_summary"] = counts.model_dump(mode="json")
        if summary_out is not None:
            write_summary(summary_out, counts)
        if json_output:
            _emit_json(payload)
            return

        ingestions = cast(dict[str, object], payload["ingestions"])
        index = cast(dict[str, object], payload["search_index"])
        reports = cast(dict[str, int], payload["reports"])
        ask_runs = cast(dict[str, int], payload["ask_runs"])
        model = cast(dict[str, object], payload["model"])
        typer.echo(f"Archiv home: {payload['home']}")
        typer.echo(f"Documents: {payload['documents']}")
        typer.echo(
            "Ingestions: "
            f"{ingestions['successful']} succeeded, "
            f"{ingestions['duplicates']} duplicate, "
            f"{ingestions['failed']} failed, "
            f"{ingestions['degraded']} partially searchable"
        )
        if index["available"]:
            typer.echo(
                f"Search index: {index['documents']} document(s), {index['passages']} passage(s)"
            )
        else:
            typer.echo("Search index: not built")
        queue = cast(dict[str, int], payload.get("queue", {}))
        if any(queue.values()):
            typer.echo(
                "Queue: "
                f"{queue.get('pending', 0)} pending, "
                f"{queue.get('processing', 0)} processing, "
                f"{queue.get('completed', 0)} completed, "
                f"{queue.get('failed', 0)} failed"
            )
        typer.echo(
            f"Reports: {reports.get('succeeded', 0)} succeeded, "
            f"{sum(reports.values()) - reports.get('succeeded', 0)} other"
        )
        typer.echo(
            f"Ask runs: {ask_runs.get('succeeded', 0)} succeeded, "
            f"{sum(ask_runs.values()) - ask_runs.get('succeeded', 0)} other"
        )
        typer.echo(f"Model: {_model_words(model)}")
        if summary_out is not None:
            typer.echo(f"Private aggregate summary: {summary_out}")
        for error in cast(list[str], payload["errors"]):
            typer.echo(f"Warning: {error}", err=True)

    @app.command("process")
    def process_command(
        home: Annotated[
            Path | None,
            typer.Option("--home", file_okay=False, resolve_path=True),
        ] = None,
        limit: Annotated[
            int | None,
            typer.Option("--limit", min=1, help="Maximum number of queue jobs to process."),
        ] = None,
        processor: Annotated[
            str | None,
            typer.Option("--processor", help="Only process jobs for a specific processor name."),
        ] = None,
        json_output: Annotated[bool, typer.Option("--json")] = False,
    ) -> None:
        """Drain and process pending deep-tier background queue jobs."""

        layout = ArchivLayout.resolve(home)
        if not layout.database.is_file():
            if json_output:
                _emit_json({"status": "succeeded", "processed": 0, "failed": 0, "remaining": 0})
                return
            typer.echo("Database not found; no queue jobs to process.")
            return

        database = ArchivDatabase(layout.database)
        database.initialize()

        jobs = fetch_pending_jobs(database, limit=limit, processor=processor)
        processed_count = 0
        failed_count = 0

        for job in jobs:
            digest = str(job["object_sha256"])
            proc = str(job["processor"])
            update_job(database, digest, proc, state="processing")
            if proc == "archiv.visual-ocr":
                original = layout.original_path(digest)
                root = layout.derived_root(digest)
                norm_path = root / "normalized" / "document.json"
                if not original.is_file() or not norm_path.is_file():
                    update_job(
                        database,
                        digest,
                        proc,
                        state="failed",
                        error="missing original or normalized document",
                    )
                    failed_count += 1
                    continue
                try:
                    normalized = NormalizedDocument.model_validate_json(
                        norm_path.read_text(encoding="utf-8")
                    )
                    ocr_run = run_visual_ocr(original, normalized, root)
                    if ocr_run.status == "succeeded":
                        normalized.segments.extend(ocr_run.segments)
                        normalized.metadata["visual_ocr"] = ocr_run.summary
                        norm_path.write_text(
                            normalized.model_dump_json(indent=2),
                            encoding="utf-8",
                        )
                        update_job(database, digest, proc, state="completed")
                        record_processing(
                            database,
                            digest,
                            ProcessingEvidence(
                                processor="archiv.visual-ocr",
                                processor_version="1",
                                status="succeeded",
                                output_kind="ocr-manifest",
                                output_path=str(root / "ocr" / "status.json"),
                            ),
                            started_at=now_iso(),
                            finished_at=now_iso(),
                        )
                        processed_count += 1
                    elif ocr_run.status == "skipped":
                        update_job(
                            database,
                            digest,
                            proc,
                            state="failed",
                            error="ocr engine unavailable",
                        )
                        failed_count += 1
                    else:
                        update_job(
                            database,
                            digest,
                            proc,
                            state="failed",
                            error=ocr_run.error or "ocr failed",
                        )
                        failed_count += 1
                except Exception as error:
                    update_job(database, digest, proc, state="failed", error=str(error))
                    failed_count += 1
            else:
                update_job(
                    database,
                    digest,
                    proc,
                    state="failed",
                    error=f"unsupported processor: {proc}",
                )
                failed_count += 1

        if processed_count > 0:
            index_path = search_index_path(layout)
            if index_path.is_file():
                rebuild_search_index(home=home)

        remaining = get_queue_depth(database).get("pending", 0)
        payload = {
            "schema_version": "1",
            "status": "succeeded",
            "processed": processed_count,
            "failed": failed_count,
            "remaining": remaining,
        }
        if json_output:
            _emit_json(payload)
            return

        typer.echo(
            f"Processed: {processed_count} job(s), {failed_count} failed, {remaining} pending"
        )

    return add_command, find_command, ask_command, report_command, status_command, process_command
