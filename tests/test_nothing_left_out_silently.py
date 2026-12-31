"""`find` says when it cut the list, and `add` names what it left out inside a container."""

from __future__ import annotations

import io
import json
import sqlite3
import tarfile
import zipfile
from pathlib import Path
from typing import Any

import pytest
from docx import Document
from PIL import Image
from pypdf import PdfReader, PdfWriter
from reportlab.pdfgen import canvas
from typer.testing import CliRunner

from archiv.cli import app
from archiv.images.index import image_index_path
from archiv.ingestion import ingest_file
from archiv.ingestion.limits import LimitExceededError
from archiv.search import count_matches, search_documents
from archiv.storage.layout import ArchivLayout

runner = CliRunner()


def _zip_bytes(files: dict[str, bytes], compression: int = zipfile.ZIP_DEFLATED) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=compression) as archive:
        for name, data in files.items():
            archive.writestr(name, data)
    return buffer.getvalue()


def _tar_bytes(files: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def _broken_docx() -> bytes:
    """A Word file cut off half way through."""

    buffer = io.BytesIO()
    document = Document()
    document.add_paragraph("lost words")
    document.save(buffer)
    return buffer.getvalue()[: len(buffer.getvalue()) // 2]


def _write(path: Path, data: bytes) -> Path:
    path.write_bytes(data)
    return path


def _run(*args: object) -> Any:
    result = runner.invoke(app, [str(arg) for arg in args])
    assert result.exit_code == 0, result.output
    return result


def _home_with_index(tmp_path: Path) -> Path:
    """A library that already has a search index, as every library but a new one does."""

    home = tmp_path / "home"
    _run("add", _write(tmp_path / "first.txt", b"an earlier document\n"), "--home", home)
    return home


def _add_container(tmp_path: Path, name: str, data: bytes) -> tuple[Path, Any]:
    home = _home_with_index(tmp_path)
    return home, _run("add", _write(tmp_path / name, data), "--home", home)


def _found(home: Path, word: str) -> bool:
    return bool(search_documents(word, home=home))


@pytest.fixture
def many_matches(tmp_path: Path) -> Path:
    home = tmp_path / "home"
    folder = tmp_path / "docs"
    folder.mkdir()
    for number in range(5):
        _write(folder / f"note{number}.txt", f"apricot number {number}\n".encode())
    _run("add", folder, "--home", home)
    return home


def test_find_says_when_the_list_was_cut(many_matches: Path) -> None:
    assert count_matches("apricot", home=many_matches) == 5

    cut = _run("find", "apricot", "--home", many_matches, "--limit", 2)

    assert "Showing 2 of 5 matches" in cut.stdout
    assert "--limit" in cut.stdout
    assert "Found" not in cut.stdout


@pytest.mark.parametrize("limit", [5, 20])
def test_find_keeps_its_line_when_nothing_was_cut(many_matches: Path, limit: int) -> None:
    result = _run("find", "apricot", "--home", many_matches, "--limit", limit)

    assert result.stdout.splitlines()[0] == "Found 5 verified match(es)"
    assert "Showing" not in result.output


def test_find_json_stays_a_list_and_notes_the_cut_on_stderr(many_matches: Path) -> None:
    cut = _run("find", "apricot", "--home", many_matches, "--limit", 2, "--json")
    assert len(json.loads(cut.stdout)) == 2
    assert "Showing 2 of 5 matches" in cut.stderr

    whole = _run("find", "apricot", "--home", many_matches, "--json")
    assert len(json.loads(whole.stdout)) == 5
    assert whole.stderr == ""


def test_zip_names_the_file_it_does_not_read(tmp_path: Path) -> None:
    home, added = _add_container(
        tmp_path, "papers.zip", _zip_bytes({"a.txt": b"quince\n", "data.xyz": b"?"})
    )

    assert "papers.zip/data.xyz: Archiv does not read .xyz files" in added.stdout
    assert "Rejected unsupported: 1" in added.stdout
    assert "Partially searchable (degraded): 1" in added.stdout
    assert "papers.zip: 1 file(s) inside it were not added" in added.stdout
    assert _found(home, "quince")


def test_damaged_file_inside_a_zip_does_not_hide_its_neighbours(tmp_path: Path) -> None:
    home = _home_with_index(tmp_path)
    archive = _write(
        tmp_path / "papers.zip",
        _zip_bytes({"a.txt": b"quince\n", "broken.docx": _broken_docx(), "z.txt": b"medlar\n"}),
    )

    added = _run("add", archive, "--home", home, "--json")
    payload = json.loads(added.stdout)

    assert [(Path(p["path"]).name, p["kind"]) for p in payload["problems"]] == [
        ("papers.zip", "partial"),
        ("broken.docx", "unreadable"),
    ]
    assert payload["problems"][1]["path"].endswith("papers.zip/broken.docx")
    assert payload["problems"][1]["reason"]
    assert payload["failed"] == 1
    assert _found(home, "quince")
    assert _found(home, "medlar")
    originals = ArchivLayout.resolve(home).root / "originals"
    assert all(p.read_bytes() != _broken_docx() for p in originals.rglob("*") if p.is_file())


def test_member_with_a_bad_checksum_is_named(tmp_path: Path) -> None:
    data = _zip_bytes(
        {"a.txt": b"quince\n", "bad.txt": b"spoiled words\n"}, zipfile.ZIP_STORED
    ).replace(b"spoiled words", b"spoiled w0rds")

    home, added = _add_container(tmp_path, "papers.zip", data)

    assert "papers.zip/bad.txt: " in added.stdout
    assert _found(home, "quince")


def test_tar_names_what_it_left_out(tmp_path: Path) -> None:
    home, added = _add_container(
        tmp_path,
        "papers.tar",
        _tar_bytes({"broken.docx": _broken_docx(), "data.xyz": b"?", "z.txt": b"medlar\n"}),
    )

    assert "papers.tar/broken.docx: " in added.stdout
    assert "papers.tar/data.xyz: " in added.stdout
    assert _found(home, "medlar")


def test_pdf_names_the_attachment_it_left_out(tmp_path: Path) -> None:
    page = io.BytesIO()
    drawing = canvas.Canvas(page)
    drawing.drawString(72, 720, "covering letter")
    drawing.save()
    writer = PdfWriter()
    writer.append(PdfReader(page))
    writer.add_attachment("broken.docx", _broken_docx())
    writer.add_attachment("data.xyz", b"?")
    writer.add_attachment("z.txt", b"medlar\n")
    output = io.BytesIO()
    writer.write(output)

    home, added = _add_container(tmp_path, "letter.pdf", output.getvalue())

    assert "letter.pdf/broken.docx: " in added.stdout
    assert "letter.pdf/data.xyz: " in added.stdout
    assert _found(home, "medlar")


def test_zip_inside_a_zip_gives_the_whole_path(tmp_path: Path) -> None:
    inner = _zip_bytes({"notes.xyz": b"?", "deep.txt": b"medlar\n"})

    home, added = _add_container(
        tmp_path, "outer.zip", _zip_bytes({"inner.zip": inner, "a.txt": b"quince\n"})
    )

    assert "outer.zip/inner.zip/notes.xyz: " in added.stdout
    assert _found(home, "medlar")
    assert _found(home, "quince")


def test_a_folder_shows_the_zip_it_holds(tmp_path: Path) -> None:
    folder = tmp_path / "docs"
    folder.mkdir()
    _write(folder / "papers.zip", _zip_bytes({"data.xyz": b"?"}))
    _write(folder / "a.txt", b"quince\n")

    added = _run("add", folder, "--home", tmp_path / "home")

    assert "  papers.zip/data.xyz: " in added.stdout


def test_a_picture_inside_a_zip_reaches_an_existing_picture_index(tmp_path: Path) -> None:
    home = tmp_path / "home"
    pictures: dict[str, bytes] = {}
    for name in ("first.png", "second.png"):
        buffer = io.BytesIO()
        Image.new("RGB", (32, 32), "red" if name == "first.png" else "blue").save(buffer, "PNG")
        pictures[name] = buffer.getvalue()
    _run("add", _write(tmp_path / "first.png", pictures["first.png"]), "--home", home)
    papers = _write(tmp_path / "papers.zip", _zip_bytes({"second.png": pictures["second.png"]}))
    _run("add", papers, "--home", home)

    with sqlite3.connect(image_index_path(ArchivLayout.resolve(home))) as connection:
        names = {row[0] for row in connection.execute("SELECT source_name FROM image_embeddings")}
    assert names == {"first.png", "second.png"}


def test_a_cut_off_office_file_is_named_in_plain_words(tmp_path: Path) -> None:
    whole = _zip_bytes({"word/document.xml": b"x" * 500})
    archive = _write(tmp_path / "a.zip", _zip_bytes({"b.docx": whole[:-60], "c.txt": b"c"}))
    added = _run("add", archive, "--home", tmp_path / "home")

    assert "  a.zip/b.docx: the file is damaged: a part of it is missing" in added.stdout


def test_a_picture_that_is_too_large_is_left_out_and_named(tmp_path: Path) -> None:
    buffer = io.BytesIO()
    Image.new("1", (10_000, 9_000)).save(buffer, "PNG")
    archive = _write(tmp_path / "a.zip", _zip_bytes({"big.png": buffer.getvalue(), "b.txt": b"b"}))
    added = _run("add", archive, "--home", tmp_path / "home")

    assert "Added: 1 file(s)" in added.stdout
    assert "  a.zip/big.png: " in added.stdout
    assert "pixels" in added.stdout


def test_a_safety_limit_still_refuses_the_whole_zip(tmp_path: Path) -> None:
    hostile = _zip_bytes({"../evil.txt": b"hostile"})
    archive = _write(tmp_path / "outer.zip", _zip_bytes({"data.xyz": b"?", "inner.zip": hostile}))

    with pytest.raises(LimitExceededError, match="unsafe member path"):
        ingest_file(archive, home=tmp_path / "home")
