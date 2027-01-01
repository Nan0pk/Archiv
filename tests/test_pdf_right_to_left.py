"""Right-to-left text in a PDF is stored the way it is read and typed.

Before this, an Urdu, Arabic, Persian or Hebrew word came out of a PDF with its letters
backwards, often in display shapes that no keyboard types, so no search could find it. The same
reader also dropped any word printed across the middle of a page, in every language.
"""

from __future__ import annotations

import random
from collections import Counter
from io import BytesIO
from pathlib import Path

import pytest
from reportlab.pdfgen.canvas import Canvas
from rtl_pdf_support import Page, Shape, drawn

from archiv.contracts import NormalizedDocument
from archiv.ingestion import ingest_file, pdf_rtl, rebuild_derived
from archiv.ingestion import normalize_pdf as reader
from archiv.search import rebuild_search_index, search_documents, validate_citation


def _read(path: Path) -> NormalizedDocument:
    return reader.normalize_pdf(path, "0" * 64, source_name=path.name, media_type="application/pdf")


def _lines(path: Path) -> list[str]:
    return [segment.text for segment in _read(path).segments]


@pytest.mark.parametrize(
    "words",
    [
        ["کرایہ", "ہر", "ماہ", "کی", "5", "تاریخ", "کو", "45000", "روپے"],
        ["تم", "توقيع", "العقد", "رقم", "INV-778", "في", "12/05/2024"],
        ["مبلغ", "۲۵۰۰", "ریال", "در", "تهران"],
        ["החוזה", "נחתם", "במשרד", "DOC-45", "בירושלים"],
    ],
    ids=["urdu", "arabic", "persian", "hebrew"],
)
def test_a_line_is_stored_in_the_order_it_is_read(tmp_path: Path, words: list[str]) -> None:
    page = Page()
    page.draw(drawn(words), x=60, y=700)

    segments = _read(page.save(tmp_path / "line.pdf")).segments

    assert [segment.text for segment in segments] == [" ".join(words)]
    box = segments[0].locator["bbox"]
    assert isinstance(box, list)
    assert box[0] == 60.0
    assert segments[0].locator["page"] == 1


def test_display_shapes_become_the_letters_people_type(tmp_path: Path) -> None:
    page = Page()
    # "book" in Arabic and "no", drawn with initial, medial and final shapes.
    page.draw([Shape(shape) for shape in ("ﺏ", "ﺎ", "ﺘ", "ﻛ")], x=100, y=700)
    page.draw([Shape("ﻻ")], x=100, y=600)

    assert _lines(page.save(tmp_path / "shapes.pdf")) == ["كتاب", "لا"]


def test_words_without_drawn_blanks_are_kept_apart(tmp_path: Path) -> None:
    page = Page()
    end = page.draw(drawn(["مکان"]), x=100, y=700)
    page.draw(drawn(["مالک"]), x=end + 4, y=700)

    assert _lines(page.save(tmp_path / "gaps.pdf")) == ["مالک مکان"]


def _spaced(page: Page, words: list[list[Shape]], *, x: float, y: float, blank_after: int) -> None:
    """Draw words with only one drawn blank between them; the other gaps are left empty."""

    for number, word in enumerate(words):
        x = page.draw(word, x=x, y=y) + 4
        if number == blank_after:
            page.draw([Shape(" ", 250)], x=x - 4, y=y)


def test_one_drawn_blank_does_not_hide_the_other_gaps(tmp_path: Path) -> None:
    page = Page()
    english = ["Your", "safety", "is", "important", "to", "us"]
    _spaced(page, [[Shape(c) for c in w] for w in english], x=60, y=700, blank_after=2)
    urdu = ["یہ", "قرارداد", "دو", "شرکت", "کا", "ہے"]
    _spaced(page, [drawn([word]) for word in reversed(urdu)], x=60, y=600, blank_after=2)

    assert _lines(page.save(tmp_path / "blanks.pdf")) == [" ".join(english), " ".join(urdu)]


@pytest.mark.parametrize(
    "number", ["12-05-2024", "+92-300-1234567", "0300-1234567", "10-20", "12/05/2024", "10:30"]
)
def test_a_number_is_stored_as_it_is_printed(tmp_path: Path, number: str) -> None:
    page = Page()
    page.draw(drawn(["فون", number, "ہے"]), x=60, y=700)

    assert _lines(page.save(tmp_path / "number.pdf")) == [f"فون {number} ہے"]


