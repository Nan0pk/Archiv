# pyright: reportMissingTypeStubs=false, reportUnknownMemberType=false, reportUnknownVariableType=false, reportUnknownArgumentType=false
"""Layout-aware PDF normalization, coordinates, tables, annotations, and encryption handling."""

from __future__ import annotations

import contextlib
import re
import unicodedata
from itertools import groupby, pairwise
from operator import itemgetter
from pathlib import Path
from typing import Any

from pypdf import PdfReader
from pypdf.errors import FileNotDecryptedError

from archiv.contracts import NormalizedDocument, NormalizedSegment, NormalizedTable
from archiv.ingestion import pdf_rtl
from archiv.ingestion.limits import check_native_pages

try:
    import pdfplumber
    from pdfplumber.utils.text import extract_words
except ImportError:  # pragma: no cover
    pdfplumber = extract_words = None

# Two columns: how wide the gap between them must be, in points (between two words it is about
# 3), how far it may lie from the middle, as a part of the page's width, and how many lines each
# side must have. ``pdf_rtl.is_column`` says how full those lines must be.
COLUMN_GAP = 12.0
COLUMN_OFF_CENTRE = 0.08
COLUMN_LINES = 2
# The share of the words pypdf finds on a page that must also be there line by line.
KEPT_WORDS = 0.95


def _extract_outlines(
    outline: list[Any], current_page: int = 1, depth: int = 1
) -> list[NormalizedSegment]:
    """Traverse outline/bookmark tree and produce document segments."""
    segments: list[NormalizedSegment] = []
    for item in outline:
        if isinstance(item, list):
            segments.extend(_extract_outlines(item, current_page, depth + 1))
        elif isinstance(item, dict):
            title = item.get("/Title")
            if title:
                page_dest = item.get("/Page")
                page_num = current_page
                if isinstance(page_dest, int):
                    page_num = page_dest + 1
                segments.append(
                    NormalizedSegment(
                        locator={
                            "origin": "bookmark",
                            "page": page_num,
                            "level": depth,
                        },
                        text=str(title).strip(),
                    )
                )
        else:
            title = getattr(item, "title", None)
            if title:
                page_dest = getattr(item, "page", None)
                page_num = current_page
                if isinstance(page_dest, int):
                    page_num = page_dest + 1
                segments.append(
                    NormalizedSegment(
                        locator={
                            "origin": "bookmark",
                            "page": page_num,
                            "level": depth,
                        },
                        text=str(title).strip(),
                    )
                )
    return segments


def _extract_form_fields(reader: PdfReader) -> list[NormalizedSegment]:
    """Extract form field names and values as searchable segments."""
    segments: list[NormalizedSegment] = []
    with contextlib.suppress(Exception):
        fields = reader.get_fields()
        if fields:
            for field_name, field_data in fields.items():
                if not isinstance(field_data, dict):
                    continue
                val = field_data.get("/V")
                if val is not None:
                    text_val = str(val).strip()
                    if text_val:
                        segments.append(
                            NormalizedSegment(
                                locator={
                                    "origin": "form_field",
                                    "field": str(field_name),
                                },
                                text=f"{field_name}: {text_val}",
                            )
                        )
    return segments


def _extract_annotations(page: Any, page_idx: int) -> list[NormalizedSegment]:
    """Extract comments, highlights, and annotations from a PDF page."""
    segments: list[NormalizedSegment] = []
    annots = getattr(page, "annotations", None) or []
    for annot in annots:
        try:
            obj = annot.get_object() if hasattr(annot, "get_object") else annot
            contents = obj.get("/Contents")
            if contents:
                contents_str = str(contents).strip()
                if contents_str:
                    subtype = str(obj.get("/Subtype", "/Text")).lstrip("/").lower()
                    rect = obj.get("/Rect")
                    bbox = [round(float(v), 2) for v in rect] if rect and len(rect) == 4 else None
                    loc: dict[str, object] = {
                        "page": page_idx,
                        "origin": "annotation",
                        "type": subtype,
                    }
                    if bbox:
                        loc["bbox"] = bbox
                    segments.append(
                        NormalizedSegment(
                            locator=loc,
                            text=contents_str,
                        )
                    )
        except Exception:
            continue
    return segments


