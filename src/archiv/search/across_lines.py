"""Find a phrase that starts on one printed line and ends on a later one.

Text files and PDFs are stored line by line, so that a citation points to a line. A phrase that
runs over the end of a line is then in no single passage. This looks for the lines that hold it
together. Each line stays its own passage with its own exact citation.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from sqlite3 import Connection, Row, connect
from typing import cast


def rows_across_lines(
    connection: Connection, query: str, where: str = "", values: Iterable[str] = ()
) -> list[list[Row]]:
    """The runs of consecutive lines that hold ``query`` only together, in stored order.

    ``where`` narrows the lines the phrase may end on, with ``values`` for its placeholders.
    """

    # The same tokenizer as the index, so that a word here is a word there.
    words = connect(":memory:")
    try:
        words.executescript(
            "CREATE VIRTUAL TABLE t USING fts5(text, tokenize='unicode61');"
            "CREATE VIRTUAL TABLE v USING fts5vocab(t, 'instance');"
        )

        def split(text: str) -> list[str]:
            words.execute("DELETE FROM t")
            words.execute("INSERT INTO t(text) VALUES (?)", (text,))
            return [str(term) for (term,) in words.execute('SELECT term FROM v ORDER BY "offset"')]

        phrase = split(query)
        narrowed = tuple(values)
        found: dict[tuple[int, int], list[Row]] = {}
        for cut in range(1, len(phrase)):
            # Lines that begin with the rest of the phrase, after a passage with the word before.
            last_lines = connection.execute(
                f"""
                SELECT s.* FROM segments AS s
                WHERE s.rowid IN (
                    SELECT rowid FROM segments_fts WHERE segments_fts MATCH ?
                    INTERSECT
                    SELECT rowid + 1 FROM segments_fts WHERE segments_fts MATCH ?
                ) {where}
                ORDER BY s.rowid
                """,
                (f'^ "{" ".join(phrase[cut:])}"', f'"{phrase[cut - 1]}"', *narrowed),
            ).fetchall()
            for last in last_lines:
                lines, before = [last], list[str]()
                while len(before) < cut:
                    previous = connection.execute(
                        "SELECT * FROM segments WHERE rowid = ?", (lines[0]["rowid"] - 1,)
                    ).fetchone()
                    if previous is None or not _follows(previous, lines[0]):
                        break
                    lines.insert(0, previous)
                    before = split(str(previous["text"])) + before
                if before[-cut:] == phrase[:cut]:
                    found[int(lines[0]["rowid"]), int(last["rowid"])] = lines
    finally:
        words.close()
    return [found[place] for place in sorted(found)]


def _follows(before: Row, after: Row) -> bool:
    """Whether two passages are printed lines of one document, one after the other."""

    return before["object_sha256"] == after["object_sha256"] and all(
        "line" in cast(dict[str, object], json.loads(str(row["locator_json"])))
        for row in (before, after)
    )