def test_a_list_number_keeps_its_dash_behind_it(tmp_path: Path) -> None:
    page = Page()
    end = page.draw(drawn(["کرایہ"]), x=60, y=700)
    page.draw([Shape(shape) for shape in " -12"], x=end, y=700)

    assert _lines(page.save(tmp_path / "item.pdf")) == ["12- کرایہ"]


def test_a_label_in_an_english_document_comes_first(tmp_path: Path) -> None:
    page = Page()
    page.draw([Shape(letter) for letter in "This lease is for the flat below."], x=60, y=700)
    for row, (label, name, rest) in enumerate(
        (("Owner: ", ["محمد", "علي"], ""), ("Address ", ["شارع", "الملك", "فيصل"], ", Cairo"))
    ):
        x = page.draw([Shape(letter) for letter in label], x=60, y=600 - 40 * row)
        x = page.draw(drawn(name), x=x, y=600 - 40 * row)
        page.draw([Shape(letter) for letter in rest], x=x, y=600 - 40 * row)

    assert _lines(page.save(tmp_path / "labels.pdf"))[1:] == [
        "Owner: محمد علي",
        "Address شارع الملك فيصل, Cairo",
    ]


def test_an_arabic_sentence_in_an_english_document_starts_at_its_right_end(tmp_path: Path) -> None:
    page = Page()
    page.draw([Shape(letter) for letter in "This lease is for the flat below."], x=60, y=700)
    words = ["يدفع", "المستأجر", "مبلغ", "العقد", "رقم", "INV-778"]
    page.draw([Shape("."), *drawn(words)], x=60, y=600)

    assert _lines(page.save(tmp_path / "bilingual.pdf"))[1:] == [" ".join(words) + "."]


@pytest.mark.parametrize(
    ("before", "prefix"),
    [
        (["אפשר", "לשלוח", "קובץ", "Word", "או", "לשמור"], "ב-"),
        (["افتح", "ملف", "Word", "ثم", "احفظه", "بصيغة"], "الـ"),
    ],
    ids=["hebrew", "arabic"],
)
def test_a_prefix_joined_to_a_latin_word_does_not_stop_the_reading(
    tmp_path: Path, before: list[str], prefix: str
) -> None:
    page = Page()
    page.draw(
        [
            *(Shape(letter) for letter in "PDF"),
            *(Shape(letter) for letter in reversed(prefix)),
            Shape(" ", 250),
            *drawn(before),
        ],
        x=60,
        y=700,
    )

    assert _lines(page.save(tmp_path / "prefix.pdf")) == [" ".join([*before, f"{prefix}PDF"])]


def test_no_mixture_of_letters_stops_the_reading_or_loses_one() -> None:
    choose = random.Random(20261231)
    letters = "אבגמشمكی0159۲۵ABcd-+:/.,%$()[]!  "
    for _ in range(5000):
        text = "".join(choose.choices(letters, k=choose.randint(1, 14)))
        line = [
            {"text": letter, "x0": 6.0 * place, "x1": 6.0 * place + 6, "size": 12.0}
            for place, letter in enumerate(text)
        ]
        for page_rtl in (True, False):
            read = pdf_rtl.line_text(line, page_rtl=page_rtl)
            # A bracket may be turned round, which is part of reading from the right.
            turned = str.maketrans(")]", "([")
            assert Counter(read.translate(turned).replace(" ", "")) == Counter(
                text.translate(turned).replace(" ", "")
            ), text


def test_text_in_a_table_outline_but_in_no_cell_is_kept(tmp_path: Path) -> None:
    page = Page()
    # Three cells of a two-by-two table; the fourth has no lines around it.
    for x, y in ((100, 640), (100, 600), (250, 640)):
        page.box(x, y, x + 150, y + 40)
        page.draw(drawn(["کرایہ"]), x=x + 20, y=y + 15)
    page.draw(drawn(["گمشدہ"]), x=290, y=615)

    lines = _lines(page.save(tmp_path / "corner.pdf"))

    assert sorted(lines) == sorted(["کرایہ"] * 3 + ["گمشدہ"])


def test_a_latin_accent_stays_with_its_latin_letter(tmp_path: Path) -> None:
    page = Page()
    end = page.draw([Shape(letter) for letter in "cafe"], x=60, y=700)
    page.draw([Shape("\u0301", 0)], x=end - 1, y=700)
    page.draw(drawn(["مالک"]), x=end + 4, y=700)

    assert _lines(page.save(tmp_path / "accent.pdf")) == ["مالک cafe\u0301"]


