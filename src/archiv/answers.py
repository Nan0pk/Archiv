"""Show a model's answer so that a reader can tell what was checked and what was not.

Archiv can check that a cited passage exists and is unchanged. It cannot check that the
passage says what the model claims. So `ask` and `report` show the passage beside the
statement, and point out what a program can notice: a statement without a source, or a
number that is not found in the cited passage.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable, Mapping
from typing import Final, NamedTuple

from archiv.contracts import SearchResult
from archiv.grounding_contracts import GroundedModelResponse
from archiv.search.cells import cell_position, column_letters

NO_SOURCE_GIVEN: Final[str] = "(no source given)"
WHAT_WAS_CHECKED: Final[str] = (
    "Archiv checked that these passages exist and are unchanged. It cannot check that a "
    "passage says what the answer says. Compare them before you rely on the answer."
)

_LABELS = re.compile(r"\[(\s*(?:CIT-)?\d+(?:\s*,\s*(?:CIT-)?\d+)*\s*)\]")
_IDENTIFIER = re.compile(r"\bCIT-\d+\b")
_NUMBER = re.compile(r"\d+(?:[.,]\d+)*")
_GROUPED = re.compile(r"\d{1,3}(,\d{3})+(\.\d+)?|\d{1,2}(,\d{2})*,\d{3}(\.\d+)?")  # 1,50,000.50
_DECIMAL_COMMA = re.compile(r"\d{1,3}(\.\d{3})+(,\d+)?|\d+,\d{1,2}")  # 4.500,00
_PART_OF_A_NAME = re.compile(r"(?<=[^\W\d_])\d{1,2}(?![.,]?\d)")  # "Q1", but not "Rs4500"
_HEADING = re.compile(r"[^\W\d_]|(19|20)\d\d(?![\d.,])")  # "Budget 2026" or "2025/26", not "20000"
_UNPRINTABLE = re.compile(r"[\x00-\x1f\x7f-\x9f\ud800-\udfff\ufffe\uffff]")


class Statement(NamedTuple):
    """One thing the model said, and the passages it cites for it."""

    text: str
    citation_ids: tuple[str, ...]
    numbers: tuple[str, ...]
    """The numbers in it as the model wrote them, without those of its labels."""


def own_words(text: str, passages: Mapping[str, SearchResult]) -> str:
    """The model's text without anything that could pass for something written by Archiv.

    A "[2]" typed by the model becomes "(2)", and "CIT-7" the name of that document. It is
    put on one line, so that it cannot look like a section of its own.
    """

    def name(match: re.Match[str]) -> str:
        passage = passages.get(match[0])
        return passage.citation.source_name if passage else match[0]

    one_line = _UNPRINTABLE.sub("", " ".join(text.split()))
    return _IDENTIFIER.sub(name, _LABELS.sub(r"(\1)", one_line))


def _statement(
    text: str, citation_ids: Iterable[str], passages: Mapping[str, SearchResult]
) -> Statement:
    said = _IDENTIFIER.sub(" ", _LABELS.sub(" ", text))
    for passage in passages.values():
        said = said.replace(passage.citation.source_name, " ")
    runs = _NUMBER.findall(_PART_OF_A_NAME.sub("", said))
    numbers = tuple(number for run in runs for number in _split(run))
    return Statement(own_words(text, passages), tuple(citation_ids), numbers)


def statements(
    response: GroundedModelResponse, passages: Mapping[str, SearchResult]
) -> tuple[list[Statement], list[Statement]]:
    """The answer's paragraphs, and its claims without those that only repeat a paragraph."""

    paragraphs = [_statement(i.text, i.citation_ids, passages) for i in response.paragraphs]
    claims = [_statement(i.statement, i.citation_ids, passages) for i in response.claims]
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


def _sent_rows(citation_id: str, passages: Mapping[str, SearchResult]) -> dict[int, dict[int, str]]:
    """For a table cell, what was sent of its row, after the first row sent of that table."""

    cited = passages[citation_id].citation
    cell = cell_position(cited.locator, cited.kind)
    if cell is None:
        return {}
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
    return {number: rows[number] for number in (min(rows), cell.row)}


def row_lines(citation_id: str, passages: Mapping[str, SearchResult]) -> list[str]:
    """For a table cell, its row as it was sent, below the first row sent of that table.

    The first row often holds the headings, but not always, so it is only called a row.
    """

    return [
        f"row {number}: "
        + " | ".join(
            f"{column_letters(column)} {' '.join(text.split())}"
            for column, text in sorted(cells.items())
        )
        for number, cells in _sent_rows(citation_id, passages).items()
    ]


def _checked_text(citation_id: str, passages: Mapping[str, SearchResult]) -> str:
    """Where a number in a statement may come from: the cited passage, or a cell's row.

    A heading such as "Budget 2026" counts too. An amount in the first row does not,
    because that row may be data about something else.
    """

    rows = [*_sent_rows(citation_id, passages).values()]
    if not rows:
        return passages[citation_id].text
    headings = [text for text in rows[0].values() if _HEADING.match(text.strip())]
    return "\n".join([*headings, *rows[-1].values()])


def _split(run: str) -> list[str]:
    """The numbers in digits joined by commas: "45,000" is one, "3,4,5" are three."""

    return [run] if _GROUPED.fullmatch(run) else run.split(",")


def _value(number: str) -> str:
    """A number in one fixed form: ordinary digits, no commas and no needless zeros."""

    digits = (str(unicodedata.digit(sign)) if sign.isdigit() else sign for sign in number)
    whole, _, fraction = "".join(digits).replace(",", "").partition(".")
    fraction = fraction.rstrip("0")
    return (whole.lstrip("0") or "0") + (f".{fraction}" if fraction else "")


def _values_in(text: str) -> set[str]:
    """Every value that can be read in a text. "4.500" may be a small number or a large one."""

    values: set[str] = set()
    for run in _NUMBER.findall(text):
        for number in _split(run):
            values.add(_value(number))
            if number.count(".") > 1:  # 31.12.2026
                values.update(map(_value, number.split(".")))
        if _DECIMAL_COMMA.fullmatch(run):
            values.add(_value(run.replace(".", "").replace(",", ".")))
    return values


def things_to_check(said: Iterable[Statement], passages: Mapping[str, SearchResult]) -> list[str]:
    """What a reader should look at first. Finding nothing here does not make an answer right."""

    remarks: list[str] = []
    for statement in said:
        quoted = f'"{statement.text}"'
        if not statement.citation_ids:
            remarks.append(f"No source given for {quoted}")
            continue
        cited = _values_in("\n".join(_checked_text(i, passages) for i in statement.citation_ids))
        missing = [number for number in statement.numbers if _value(number) not in cited]
        if missing:
            numbers = " and ".join(dict.fromkeys(missing))
            remarks.append(f"Not found in the cited passage: {numbers}. See {quoted}")
    return remarks
