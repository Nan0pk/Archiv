from __future__ import annotations

import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest
from ingestion_support import GENERATOR


@pytest.fixture(autouse=True)
def isolate_from_this_machine(
    monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[None]:
    """Keep tests independent of this machine's OCR tools, settings and library."""

    monkeypatch.setenv("ARCHIV_OCR", "off")
    # A library remembered by `archiv setup` on this machine must not redirect tests.
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path_factory.mktemp("xdg-config")))
    # A test that names no library must not write to the real one.
    monkeypatch.delenv("ARCHIV_HOME", raising=False)
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path_factory.mktemp("xdg-data")))
    yield


@pytest.fixture
def ingestion_corpus(tmp_path: Path) -> Path:
    """Generate the public-safe corpus used by ingestion acceptance tests."""

    output = tmp_path / "corpus"
    subprocess.run(
        [sys.executable, str(GENERATOR), "--output", str(output)],
        check=True,
    )
    return output
