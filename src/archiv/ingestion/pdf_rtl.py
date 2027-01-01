# pyright: reportMissingTypeStubs=false, reportUnknownMemberType=false, reportUnknownVariableType=false, reportUnknownArgumentType=false
"""Put right-to-left text (Arabic, Urdu, Persian, Hebrew) from a PDF page in reading order.

A PDF stores where each letter is drawn, not the order in which it is read. Read from left to
right, an Arabic word comes out backwards, often in shapes (U+FB50 to U+FEFF) that nobody
types, so it cannot be found. This module works on single letters and their positions, so page
numbers and boxes stay those of the page. Two sources of truth are used, in this order:

1. The real text, when the PDF attaches it to a group of shapes (``ActualText``). Nastaliq
   fonts need it: they draw one letter as a bare stroke plus dots, which carry no letter.
2. Otherwise the letter that the font gives for each shape, placed in reading order by the
   rules that put it on the page (the Unicode bidirectional algorithm, run backwards).

Nothing here changes a page without right-to-left letters.
"""

from __future__ import annotations

import re
import unicodedata
from bisect import bisect_right
from collections.abc import Iterable
from dataclasses import dataclass
from itertools import chain, groupby, pairwise, takewhile
from operator import itemgetter
from typing import Any

try:
    from pdfminer.layout import LTChar
    from pdfminer.pdfinterp import PDFPageInterpreter
    from pdfminer.utils import decode_text
    from pdfplumber.page import PDFPageAggregatorWithMarkedContent
except ImportError:  # pragma: no cover - pdfplumber is an optional extra
    LTChar = PDFPageInterpreter = decode_text = None
    PDFPageAggregatorWithMarkedContent = object

Glyph = dict[str, Any]
# One side of a printed row: how wide its words are, not counting numbers, and its text.
Side = tuple[float, str]

# The gap, in points, at which pdfplumber starts a new word. The same value is used here. In
# large print the letters of a Nastaliq word stand further apart, so between right-to-left
# letters the gap must also be this share of the letter size.
WORD_GAP = 3.0
WORD_GAP_SHARE = 0.15
# A new line starts when the baseline moves by more than this share of the smaller letter size.
# Letters of one Nastaliq word step down, so each letter is compared with the one before it.
LINE_STEP = 0.35
# A line has at most a few letters per word that stand high above it. The limit also keeps the
# time short on a page made to be slow.
MOST_RAISED_LETTERS = 60
# The share of the page's width that the words of a line fill, not counting numbers. A column
# holds running text, so half of its lines or more fill COLUMN_TEXT, or at least FULL_LINES do:
# the labels of a figure above the text must not hide that it is a column. In a row with a label
# and its amount, one side fills less than AMOUNT and the other less than LABEL.
COLUMN_TEXT = 0.15
FULL_LINES = 8
AMOUNT = 0.1
LABEL = 0.3
_UNMAPPED = re.compile(r"\(cid:\d+\)|\x00")
# Invisible marks that only steer display. The joiner U+200C is kept: Persian spelling uses it.
_DIRECTION_MARKS = re.compile("[\u200e\u200f\u061c\u202a-\u202e\u2066-\u2069\ufeff]")
_SHAPES = re.compile("[\ufb00-\ufb06\ufb1d-\ufdf9\ufdfc\ufe70-\ufefc]")
_MIRROR = str.maketrans("()[]{}<>«»‹›", ")(][}{><»«›‹")


def is_rtl(character: str) -> bool:
    return character >= "\u0590" and unicodedata.bidirectional(character) in {"R", "AL"}


def has_rtl(text: str) -> bool:
    return any(is_rtl(character) for character in text)


def has_letter(text: str) -> bool:
    return any(character.isalpha() for character in text)


def is_column(widths: list[float], page_width: float, lines: int) -> bool:
    """Whether lines whose words are ``widths`` wide are running text, and at least ``lines``."""

    full = sum(width >= COLUMN_TEXT * page_width for width in widths)
    return len(widths) >= lines and (2 * full >= len(widths) or full >= FULL_LINES)


