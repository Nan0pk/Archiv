"""The questions printed in the instructions must work on the sample folder they use."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from typer.testing import CliRunner

from archiv.cli import app
from archiv.search import retrieve_evidence

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = re.compile(r'^\$? ?archiv (?:ask|report) "([^"]+)"', re.MULTILINE)
EXAMPLES = sorted(
    {
        question
        for name in ("README.md", "docs/offline-alpha.md")
        for question in EXAMPLE.findall((ROOT / name).read_text(encoding="utf-8"))
    }
)


@pytest.fixture(scope="module")
def sample_home(tmp_path_factory: pytest.TempPathFactory) -> Path:
    folder = tmp_path_factory.mktemp("sample")
    runner = CliRunner()
    assert runner.invoke(app, ["sample-vault", str(folder / "vault")]).exit_code == 0
    runner.invoke(app, ["add", str(folder / "vault"), "--home", str(folder / "home")])
    return folder / "home"


@pytest.mark.parametrize("question", EXAMPLES)
def test_documented_questions_find_something(question: str, sample_home: Path) -> None:
    assert retrieve_evidence(question, home=sample_home).results
