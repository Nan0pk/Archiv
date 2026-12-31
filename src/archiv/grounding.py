"""Grounding protocol, evidence packaging, model response validation, and ask workflow."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Sequence
from pathlib import Path
from typing import Literal
from uuid import uuid4

from archiv.ask_contracts import AskRunResult
from archiv.contracts import Citation, RetrievalSelection, RunStatus, SearchResult
from archiv.cost_control import SpendRefusedError, decide_spend, summarise_spend
from archiv.evaluation_config import EvaluationNotEnabledError, check_evaluation_opt_in
from archiv.grounding_contracts import GroundedModelResponse
from archiv.model_adapter import (
    ModelConfig,
    build_model_adapter,
    load_model_config,
    spend_payload,
    usage_payload,
)
from archiv.reports.formatting import format_locator
from archiv.search import CitationChecker, retrieve_evidence
from archiv.search.cells import cell_position, column_letters
from archiv.storage.layout import ArchivLayout
from archiv.structured_output import request_grounded_response


def shown_text(text: str, part: tuple[int, int] | None) -> str:
    """The part of a passage that was sent, with … where something was left out."""

    if part is None:
        return text
    start, end = part
    return ("… " if start else "") + text[start:end] + (" …" if end < len(text) else "")


def _evidence_text(
    citations: dict[str, SearchResult], selections: Sequence[RetrievalSelection] = ()
) -> str:
    """Lay the passages out by document, with the cells of one table row on one line."""

    parts = {selection.segment_id: selection.part for selection in selections}
    lines: list[str] = []
    document: str | None = None
    row: tuple[str, int] | None = None
    for citation_id, result in citations.items():
        citation = result.citation
        if citation.object_sha256 != document:
            lines += ["", f"Document: {citation.source_name}"]
            document, row = citation.object_sha256, None
        cell = cell_position(citation.locator, citation.kind)
        if cell is None:
            row = None
            text = shown_text(result.text, parts.get(citation.segment_id))
            # Later lines of a passage are indented, so its text cannot pass for a label.
            text = text.replace("\n", "\n  ")
            lines.append(f"[{citation_id}] ({format_locator(citation.locator)}) {text}")
            continue
        entry = f"{column_letters(cell.column)} [{citation_id}] {' '.join(result.text.split())}"
        if (cell.table, cell.row) == row:
            lines[-1] += f" | {entry}"
        else:
            row = (cell.table, cell.row)
            lines.append(f"Table {cell.table}, row {cell.row}: {entry}")
    return "\n".join(lines).strip()


def build_grounding_prompt(
    query: str,
    citations: dict[str, SearchResult],
    selections: Sequence[RetrievalSelection] = (),
) -> str:
    """Construct bounded evidence package and task instructions for the local model."""

    evidence_text = _evidence_text(citations, selections) or "No relevant evidence found."
    identifiers = list(citations)
    allowed_list = ", ".join(identifiers) or "None"
    if len(identifiers) > 3:
        allowed_list = f"{identifiers[0]} to {identifiers[-1]}"

    return f"""You are Archiv's grounded evidence synthesis assistant.
Your task is to answer the user's objective or question using ONLY the provided evidence citations.

USER QUESTION / OBJECTIVE:
{query}

ALLOWED CITATION IDENTIFIERS:
{allowed_list}

EVIDENCE PACKAGE:
{evidence_text}

STRICT INSTRUCTIONS:
1. Respond ONLY with a valid JSON object matching the schema below.
   Do not wrap in extra prose outside JSON.
2. Use ONLY citation identifiers listed under ALLOWED CITATION IDENTIFIERS ({allowed_list}).
3. Do NOT invent document identifiers, locators, page numbers, or unsupported citations.
4. Every paragraph or claim MUST list exact citation_ids (e.g. ["CIT-1"]) supporting it.
5. If evidence is missing or insufficient, say what is missing in "insufficient_evidence".
   Otherwise leave that list empty.
6. If evidence sources contradict each other, explain how in "contradictions".
   Otherwise leave that list empty.