def _cluster_words_into_lines(
    words: list[dict[str, Any]], vertical_tol: float = 4.0
) -> list[list[dict[str, Any]]]:
    """Cluster words with similar vertical positions into ordered lines."""
    if not words:
        return []
    sorted_words = sorted(words, key=lambda w: (w["top"], w["x0"]))
    lines: list[list[dict[str, Any]]] = []
    current_line: list[dict[str, Any]] = []
    current_top: float | None = None

    for w in sorted_words:
        top = float(w["top"])
        if current_top is None or abs(top - current_top) < vertical_tol:
            current_line.append(w)
            current_top = top if current_top is None else current_top
        else:
            lines.append(sorted(current_line, key=lambda item: float(item["x0"])))
            current_line = [w]
            current_top = top
    if current_line:
        lines.append(sorted(current_line, key=lambda item: float(item["x0"])))
    return lines


def _column_gap(lines: list[list[dict[str, Any]]], page_width: float) -> float:
    """Where the gap between two columns is: the place near the middle most lines leave free."""

    middle = page_width / 2.0
    reach = int(page_width * COLUMN_OFF_CENTRE)
    free = [
        (float(before["x1"]) + COLUMN_GAP / 2, float(after["x0"]) - COLUMN_GAP / 2)
        for line in lines
        for before, after in pairwise(line)
    ]
    return max(
        (middle + step for step in range(-reach, reach + 1)),
        key=lambda x: (sum(start <= x <= end for start, end in free), -abs(x - middle)),
    )


def _text_width(words: list[dict[str, Any]]) -> float:
    return sum(float(w["x1"]) - float(w["x0"]) for w in words if pdf_rtl.has_letter(str(w["text"])))


def _side(words: list[dict[str, Any]]) -> pdf_rtl.Side:
    return _text_width(words), " ".join(str(w["text"]) for w in words)