def test_brackets_point_the_right_way(tmp_path: Path) -> None:
    for name, left, right in (("as-drawn", "(", ")"), ("as-typed", ")", "(")):
        page = Page()
        second, first = drawn(["منزل"]), drawn(["دوسری"])
        page.draw(
            [Shape(left), *second, Shape(" ", 250), *first, Shape(right)],
            x=100,
            y=700,
        )
        assert _lines(page.save(tmp_path / f"{name}.pdf")) == ["(دوسری منزل)"], name


def test_right_to_left_words_inside_an_english_line(tmp_path: Path) -> None:
    page = Page()
    end = page.draw([Shape(letter) for letter in "The office in "], x=60, y=700)
    end = page.draw(drawn(["دفتر", "لاہور"]), x=end, y=700)
    page.draw([Shape(letter) for letter in " is open on Monday"], x=end, y=700)

    assert _lines(page.save(tmp_path / "mixed.pdf")) == [
        "The office in دفتر لاہور is open on Monday"
    ]


def test_vowel_marks_stay_with_their_letter(tmp_path: Path) -> None:
    page = Page()
    # Each mark takes no room and is drawn over the middle of its letter.
    page.draw([Shape("ب"), Shape("ت"), Shape("ك")], x=100, y=700)
    for mark, x in (("\u064e", 103), ("\u064e", 109), ("\u064f", 115)):
        page.draw([Shape(mark, 0)], x=x, y=705)

    assert _lines(page.save(tmp_path / "marks.pdf")) == ["ك\u064fت\u064eب\u064e"]


def _nastaliq(page: Page, *, x: float, y: float) -> None:
    """Draw "ہے کتاب" as a Nastaliq font does: bare strokes, loose dots, stepping down."""

    for text, shapes in (
        ("ب", [Shape(None, 0, -3), Shape("ی", 700)]),
        ("ا", [Shape("ا", 300)]),
        ("ت", [Shape(None, 0, 9), Shape("ی", 300, 4)]),
        ("ک", [Shape("ک", 400, 8)]),
        (" ", [Shape(" ", 200)]),
        ("ے", [Shape(None, 900)]),
        ("ہ", [Shape(None, 300, 5)]),
    ):
        x = page.draw_meaning(text, shapes, x=x, y=y)


def test_text_attached_to_the_shapes_wins_over_the_shapes(tmp_path: Path) -> None:
    page = Page()
    _nastaliq(page, x=100, y=700)
    _nastaliq(page, x=100, y=670)

    assert _lines(page.save(tmp_path / "nastaliq.pdf")) == ["ہے کتاب", "ہے کتاب"]


def test_text_attached_to_the_wrong_shapes_is_not_used(tmp_path: Path) -> None:
    # Seen in a real file: the letters of each word were attached one shape too far along.
    page = Page()
    x = 100.0
    for shape, attached in zip("ﺏﺎﺘﻛ", "كبات", strict=True):
        x = page.draw_meaning(attached, [Shape(shape)], x=x, y=700)

    assert _lines(page.save(tmp_path / "misplaced.pdf")) == ["كتاب"]


def test_damaged_markers_do_not_stop_the_reading(tmp_path: Path) -> None:
    page = Page()
    page.commands.append("EMC EMC")
    page.draw(drawn(["مالک", "مکان"]), x=100, y=700)
    page.commands.append("/Span /NoSuchName BDC /Span <</ActualText 7>> BDC")
    page.draw(drawn(["کرایہ", "دار"]), x=100, y=600)

    assert _lines(page.save(tmp_path / "damaged.pdf")) == ["مالک مکان", "کرایہ دار"]


def test_a_letter_the_font_does_not_name_leaves_a_visible_gap(tmp_path: Path) -> None:
    page = Page()
    page.draw([Shape("ب"), Shape(None), Shape("ك")], x=100, y=700)

    assert _lines(page.save(tmp_path / "unnamed.pdf")) == ["ك\ufffdب"]


def test_table_cells_are_read_right_to_left(tmp_path: Path) -> None:
    page = Page()
    for column, words in enumerate((["45000"], ["کرایہ", "دار"])):
        for row in range(2):
            x, y = 100 + 150 * column, 600 - 40 * row
            page.box(x, y, x + 150, y + 40)
            page.draw(drawn(words), x=x + 20, y=y + 15)

    document = _read(page.save(tmp_path / "table.pdf"))

    assert [table.rows for table in document.tables] == [[["45000", "کرایہ دار"]] * 2]
    assert [segment.text for segment in document.segments] == ["45000", "کرایہ دار"] * 2


