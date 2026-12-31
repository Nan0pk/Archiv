"""Build small PDFs that place right-to-left letters the way real programs do.

Every shape is placed on its own, with its own width, and the PDF says which text a shape
stands for. No font is needed, so the tests do not depend on what a machine has installed.
Shapes are listed as they stand on the page, from left to right.
"""

from __future__ import annotations

import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True, slots=True)
class Shape:
    """One drawn shape: ``text`` is what the font says it means (None: the font does not say)."""

    text: str | None
    width: int = 500  # In thousandths of the letter size.
    rise: float = 0.0


def drawn(right_to_left_words: Sequence[str]) -> list[Shape]:
    """Place words from the right of the page, as a reader of Urdu or Hebrew meets them.

    A word with right-to-left letters is drawn backwards. Numbers and Latin words are not.
    """

    shapes: list[Shape] = []
    for word in reversed(right_to_left_words):
        if shapes:
            shapes.append(Shape(" ", 250))
        letters = (
            reversed(word)
            if any(unicodedata.bidirectional(letter) in {"R", "AL"} for letter in word)
            else iter(word)
        )
        shapes.extend(Shape(letter) for letter in letters)
    return shapes


class Page:
    def __init__(self) -> None:
        self.commands: list[str] = []
        self._shapes: dict[tuple[str | None, int], int] = {}

    def draw(self, shapes: Sequence[Shape], *, x: float, y: float, size: int = 12) -> float:
        """Draw shapes side by side from ``x`` and return where they end."""

        for shape in shapes:
            code = self._shapes.setdefault((shape.text, shape.width), len(self._shapes) + 1)
            self.commands.append(
                f"BT /F1 {size} Tf 1 0 0 1 {x:.3f} {y + shape.rise:.3f} Tm <{code:04X}> Tj ET"
            )
            x += shape.width * size / 1000
        return x

    def draw_meaning(
        self, text: str, shapes: Sequence[Shape], *, x: float, y: float, size: int = 12
    ) -> float:
        """Draw a group of shapes with the real text attached to it (``ActualText``)."""

        encoded = ("\ufeff" + text).encode("utf-16-be").hex()
        self.commands.append(f"/Span <</ActualText <{encoded}>>> BDC")
        x = self.draw(shapes, x=x, y=y, size=size)
        self.commands.append("EMC")
        return x

    def box(self, x0: float, y0: float, x1: float, y1: float) -> None:
        self.commands.append(f"{x0} {y0} {x1 - x0} {y1 - y0} re S")

    def save(self, path: Path) -> Path:
        mapping = "\n".join(
            f"<{code:04X}> <{text.encode('utf-16-be').hex()}>"
            for (text, _), code in self._shapes.items()
            if text is not None
        )
        count = sum(text is not None for text, _ in self._shapes)
        unicode_map = (
            "/CIDInit /ProcSet findresource begin 12 dict begin begincmap\n"
            "1 begincodespacerange <0000> <FFFF> endcodespacerange\n"
            f"{count} beginbfchar\n{mapping}\nendbfchar\n"
            "endcmap end end"
        )
        widths = " ".join(f"{code} [{width}]" for (_, width), code in self._shapes.items())
        objects = [
            "<</Type /Catalog /Pages 2 0 R>>",
            "<</Type /Pages /Kids [3 0 R] /Count 1>>",
            "<</Type /Page /Parent 2 0 R /MediaBox [0 0 600 800] /Contents 4 0 R "
            "/Resources <</Font <</F1 5 0 R>>>>>>",
            _stream("\n".join(self.commands)),
            "<</Type /Font /Subtype /Type0 /BaseFont /Shapes /Encoding /Identity-H "
            "/DescendantFonts [6 0 R] /ToUnicode 7 0 R>>",
            "<</Type /Font /Subtype /CIDFontType2 /BaseFont /Shapes /CIDSystemInfo "
            f"<</Registry (Adobe) /Ordering (Identity) /Supplement 0>> /W [{widths}] "
            "/FontDescriptor 8 0 R>>",
            _stream(unicode_map),
            "<</Type /FontDescriptor /FontName /Shapes /Flags 4 /FontBBox [0 -200 1000 800] "
            "/ItalicAngle 0 /Ascent 800 /Descent -200 /CapHeight 700 /StemV 80>>",
        ]
        out = b"%PDF-1.7\n"
        offsets: list[int] = []
        for number, body in enumerate(objects, 1):
            offsets.append(len(out))
            out += f"{number} 0 obj\n{body}\nendobj\n".encode("ascii")
        start = len(out)
        out += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode("ascii")
        out += b"".join(f"{offset:010d} 00000 n \n".encode("ascii") for offset in offsets)
        out += (
            f"trailer <</Size {len(objects) + 1} /Root 1 0 R>>\nstartxref\n{start}\n%%EOF\n"
        ).encode("ascii")
        path.write_bytes(out)
        return path


def _stream(content: str) -> str:
    return f"<</Length {len(content)}>>\nstream\n{content}\nendstream"
