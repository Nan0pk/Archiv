"""Generate cited DOCX reports from validated Archiv search results."""

from __future__ import annotations

import json
import os
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from types import MappingProxyType
from uuid import uuid4

from docx.document import Document
from docx.enum.table import WD_CELL_VERTICAL_ALIGNMENT, WD_TABLE_ALIGNMENT
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.shared import Pt

from archiv.answers import (
    WHAT_WAS_CHECKED,
    number_sources,
    own_words,
    row_lines,
    source_labels,
    statements,
    things_to_check,
)
from archiv.contracts import Citation, SearchResult
from archiv.grounding_contracts import GroundedModelResponse
from archiv.hashing import sha256_file
from archiv.report_contracts import (
    REQUIRED_REPORT_SECTIONS,
    ReportGenerationResult,
    ReportManifest,
    ReportSource,
    ReportStatus,
)
from archiv.reports.formatting import format_locator, places_by_document
from archiv.reports.template import new_report_document
from archiv.reports.validation import ALSO_SENT, MODEL_FINDINGS, validate_report, write_validation
from archiv.search import CitationChecker, retrieve_evidence, search_documents


def _write_manifest(path: Path, manifest: ReportManifest) -> None:
    path.write_text(
        json.dumps(manifest.model_dump(mode="json"), indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )


def distinct_sources(results: list[SearchResult], *, limit: int) -> list[SearchResult]:
    selected: list[SearchResult] = []
    seen: set[str] = set()
    for result in results:
        digest = result.citation.object_sha256
        if digest in seen:
            continue
        selected.append(result)
        seen.add(digest)
        if len(selected) == limit:
            break
    return selected


def _add_source_overview(document: Document, sources: list[ReportSource]) -> None:
    table = document.add_table(rows=1, cols=3)
    table.alignment = WD_TABLE_ALIGNMENT.CENTER
    table.style = "Table Grid"
    headers = ("Citation", "Source", "Location")
    for index, value in enumerate(headers):
        cell = table.rows[0].cells[index]
        cell.text = value
        cell.vertical_alignment = WD_CELL_VERTICAL_ALIGNMENT.CENTER
        for run in cell.paragraphs[0].runs:
            run.bold = True
    for source in sources:
        row = table.add_row().cells
        row[0].text = f"[{source.number}]"
        row[1].text = source.citation.source_name
        row[2].text = source.locator_text


def _provenance_sentence(model_provenance: str) -> str:
    """Plain words for where the prose came from, readable outside Archiv."""

    if model_provenance == "remote-evaluation":
        return (
            "computers not controlled by the archive owner (evaluation mode) — the text "
            "of the passages listed above, cited or not, was sent there"
        )
    if model_provenance == "local-loopback":
        return "the machine holding this archive"
    return "no model was used; this report is retrieved evidence only"


def _build_document(
    *,
    title: str,
    query: str,
    report_id: str,
    sources: list[ReportSource],
    grounded_response: GroundedModelResponse | None = None,
    passages: Mapping[str, SearchResult] = MappingProxyType({}),
    also_sent: Sequence[Citation] = (),
    model_identity: str,
    model_provenance: str,
) -> Document:
    document = new_report_document(title=title, report_id=report_id)

    document.add_heading("Executive Summary", level=1)
    summary = document.add_paragraph()
    if grounded_response:
        summary.add_run(
            f'An AI model wrote the findings below for the request "{query}". It was given '
            f"{len(passages)} passage(s) of your documents and cited {len(sources)}. "
            f"{WHAT_WAS_CHECKED}"
        )
    else:
        summary.add_run(
            f"This report presents {len(sources)} validated source finding(s) for the query "
            f'"{query}". Every excerpt and source location was validated against Archiv\'s '
            "immutable original and normalized evidence before document generation."
        )
    _add_source_overview(document, sources)

    document.add_heading("Findings", level=1)

    if grounded_response:
        paragraphs, claims = statements(grounded_response, passages)
        numbers = number_sources([*paragraphs, *claims])
        for statement in [*paragraphs, *claims]:
            p = document.add_paragraph()
            p.add_run(statement.text)
            run = p.add_run(source_labels(statement, numbers))
            run.bold = True
            run.font.size = Pt(9)

        if remarks := things_to_check([*paragraphs, *claims], passages):
            document.add_heading("Check These First", level=2)
            for item in remarks:
                document.add_paragraph(item, style="List Bullet")

        if grounded_response.insufficient_evidence:
            document.add_heading("Insufficient Evidence & Unresolved Aspects", level=2)
            for item in grounded_response.insufficient_evidence:
                document.add_paragraph(own_words(item, passages), style="List Bullet")

        if grounded_response.contradictions:
            document.add_heading("Contradictions Between Sources", level=2)
            for item in grounded_response.contradictions:
                document.add_paragraph(own_words(item, passages), style="List Bullet")
    else:
        for source in sources:
            document.add_heading(f"Finding {source.number}: {source.citation.source_name}", level=2)
            doc_paragraph = document.add_paragraph()
            doc_paragraph.add_run(source.excerpt)
            citation_run = doc_paragraph.add_run(f" [{source.number}]")
            citation_run.bold = True
            citation_run.font.size = Pt(9)
            locator = document.add_paragraph()
            locator_run = locator.add_run(f"Source location: {source.locator_text}")
            locator_run.italic = True
            locator_run.font.size = Pt(9)

    by_segment = {passage.citation.segment_id: passage for passage in passages.values()}
    appendix_heading = document.add_heading("Source Appendix", level=1)
    appendix_heading.paragraph_format.page_break_before = True
    for source in sources:
        document.add_heading(f"[{source.number}] {source.citation.source_name}", level=2)
        details = (
            ("Location", source.locator_text),
            ("Object SHA-256", source.citation.object_sha256),
            ("Segment ID", source.citation.segment_id),
            ("Normalized SHA-256", source.citation.normalized_sha256),
            ("Text SHA-256", source.citation.text_sha256),
        )
        table = document.add_table(rows=0, cols=2)
        table.style = "Table Grid"
        table.alignment = WD_TABLE_ALIGNMENT.CENTER
        for label, value in details:
            cells = table.add_row().cells
            cells[0].text = label
            cells[1].text = value
            cells[0].paragraphs[0].runs[0].bold = True
        excerpt = document.add_paragraph()
        excerpt.add_run("Validated excerpt: ").bold = True
        excerpt.add_run(source.excerpt)
        row = row_lines(source.citation.segment_id, by_segment)
        if grounded_response and row:
            sent_row = document.add_paragraph()
            sent_row.add_run("Its row, as sent to the model:\n").bold = True
            sent_row.add_run("\n".join(row))

    if also_sent:
        document.add_heading(ALSO_SENT, level=1)
        for line in places_by_document(also_sent):
            document.add_paragraph(line)

    document.add_heading("Provenance", level=1)
    provenance = document.add_paragraph()
    provenance.add_run("Report ID: ").bold = True
    provenance.add_run(report_id)
    provenance.add_run("\nQuery: ").bold = True
    provenance.add_run(query)
    provenance.add_run("\nModel identity: ").bold = True
    provenance.add_run(model_identity)
    provenance.add_run("\nModel ran on: ").bold = True
    provenance.add_run(_provenance_sentence(model_provenance))
    provenance.add_run("\nGeneration policy: ").bold = True
    provenance.add_run(
        "validated citations only; no source mutation; DOCX success requires "
        "independent package validation"
    )

    for paragraph in document.paragraphs:
        paragraph_style = paragraph.style
        if paragraph_style is not None and (paragraph_style.name or "").startswith("Heading"):
            paragraph.paragraph_format.keep_with_next = True
    document.paragraphs[0].alignment = WD_ALIGN_PARAGRAPH.CENTER
    return document


def generate_report(
    query: str,
    output: Path,
    *,
    title: str = "Archiv Evidence Report",
    home: Path | None = None,
    search_limit: int = 50,
    max_sources: int = 8,
    render: bool = False,
    evidence_dir: Path | None = None,
    grounded_response: GroundedModelResponse | None = None,
    model_identity: str,
    model_provenance: str,
) -> ReportGenerationResult:
    """Search Archiv and generate a report from independently validated results.

    Looks for the exact text first, and for its words if that is found nowhere.
    """

    results = search_documents(query, home=home, limit=search_limit)
    if not results:
        evidence = retrieve_evidence(query, home=home, evidence_limit=max_sources)
        results = [
            result
            for result, selection in zip(
                evidence.results, evidence.diagnostics.selections, strict=True
            )
            if selection.role == "best"
        ]
    return generate_report_from_results(
        results,
        output,
        query=query,
        title=title,
        home=home,
        max_sources=max_sources,
        render=render,
        evidence_dir=evidence_dir,
        grounded_response=grounded_response,
        model_identity=model_identity,
        model_provenance=model_provenance,
    )


def generate_report_from_results(
    results: list[SearchResult],
    output: Path,
    *,
    query: str,
    title: str = "Archiv Evidence Report",
    home: Path | None = None,
    max_sources: int = 8,
    render: bool = False,
    evidence_dir: Path | None = None,
    grounded_response: GroundedModelResponse | None = None,
    model_identity: str,
    model_provenance: str,
) -> ReportGenerationResult:
    """Generate a report from validated results and return only evidence-backed status."""

    if max_sources < 1 or max_sources > 50:
        raise ValueError("max_sources must be between 1 and 50")
    if not results:
        raise ValueError(
            "nothing in your documents matches this request; try words that appear in them"
        )
    # The model's "CIT-3" is the third passage it was given.
    passages = {f"CIT-{number}": result for number, result in enumerate(results, 1)}
    if grounded_response is None:
        selected = distinct_sources(results, limit=max_sources)
    else:
        paragraphs, claims = statements(grounded_response, passages)
        # Only the passages it cited, numbered here once, so that no label can point
        # at another source.
        selected = [passages[cited] for cited in number_sources([*paragraphs, *claims])]
        if not selected and (paragraphs or claims):
            raise ValueError("the model named no source for what it wrote, so no report was made")
        if not selected:
            missing = " ".join(grounded_response.insufficient_evidence)
            raise ValueError(
                "the model found nothing in your documents to report"
                + (f". It said: {own_words(missing, passages)}" if missing else "")
            )

    listed = {result.citation.segment_id for result in selected}
    also_sent = [
        result.citation
        for result in results
        if grounded_response is not None and result.citation.segment_id not in listed
    ]
    checker = CitationChecker(home)
    sources: list[ReportSource] = []
    for number, result in enumerate(selected, 1):
        validation = checker.check(result.citation, result.text)
        if not validation.valid:
            raise ValueError(
                f"search result {number} has an invalid citation: " + "; ".join(validation.errors)
            )
        sources.append(
            ReportSource(
                number=number,
                citation=result.citation,
                excerpt=result.text,
                locator_text=format_locator(result.citation.locator),
            )
        )

    output = output.expanduser().resolve()
    if output.suffix.lower() != ".docx":
        raise ValueError("report output must use the .docx extension")
    output.parent.mkdir(parents=True, exist_ok=True)
    report_id = uuid4().hex
    manifest_path = output.with_suffix(output.suffix + ".manifest.json")
    validation_path = output.with_suffix(output.suffix + ".validation.json")
    temporary = output.with_name(f".{output.name}.{report_id}.tmp")

    document = _build_document(
        title=title,
        query=query,
        report_id=report_id,
        sources=sources,
        grounded_response=grounded_response,
        passages=passages,
        also_sent=also_sent,
        model_identity=model_identity,
        model_provenance=model_provenance,
    )
    document.save(str(temporary))
    os.replace(temporary, output)

    manifest = ReportManifest(
        schema_version="1" if grounded_response is None else MODEL_FINDINGS,
        report_id=report_id,
        title=title,
        query=query,
        generated_at=datetime.now(UTC).isoformat(),
        docx_path=str(output),
        docx_sha256=sha256_file(output),
        required_sections=list(REQUIRED_REPORT_SECTIONS),
        model_identity=model_identity,
        model_provenance=model_provenance,
        sources=sources,
        also_sent=also_sent,
    )
    _write_manifest(manifest_path, manifest)
    report_validation = validate_report(
        output,
        manifest_path,
        home=home,
        render=render,
        evidence_dir=evidence_dir,
    )
    write_validation(validation_path, report_validation)
    status = ReportStatus.SUCCEEDED if report_validation.valid else ReportStatus.FAILED
    return ReportGenerationResult(
        status=status,
        report_id=report_id,
        docx_path=str(output),
        manifest_path=str(manifest_path),
        validation_path=str(validation_path),
        validation=report_validation,
    )