def test_the_right_column_is_read_first_and_the_title_before_both(tmp_path: Path) -> None:
    page = Page()
    page.draw(drawn(["معاہدہ", "کرایہ", "داری", "لاہور"]), x=200, y=740, size=18)
    for row, (right, left) in enumerate(
        (("پہلا", "چوتھا"), ("دوسرا", "پانچواں"), ("تیسرا", "چھٹا"))
    ):
        page.draw(drawn([right, "حصہ", "کرایہ", "دار"]), x=340, y=700 - 20 * row)
        # Baselines of the two columns need not agree.
        page.draw(drawn([left, "حصہ", "کرایہ", "دار"]), x=80, y=695 - 20 * row)

    segments = _read(page.save(tmp_path / "columns.pdf")).segments

    assert [(segment.locator.get("column"), segment.text) for segment in segments] == [
        (None, "معاہدہ کرایہ داری لاہور"),
        (1, "پہلا حصہ کرایہ دار"),
        (1, "دوسرا حصہ کرایہ دار"),
        (1, "تیسرا حصہ کرایہ دار"),
        (2, "چوتھا حصہ کرایہ دار"),
        (2, "پانچواں حصہ کرایہ دار"),
        (2, "چھٹا حصہ کرایہ دار"),
    ]


def test_rows_of_labels_and_amounts_stay_whole(tmp_path: Path) -> None:
    page = Page()
    for row, (label, amount) in enumerate(
        (("کرایہ", "45000"), ("ضمانت", "90000"), ("بجلی", "3450"))
    ):
        page.draw(drawn([label]), x=480, y=700 - 20 * row)
        page.draw(drawn([amount]), x=80, y=700 - 20 * row)

    assert [s.text for s in _read(page.save(tmp_path / "rows.pdf")).segments] == [
        "کرایہ 45000",
        "ضمانت 90000",
        "بجلی 3450",
    ]


def test_a_label_and_its_value_stay_on_one_line(tmp_path: Path) -> None:
    page = Page()
    page.draw(drawn(["کرایہ"]), x=480, y=700)
    page.draw(drawn(["45000"]), x=80, y=700)

    assert _lines(page.save(tmp_path / "form.pdf")) == ["کرایہ 45000"]


def test_without_the_pdf_add_on_display_shapes_are_still_replaced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    page = Page()
    page.draw([Shape("ﻛﺘﺎﺏ", 2000)], x=100, y=700)
    path = page.save(tmp_path / "basic.pdf")
    monkeypatch.setattr(reader, "pdfplumber", None)

    assert _lines(path) == ["كتاب"]


def test_typed_words_find_the_document_and_the_citation_holds(tmp_path: Path) -> None:
    home = tmp_path / "home"
    page = Page()
    page.draw([Shape(shape) for shape in "ﺪﻘﻌﻟﺍ"], x=100, y=700)
    source = page.save(tmp_path / "contract.pdf")
    digest = ingest_file(source, home=home).object_sha256
    rebuild_search_index(home=home)

    results = search_documents("العقد", home=home)

    assert [result.text for result in results] == ["العقد"]
    assert validate_citation(results[0].citation, home=home).valid
    # A library filled by an older version is repaired from the untouched original.
    rebuild_derived(digest, home=home)
    assert validate_citation(results[0].citation, home=home).valid


def _english(draw: list[tuple[float, float, str]]) -> bytes:
    raw = BytesIO()
    canvas = Canvas(raw, pagesize=(600, 800), invariant=1)
    canvas.setFont("Helvetica", 12)
    for x, y, text in draw:
        canvas.drawString(x, y, text)
    canvas.save()
    return raw.getvalue()


def test_a_word_across_the_middle_of_the_page_is_not_lost(tmp_path: Path) -> None:
    path = tmp_path / "middle.pdf"
    # "on" is printed across the middle (300), which put it in neither half of the page.
    path.write_bytes(_english([(225, 700, "Rent is due"), (293, 700, "on"), (318, 700, "Friday")]))

    words = " ".join(_lines(path)).split()

    assert sorted(words) == sorted(["Rent", "is", "due", "on", "Friday"])


def test_a_page_without_right_to_left_letters_takes_the_old_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "english.pdf"
    path.write_bytes(_english([(72, 700, "Total cost: 1,250.75 (second floor)")]))

    def refuse(*_: object) -> None:
        raise AssertionError("an English page must not be reordered")

    monkeypatch.setattr(reader, "_extract_rtl_page_segments", refuse)

    assert _lines(path) == ["Total cost: 1,250.75 (second floor)"]