def _column_groups(
    words: list[dict[str, Any]], page_width: float
) -> list[tuple[int | None, list[dict[str, Any]]]]:
    """Split a page's words into the blocks to read one after another, with their column.

    Two columns are lines that all leave the same gap near the middle of the page, with running
    text on both sides. One line across that gap, such as a title or an ordinary full-width
    line, ends the columns above it. So does a label with its amount, which has to stay whole.
    """

    lines = _cluster_words_into_lines(words)
    gap = _column_gap(lines, page_width)

    def sides(line: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        return (
            [w for w in line if float(w["x1"]) <= gap - COLUMN_GAP / 2],
            [w for w in line if float(w["x0"]) >= gap + COLUMN_GAP / 2],
        )

    halves = [sides(line) for line in lines]
    amounts = pdf_rtl.label_rows(
        [(_side(left), _side(right)) if left and right else None for left, right in halves],
        page_width,
    )
    whole = [
        amount or len(left) + len(right) < len(line)
        for amount, (left, right), line in zip(amounts, halves, lines, strict=True)
    ]

    groups: list[tuple[int | None, list[dict[str, Any]]]] = []
    for across, block in groupby(zip(whole, lines, strict=True), key=itemgetter(0)):
        printed = [line for _, line in block]
        columns = [
            [side for side in column if side] for column in zip(*map(sides, printed), strict=True)
        ]
        if across or not all(
            pdf_rtl.is_column([_text_width(side) for side in column], page_width, COLUMN_LINES)
            for column in columns
        ):
            groups.append((None, [w for line in printed for w in line]))
        else:
            groups.extend(
                (number, [w for side in column for w in side])
                for number, column in enumerate(columns, 1)
            )
    return groups


def _extract_layout_page_segments(
    page: Any, page_idx: int, table_bboxes: list[tuple[float, float, float, float]]
) -> list[NormalizedSegment]:
    """Extract layout-aware text lines with bounding boxes and column sorting."""
    words = page.extract_words(x_tolerance_ratio=pdf_rtl.WORD_GAP_SHARE)
    if not words:
        return []

    def in_any_table(w: dict[str, Any]) -> bool:
        x0, top, x1, bottom = float(w["x0"]), float(w["top"]), float(w["x1"]), float(w["bottom"])
        for tb in table_bboxes:
            if x0 >= tb[0] - 2 and top >= tb[1] - 2 and x1 <= tb[2] + 2 and bottom <= tb[3] + 2:
                return True
        return False

    body_words = [w for w in words if not in_any_table(w)]
    if not body_words:
        return []

    page_width = float(getattr(page, "width", 612.0))
    segments: list[NormalizedSegment] = []
    line_counter = 1

    for column, col_words in _column_groups(body_words, page_width):
        lines = _cluster_words_into_lines(col_words)
        for line in lines:
            line_text = " ".join(str(w["text"]) for w in line).strip()
            if not line_text:
                continue
            x0 = min(float(w["x0"]) for w in line)
            top = min(float(w["top"]) for w in line)
            x1 = max(float(w["x1"]) for w in line)
            bottom = max(float(w["bottom"]) for w in line)
            loc: dict[str, object] = {
                "page": page_idx,
                "bbox": [round(x0, 2), round(top, 2), round(x1, 2), round(bottom, 2)],
                "line": line_counter,
            }
            if column is not None:
                loc["column"] = column
            segments.append(NormalizedSegment(locator=loc, text=line_text))
            line_counter += 1

    return segments


def _inside(glyph: dict[str, Any], box: tuple[float, float, float, float]) -> bool:
    across = (float(glyph["x0"]) + float(glyph["x1"])) / 2
    down = (float(glyph["top"]) + float(glyph["bottom"])) / 2
    return box[0] <= across < box[2] and box[1] <= down < box[3]


def _extract_rtl_page_segments(
    page: Any, page_idx: int, cells: list[tuple[float, float, float, float]]
) -> list[NormalizedSegment]:
    """Extract the lines of a page that holds right-to-left text, in reading order.

    Everything outside the table ``cells`` counts, so text inside a table's outline that is in
    no cell is kept.
    """

    page_rtl = pdf_rtl.is_rtl_page(page.chars)
    body = [glyph for glyph in page.chars if not any(_inside(glyph, box) for box in cells)]
    upright = [glyph for glyph in body if glyph["upright"]]
    lines = [
        (column, line, pdf_rtl.line_text(line, page_rtl=page_rtl))
        for column, line in pdf_rtl.ordered_lines(upright, float(page.width) / 2.0)
    ]
    # Rotated text is read as on any other page.
    rotated = [glyph for glyph in body if not glyph["upright"]]
    if rotated and extract_words is not None:
        lines.extend(
            (None, line, " ".join(str(word["text"]) for word in line))
            for line in _cluster_words_into_lines(extract_words(rotated))
        )

    segments: list[NormalizedSegment] = []
    for column, line, text in lines:
        if not text:
            continue
        drawn = [glyph for glyph in line if not str(glyph["text"] or "").isspace()]
        locator: dict[str, object] = {
            "page": page_idx,
            "bbox": [
                round(min(float(glyph["x0"]) for glyph in drawn), 2),
                round(min(float(glyph["top"]) for glyph in drawn), 2),
                round(max(float(glyph["x1"]) for glyph in drawn), 2),
                round(max(float(glyph["bottom"]) for glyph in drawn), 2),
            ],
            "line": len(segments) + 1,
        }
        if column is not None:
            locator["column"] = column
        segments.append(NormalizedSegment(locator=locator, text=text))
    return segments


def _page_text(page: Any) -> str:
    """Read a page with pypdf, for a page where nothing better is available."""

    text = (page.extract_text() or "").strip()
    return pdf_rtl.fold_shapes(text) if pdf_rtl.has_rtl(text) else text


def _table_rows(table: Any) -> list[list[str | None]]:
    """Read a table's cells, with right-to-left cells in reading order."""

    rows: list[list[str | None]] = table.extract(x_tolerance_ratio=pdf_rtl.WORD_GAP_SHARE)
    page_rtl = pdf_rtl.is_rtl_page(table.page.chars)
    for row, texts in zip(table.rows, rows, strict=True):
        for index, box in enumerate(row.cells):
            if box is None or not pdf_rtl.has_rtl(texts[index] or ""):
                continue
            texts[index] = pdf_rtl.block_text(
                (glyph for glyph in table.page.chars if _inside(glyph, box)), page_rtl=page_rtl
            )
    return rows


def _loses_words(segments: list[NormalizedSegment], plain: str) -> bool:
    """Whether a page read line by line lacks words that pypdf finds on it.

    pdfplumber cannot read the letters of some fonts, and joins the words of some pages.
    """

    def words(text: str) -> set[str]:
        return set(re.findall(r"[^\W\d_]+", unicodedata.normalize("NFKC", text).casefold()))

    expected = words(plain)
    found = words("\n".join(segment.text for segment in segments))
    return len(expected & found) < KEPT_WORDS * len(expected)


def _read_laid_out_page(
    page: Any, page_idx: int, pypdf_page: Any
) -> tuple[list[NormalizedSegment], list[NormalizedTable]] | None:
    """Read one page with pdfplumber: its table cells, then its lines in reading order.

    Gives None when pypdf reads the page better.
    """

    segments: list[NormalizedSegment] = []
    tables: list[NormalizedTable] = []
    with contextlib.suppress(Exception):
        pdf_rtl.read_real_text(page)

    found_tables = page.find_tables()
    for t_idx, raw_tbl in enumerate([_table_rows(table) for table in found_tables], 1):
        cleaned_rows: list[list[object | None]] = []
        for r_idx, row in enumerate(raw_tbl, 1):
            row_cells: list[object | None] = []
            for c_idx, cell in enumerate(row, 1):
                val = str(cell).strip() if cell is not None else ""
                row_cells.append(val if val else None)
                if val:
                    locator: dict[str, object] = {
                        "page": page_idx,
                        "table_index": t_idx,
                        "row": r_idx,
                        "column": c_idx,
                    }
                    segments.append(NormalizedSegment(locator=locator, text=val))
            cleaned_rows.append(row_cells)
        if cleaned_rows:
            tables.append(
                NormalizedTable(locator={"page": page_idx, "table_index": t_idx}, rows=cleaned_rows)
            )

    text = _page_text(pypdf_page)
    if pdf_rtl.page_has_rtl(page):
        cells = [cell for table in found_tables for cell in table.cells]
        lines = _extract_rtl_page_segments(page, page_idx, cells)
        # pypdf may give the letters of right-to-left cells backwards, and the cells of a page
        # with nothing but tables are stored already.
        if not lines and not (tables and pdf_rtl.has_rtl(text)):
            return None
        segments.extend(lines)
    else:
        segments.extend(
            _extract_layout_page_segments(page, page_idx, [t.bbox for t in found_tables])
        )
        if (text and not segments) or _loses_words(segments, text):
            return None
    return segments, tables


def normalize_pdf(
    path: Path,
    digest: str,
    *,
    source_name: str,
    media_type: str,
) -> NormalizedDocument:
    """Normalize a PDF with layout ordering, bounding boxes, tables, and annotations."""
    # 1. Structural read and encryption check via pypdf
    try:
        reader = PdfReader(path, strict=False)
    except Exception as error:
        raise ValueError(f"malformed PDF file: {error}") from error

    is_encrypted = bool(reader.is_encrypted)
    unlocked_empty = False

    if is_encrypted:
        try:
            decrypt_res = reader.decrypt("")
            if decrypt_res == 0:
                return NormalizedDocument(
                    object_sha256=digest,
                    media_type=media_type,
                    kind="pdf",
                    source_name=source_name,
                    segments=[],
                    metadata={
                        "pages": 0,
                        "pdf_locked": True,
                        "archive_locked": True,
                    },
                )
            unlocked_empty = True
        except (FileNotDecryptedError, Exception):
            return NormalizedDocument(
                object_sha256=digest,
                media_type=media_type,
                kind="pdf",
                source_name=source_name,
                segments=[],
                metadata={
                    "pages": 0,
                    "pdf_locked": True,
                    "archive_locked": True,
                },
            )

    try:
        page_count = len(reader.pages)
    except FileNotDecryptedError:
        return NormalizedDocument(
            object_sha256=digest,
            media_type=media_type,
            kind="pdf",
            source_name=source_name,
            segments=[],
            metadata={
                "pages": 0,
                "pdf_locked": True,
                "archive_locked": True,
            },
        )

    check_native_pages(page_count)

    segments: list[NormalizedSegment] = []
    tables: list[NormalizedTable] = []

    # 2. Extract outline / bookmarks
    outline = getattr(reader, "outline", []) or []
    if outline:
        segments.extend(_extract_outlines(outline))

    # 3. Extract form fields
    segments.extend(_extract_form_fields(reader))

    # 4. Extract attachments metadata
    attachments_dict = getattr(reader, "attachments", None) or {}
    attachment_names = sorted(str(k) for k in attachments_dict)

    # 5. Extract text, layout, coordinates, and tables per page
    plumber_doc = None
    plumber_pages: list[Any] = []
    simple_pages: list[int] = []
    if pdfplumber is not None and not (is_encrypted and not unlocked_empty):
        with contextlib.suppress(Exception):
            plumber_doc = pdfplumber.open(path)
            plumber_pages = plumber_doc.pages

    try:
        for page_idx in range(1, page_count + 1):
            pypdf_page = reader.pages[page_idx - 1]
            segments.extend(_extract_annotations(pypdf_page, page_idx))

            laid_out = False
            if page_idx <= len(plumber_pages):
                plumber_page = plumber_pages[page_idx - 1]
                try:
                    read = _read_laid_out_page(plumber_page, page_idx, pypdf_page)
                    if read is not None:
                        segments.extend(read[0])
                        tables.extend(read[1])
                        laid_out = True
                except Exception:
                    # One damaged page must not cost the whole file. Nothing of it is stored yet.
                    laid_out = False
                finally:
                    # pdfplumber keeps every character, line and layout object of a page for as
                    # long as the document is open, so a long text-heavy PDF held all of its pages
                    # at once (2.9 GB for a 12 MB file). Everything needed has been read.
                    with contextlib.suppress(Exception):
                        plumber_page.close()
            if not laid_out:
                text = _page_text(pypdf_page)
                if text:
                    simple_pages.append(page_idx)
                    segments.append(NormalizedSegment(locator={"page": page_idx}, text=text))
    finally:
        if plumber_doc is not None:
            with contextlib.suppress(Exception):
                plumber_doc.close()

    metadata: dict[str, object] = {
        "pages": page_count,
        "tables": len(tables),
    }
    if simple_pages and pdfplumber is not None:
        metadata["pages_read_without_layout"] = simple_pages
    if attachment_names:
        metadata["attachments"] = attachment_names
    if is_encrypted:
        metadata["pdf_encrypted"] = True
    if unlocked_empty:
        metadata["pdf_unlocked_with_empty_password"] = True

    return NormalizedDocument(
        object_sha256=digest,
        media_type=media_type,
        kind="pdf",
        source_name=source_name,
        segments=segments,
        tables=tables,
        metadata=metadata,
    )