EXPECTED JSON SCHEMA:
{{
  "schema_version": "1",
  "paragraphs": [
    {{
      "paragraph_id": "PAR-1",
      "text": "Your synthesized paragraph text here.",
      "citation_ids": ["CIT-1"]
    }}
  ],
  "claims": [
    {{
      "claim_id": "CLM-1",
      "statement": "Specific statement supported by sources.",
      "citation_ids": ["CIT-1", "CIT-2"]
    }}
  ],
  "insufficient_evidence": [],
  "contradictions": []
}}
"""


def _extract_json_payload(raw_text: str) -> str:
    cleaned = raw_text.strip()
    match = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", cleaned, re.DOTALL)
    if match:
        return match.group(1).strip()
    if cleaned.startswith("{") and cleaned.endswith("}"):
        return cleaned
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start != -1 and end != -1 and end > start:
        return cleaned[start : end + 1]
    return cleaned


GroundedFailure = Literal["schema_violation", "valid_but_unsupported"]
"""The two ways a reply can be unusable, which have different causes and fixes."""


class AskEvidenceUnwritableError(RuntimeError):
    """An ask reached the model, but its own record could not be written.

    This is the honest end of the one path that cannot be recorded: if writing
    `result.json` is what failed, a handler that writes `result.json` fails too. So it
    raises, carrying the model policy, because the caller still has to be able to tell
    the user where the answer would have come from -- and that matters most in exactly
    this case, since the archive's text has already been sent and there is nothing on
    disk to say so.
    """

    def __init__(self, message: str, *, model: ModelConfig, text_may_have_been_sent: bool) -> None:
        super().__init__(message)
        self.model = model
        self.text_may_have_been_sent = text_may_have_been_sent


def classify_grounded_response(
    raw_text: str,
    allowed_citations: set[str],
) -> tuple[GroundedModelResponse | None, GroundedFailure | None, list[str]]:
    """Parse and validate, saying *which* way it failed rather than only that it did.

    The two failures are different problems with different causes. A reply that does not
    parse means the schema was not held to. A reply that parses but cites evidence it was
    never given means the schema was held to and the answer is still unsupported -- the
    failure that gets worse as models get smaller, and the one that a single "invalid"
    counter would hide.

    Returns the response when it is usable, otherwise `"schema_violation"` or
    `"valid_but_unsupported"` alongside the reasons.
    """

    json_str = _extract_json_payload(raw_text)
    try:
        data = json.loads(json_str)
        response = GroundedModelResponse.model_validate(data)
    except Exception as error:
        return None, "schema_violation", [f"malformed model JSON or schema mismatch: {error}"]

    errors: list[str] = []
    for paragraph in response.paragraphs:
        for cid in paragraph.citation_ids:
            if cid not in allowed_citations:
                errors.append(f"model cited unknown or un-retrieved source: {cid}")

    for claim in response.claims:
        for cid in claim.citation_ids:
            if cid not in allowed_citations:
                errors.append(f"model cited unknown or un-retrieved source: {cid}")

    if errors:
        return None, "valid_but_unsupported", errors
    return response, None, []


def parse_and_validate_grounded_response(
    raw_text: str,
    allowed_citations: set[str],
) -> tuple[GroundedModelResponse | None, list[str]]:
    """Parse JSON and validate that all cited sources are present in allowed_citations."""

    response, _failure, errors = classify_grounded_response(raw_text, allowed_citations)
    return response, errors


def _finalise(
    evidence_dir: Path, result: AskRunResult, *, text_may_have_been_sent: bool = False
) -> AskRunResult:
    """Persist a terminal result, or fail loudly rather than silently.

    Every ending goes through here. Before this existed, the writes after the model call
    sat outside every guard, so a filesystem failure escaped `run_grounded_ask` with the
    archive's text already sent, no result on disk, and no warning shown -- because the
    warning is driven by the returned result. Reproduced with a simulated full disk.
    """

    try:
        _write_json(evidence_dir / "result.json", result.model_dump(mode="json"))
    except OSError as error:
        raise AskEvidenceUnwritableError(
            f"the run ended but its record could not be written to {evidence_dir}: "
            f"{type(error).__name__}: {error}",
            model=result.model,
            text_may_have_been_sent=text_may_have_been_sent,
        ) from error
    return result


def _write_json(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(temporary, path)


def run_grounded_ask(
    query: str,
    *,
    home: Path | None = None,
    max_sources: int = 8,
) -> AskRunResult:
    """Execute a grounded question workflow over local Archiv evidence."""

    if not query.strip():
        raise ValueError("query cannot be empty")

    layout = ArchivLayout.resolve(home)
    layout.ensure()
    model_config = load_model_config(layout.root)
    run_id = uuid4().hex
    evidence_dir = layout.runs / "ask" / run_id
    evidence_dir.mkdir(parents=True, exist_ok=False)

    # Tracks whether the archive's text has actually left this machine yet, so a failure
    # after that point can say so. Every ending reads it; exactly one place sets it.
    text_may_have_been_sent = False

    if model_config.adapter == "disabled":
        result = AskRunResult(
            run_id=run_id,
            status=RunStatus.BLOCKED_BY_POLICY,
            query=query,
            evidence_dir=str(evidence_dir),
            model=model_config,
            text_may_have_been_sent=text_may_have_been_sent,
            errors=["model use is disabled; Archiv will not select a hidden fallback"],
        )
        return _finalise(evidence_dir, result, text_may_have_been_sent=text_may_have_been_sent)

    if model_config.adapter == "remote-evaluation":
        # Checked here as well as inside the adapter, and before anything is retrieved
        # or written, so an unmarked archive never even builds a prompt out of its own
        # documents. The adapter keeps its own check because it is the thing that opens
        # the socket; this one exists so the refusal is recorded as policy rather than
        # arriving as a generic failure from the call below.
        try:
            check_evaluation_opt_in(layout.root)
        except EvaluationNotEnabledError as error:
            result = AskRunResult(
                run_id=run_id,
                status=RunStatus.BLOCKED_BY_POLICY,
                query=query,
                evidence_dir=str(evidence_dir),
                model=model_config,
                text_may_have_been_sent=text_may_have_been_sent,
                errors=[str(error)],
            )
            return _finalise(evidence_dir, result, text_may_have_been_sent=text_may_have_been_sent)

    try:
        retrieval = retrieve_evidence(query, home=layout.root, evidence_limit=max_sources)
        _write_json(
            evidence_dir / "retrieval.json",
            retrieval.diagnostics.model_dump(mode="json"),
        )
    except Exception as error:
        # Nothing has been sent at this point, so this is not a disclosure -- but an
        # escape here used to leave a run directory with nothing in it, and `runs/` is
        # terminal append-only evidence. A run that happened leaves a record of having
        # happened.
        result = AskRunResult(
            run_id=run_id,
            status=RunStatus.FAILED,
            query=query,
            evidence_dir=str(evidence_dir),
            model=model_config,
            text_may_have_been_sent=text_may_have_been_sent,
            errors=[f"evidence retrieval failed: {type(error).__name__}: {error}"],
        )
        return _finalise(evidence_dir, result, text_may_have_been_sent=text_may_have_been_sent)

    citations_map: dict[str, SearchResult] = {}
    retrieved_citations: list[Citation] = []
    errors: list[str] = []

    # A new checker, so every file is read again rather than taken from the search above.
    checker = CitationChecker(layout.root)
    for index, res in enumerate(retrieval.results, start=1):
        cid = f"CIT-{index}"
        validation = checker.check(res.citation, res.text)
        if not validation.valid:
            errors.append(
                f"retrieved source {res.citation.source_name} failed citation validation: "
                + "; ".join(validation.errors)
            )
            continue
        citations_map[cid] = res
        retrieved_citations.append(res.citation)

    if errors:
        result = AskRunResult(
            run_id=run_id,
            status=RunStatus.FAILED,
            query=query,
            evidence_dir=str(evidence_dir),
            model=model_config,
            text_may_have_been_sent=text_may_have_been_sent,
            retrieved_citations=retrieved_citations,
            retrieval_diagnostics=retrieval.diagnostics,
            errors=errors,
        )
        return _finalise(evidence_dir, result, text_may_have_been_sent=text_may_have_been_sent)

    if not citations_map:
        grounded_resp = GroundedModelResponse(
            insufficient_evidence=[f"No matching evidence found in Archiv for query: {query}"]
        )
        result = AskRunResult(
            run_id=run_id,
            status=RunStatus.SUCCEEDED,
            query=query,
            evidence_dir=str(evidence_dir),
            model=model_config,
            text_may_have_been_sent=text_may_have_been_sent,
            retrieved_citations=[],
            retrieval_diagnostics=retrieval.diagnostics,
            grounded_response=grounded_resp.model_dump(mode="json"),
        )
        return _finalise(evidence_dir, result, text_may_have_been_sent=text_may_have_been_sent)

    prompt = build_grounding_prompt(query, citations_map, retrieval.diagnostics.selections)
    _write_json(
        evidence_dir / "request.json",
        {
            "schema_version": "1",
            "run_id": run_id,
            "query": query,
            "prompt": prompt,
            "allowed_citations": list(citations_map.keys()),
            "model": model_config.model_dump(mode="json"),
        },
    )

    raw_response: str | None = None
    try:
        # Built inside the guard, not before it. A failure here -- an adapter that
        # refuses to be constructed, or one whose configuration is rejected -- would
        # otherwise escape with no run result at all, which is worse than an unstamped
        # one: there would be nothing on disk saying what was attempted.
        if model_config.provenance == "remote-evaluation":
            # Decide, write it down, then act on it -- in that order. Writing the result
            # of the check meant a refused run left no cost record at all, and a refusal
            # is the run somebody comes back to asking what the ceiling was.
            spend = decide_spend(prompt, layout.root)
            _write_json(
                evidence_dir / "cost.json",
                summarise_spend([spend]).model_dump(mode="json"),
            )
            if spend.refused_because is not None:
                result = AskRunResult(
                    run_id=run_id,
                    status=RunStatus.BLOCKED_BY_POLICY,
                    query=query,
                    evidence_dir=str(evidence_dir),
                    model=model_config,
                    text_may_have_been_sent=text_may_have_been_sent,
                    retrieved_citations=retrieved_citations,
                    retrieval_diagnostics=retrieval.diagnostics,
                    errors=[spend.explanation],
                )
                return _finalise(
                    evidence_dir, result, text_may_have_been_sent=text_may_have_been_sent
                )

        adapter = build_model_adapter(model_config, layout.root)
        # Set before the call, not after. Once this line is passed there is no way to be
        # certain the request did not reach the provider, and over-reporting "the text
        # may have left this machine" is the only safe direction to be wrong in.
        text_may_have_been_sent = True
        try:
            structured = request_grounded_response(adapter, prompt, set(citations_map.keys()))
        finally:
            # In a finally, because a call that failed was still paid for and still used
            # the tokens it used. Recording usage only for runs that worked would leave
            # the expensive failures invisible.
            usage = usage_payload(adapter)
            if usage is not None:
                _write_json(evidence_dir / "usage.json", usage)
            # Replaces the decision written before the call with what actually happened
            # across every attempt. The gate runs per attempt, so a run allowed to send
            # and then stopped has more than one answer -- and the earlier file recorded
            # only the first, which said the spending was allowed.
            spent = spend_payload(adapter)
            if spent is not None:
                _write_json(evidence_dir / "cost.json", spent)
        _write_json(
            evidence_dir / "structured_output.json",
            structured.record.model_dump(mode="json"),
        )
        raw_response = json.dumps(
            structured.response.model_dump(mode="json") if structured.response else {},
            indent=2,
            sort_keys=True,
        )
    except SpendRefusedError as error:
        # A ceiling reached part-way through is the same boundary as one reached before
        # the first attempt, and is recorded the same way. Caught ahead of the general
        # case below, which would otherwise report a policy stop as a broken product.
        # `text_may_have_been_sent` is left exactly as it is: an earlier attempt did
        # reach the model, and the disclosure has nothing to do with the refusal.
        result = AskRunResult(
            run_id=run_id,
            status=RunStatus.BLOCKED_BY_POLICY,
            query=query,
            evidence_dir=str(evidence_dir),
            model=model_config,
            text_may_have_been_sent=text_may_have_been_sent,
            retrieved_citations=retrieved_citations,
            retrieval_diagnostics=retrieval.diagnostics,
            errors=[str(error)],
        )
        return _finalise(evidence_dir, result, text_may_have_been_sent=text_may_have_been_sent)
    except Exception as error:
        result = AskRunResult(
            run_id=run_id,
            status=RunStatus.FAILED,
            query=query,
            evidence_dir=str(evidence_dir),
            model=model_config,
            text_may_have_been_sent=text_may_have_been_sent,
            retrieved_citations=retrieved_citations,
            retrieval_diagnostics=retrieval.diagnostics,
            errors=[f"model request failed: {type(error).__name__}: {error}"],
        )
        return _finalise(evidence_dir, result, text_may_have_been_sent=text_may_have_been_sent)

    parsed_response = structured.response
    parse_errors = list(structured.errors)

    try:
        (evidence_dir / "model_response.txt").write_text(raw_response, encoding="utf-8")
    except OSError as error:
        # The transcript is useful, but the result is the record. Losing the transcript
        # is worth reporting inside the result; losing the whole run over it is not.
        parse_errors.append(
            f"model response transcript could not be written: {type(error).__name__}: {error}"
        )

    if parse_errors or parsed_response is None:
        result = AskRunResult(
            run_id=run_id,
            status=RunStatus.PARTIALLY_PRODUCED_BUT_INVALID,
            query=query,
            evidence_dir=str(evidence_dir),
            model=model_config,
            text_may_have_been_sent=text_may_have_been_sent,
            retrieved_citations=retrieved_citations,
            retrieval_diagnostics=retrieval.diagnostics,
            raw_model_response=raw_response,
            errors=parse_errors or ["failed to parse model response"],
        )
        return _finalise(evidence_dir, result, text_may_have_been_sent=text_may_have_been_sent)

    result = AskRunResult(
        run_id=run_id,
        status=RunStatus.SUCCEEDED,
        query=query,
        evidence_dir=str(evidence_dir),
        model=model_config,
        text_may_have_been_sent=text_may_have_been_sent,
        retrieved_citations=retrieved_citations,
        retrieval_diagnostics=retrieval.diagnostics,
        passages=list(citations_map.values()),
        raw_model_response=raw_response,
        grounded_response=parsed_response.model_dump(mode="json"),
    )
    return _finalise(evidence_dir, result, text_may_have_been_sent=text_may_have_been_sent)
