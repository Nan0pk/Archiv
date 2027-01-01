"""Literal full-text retrieval, exact citations, and integrity validation."""

from __future__ import annotations

import json
from dataclasses import dataclass
from itertools import chain
from pathlib import Path
from typing import cast

from archiv.contracts import Citation, CitationValidation, NormalizedDocument, SearchResult
from archiv.hashing import sha256_bytes, sha256_file
from archiv.search.across_lines import rows_across_lines
from archiv.search.index import search_index_path, segment_id_for
from archiv.search.schema import connect_index
from archiv.storage.layout import ArchivLayout


def _literal_match(query: str) -> str:
    value = query.strip()
    if not value:
        raise ValueError("query must not be empty")
    return '"' + value.replace('"', '""') + '"'


@dataclass(frozen=True, slots=True)
class _CheckedDocument:
    """What checking a citation needs to know about one normalized document.

    The text itself is left out, because a question can touch hundreds of documents and
    all their text together would not fit in memory beside a local model.
    """

    sha256: str
    object_sha256: str
    source_name: str
    media_type: str
    kind: str
    segments: tuple[tuple[str, str], ...]
    """For each segment, its locator as JSON and the SHA-256 of its text."""


class CitationChecker:
    """Checks citations, reading each stored file once however many citations point at it.

    Use one for a single question, then drop it. It trusts what it has already read, so
    keeping one for longer would miss a file that changed in the meantime.
    """

    def __init__(self, home: Path | None = None) -> None:
        self._layout = ArchivLayout.resolve(home)
        self._originals: dict[str, str | None] = {}
        self._documents: dict[str, _CheckedDocument | None] = {}

    def _original_sha256(self, object_sha256: str) -> str | None:
        """The digest of the stored original as it is now, or None if it is missing."""

        if object_sha256 not in self._originals:
            path = self._layout.original_path(object_sha256)
            self._originals[object_sha256] = sha256_file(path) if path.is_file() else None
        return self._originals[object_sha256]

    def _normalized_path(self, object_sha256: str) -> Path:
        return self._layout.derived_root(object_sha256) / "normalized" / "document.json"

    def _document(self, object_sha256: str) -> _CheckedDocument | None:
        """The stored normalized document, or None if it is missing."""

        if object_sha256 not in self._documents:
            path = self._normalized_path(object_sha256)
            self._documents[object_sha256] = _read_document(path) if path.is_file() else None
        return self._documents[object_sha256]

    def check(self, citation: Citation, text: str | None = None) -> CitationValidation:
        """Verify a citation against canonical bytes and normalized segment evidence.

        Given ``text`` as well, also verify that it is exactly the text the citation is for.
        """

        errors: list[str] = []
        if text is not None and sha256_bytes(text.encode("utf-8")) != citation.text_sha256:
            errors.append("text is not the cited text")
        original_sha256 = self._original_sha256(citation.object_sha256)
        if original_sha256 is None:
            errors.append("canonical original is missing")
        elif original_sha256 != citation.object_sha256:
            errors.append("canonical original hash mismatch")

        expected_normalized = self._normalized_path(citation.object_sha256)
        if Path(citation.normalized_path).resolve() != expected_normalized.resolve():
            errors.append("normalized path is not canonical for the object")
        document = self._document(citation.object_sha256)
        if document is None:
            errors.append("normalized document is missing")
            return CitationValidation(valid=False, errors=errors)
        if document.sha256 != citation.normalized_sha256:
            errors.append("normalized document hash mismatch")
            return CitationValidation(valid=False, errors=errors)

        if document.object_sha256 != citation.object_sha256:
            errors.append("normalized object digest mismatch")
        if document.source_name != citation.source_name:
            errors.append("source name mismatch")
        if document.media_type != citation.media_type:
            errors.append("media type mismatch")
        if document.kind != citation.kind:
            errors.append("kind mismatch")
        if citation.segment_index >= len(document.segments):
            errors.append("segment index is out of range")
            return CitationValidation(valid=False, errors=errors)

        locator_json, text_sha256 = document.segments[citation.segment_index]
        expected_segment_id = segment_id_for(
            citation.object_sha256,
            citation.segment_index,
            locator_json,
            text_sha256,
        )
        if json.loads(locator_json) != citation.locator:
            errors.append("segment locator mismatch")
        if text_sha256 != citation.text_sha256:
            errors.append("segment text hash mismatch")
        if expected_segment_id != citation.segment_id:
            errors.append("segment identifier mismatch")
        return CitationValidation(valid=not errors, errors=errors)


