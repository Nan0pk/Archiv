"""Decide how much of each selected document goes to the model.

A match is often one line or one cell: the title above the answer, or the word "Security"
without the amount beside it. So each match is sent with what surrounds it, and a document
may supply several matches. A match can also be a whole page, of which only a part is needed.

The total is limited, because a model reads only so much at once and some servers cut a
longer question short without saying so. Ollama, for one, keeps about 4,000 tokens on a
computer with less than 24 GB of graphics memory (https://docs.ollama.com/context-length).
"""

from __future__ import annotations

import json
import re
from collections import Counter
from collections.abc import Iterable
from pathlib import Path
from sqlite3 import Connection, Row
from typing import Final, NamedTuple, cast

from archiv.contracts import Citation, SearchResult
from archiv.search.cells import CellPosition, cell_position
from archiv.search.index import search_index_path
from archiv.search.schema import connect_index
from archiv.search.service import CitationChecker
from archiv.storage.layout import ArchivLayout

EVIDENCE_BYTES: Final[int] = 6000
"""How much text from documents may be sent with one question.

Counted in UTF-8 bytes rather than characters: Arabic or Urdu text takes both more bytes
and more tokens for each character than English does.
"""
PLACES_PER_DOCUMENT: Final[int] = 4
LONG_PASSAGE_BYTES: Final[int] = 400
"""A passage at least this long stands on its own, so nothing around it is added."""
SHORTEST_PART_BYTES: Final[int] = 600
"""A long passage is cut to no less than this. Eight documents fit even if each is cut."""
NEARBY_LINES: Final[int] = 4
NEARBY_CELLS: Final[int] = 200


def result_from_row(row: Row) -> SearchResult:
    """One indexed passage. The caller checks the citation before using it."""

    return SearchResult(
        text=str(row["text"]),
        rank=0.0,
        citation=Citation(
            segment_id=str(row["segment_id"]),
            segment_index=int(row["segment_index"]),
            object_sha256=str(row["object_sha256"]),
            source_name=str(row["source_name"]),
            media_type=str(row["media_type"]),
            kind=str(row["kind"]),
            locator=cast(dict[str, object], json.loads(str(row["locator_json"]))),
            normalized_path=str(row["normalized_path"]),
            normalized_sha256=str(row["normalized_sha256"]),
            text_sha256=str(row["text_sha256"]),
        ),
    )


def _cell_of(result: SearchResult) -> CellPosition | None:
    return cell_position(result.citation.locator, result.citation.kind)


def _sent_bytes(result: SearchResult) -> int:
    """About how much a passage adds to the question, with the label printed beside it.

    A label such as ``B [CIT-12] |`` is short, but takes a model about ten tokens, as many
    as 40 letters of ordinary text.
    """

    return len(result.text.encode("utf-8")) + 40


def _cells_around(
    connection: Connection, place: SearchResult, position: CellPosition
) -> list[SearchResult]:
    """The rest of a cell's row and the headings above it, nearest column first."""

    citation = place.citation
    rows = connection.execute(
        """
        SELECT * FROM segments WHERE object_sha256 = :object AND (
            segment_index BETWEEN :index - :reach AND :index + :reach
            OR rowid IN (
                SELECT rowid FROM segments
                WHERE object_sha256 = :object AND json_extract(locator_json, '$.sheet') = :sheet
                ORDER BY segment_index LIMIT :reach
            )
        )
        """,
        {
            "object": citation.object_sha256,
            "index": citation.segment_index,
            "sheet": position.table,
            "reach": NEARBY_CELLS,
        },
    ).fetchall()
    by_row: dict[int, list[tuple[int, Row]]] = {}
    for row in rows:
        found = cell_position(json.loads(str(row["locator_json"])), str(row["kind"]))
        if found is not None and found.table == position.table:
            by_row.setdefault(found.row, []).append((found.column, row))
    own_row = by_row.get(position.row, [])
    # The first row that is about as full as this one: above it there may be a title.
    heading_row = next(
        (number for number in sorted(by_row) if 2 * len(by_row[number]) >= len(own_row)),
        position.row,
    )
    headings = by_row[heading_row] if heading_row != position.row else []
    nearest = sorted(
        [(abs(column - position.column), 0, column, cell) for column, cell in own_row]
        + [(abs(column - position.column), 1, column, cell) for column, cell in headings],
        key=lambda entry: entry[:3],
    )
    return [result_from_row(cell) for *_, cell in nearest]


