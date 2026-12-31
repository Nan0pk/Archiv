"""How `ask` shows an answer in the terminal and in the desktop window."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Final

from archiv.answers import (
    WHAT_WAS_CHECKED,
    Statement,
    number_sources,
    own_words,
    row_lines,
    source_labels,
    statements,
    things_to_check,
)
from archiv.ask_contracts import AskRunResult
from archiv.contracts import SearchResult
from archiv.grounding_contracts import GroundedModelResponse
from archiv.reports.formatting import format_locator
from archiv.search.evidence import best_part

QUOTE_CHARACTERS: Final[int] = 400


def _quote(
    citation_id: str, said: Sequence[Statement], passages: Mapping[str, SearchResult]
) -> list[str]:
    """The cited passage, or a table cell's row, for each line of the text to show.

    Of a long one, the part closest to what the model says about it.
    """

    about = {
        word
        for statement in said
        if citation_id in statement.citation_ids
        for word in re.findall(r"\w{3,}", statement.text)
    }
    lines: list[str] = []
    for text in row_lines(citation_id, passages) or [passages[citation_id].text]:
        start, end = best_part(text, about, QUOTE_CHARACTERS)
        part = " ".join(text[start:end].split())
        lines.append(("… " if start else "") + part + (" …" if end < len(text) else ""))
    return lines


def answer_lines(result: AskRunResult) -> list[str]:
    """The answer as `ask` prints it."""

    response = GroundedModelResponse.model_validate(result.grounded_response or {})
    passages = {f"CIT-{number}": passage for number, passage in enumerate(result.passages, 1)}
    paragraphs, claims = statements(response, passages)
    said = [*paragraphs, *claims]
    numbers = number_sources(said)

    def section(heading: str, items: Sequence[str]) -> list[str]:
        return [heading, *(f"  - {item}" for item in items), ""] if items else []

    lines: list[str] = []
    if not said:
        lines += ["No answer was found in your documents.", ""]
    if paragraphs:
        missing = " (the model also says that something is missing, see below)"
        heading = f"Answer{missing if response.insufficient_evidence else ''}:"
        lines += [heading, *(f"  {s.text}{source_labels(s, numbers)}" for s in paragraphs), ""]
    lines += section("Key Claims:", [f"{s.text}{source_labels(s, numbers)}" for s in claims])
    lines += section("Check These First:", things_to_check(said, passages))
    lines += section(
        "Missing / Insufficient Evidence:",
        [own_words(item, passages) for item in response.insufficient_evidence],
    )
    lines += section(
        "Contradictions Between Sources:",
        [own_words(item, passages) for item in response.contradictions],
    )
    if numbers:
        lines.append("Sources Cited:")
        for citation_id, number in numbers.items():
            citation = passages[citation_id].citation
            lines.append(f" [{number}] {citation.source_name} — {format_locator(citation.locator)}")
            lines += [f"     {line}" for line in _quote(citation_id, said, passages)]
        lines += ["", WHAT_WAS_CHECKED]
    others = [passage.citation.source_name for i, passage in passages.items() if i not in numbers]
    if others:
        names = ", ".join(dict.fromkeys(others))
        lines.append(f"The model was also given {len(others)} passage(s) it did not cite: {names}")
    return lines
