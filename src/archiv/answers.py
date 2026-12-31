"""Show a model's answer so that a reader can tell what was checked and what was not.

Archiv can check that a cited passage exists and is unchanged. It cannot check that the
passage says what the model claims. So `ask` and `report` show the passage beside the
statement, and point out what a program can notice: a statement without a source, or a
number that the cited passage does not contain.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from typing import Final, NamedTuple

from archiv.contracts import SearchResult
from archiv.grounding_contracts import GroundedModelResponse
from archiv.search.cells import cell_position

NO_SOURCE_GIVEN: Final[str] = "(no source given)"
WHAT_WAS_CHECKED: Final[str] = (
    "Archiv checked that these passages exist and are unchanged. It cannot check that a "
    "passage says what the answer says. Compare them before you rely on the answer."
)

_LABELS = re.compile(r"\[(\s*(?:CIT-)?\d+(?:\s*,\s*(?:CIT-)?\d+)*\s*)\]")
_NUMBER = re.compile(r"(?<!CIT-)(?<![\w.,])\d+(?:[.,]\d+)*")


class Statement(NamedTuple):
    """One thing the model said, and the passages it cites for it."""

    text: str
    citation_ids: tuple[str, ...]


def own_words(text: str, passages: Mapping[str, SearchResult]) -> str:
    """The model's text without anything that could pass for a label written by Archiv.

    A "[2]" typed by the model becomes "(2)", and "CIT-7" the name of that document.
    """

    def name(match: re.Match[str]) -> str:
        passage = passages.get(match[0])
        return passage.citation.source_name if passage else match[0]

    return re.sub(r"\bCIT-\d+\b", name, _LABELS.sub(r"(\1)", text))


def statements(
    response: GroundedModelResponse, passages: Mapping[str, SearchResult]
) -> tuple[list[Statement], list[Statement]]:
    """The answer's paragraphs, and its claims without those that only repeat a paragraph."""

    paragraphs = [
        Statement(own_words(item.text, passages), tuple(item.citation_ids))
        for item in response.paragraphs
    ]
    claims = [
        Statement(own_words(item.statement, passages), tuple(item.citation_ids))
        for item in response.claims
    ]
    return paragraphs, [claim for claim in dict.fromkeys(claims) if claim not in paragraphs]


def number_sources(said: Iterable[Statement]) -> dict[str, int]:
    """Number the cited passages 1, 2, 3 in the order in which the model was given them."""

    cited = {citation_id for statement in said for citation_id in statement.citation_ids}
    in_order = sorted(cited, key=lambda citation_id: int(citation_id.removeprefix("CIT-")))
    return {citation_id: number for number, citation_id in enumerate(in_order, 1)}


def source_labels(statement: Statement, numbers: Mapping[str, int]) -> str:
    """What follows a statement: " [1] [3]", or that it has no source."""

    labels = [f"[{number}]" for number in sorted({numbers[i] for i in statement.citation_ids})]
    return " " + (" ".join(labels) or NO_SOURCE_GIVEN)


def place_text(citation_id: str, passages: Mapping[str, SearchResult]) -> str:
    """The cited passage; for a table cell, what was sent of its row, with the headings."""

    cited = passages[citation_id].citation
    cell = cell_position(cited.locator, cited.kind)
    if cell is None:
        return passages[citation_id].text
    rows: dict[int, dict[int, str]] = {}
    for passage in passages.values():
        citation = passage.citation
        other = cell_position(citation.locator, citation.kind)
        if (
            other is not None
            and other.table == cell.table
            and citation.object_sha256 == cited.object_sha256
        ):
            rows.setdefault(other.row, {})[other.column] = passage.text
    top = min(rows)
    headings = rows[top] if top != cell.row else {}
    return " | ".join(
        f"{headings[column]}: {text}" if column in headings else text
        for column, text in sorted(rows[cell.row].items())
    )


def _numbers(text: str) -> dict[str, str]:
    """The numbers in a text as written, under a form that ignores commas and extra zeros."""

    found: dict[str, str] = {}
    for written in _NUMBER.findall(text):
        plain = written.replace(",", "").lstrip("0") or "0"
        found[plain.rstrip("0").rstrip(".") if "." in plain else plain] = written
    return found


def things_to_check(said: Iterable[Statement], passages: Mapping[str, SearchResult]) -> list[str]:
    """What a reader should look at first. Finding nothing here does not make an answer right."""

    remarks: list[str] = []
    for statement in said:
        quoted = f'"{statement.text}"'
        if not statement.citation_ids:
            remarks.append(f"No source given for {quoted}")
            continue
        cited = _numbers("\n".join(place_text(i, passages) for i in statement.citation_ids))
        missing = [
            written for plain, written in _numbers(statement.text).items() if plain not in cited
        ]
        if missing:
            remarks.append(f"The cited passage does not contain {' or '.join(missing)}: {quoted}")
    return remarks