def _lines_around(connection: Connection, place: SearchResult) -> list[SearchResult]:
    """The passages just after and just before a short one, nearest first."""

    if len(place.text.encode("utf-8")) >= LONG_PASSAGE_BYTES:
        return []
    index = place.citation.segment_index
    rows = connection.execute(
        "SELECT * FROM segments WHERE object_sha256 = ? AND segment_index BETWEEN ? AND ?",
        (place.citation.object_sha256, index - NEARBY_LINES, index + NEARBY_LINES),
    ).fetchall()
    return sorted(
        (result for result in map(result_from_row, rows) if _cell_of(result) is None),
        key=lambda result: (
            abs(result.citation.segment_index - index),
            result.citation.segment_index < index,
        ),
    )


def best_part(text: str, words: Iterable[str], size: int) -> tuple[int, int]:
    """Where the stretch of a long text starts and ends that holds the most of these words."""

    lead = size // 4
    longest_first = sorted(map(re.escape, words), key=len, reverse=True)
    found = [
        (match.start(), match[0].lower())
        for match in re.finditer("|".join(longest_first) or r"(?!)", text, re.IGNORECASE)
    ]
    inside: Counter[str] = Counter()
    first = most = start = 0
    for position, word in found:
        inside[word] += 1
        while position - found[first][0] > size - 2 * lead:
            inside[found[first][1]] -= 1
            first += 1
        distinct = sum(count > 0 for count in inside.values())
        if distinct > most:
            most, start = distinct, found[first][0]
    start = max(0, min(start - lead, len(text) - size))
    end = min(len(text), start + size)
    # Do not start or end in the middle of a word.
    if start and (gap := re.search(r"\s", text[start:end])):
        start += gap.end()
    if end < len(text) and (tail := re.search(r"\s\S*$", text[start:end])):
        end = start + tail.start()
    return start, end


class Chosen(NamedTuple):
    document: int
    passage: SearchResult
    part: tuple[int, int] | None
    """Where the part to send starts and ends, if the passage is too long to send whole."""


def _cut_to_fit(passage: SearchResult, words: Iterable[str], room: int) -> tuple[int, int] | None:
    """Which part of a passage to send in this much room, or None if none is worth sending."""

    size = _sent_bytes(passage)
    if size <= room:
        return 0, len(passage.text)
    if room < SHORTEST_PART_BYTES or size < SHORTEST_PART_BYTES:
        return None
    return best_part(passage.text, words, len(passage.text) * (room - 40) // size)


def select_passages(
    documents: list[tuple[list[SearchResult], set[str]]],
    *,
    home: Path | None,
    checker: CitationChecker,
) -> list[Chosen]:
    """Pick the passages to send, from each document's matches and the words that found them.

    Matches are given best first. The best one of every document is sent, then what
    surrounds it, then the next matches and what surrounds those, sharing ``EVIDENCE_BYTES``
    fairly between the documents. A passage too long for its share is cut to the part that
    holds the words searched for. Every passage keeps its own exact citation, which is for
    the whole passage. They come back document by document, in reading order.
    """

    chosen: dict[str, Chosen] = {}
    left = EVIDENCE_BYTES
    with connect_index(search_index_path(ArchivLayout.resolve(home))) as connection:
        for turn in range(PLACES_PER_DOCUMENT):
            waiting = [
                (n, places[turn]) for n, (places, _) in enumerate(documents) if places[turn:]
            ]
            for position, (number, place) in enumerate(waiting):
                share = left // (len(waiting) - position)
                if turn == 0:
                    share = min(left, max(share, SHORTEST_PART_BYTES))
                cell = _cell_of(place)
                around = (
                    _cells_around(connection, place, cell)
                    if cell is not None
                    else _lines_around(connection, place)
                )
                for passage in (place, *around):
                    identity = passage.citation.segment_id
                    if identity in chosen:
                        continue
                    part = _cut_to_fit(passage, documents[number][1], share)
                    if part is None or not checker.check(passage.citation, passage.text).valid:
                        continue
                    whole = part == (0, len(passage.text))
                    used = _sent_bytes(passage)
                    if not whole:
                        used = min(used, share)
                    chosen[identity] = Chosen(number, passage, None if whole else part)
                    share -= used
                    left -= used

    return sorted(chosen.values(), key=lambda c: (c.document, c.passage.citation.segment_index))