def label_rows(rows: list[tuple[Side, Side] | None], page_width: float) -> list[bool]:
    """Which rows, given as label side and amount side, are a label with its amount.

    Such a row has to stay whole.

    The short last line of a paragraph beside another column looks much the same. So the amount
    must be digits for two fifths or more, in half of a run of at least two such rows, or in a row
    that is short on both sides.
    ``None`` stands for a line without two sides.
    """

    def amount(row: tuple[Side, Side]) -> bool:
        printed = "".join(row[1][1].split())
        return 5 * sum(map(str.isdigit, printed)) >= 2 * len(printed) > 0

    def like(row: tuple[Side, Side] | None) -> bool:
        if row is None:
            return False
        (label, _), (value, _) = row
        return value < AMOUNT * page_width and label < LABEL * page_width

    result: list[bool] = []
    for alike, group in groupby(rows, key=like):
        run = list(group)
        candidates = [row for row in run if alike and row is not None]
        if not candidates:
            result.extend([False] * len(run))
        elif len(run) > 1 and 2 * sum(map(amount, candidates)) >= len(run):
            result.extend([True] * len(run))
        else:
            result.extend(
                amount(row) and row[0][0] < COLUMN_TEXT * page_width for row in candidates
            )
    return result


def _plain_letter(match: re.Match[str]) -> str:
    # A vowel mark on its own is defined as a space plus the mark; only the mark was drawn.
    return unicodedata.normalize("NFKC", match.group()).strip() or match.group()


def fold_shapes(text: str) -> str:
    """Replace the drawn shapes of letters by the letters that people type."""

    return _SHAPES.sub(_plain_letter, text)


