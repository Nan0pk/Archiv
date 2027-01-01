"""Deterministic local query derivation and explainable evidence selection."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final, cast

from archiv.contracts import (
    EvidenceRetrieval,
    RetrievalDiagnostics,
    RetrievalQueryVariant,
    RetrievalSelection,
    SearchResult,
)
from archiv.search.cells import cell_position
from archiv.search.evidence import result_from_row, select_passages
from archiv.search.index import search_index_path
from archiv.search.schema import connect_index
from archiv.search.service import CitationChecker, search_documents
from archiv.storage.layout import ArchivLayout

_TOKEN_RE: Final[re.Pattern[str]] = re.compile(
    r"[^\W_]+(?:['’.-][^\W_]+)*|\d+(?:[.,:/-]\d+)*",
    re.UNICODE,
)
_STOPWORDS: Final[frozenset[str]] = frozenset(
    {
        "a",
        "about",
        "all",
        "an",
        "and",
        "any",
        "are",
        "as",
        "at",
        "be",
        "because",
        "been",
        "between",
        "by",
        "could",
        "did",
        "do",
        "does",
        "during",
        "for",
        "from",
        "had",
        "has",
        "have",
        "he",
        "her",
        "his",
        "how",
        "if",
        "in",
        "into",
        "is",
        "it",
        "its",
        "made",
        "many",
        "me",
        "much",
        "my",
        "of",
        "on",
        "or",
        "our",
        "prepare",
        "she",
        "should",
        "than",
        "that",
        "the",
        "their",
        "them",
        "then",
        "there",
        "these",
        "they",
        "this",
        "those",
        "to",
        "us",
        "was",
        "we",
        "were",
        "what",
        "when",
        "where",
        "which",
        "who",
        "why",
        "with",
        "would",
        "you",
        "your",
    }
)
_GENERIC_TERMS: Final[frozenset[str]] = frozenset(
    {
        "claim",
        "claims",
        "current",
        "described",
        "details",
        "document",
        "documents",
        "established",
        "evidence",
        "information",
        "missing",
        "policy",
        "project",
        "source",
        "sources",
        "status",
        "work",
    }
)


@dataclass(frozen=True)
class _Concept:
    triggers: frozenset[str]
    queries: tuple[str, ...]


_CONCEPTS: Final[dict[str, _Concept]] = {
    "architecture": _Concept(
        triggers=frozenset({"architecture", "architectural"}),
        queries=("architecture", "approved architecture", "search backend", "content-addressed"),
    ),
    "decisions": _Concept(
        triggers=frozenset({"decision", "decisions", "decided"}),
        queries=("decision", "decided", "approved"),
    ),
    "status": _Concept(
        triggers=frozenset({"overview", "status", "summary"}),
        queries=("project status", "approved and current"),
    ),
    "completed-work": _Concept(
        triggers=frozenset({"complete", "completed", "done", "finished"}),
        queries=("completed work", "completed", "implemented", "delivered"),
    ),
    "unfinished-work": _Concept(
        triggers=frozenset(
            {"incomplete", "outstanding", "pending", "remains", "unfinished", "unresolved"}
        ),
        queries=("unfinished work", "unresolved", "remains unresolved", "not yet"),
    ),
    "risks": _Concept(
        triggers=frozenset({"mitigation", "risk", "risks"}),
        queries=("risk", "risks", "mitigation", "likelihood", "impact"),
    ),
    "contradictions": _Concept(
        triggers=frozenset(
            {"conflict", "conflicting", "conflicts", "contradiction", "contradictions"}
        ),
        queries=("requires", "not approved", "superseded", "according to"),
    ),
    "dates-and-deadlines": _Concept(
        triggers=frozenset(
            {"date", "dates", "deadline", "deadlines", "due", "schedule", "scheduled"}
        ),
        queries=(
            "date",
            "deadline",
            "due",
            "approval date",
            "review date",
            "start date",
            "approved on",
        ),
    ),
    "numerical-claims": _Concept(
        triggers=frozenset({"number", "numbers", "numeric", "numerical", "quantitative"}),
        queries=("budget", "target", "tests", "files", "likelihood", "impact"),
    ),
}


@dataclass(frozen=True)
class _QuerySpec:
    kind: str
    query: str
    weight: int


@dataclass
class _SourceCandidate:
    score: float = 0.0
    best_result: SearchResult | None = None
    best_result_score: float = float("-inf")
    matched_queries: set[str] = field(default_factory=lambda: set[str]())
    places: dict[str, tuple[float, SearchResult]] = field(
        default_factory=lambda: dict[str, tuple[float, SearchResult]]()
    )
    """Every match in this document with its score, summed over the queries that found it."""

    def best_first(self) -> list[SearchResult]:
        ranked = sorted(
            self.places.values(),
            key=lambda place: (
                place[1] is not self.best_result,
                -place[0],
                place[1].citation.segment_index,
            ),
        )
        return [result for _, result in ranked]


def _tokens(objective: str) -> list[str]:
    return [match.group(0).casefold() for match in _TOKEN_RE.finditer(objective)]


def _append_variant(
    variants: list[_QuerySpec],
    seen: set[str],
    *,
    kind: str,
    query: str,
    weight: int,
) -> None:
    compact = " ".join(query.split()).strip()
    key = compact.casefold()
    if not compact or key in seen:
        return
    variants.append(_QuerySpec(kind=kind, query=compact, weight=weight))
    seen.add(key)


def derive_query_variants(objective: str) -> tuple[list[_QuerySpec], list[str], list[str]]:
    """Derive a stable bounded set of literal searches from one objective."""

    value = objective.strip()
    if not value:
        raise ValueError("query cannot be empty")

    tokens = _tokens(value)
    variants: list[_QuerySpec] = []
    seen: set[str] = set()
    _append_variant(variants, seen, kind="exact-objective", query=value, weight=120)

    phrase_tokens = [token for token in tokens if token not in _STOPWORDS]
    phrase_count = 0
    for size in (3, 2):
        for index in range(0, max(0, len(phrase_tokens) - size + 1)):
            phrase = phrase_tokens[index : index + size]
            if all(token in _GENERIC_TERMS for token in phrase):
                continue
            _append_variant(
                variants,
                seen,
                kind=f"derived-{size}-term-phrase",
                query=" ".join(phrase),
                weight=80,
            )
            phrase_count += 1
            if phrase_count >= 6:
                break
        if phrase_count >= 6:
            break

    derived_terms: list[str] = []
    for token in tokens:
        if token in _STOPWORDS or token in _GENERIC_TERMS or len(token) < 2:
            continue
        if token not in derived_terms:
            derived_terms.append(token)
        if len(derived_terms) == 8:
            break
    for term in derived_terms:
        _append_variant(variants, seen, kind="derived-term", query=term, weight=60)

    token_set = set(tokens)
    triggered_concepts: list[str] = []
    for name, concept in _CONCEPTS.items():
        if token_set.isdisjoint(concept.triggers):
            continue
        triggered_concepts.append(name)
        for query in concept.queries:
            _append_variant(
                variants,
                seen,
                kind=f"concept:{name}",
                query=query,
                weight=90,
            )

    return variants[:24], derived_terms, triggered_concepts


_TOGETHER_KIND: Final[str] = "words-together"
_TOGETHER_WEIGHT: Final[int] = 120


def _words_together(
    terms: list[str], *, home: Path | None, limit: int, checker: CitationChecker
) -> list[tuple[SearchResult, list[str]]]:
    """The best passages that hold at least two of the words, each with the words it holds.

    The other searches look for one word or phrase each, and their scores are added up per
    document. Without this one, a document with the words in unrelated places scores as well as
    one with a passage that holds them all, and a passage is missed when each of its words is
    common enough to fill its own search with other passages.
    """

    if len(terms) < 2:
        return []
    literals = ['"' + term.replace('"', '""') + '"' for term in terms]
    numbers = range(len(terms))
    holds = ", ".join(
        f"s.rowid IN (SELECT rowid FROM segments_fts WHERE segments_fts MATCH ?) AS holds_{n}"
        for n in numbers
    )
    two_or_more = " + ".join(f"holds_{n}" for n in numbers)
    with connect_index(search_index_path(ArchivLayout.resolve(home))) as connection:
        rows = connection.execute(
            f"""
            SELECT s.*, bm25(segments_fts) AS rank, {holds}
            FROM segments_fts
            JOIN segments AS s ON s.rowid = segments_fts.rowid
            WHERE segments_fts MATCH ? AND {two_or_more} >= 2
            ORDER BY rank, s.segment_id
            LIMIT ?
            """,
            (*literals, " OR ".join(literals), limit),
        ).fetchall()
    found: list[tuple[SearchResult, list[str]]] = []
    for row in rows:
        result = result_from_row(row)
        if checker.check(result.citation, result.text).valid:
            found.append((result, [terms[n] for n in numbers if row[f"holds_{n}"]]))
    return found


_ROW_AWARE_PHRASE_KIND: Final[str] = "row-aware-phrase"
_ROW_AWARE_PHRASE_WEIGHT: Final[int] = 70


def _document_spreadsheet_segments(
    object_sha256: str, kind: str, *, home: Path | None
) -> list[sqlite3.Row]:
    layout = ArchivLayout.resolve(home)
    path = search_index_path(layout)
    with connect_index(path) as connection:
        return connection.execute(
            "SELECT * FROM segments WHERE object_sha256 = ? AND kind = ?",
            (object_sha256, kind),
        ).fetchall()


def _row_aware_phrase_matches(
    phrase: str,
    *,
    home: Path | None,
    limit: int,
    checker: CitationChecker | None = None,
) -> list[SearchResult]:
    """Find a phrase that spans adjacent spreadsheet cells within one row.

    ``search_documents`` (used by ``archiv find``) indexes each normalized
    cell independently and is never modified here. This looks only at
    documents an ordinary single-word search already surfaced, reconstructs
    each candidate row from the segments already in the index (never from
    ``NormalizedTable.rows``, whose blank-row skipping breaks any relationship
    to a segment), and cites the individual cell within a matching row with
    the strongest word overlap -- never a cell whose own text does not
    contain what it is cited for.
    """

    words = [word for word in phrase.casefold().split() if word]
    if len(words) < 2:
        return []

    checker = checker or CitationChecker(home)
    candidate_documents: dict[tuple[str, str], None] = {}
    for word in words:
        for result in search_documents(word, home=home, limit=limit, checker=checker):
            citation = result.citation
            if cell_position(citation.locator, citation.kind) is not None:
                candidate_documents.setdefault((citation.object_sha256, citation.kind), None)

    matches: list[SearchResult] = []
    seen_segment_ids: set[str] = set()
    for object_sha256, kind in candidate_documents:
        rows: dict[tuple[str, int], list[tuple[int, sqlite3.Row]]] = {}
        for row in _document_spreadsheet_segments(object_sha256, kind, home=home):
            locator = cast(dict[str, object], json.loads(str(row["locator_json"])))
            position = cell_position(locator, kind)
            if position is None:
                continue
            sheet, row_number, column_index = position
            rows.setdefault((sheet, row_number), []).append((column_index, row))

        for cells in rows.values():
            if len(cells) < 2:
                continue
            cells.sort(key=lambda entry: entry[0])
            row_text = " ".join(str(cell_row["text"]) for _, cell_row in cells).casefold()
            if phrase.casefold() not in row_text:
                continue
            _, best_row = max(
                cells,
                key=lambda entry: (
                    sum(1 for word in words if word in str(entry[1]["text"]).casefold()),
                    -entry[0],
                ),
            )
            if str(best_row["segment_id"]) in seen_segment_ids:
                continue
            match = result_from_row(best_row)
            if not checker.check(match.citation, match.text).valid:
                continue
            seen_segment_ids.add(match.citation.segment_id)
            matches.append(match)
            if len(matches) >= limit:
                return matches
    return matches


def retrieve_evidence(
    objective: str,
    *,
    home: Path | None = None,
    evidence_limit: int = 8,
    per_query_limit: int = 40,
) -> EvidenceRetrieval:
    """Retrieve source-diverse validated evidence for a natural-language objective."""

    if evidence_limit < 1 or evidence_limit > 50:
        raise ValueError("evidence_limit must be between 1 and 50")
    if per_query_limit < 1 or per_query_limit > 100:
        raise ValueError("per_query_limit must be between 1 and 100")

    variants, derived_terms, triggered_concepts = derive_query_variants(objective)
    sources: dict[str, _SourceCandidate] = {}
    candidate_segments: set[str] = set()
    recorded_variants: list[RetrievalQueryVariant] = []

    checker = CitationChecker(home)
    query_results: list[tuple[_QuerySpec, list[SearchResult]]] = []
    for spec in variants:
        results = search_documents(spec.query, home=home, limit=per_query_limit, checker=checker)
        query_results.append((spec, results))
        if spec.kind.endswith("-term-phrase") and not results:
            row_aware_results = _row_aware_phrase_matches(
                spec.query, home=home, limit=per_query_limit, checker=checker
            )
            if row_aware_results:
                query_results.append(
                    (
                        _QuerySpec(
                            kind=_ROW_AWARE_PHRASE_KIND,
                            query=spec.query,
                            weight=_ROW_AWARE_PHRASE_WEIGHT,
                        ),
                        row_aware_results,
                    )
                )

    for spec, results in query_results:
        recorded_variants.append(
            RetrievalQueryVariant(
                kind=spec.kind,
                query=spec.query,
                weight=spec.weight,
                result_count=len(results),
            )
        )
        seen_sources_for_query: set[str] = set()
        for position, result in enumerate(results):
            citation = result.citation
            candidate_segments.add(citation.segment_id)
            source = sources.setdefault(citation.object_sha256, _SourceCandidate())
            position_bonus = 1.0 / (position + 1)
            if citation.object_sha256 not in seen_sources_for_query:
                source.score += float(spec.weight) + position_bonus
                source.matched_queries.add(spec.query)
                seen_sources_for_query.add(citation.object_sha256)

            information_bonus = min(len(" ".join(result.text.split())), 400) / 1000.0
            result_score = float(spec.weight) + position_bonus + information_bonus
            earlier_score, place = source.places.get(citation.segment_id, (0.0, result))
            source.places[citation.segment_id] = (earlier_score + result_score, place)
            if result_score > source.best_result_score:
                source.best_result = place
                source.best_result_score = result_score

    together = _words_together(derived_terms, home=home, limit=per_query_limit, checker=checker)
    if len(derived_terms) > 1:
        recorded_variants.append(
            RetrievalQueryVariant(
                kind=_TOGETHER_KIND,
                query=" ".join(derived_terms),
                weight=_TOGETHER_WEIGHT,
                result_count=len(together),
            )
        )
    best_together: dict[str, float] = {}
    for position, (result, words) in enumerate(together):
        citation = result.citation
        candidate_segments.add(citation.segment_id)
        source = sources.setdefault(citation.object_sha256, _SourceCandidate())
        source.matched_queries.update(words)
        score = _TOGETHER_WEIGHT * (len(words) - 1) + 1.0 / (position + 1)
        best_together[citation.object_sha256] = max(
            best_together.get(citation.object_sha256, 0.0), score
        )
        earlier_score, place = source.places.get(citation.segment_id, (0.0, result))
        source.places[citation.segment_id] = (earlier_score + score, place)
        if score > source.best_result_score:
            source.best_result = place
            source.best_result_score = score
    for object_sha256, score in best_together.items():
        sources[object_sha256].score += score

    ordered_sources = sorted(
        (source for source in sources.values() if source.best_result is not None),
        key=lambda source: (
            -source.score,
            source.best_result.citation.source_name.casefold()
            if source.best_result is not None
            else "",
            source.best_result.citation.segment_id if source.best_result is not None else "",
        ),
    )
    selected_sources = ordered_sources[:evidence_limit]
    chosen = select_passages(
        [(source.best_first(), source.matched_queries) for source in selected_sources],
        home=home,
        checker=checker,
    )
    selected_results = [passage for _, passage, _ in chosen]
    sent = {passage.citation.object_sha256 for passage in selected_results}
    selections: list[RetrievalSelection] = []
    for _, result, part in chosen:
        source = sources[result.citation.object_sha256]
        place = source.places.get(result.citation.segment_id)
        selections.append(
            RetrievalSelection(
                segment_id=result.citation.segment_id,
                object_sha256=result.citation.object_sha256,
                source_name=result.citation.source_name,
                locator=result.citation.locator,
                rank=result.rank,
                score=round(source.score, 6),
                matched_queries=sorted(source.matched_queries, key=str.casefold),
                role=(
                    "context"
                    if place is None
                    else "best"
                    if place[1] is source.best_result
                    else "match"
                ),
                part=part,
            )
        )
    diagnostics = RetrievalDiagnostics(
        original_objective=objective,
        derived_terms=derived_terms,
        triggered_concepts=triggered_concepts,
        query_variants=recorded_variants,
        evidence_limit=evidence_limit,
        candidate_count=len(candidate_segments),
        selected_count=len(selected_results),
        selections=selections,
        sources_left_out=[
            source.best_result.citation.source_name
            for source in selected_sources
            if source.best_result is not None
            and source.best_result.citation.object_sha256 not in sent
        ],
    )
    return EvidenceRetrieval(results=selected_results, diagnostics=diagnostics)


def sanitized_retrieval_diagnostics(diagnostics: RetrievalDiagnostics) -> dict[str, object]:
    """Return shareable aggregate diagnostics without user text or identifying metadata."""

    variant_counts: dict[str, int] = {}
    for variant in diagnostics.query_variants:
        variant_counts[variant.kind] = variant_counts.get(variant.kind, 0) + 1
    return {
        "schema_version": diagnostics.schema_version,
        "strategy_version": diagnostics.strategy_version,
        "objective_sha256": hashlib.sha256(
            diagnostics.original_objective.encode("utf-8")
        ).hexdigest(),
        "objective_character_count": len(diagnostics.original_objective),
        "derived_term_count": len(diagnostics.derived_terms),
        "triggered_concept_count": len(diagnostics.triggered_concepts),
        "query_variant_counts": variant_counts,
        "query_variant_count": len(diagnostics.query_variants),
        "evidence_limit": diagnostics.evidence_limit,
        "candidate_count": diagnostics.candidate_count,
        "selected_count": diagnostics.selected_count,
        "selection_scores": [selection.score for selection in diagnostics.selections],
        "selection_ranks": [selection.rank for selection in diagnostics.selections],
        "matched_query_counts": [
            len(selection.matched_queries) for selection in diagnostics.selections
        ],
    }