def _read_document(path: Path) -> _CheckedDocument:
    # Hashed and parsed from the same bytes, so the digest is of what was parsed.
    data = path.read_bytes()
    document = NormalizedDocument.model_validate_json(data)
    return _CheckedDocument(
        sha256=sha256_bytes(data),
        object_sha256=document.object_sha256,
        source_name=document.source_name,
        media_type=document.media_type,
        kind=document.kind,
        segments=tuple(
            (
                json.dumps(segment.locator, sort_keys=True, separators=(",", ":")),
                sha256_bytes(segment.text.encode("utf-8")),
            )
            for segment in document.segments
        ),
    )


def search_documents(
    query: str,
    *,
    home: Path | None = None,
    source_name: str | None = None,
    media_type: str | None = None,
    kind: str | None = None,
    object_sha256: str | None = None,
    limit: int = 20,
    checker: CitationChecker | None = None,
    across_lines: bool = False,
) -> list[SearchResult]:
    """Search literal text and return only independently validated citations.

    With ``across_lines``, a phrase that runs over the end of a line is found too. Each line
    that holds a part of it is a result of its own, in order, after the ones that hold all of it.

    Pass one ``checker`` to every search made for the same question, so a file found by
    several of them is read once rather than once for each match.
    """

    if limit < 1 or limit > 100:
        raise ValueError("limit must be between 1 and 100")
    layout = ArchivLayout.resolve(home)
    path = search_index_path(layout)
    if not path.is_file():
        raise FileNotFoundError("search index missing; run rebuild-search-index")

    clauses = [""]
    values: list[str] = []
    for column, value in (
        ("source_name", source_name),
        ("media_type", media_type),
        ("kind", kind),
        ("object_sha256", object_sha256),
    ):
        if value is not None:
            clauses.append(f"s.{column} = ?")
            values.append(value)
    where = " AND ".join(clauses)

    statement = f"""
        SELECT s.*, bm25(segments_fts) AS rank
        FROM segments_fts
        JOIN segments AS s ON s.rowid = segments_fts.rowid
        WHERE segments_fts MATCH ? {where}
        ORDER BY rank, s.segment_id
        LIMIT ?
    """
    with connect_index(path) as connection:
        rows = connection.execute(statement, (_literal_match(query), *values, limit)).fetchall()
        ranked = [(row, float(row["rank"])) for row in rows]
        if across_lines and len(rows) < limit:
            seen = {str(row["segment_id"]) for row in rows}
            for row in chain.from_iterable(rows_across_lines(connection, query, where, values)):
                if len(ranked) < limit and str(row["segment_id"]) not in seen:
                    seen.add(str(row["segment_id"]))
                    ranked.append((row, 0.0))

    checker = checker or CitationChecker(home)
    results: list[SearchResult] = []
    for row, rank in ranked:
        locator = cast(
            dict[str, object],
            json.loads(str(row["locator_json"])),
        )
        citation = Citation(
            segment_id=str(row["segment_id"]),
            segment_index=int(row["segment_index"]),
            object_sha256=str(row["object_sha256"]),
            source_name=str(row["source_name"]),
            media_type=str(row["media_type"]),
            kind=str(row["kind"]),
            locator=locator,
            normalized_path=str(row["normalized_path"]),
            normalized_sha256=str(row["normalized_sha256"]),
            text_sha256=str(row["text_sha256"]),
        )
        text = str(row["text"])
        validation = checker.check(citation, text)
        if not validation.valid:
            raise RuntimeError(
                "search index contains an invalid citation: " + "; ".join(validation.errors)
            )
        results.append(SearchResult(text=text, rank=rank, citation=citation))
    return results


def count_matches(query: str, *, home: Path | None = None) -> int:
    """How many passages hold the literal text, or a part of it that runs over a line end."""

    path = search_index_path(ArchivLayout.resolve(home))
    if not path.is_file():
        raise FileNotFoundError("search index missing; run rebuild-search-index")
    with connect_index(path) as connection:
        rows = connection.execute(
            "SELECT rowid FROM segments_fts WHERE segments_fts MATCH ?", (_literal_match(query),)
        ).fetchall()
        across = chain.from_iterable(rows_across_lines(connection, query))
        return len({int(row["rowid"]) for row in (*rows, *across)})


def validate_citation(
    citation: Citation,
    *,
    home: Path | None = None,
) -> CitationValidation:
    """Verify a citation against canonical bytes and normalized segment evidence."""

    return CitationChecker(home).check(citation)


def read_source_excerpt(
    citation: Citation,
    *,
    home: Path | None = None,
) -> str:
    """Return exact normalized source text only after citation validation."""

    validation = validate_citation(citation, home=home)
    if not validation.valid:
        raise ValueError("invalid citation: " + "; ".join(validation.errors))
    document = NormalizedDocument.model_validate_json(
        Path(citation.normalized_path).read_text(encoding="utf-8")
    )
    return document.segments[citation.segment_index].text