class _RealTextAggregator(PDFPageAggregatorWithMarkedContent):  # type: ignore[misc]
    """Collect the right-to-left text that a PDF attaches to groups of shapes."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._open: list[tuple[str, Any, int]] = []
        self.spans: list[tuple[Any, list[Any], str]] = []

    def begin_tag(self, tag: Any, props: Any = None) -> None:
        super().begin_tag(tag, props)
        text = ""
        if isinstance(props, dict) and isinstance(props.get("ActualText"), bytes | str):
            text = decode_text(props["ActualText"])  # type: ignore[misc]
        self._open.append((text, self.cur_item, len(self.cur_item._objs)))

    def end_tag(self) -> None:
        super().end_tag()
        if not self._open:
            return
        text, container, start = self._open.pop()
        if container is not self.cur_item or not has_rtl(text):
            return
        items = container._objs[start:]
        drawn = [item for item in items if isinstance(item, LTChar)]  # type: ignore[arg-type]
        if drawn and _on_one_line(drawn):
            self.spans.append((container, drawn, text))


def _on_one_line(drawn: list[Any]) -> bool:
    baselines = [item.matrix[5] for item in drawn]
    return all(item.upright for item in drawn) and max(baselines) - min(baselines) <= 1.5 * max(
        item.size for item in drawn
    )


def _real_text_is_misplaced(spans: list[tuple[Any, list[Any], str]]) -> bool:
    """Whether the attached text belongs to other shapes than those it is attached to.

    Some programs attach the letters of a word to its shapes in the wrong order. It shows where
    one shape stands for one letter: the font then names another letter. A sound file has a few
    of these at most, a file with this fault has them nearly everywhere.
    """

    wrong = 0
    for _, drawn, text in spans:
        named = {letter for letter in fold_shapes(drawn[0].get_text()) if is_rtl(letter)}
        if len(drawn) == 1 and named and not named & set(text):
            wrong += 1
    return 4 * wrong > len(spans)


def read_real_text(page: Any) -> None:
    """Lay out ``page`` with the text attached to its shapes, before pdfplumber lays it out."""

    device = _RealTextAggregator(
        page.pdf.rsrcmgr, pageno=page.page_number, laparams=page.pdf.laparams
    )
    PDFPageInterpreter(page.pdf.rsrcmgr, device).process_page(page.page_obj)  # type: ignore[misc]
    if not _real_text_is_misplaced(device.spans):
        merged: set[int] = set()
        for _, drawn, text in device.spans:
            # The widest shape stands for the group, over the width of the whole group.
            main = max(drawn, key=lambda item: item.width)
            merged.update(id(item) for item in drawn if item is not main)
            x0, x1 = min(item.x0 for item in drawn), max(item.x1 for item in drawn)
            main._text = text
            main.set_bbox((x0, main.y0, x1, main.y1))
        for container in {id(span[0]): span[0] for span in device.spans}.values():
            container._objs = [item for item in container._objs if id(item) not in merged]
    page._layout = device.get_result()


@dataclass(slots=True)
class _Mark:
    """One drawn letter, or a blank, in the left-to-right order of the page."""

    text: str
    x0: float
    x1: float
    kind: str  # "R" right-to-left, "L" left-to-right, "N" digit, "S" blank, "O" other


def _kind(text: str) -> str:
    if text.isspace():
        return "S"
    if has_rtl(text):
        return "R"
    classes = {unicodedata.bidirectional(character) for character in text}
    if "L" in classes:
        return "L"
    return "N" if classes & {"EN", "AN"} else "O"


def _letters(glyphs: Iterable[Glyph]) -> list[_Mark]:
    """Clean the letters of one line, sort them by position, and mark the blanks."""

    marks: list[_Mark] = []
    accents: list[_Mark] = []
    ordered = sorted(glyphs, key=lambda item: (item["x0"], item["x1"]))
    for glyph in ordered:
        x0, x1 = float(glyph["x0"]), float(glyph["x1"])
        # A shape without a letter: nothing to say about one that takes no room (a dot, an
        # accent), but a gap in the text must not look like complete text.
        unknown = "" if x1 - x0 < 0.05 * float(glyph["size"]) else "\ufffd"
        text = _UNMAPPED.sub(unknown, str(glyph["text"] or ""))
        text = fold_shapes(_DIRECTION_MARKS.sub("", text))
        if not text:
            continue
        mark = _Mark(text, x0, x1, _kind(text))
        only_accents = all(unicodedata.category(character) == "Mn" for character in text)
        (accents if only_accents else marks).append(mark)
    letters = [mark for mark in marks if mark.kind != "S"]
    for right_to_left in (True, False):
        group = [accent for accent in accents if _is_rtl_accent(accent.text) is right_to_left]
        carriers = [mark for mark in letters if (mark.kind == "R") is right_to_left] or letters
        _attach_accents(group, carriers)

    share = WORD_GAP_SHARE * max((float(glyph["size"]) for glyph in ordered), default=0.0)
    result: list[_Mark] = []
    end = float("-inf")
    for mark in marks:
        if mark.kind != "S" and result and result[-1].kind != "S":
            both_rtl = mark.kind == result[-1].kind == "R"
            if mark.x0 - end > (max(WORD_GAP, share) if both_rtl else WORD_GAP):
                result.append(_Mark(" ", end, mark.x0, "S"))
        result.append(mark)
        if mark.kind != "S":
            end = max(end, mark.x1)
    return result


def _is_rtl_accent(text: str) -> bool:
    return "\u0591" <= text[0] <= "\u08ff" or text[0] == "\ufb1e"


def _attach_accents(accents: list[_Mark], carriers: list[_Mark]) -> None:
    """Add each accent to the letter it is drawn over; it is typed after that letter.

    Exactly between two letters, that is the one on the right: a right-to-left letter ends at
    its left edge, where the accent is drawn next.
    """

    starts = [mark.x0 for mark in carriers]
    for accent in accents:
        middle = (accent.x0 + accent.x1) / 2
        place = bisect_right(starts, middle)
        # Letters are sorted by position, so only the neighbours can be the nearest.
        near = carriers[max(0, place - 4) : place + 4]
        if near:
            min(
                near,
                key=lambda mark: (max(mark.x0 - middle, middle - mark.x1, 0.0), -mark.x0),
            ).text += accent.text


def _is_arabic(text: str) -> bool:
    return any(unicodedata.bidirectional(character) == "AL" for character in text)


def _number_units(marks: list[_Mark], after_arabic: bool, starts_line: bool) -> list[list[_Mark]]:
    """Split marks that hold digits but no letters into numbers and single other marks."""

    units: list[list[_Mark]] = []
    for index, mark in enumerate(marks):
        previous = marks[index - 1] if index else None
        joined = False
        if previous is not None:
            pair = {previous.kind, mark.kind}
            if pair == {"N"}:
                joined = True
            elif pair == {"N", "O"}:
                other = previous if previous.kind == "O" else mark
                group = unicodedata.bidirectional(other.text[0])
                outer = index - 2 if previous is other else index + 1
                between = 0 <= outer < len(marks) and marks[outer].kind == "N"
                joined = (group == "CS" and between) or (group == "ET" and not after_arabic)
                # A number with hyphens or a plus sign is kept as printed. Whether it was typed
                # that way round cannot be told, and a citation must show what the page shows.
                if group == "ES":
                    signed = any(m.text in {"-", "+"} for m in units[-1]) and len(units[-1]) > 1
                    # "5- " at the start of a line is a list number, not minus five.
                    rest_is_number = all(m.kind in {"N", "S"} for m in marks[index:])
                    item = starts_line and other.text == "-" and rest_is_number
                    joined = between or signed or (previous is other and not item)
        if joined:
            units[-1].append(mark)
        else:
            units.append([mark])
    return units


def _reversed_text(marks: list[_Mark]) -> str:
    """Read marks from right to left, keeping Latin words and numbers left to right."""

    units: list[list[_Mark]] = []
    index = 0
    while index < len(marks):
        if marks[index].kind == "R":
            units.append([marks[index]])
            index += 1
            continue
        stop = index
        while stop < len(marks) and marks[stop].kind != "R":
            stop += 1
        part = marks[index:stop]
        inner = [place for place, mark in enumerate(part) if mark.kind in {"L", "N"}]
        if not inner:
            units.extend([mark] for mark in part)
        elif not any(mark.kind == "L" for mark in part):
            units.extend(
                _number_units(
                    part,
                    after_arabic=stop < len(marks) and _is_arabic(marks[stop].text),
                    starts_line=stop == len(marks),
                )
            )
        else:
            first, last = inner[0], inner[-1]
            units.extend([mark] for mark in part[:first])
            units.append(part[first : last + 1])
            units.extend([mark] for mark in part[last + 1 :])
        index = stop

    def read(mirror: bool) -> str:
        return "".join(
            unit[0].text.translate(_MIRROR)
            if mirror and len(unit) == 1 and unit[0].kind == "O"
            else "".join(mark.text for mark in unit)
            for unit in reversed(units)
        )

    # A bracket is drawn mirrored in right-to-left text. Most PDFs name the drawn shape, some
    # name the bracket that was typed; the second is recognised when only it pairs up.
    mirrored = read(mirror=True)
    if not _brackets_pair(mirrored) and _brackets_pair(typed := read(mirror=False)):
        return typed
    return mirrored


def _brackets_pair(text: str) -> bool:
    stack: list[str] = []
    for character in text:
        if character in "([{«":
            stack.append(character.translate(_MIRROR))
        elif character in ")]}»" and (not stack or stack.pop() != character):
            return False
    return not stack


def _reads_rtl(marks: list[_Mark], page_rtl: bool) -> bool:
    """Whether a line starts at its right end.

    A line with both kinds of words goes by the majority, with two exceptions. A Latin label
    with its colon on the right ("Owner:") starts a left-to-right line, as a right-to-left line
    puts that colon on the left. And on a left-to-right page a line that has a Latin word at
    its left end starts there, unless nearly all of it is right-to-left.
    """

    words = "".join(mark.text for mark in marks).split()
    rtl = sum(has_rtl(word) for word in words)
    latin = sum(_kind(word) == "L" for word in words)
    if not rtl or not latin:
        return rtl > 0
    starts_latin = _kind(words[0][0]) == "L"
    if starts_latin and _ends_with_colon(words):
        return False
    if starts_latin and not page_rtl and rtl <= 4 * latin:
        return False
    return rtl >= latin


def _ends_with_colon(words: list[str]) -> bool:
    """Whether the Latin words at the left end of a line finish with a colon."""

    label = list(takewhile(lambda word: not has_rtl(word), words))
    # Empty when the first word is of both kinds, such as a Hebrew prefix joined to "PDF".
    return bool(label) and label[-1].endswith(":")


def is_rtl_page(glyphs: Iterable[Glyph]) -> bool:
    """Whether a page has at least as many right-to-left letters as others."""

    kinds = [_kind(text) for glyph in glyphs if (text := str(glyph["text"] or ""))]
    return kinds.count("R") >= kinds.count("L")


def line_text(glyphs: Iterable[Glyph], *, page_rtl: bool = True) -> str:
    """Give the text of one printed line in the order in which it is read."""

    marks = _letters(glyphs)
    if _reads_rtl(marks, page_rtl):
        text = _reversed_text(marks)
    else:
        # A left-to-right line: only the stretches between right-to-left letters turn round.
        pieces: list[str] = []
        index = 0
        while index < len(marks):
            stop = last = index
            if marks[index].kind == "R":
                while stop < len(marks) and marks[stop].kind != "L":
                    last = stop if marks[stop].kind == "R" else last
                    stop += 1
                pieces.append(_reversed_text(marks[index : last + 1]))
            else:
                pieces.append(marks[index].text)
            index = last + 1
        text = "".join(pieces)
    return " ".join(text.split())


def _rejoin_raised_letters(lines: list[list[Glyph]]) -> list[list[Glyph]]:
    """Put back letters that a Nastaliq word starts with, high above the rest of its line.

    They touch a letter of the line below and stand over none. Two lines of ordinary text stand
    over each other, or are a full letter size apart.
    """

    result = [lines[0]]
    for line in lines[1:]:
        above = result[-1]
        size = min(float(glyph["size"]) for glyph in (*above, *line))
        largest = max(float(glyph["size"]) for glyph in (*above, *line))
        drop = min(float(glyph["matrix"][5]) for glyph in above) - max(
            float(glyph["matrix"][5]) for glyph in line
        )
        few, many = sorted((above, line), key=len)
        if (
            len(few) <= MOST_RAISED_LETTERS
            and largest <= 1.25 * size
            and drop < 0.8 * size
            and has_rtl("".join(str(glyph["text"] or "") for glyph in few))
            and all(_touches_beside(glyph, many, 0.2 * size) for glyph in few)
        ):
            above.extend(line)
        else:
            result.append(line)
    return result


def _touches_beside(glyph: Glyph, others: list[Glyph], reach: float) -> bool:
    gaps = [
        max(float(other["x0"]) - float(glyph["x1"]), float(glyph["x0"]) - float(other["x1"]))
        for other in others
    ]
    return -reach <= min(gaps) <= reach


def group_lines(glyphs: Iterable[Glyph]) -> list[list[Glyph]]:
    """Group letters into printed lines, from the top of the page down, by their baseline."""

    letters: list[Glyph] = []
    loose: list[Glyph] = []
    for glyph in glyphs:
        text = _UNMAPPED.sub("", str(glyph["text"] or ""))
        small = float(glyph["x1"]) - float(glyph["x0"]) < 0.05 * float(glyph["size"])
        solid = any(
            unicodedata.category(character) != "Mn" and not character.isspace()
            for character in fold_shapes(text)
        )
        (letters if solid or not (text or small) else loose).append(glyph)
    if not letters:
        return []
    letters.sort(key=lambda glyph: -float(glyph["matrix"][5]))
    lines = [[letters[0]]]
    for previous, glyph in pairwise(letters):
        step = float(previous["matrix"][5]) - float(glyph["matrix"][5])
        if step > LINE_STEP * min(float(previous["size"]), float(glyph["size"])):
            lines.append([])
        lines[-1].append(glyph)
    lines = _rejoin_raised_letters(lines)
    # Blanks, accents and dots sit off the baseline, so they join the nearest line.
    extents = [
        (
            min(float(glyph["matrix"][5]) for glyph in line),
            max(float(glyph["matrix"][5]) for glyph in line),
        )
        for line in lines
    ]
    for glyph in loose:
        height = float(glyph["matrix"][5])
        distances = [max(low - height, height - high, 0.0) for low, high in extents]
        nearest = distances.index(min(distances))
        if distances[nearest] <= float(glyph["size"]):
            lines[nearest].append(glyph)
    return lines


def block_text(glyphs: Iterable[Glyph], *, page_rtl: bool = True) -> str:
    """Give the text of a table cell, one printed line per line."""

    lines = (line_text(line, page_rtl=page_rtl) for line in group_lines(glyphs))
    return "\n".join(line for line in lines if line)


def page_has_rtl(page: Any) -> bool:
    return any(has_rtl(str(glyph["text"] or "")) for glyph in page.chars)


def ordered_lines(glyphs: list[Glyph], middle: float) -> list[tuple[int | None, list[Glyph]]]:
    """Give the lines of a page in reading order, each with its column if there are two.

    Right-to-left text starts with the right column. A line across the middle, such as a title,
    is read before the columns below it. Fewer than three lines on a side make no column, and
    neither do labels or amounts: a row with a label and its amount stays whole.
    """

    width = 2 * middle

    lines = group_lines(glyphs)
    halves = [_sides(line, middle) for line in lines]
    # The amount follows its label: on the left of a right-to-left page.
    label, value = (1, 0) if is_rtl_page(glyphs) else (0, 1)
    amounts = label_rows(
        [
            (_side(half[label]), _side(half[value])) if half is not None and all(half) else None
            for half in halves
        ],
        width,
    )
    whole = [half is None or amount for half, amount in zip(halves, amounts, strict=True)]

    result: list[tuple[int | None, list[Glyph]]] = []
    for across, group in groupby(zip(whole, lines, strict=True), key=itemgetter(0)):
        block = [line for _, line in group]
        sides = [side for line in block if (side := _sides(line, middle)) is not None]
        left = [line for line, _ in sides if line]
        right = [line for _, line in sides if line]
        if across or not all(
            is_column([_text_width(line) for line in side], width, 3) for side in (left, right)
        ):
            result.extend((None, line) for line in block)
            continue
        columns = (right, left) if is_rtl_page(chain.from_iterable(block)) else (left, right)
        for number, column in enumerate(columns, 1):
            ordered = group_lines(chain.from_iterable(column))
            result.extend((number, line) for line in ordered)
    return result


def _text_width(line: list[Glyph]) -> float:
    return sum(
        float(glyph["x1"]) - float(glyph["x0"])
        for glyph in line
        if has_letter(str(glyph["text"] or ""))
    )


def _side(line: list[Glyph]) -> Side:
    return _text_width(line), "".join(str(glyph["text"] or "") for glyph in line)


def _sides(line: list[Glyph], middle: float) -> tuple[list[Glyph], list[Glyph]] | None:
    """Split a line at the middle of the page, or give None when it runs across it."""

    drawn = [glyph for glyph in line if not str(glyph["text"] or "").isspace()]
    if any(glyph["x0"] < middle + 6 and glyph["x1"] > middle - 6 for glyph in drawn):
        return None
    left = [glyph for glyph in drawn if glyph["x1"] <= middle]
    right = [glyph for glyph in drawn if glyph["x0"] >= middle]
    blanks = [glyph for glyph in line if str(glyph["text"] or "").isspace()]
    # A blank between the columns belongs to neither; it has no letter to follow.
    if left:
        left += [glyph for glyph in blanks if glyph["x1"] <= middle]
    if right:
        right += [glyph for glyph in blanks if glyph["x0"] >= middle]
    return left, right
