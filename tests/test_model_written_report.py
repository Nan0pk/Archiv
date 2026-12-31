"""A report written by a model must be produced, and must never hide what it lacks."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import cast

import pytest
from docx import Document
from openpyxl import Workbook
from openpyxl.worksheet.worksheet import Worksheet
from typer.testing import CliRunner

from archiv import tasks
from archiv.cli import app
from archiv.model_adapter import ModelConfig, save_model_config
from archiv.report_contracts import ReportManifest
from archiv.reports.validation import validate_report

RUNNER = CliRunner()
FILES = {
    "decision.txt": "Decision record\n\nThe pilot starts on 5 August 2026.\n",
    "findings.txt": "Finding one\n\nBackups were not tested.\n\nFinding two\n\nThe roof leaks.\n",
}
REQUEST = "Report the decision and each finding"


class _Model:
    """Answers in its own words, citing whatever the test tells it to."""

    def __init__(self, said: list[tuple[str, str | None]]) -> None:
        self.said = said

    def complete(self, prompt: str) -> str:
        lines = re.findall(r"\[(CIT-\d+)\] \([^)]*\) ([^\n]*)", prompt)
        cells = re.findall(r"\[(CIT-\d+)\] ([^(|\n]+?)(?: \||\n)", prompt)
        labels = {text: label for label, text in [*lines, *cells]}
        return json.dumps(
            {
                "schema_version": "1",
                "paragraphs": [
                    {
                        "paragraph_id": f"PAR-{number}",
                        "text": text,
                        "citation_ids": [labels[passage]] if passage else [],
                    }
                    for number, (text, passage) in enumerate(self.said, 1)
                ],
                "insufficient_evidence": [] if self.said else ["No decision is recorded."],
            }
        )


def _write(path: Path, text: str) -> None:
    if path.suffix != ".xlsx":
        path.write_text(text, encoding="utf-8")
        return
    book = Workbook()
    sheet = cast(Worksheet, book.active)
    for line in text.splitlines():
        sheet.append(line.split(","))
    book.save(path)


def _report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, said: list[tuple[str, str | None]]
) -> tuple[int, str, Path]:
    home = tmp_path / "home"
    for name, text in FILES.items():
        _write(tmp_path / name, text)
        assert RUNNER.invoke(app, ["add", str(tmp_path / name), "--home", str(home)]).exit_code == 0
    save_model_config(
        ModelConfig(
            adapter="openai-compatible-loopback", endpoint="http://127.0.0.1:9", model="stand-in"
        ),
        home,
    )

    def stand_in(_model: ModelConfig, _home: Path) -> _Model:
        return _Model(said)

    monkeypatch.setattr(tasks, "build_model_adapter", stand_in)
    result = RUNNER.invoke(app, ["report", REQUEST, "--no-render", "--home", str(home)])
    return result.exit_code, result.output, home


def _paragraphs(home: Path) -> list[str]:
    path = next(home.rglob("archiv-report.docx"))
    return [paragraph.text for paragraph in Document(str(path)).paragraphs]


def test_a_report_in_the_models_own_words_is_produced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    code, output, home = _report(
        tmp_path,
        monkeypatch,
        [
            ("There is a leak in the roof.", "The roof leaks."),
            ("Work begins in early August 2026.", "The pilot starts on 5 August 2026."),
        ],
    )
    assert code == 0, output
    text = _paragraphs(home)
    manifest = ReportManifest.model_validate_json(
        next(home.rglob("*.manifest.json")).read_text(encoding="utf-8")
    )
    numbers = {source.excerpt: source.number for source in manifest.sources}

    # Each label points at the passage the model cited, not at its position in some list.
    assert f"There is a leak in the roof. [{numbers['The roof leaks.']}]" in text
    august = numbers["The pilot starts on 5 August 2026."]
    assert f"Work begins in early August 2026. [{august}]" in text
    assert any("cannot check that a passage says what the answer says" in line for line in text)


def test_statements_without_a_source_are_marked_in_the_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    code, output, home = _report(
        tmp_path,
        monkeypatch,
        [
            ("The roof leaks. [2]", "The roof leaks."),
            ("The tenant was evicted.", None),
            ("Repairs cost 9,000.", "The roof leaks."),
        ],
    )
    assert code == 0, output
    text = _paragraphs(home)

    assert "The roof leaks. (2) [1]" in text
    assert "The tenant was evicted. (no source given)" in text
    assert 'No source given for "The tenant was evicted."' in text
    assert 'Not found in the cited passage: 9,000. See "Repairs cost 9,000."' in text


def test_a_report_names_everything_that_was_sent_to_the_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    code, output, home = _report(tmp_path, monkeypatch, [("A leak.", "The roof leaks.")])
    assert code == 0, output
    path = next(home.rglob("archiv-report.docx"))
    manifest = next(home.rglob("*.manifest.json"))
    text = _paragraphs(home)
    listed = text[text.index("Also Sent to the Model") + 1 : text.index("Provenance")]

    assert [line.split(":")[0] for line in listed] == ["decision.txt", "findings.txt"]
    assert "It was given 6 passage(s) of your documents and cited 1." in "\n".join(text)

    document = Document(str(path))
    next(item for item in document.paragraphs if item.text == listed[0]).text = "nothing else"
    changed = tmp_path / "changed.docx"
    document.save(str(changed))
    errors = validate_report(changed, manifest, home=home).errors
    assert any("what else was sent to the model" in error for error in errors), errors


def test_a_cell_in_a_report_is_shown_with_its_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(FILES, "costs.xlsx", "item,cost\nroof finding,1200\n")
    code, output, home = _report(tmp_path, monkeypatch, [("The roof costs 4500.", "1200")])
    assert code == 0, output
    text = _paragraphs(home)

    rows = "row 1: A item | B cost\nrow 2: A roof finding | B 1200"
    assert f"Its row, as sent to the model:\n{rows}" in text
    assert 'Not found in the cited passage: 4500. See "The roof costs 4500."' in text


def test_a_changed_model_report_no_longer_passes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    code, output, home = _report(tmp_path, monkeypatch, [("A leak.", "The roof leaks.")])
    assert code == 0, output
    path = next(home.rglob("archiv-report.docx"))
    manifest = next(home.rglob("*.manifest.json"))

    for old, new, complaint in (
        ("A leak. [1]", "A leak.", "neither a source nor a warning"),
        ("A leak. [1]", "A leak. [7]", "not listed"),
        ("Validated excerpt: The roof leaks.", "Validated excerpt: Fine.", "missing from appendix"),
    ):
        document = Document(str(path))
        paragraph = next(item for item in document.paragraphs if item.text == old)
        paragraph.text = new
        changed = tmp_path / "changed.docx"
        document.save(str(changed))
        errors = validate_report(changed, manifest, home=home).errors
        assert any(complaint in error for error in errors), errors


def test_a_report_without_any_source_says_why_it_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    code, output, _home = _report(tmp_path, monkeypatch, [("The tenant was evicted.", None)])

    assert code == 1
    assert "the model named no source for what it wrote" in output


def test_an_answer_that_cites_nothing_fails_in_plain_words(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    code, output, _home = _report(tmp_path, monkeypatch, [])

    assert code == 1
    assert "the model found nothing in your documents to report" in output
    assert "No decision is recorded." in output


def test_a_report_without_a_model_finds_a_request_in_plain_words(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _code, _output, home = _report(tmp_path, monkeypatch, [("A leak.", "The roof leaks.")])
    result = RUNNER.invoke(
        app, ["report", REQUEST, "--deterministic", "--no-render", "--home", str(home)]
    )
    assert result.exit_code == 0, result.output
