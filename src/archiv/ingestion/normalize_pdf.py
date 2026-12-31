# pyright: reportMissingTypeStubs=false, reportUnknownMemberType=false, reportUnknownVariableType=false, reportUnknownArgumentType=false
"""Layout-aware PDF normalization, coordinates, tables, annotations, and encryption handling."""

from __future__ import annotations

import contextlib
from itertools import groupby, pairwise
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
# side must have.
COLUMN_GAP = 12.0
COLUMN_OFF_CENTRE = 0.08
COLUMN_LINES = 2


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


def _column_groups(
    words: list[dict[str, Any]], page_width: float
) -> list[tuple[int | None, list[dict[str, Any]]]]:
    """Split a page's words into the blocks to read one after another, with their column.

    Two columns are lines that all leave the same gap near the middle of the page. One line
    across that gap, such as a title or an ordinary full-width line, ends the columns above it.
    """

    lines = _cluster_words_into_lines(words)
    gap = _column_gap(lines, page_width)
    groups: list[tuple[int | None, list[dict[str, Any]]]] = []
    for across, block in groupby(
        lines,
        key=lambda line: any(
            float(w["x0"]) < gap + COLUMN_GAP / 2 and float(w["x1"]) > gap - COLUMN_GAP / 2
            for w in line
        ),
    ):
        printed = list(block)
        left = [[w for w in line if float(w["x1"]) <= gap] for line in printed]
        right = [[w for w in line if float(w["x0"]) >= gap] for line in printed]
        if across or min(sum(map(bool, left)), sum(map(bool, right))) < COLUMN_LINES:
            groups.append((None, [w for line in printed for w in line]))
        else:
            groups.append((1, [w for line in left for w in line]))
            groups.append((2, [w for line in right for w in line]))
    return groups


def _extract_layout_page_segments(
    page: Any, page_idx: int, table_bboxes: list[tuple[float, float, float, float]]
) -> list[NormalizedSegment]:
    """Extract layout-aware text lines with bounding boxes and column sorting."""
    words = page.extract_words()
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

    rows: list[list[str | None]] = table.extract()
    page_rtl = pdf_rtl.is_rtl_page(table.page.chars)
    for row, texts in zip(table.rows, rows, strict=True):
        for index, box in enumerate(row.cells):
            if box is None or not pdf_rtl.has_rtl(texts[index] or ""):
                continue
            texts[index] = pdf_rtl.block_text(
                (glyph for glyph in table.page.chars if _inside(glyph, box)), page_rtl=page_rtl
            )
    return rows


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
    if pdfplumber is not None and not (is_encrypted and not unlocked_empty):
        with contextlib.suppress(Exception):
            plumber_doc = pdfplumber.open(path)

    try:
        for page_idx in range(1, page_count + 1):
            pypdf_page = reader.pages[page_idx - 1]
            segments.extend(_extract_annotations(pypdf_page, page_idx))

            page_tables: list[NormalizedTable] = []
            page_table_bboxes: list[tuple[float, float, float, float]] = []
            plumber_page = None

            if plumber_doc is not None and page_idx - 1 < len(plumber_doc.pages):
                plumber_page = plumber_doc.pages[page_idx - 1]

                with contextlib.suppress(Exception):
                    pdf_rtl.read_real_text(plumber_page)

                # Extract tables with cell coordinates
                found_tables = plumber_page.find_tables()
                raw_tables = [_table_rows(table) for table in found_tables]
                page_table_bboxes.extend(table.bbox for table in found_tables)

                for t_idx, raw_tbl in enumerate(raw_tables, 1):
                    cleaned_rows: list[list[object | None]] = []
                    for r_idx, row in enumerate(raw_tbl, 1):
                        row_cells: list[object | None] = []
                        for c_idx, cell in enumerate(row, 1):
                            val = str(cell).strip() if cell is not None else ""
                            row_cells.append(val if val else None)
                            if val:
                                segments.append(
                                    NormalizedSegment(
                                        locator={
                                            "page": page_idx,
                                            "table_index": t_idx,
                                            "row": r_idx,
                                            "column": c_idx,
                                        },
                                        text=val,
                                    )
                                )
                        cleaned_rows.append(row_cells)
                    if cleaned_rows:
                        table_model = NormalizedTable(
                            locator={"page": page_idx, "table_index": t_idx},
                            rows=cleaned_rows,
                        )
                        page_tables.append(table_model)

                tables.extend(page_tables)

                # Extract layout-ordered body segments
                if pdf_rtl.page_has_rtl(plumber_page):
                    cells = [cell for table in found_tables for cell in table.cells]
                    layout_segs = _extract_rtl_page_segments(plumber_page, page_idx, cells)
                else:
                    layout_segs = _extract_layout_page_segments(
                        plumber_page, page_idx, page_table_bboxes
                    )
                if layout_segs:
                    segments.extend(layout_segs)
                else:
                    # Fallback to plain extract_text if word extraction was empty
                    text = _page_text(pypdf_page)
                    # A page with nothing but tables ends up here too. pypdf may give the
                    # letters of right-to-left cells backwards, and the cells are stored already.
                    if text and not (page_tables and pdf_rtl.has_rtl(text)):
                        segments.append(
                            NormalizedSegment(
                                locator={"page": page_idx},
                                text=text,
                            )
                        )
            else:
                # Fallback path when pdfplumber is unavailable
                text = _page_text(pypdf_page)
                if text:
                    segments.append(
                        NormalizedSegment(
                            locator={"page": page_idx},
                            text=text,
                        )
                    )

            if plumber_page is not None:
                # pdfplumber keeps every character, line and layout object of a page for as long
                # as the document is open, so a long text-heavy PDF held all of its pages at once
                # (2.9 GB for a 12 MB file). Everything this page needed has been read.
                plumber_page.close()
    finally:
        if plumber_doc is not None:
            with contextlib.suppress(Exception):
                plumber_doc.close()

    metadata: dict[str, object] = {
        "pages": page_count,
        "tables": len(tables),
    }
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
