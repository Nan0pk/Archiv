"""What a new user is told: problem files named, plain model wording, grouped help."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any, cast

import pytest
import typer
from rich.text import Text
from typer.testing import CliRunner

from archiv import setup_cli
from archiv.cli import HELP_PANELS, app
from archiv.user_cli import _model_words  # pyright: ignore[reportPrivateUsage]

DAMAGED_PDF = b"%PDF-1.7\nnot really a pdf"


def _folder_with_problems(root: Path) -> Path:
    folder = root / "Documents"
    (folder / "Contracts").mkdir(parents=True)
    (folder / "notes.txt").write_text("Call the insurer before March.\n", encoding="utf-8")
    (folder / "Contracts" / "broken.pdf").write_bytes(DAMAGED_PDF)
    (folder / "drawing.xyz").write_bytes(b"not a format Archiv reads")
    return folder


def test_add_names_each_problem_file_and_says_why(tmp_path: Path) -> None:
    folder = _folder_with_problems(tmp_path)
    (folder / "photo.png").write_bytes(_tiny_png())

    result = CliRunner().invoke(app, ["add", str(folder), "--home", str(tmp_path / "library")])

    assert result.exit_code == 0, result.output
    lines = result.output.splitlines()
    unreadable = lines.index("Not added, because the file could not be read:")
    assert lines[unreadable + 1].startswith("  Contracts/broken.pdf: ")
    assert "Error:" not in lines[unreadable + 1]
    unsupported = lines.index("Not added, because Archiv does not read this kind of file:")
    assert lines[unsupported + 1] == "  drawing.xyz: Archiv does not read .xyz files"
    partial = lines.index("Added, but only partly searchable:")
    assert lines[partial + 1] == (
        "  photo.png: text in the picture was not read (OCR disabled by ARCHIV_OCR)"
    )


def test_only_files_that_lost_text_are_called_partly_searchable(tmp_path: Path) -> None:
    # Picture reading is off in tests. A PDF with text on every page lost nothing; a PDF
    # page with no text layer was not read.
    from format_matrix_support import build_blank_pdf, build_pdf

    folder = tmp_path / "Documents"
    folder.mkdir()
    (folder / "typed.pdf").write_bytes(build_pdf())
    (folder / "scanned.pdf").write_bytes(build_blank_pdf())

    result = CliRunner().invoke(app, ["add", str(folder), "--home", str(tmp_path / "library")])

    assert result.exit_code == 0, result.output
    assert "Partially searchable (degraded): 1" in result.output
    assert (
        "  scanned.pdf: 1 page(s) with no text layer were not read (OCR disabled by ARCHIV_OCR)"
        in result.output
    )
    assert "typed.pdf" not in result.output


def test_with_tesseract_installed_a_text_pdf_and_its_copy_are_not_flagged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The supported Fedora setup installs Tesseract. Picture reading then records that every
    # page already has text, and the copy reuses the first file's results: neither lost text.
    from format_matrix_support import build_pdf

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    tesseract = bin_dir / "tesseract"
    tesseract.write_text(
        f"#!{sys.executable}\n"
        "import sys\n"
        "if '--version' in sys.argv: print('tesseract 5.5.0-test')\n"
        "elif '--list-langs' in sys.argv: print('List of available languages (1):\\neng')\n",
        encoding="utf-8",
    )
    tesseract.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    monkeypatch.setenv("ARCHIV_OCR", "auto")
    monkeypatch.setenv("ARCHIV_OCR_SANDBOX", "off")
    monkeypatch.setenv("ARCHIV_OCR_LANGUAGES", "eng")
    folder = tmp_path / "Documents"
    folder.mkdir()
    (folder / "Annual report.pdf").write_bytes(build_pdf())
    (folder / "Annual report copy.pdf").write_bytes(build_pdf())

    result = CliRunner().invoke(
        app, ["add", str(folder), "--home", str(tmp_path / "library"), "--json"]
    )

    payload = json.loads(result.output)
    assert payload["duplicates"] == 1
    assert payload["problems"] == []
    assert payload["ingestion_summary"]["degraded"] == 0
    manifests = [
        item["output_path"]
        for added in payload["added"]
        for item in added["processing"]
        if item["processor"] == "archiv.visual-ocr"
    ]
    assert manifests, "picture reading never ran, so this did not test the Tesseract case"
    reasons = {json.loads(Path(path).read_text(encoding="utf-8"))["reason"] for path in manifests}
    assert reasons == {"native text is available for every PDF page"}


def _stand_in_tesseract(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, fail_when: str | None
) -> None:
    """A Tesseract that answers version and language questions, and reads a picture unless
    `fail_when` appears in its arguments or in a page list it is given (then it crashes)."""

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    tesseract = bin_dir / "tesseract"
    tsv = (
        "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\t"
        "left\ttop\twidth\theight\tconf\ttext\n"
        "5\t1\t1\t1\t1\t1\t20\t20\t300\t24\t96.5\tREADABLE\n"
    )
    tesseract.write_text(
        f"""#!{sys.executable}
import sys
from pathlib import Path

if "--version" in sys.argv:
    print("tesseract 5.5.0-test")
    raise SystemExit(0)
if "--list-langs" in sys.argv:
    print("List of available languages (1):\\neng")
    raise SystemExit(0)
fail_when = {fail_when!r}
seen = " ".join(sys.argv)
for argument in sys.argv[1:]:
    path = Path(argument)
    if path.suffix == ".txt" and path.is_file():
        seen += path.read_text()
if fail_when is None or fail_when in seen:
    sys.exit("stand-in Tesseract crashed")
sys.stdout.write({tsv!r})
""",
        encoding="utf-8",
    )
    tesseract.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    monkeypatch.setenv("ARCHIV_OCR", "auto")
    monkeypatch.setenv("ARCHIV_OCR_SANDBOX", "off")
    monkeypatch.setenv("ARCHIV_OCR_LANGUAGES", "eng")


def test_a_picture_whose_text_reading_failed_is_named(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stand_in_tesseract(tmp_path, monkeypatch, fail_when=None)
    folder = tmp_path / "Documents"
    folder.mkdir()
    (folder / "whiteboard.png").write_bytes(_tiny_png())

    result = CliRunner().invoke(app, ["add", str(folder), "--home", str(tmp_path / "library")])

    assert result.exit_code == 0, result.output
    assert "Partially searchable (degraded): 1" in result.output
    assert (
        "  whiteboard.png: text in the picture could not be read "
        "(visual OCR did not complete for any page)"
    ) in result.output


def test_a_text_pdf_is_not_named_when_tesseract_cannot_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Picture reading then fails before it looks at any page, as it does where the sandbox
    # cannot start. Every page has text, so nothing was lost.
    from format_matrix_support import build_blank_pdf, build_pdf

    _stand_in_tesseract(tmp_path, monkeypatch, fail_when=None)
    tesseract = tmp_path / "bin" / "tesseract"
    tesseract.write_text(f"#!{sys.executable}\nimport sys\nsys.exit(127)\n", encoding="utf-8")
    folder = tmp_path / "Documents"
    folder.mkdir()
    (folder / "typed.pdf").write_bytes(build_pdf())
    (folder / "scanned.pdf").write_bytes(build_blank_pdf())

    result = CliRunner().invoke(
        app, ["add", str(folder), "--home", str(tmp_path / "library"), "--json"]
    )

    payload = json.loads(result.output)
    statuses = [
        item["status"]
        for added in payload["added"]
        for item in added["processing"]
        if item["processor"] == "archiv.visual-ocr"
    ]
    assert statuses == ["failed", "failed"], "picture reading must fail for both PDFs here"
    assert [(Path(p["path"]).name, p["reason"].split(" (")[0]) for p in payload["problems"]] == [
        ("scanned.pdf", "1 page(s) with no text layer could not be read")
    ]
    assert payload["ingestion_summary"]["degraded"] == 1


def test_a_scan_whose_second_page_could_not_be_read_is_named(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from reportlab.pdfgen.canvas import Canvas

    _stand_in_tesseract(tmp_path, monkeypatch, fail_when="page-0002")
    folder = tmp_path / "Documents"
    folder.mkdir()
    canvas = Canvas(str(folder / "scan.pdf"), pagesize=(612, 792), invariant=1)
    canvas.showPage()
    canvas.showPage()
    canvas.save()

    result = CliRunner().invoke(
        app, ["add", str(folder), "--home", str(tmp_path / "library"), "--json"]
    )

    payload = json.loads(result.output)
    assert payload["ingestion_summary"]["degraded"] == 1
    (problem,) = payload["problems"]
    assert problem["kind"] == "partial"
    assert problem["reason"].startswith("1 page(s) of pictures or scans could not be read (")


def test_add_lists_problem_files_in_json(tmp_path: Path) -> None:
    folder = _folder_with_problems(tmp_path)

    result = CliRunner().invoke(
        app, ["add", str(folder), "--home", str(tmp_path / "library"), "--json"]
    )

    problems = json.loads(result.output)["problems"]
    assert {(Path(item["path"]).name, item["kind"]) for item in problems} == {
        ("broken.pdf", "unreadable"),
        ("drawing.xyz", "unsupported"),
    }


def test_many_unsupported_files_are_summarised_by_kind(tmp_path: Path) -> None:
    folder = tmp_path / "Photos"
    folder.mkdir()
    (folder / "keep.txt").write_text("A note.\n", encoding="utf-8")
    for number in range(13):
        (folder / f"IMG_{number:04d}.heic").write_bytes(b"x")
    for number in range(2):
        (folder / f"clip{number}.mov").write_bytes(b"x")

    result = CliRunner().invoke(app, ["add", str(folder), "--home", str(tmp_path / "library")])

    assert result.exit_code == 0, result.output
    listed = [line for line in result.output.splitlines() if line.startswith("  ")]
    assert len(listed) == 11
    assert listed[-1] == "  …and 5 more (3 .heic, 2 .mov). `--json` lists every one."


def test_a_folder_with_nothing_readable_still_names_the_files(tmp_path: Path) -> None:
    folder = tmp_path / "Nothing"
    folder.mkdir()
    (folder / "broken.pdf").write_bytes(DAMAGED_PDF)

    result = CliRunner().invoke(app, ["add", str(folder), "--home", str(tmp_path / "library")])

    assert result.exit_code == 1
    assert "  broken.pdf: " in result.stderr


def test_library_warnings_are_not_printed_to_the_terminal(tmp_path: Path) -> None:
    # pypdf logs "EOF marker not found" for this file. Without a handler Python prints it,
    # bare, before Archiv's own output. Run through the real entry point, as a user would.
    folder = _folder_with_problems(tmp_path)

    completed = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; from archiv.cli import main; sys.argv = ['archiv', *sys.argv[1:]]; main()",
            "add",
            str(folder),
            "--home",
            str(tmp_path / "library"),
        ],
        capture_output=True,
        text=True,
        check=False,
    )

    assert completed.returncode == 0, completed.stderr
    assert "EOF marker" not in completed.stderr + completed.stdout
    assert "  Contracts/broken.pdf: " in completed.stdout


@pytest.mark.parametrize(
    ("model", "words"),
    [
        ({"adapter": "disabled"}, "none chosen; search works without one"),
        (
            {
                "adapter": "openai-compatible-loopback",
                "model": "llama3.2:3b",
                "endpoint": "http://127.0.0.1:11434",
            },
            "llama3.2:3b on this computer (http://127.0.0.1:11434)",
        ),
        (
            {
                "adapter": "remote-evaluation",
                "model": "a-hosted-model",
                "endpoint": "https://api.example.com",
            },
            "a-hosted-model off this computer, at https://api.example.com",
        ),
    ],
)
def test_status_names_the_model_in_plain_words(model: dict[str, object], words: str) -> None:
    assert _model_words(model).startswith(words)


def test_status_never_shows_the_adapter_name(tmp_path: Path) -> None:
    home = tmp_path / "library"
    CliRunner().invoke(
        app,
        [
            "model",
            "configure",
            "--endpoint",
            "http://127.0.0.1:11434",
            "--model",
            "llama3.2:3b",
            "--home",
            str(home),
        ],
    )

    result = CliRunner().invoke(app, ["status", "--home", str(home)])

    assert "Model: llama3.2:3b on this computer (http://127.0.0.1:11434)" in result.output
    assert "openai-compatible-loopback" not in result.output


def test_setup_run_again_says_what_the_library_already_holds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("ARCHIV_HOME", raising=False)
    monkeypatch.setattr(setup_cli, "detect_loopback_models", lambda: ())
    library = tmp_path / "library"
    folder = tmp_path / "Documents"
    folder.mkdir()
    (folder / "notes.txt").write_text("Call the insurer before March.\n", encoding="utf-8")

    empty = CliRunner().invoke(app, ["setup"], input=f"{library}\n\ns\n")
    first = CliRunner().invoke(app, ["setup"], input=f"\n{folder}\ns\n")
    again = CliRunner().invoke(app, ["setup"], input="\n\ns\n")

    assert "No documents added yet." in empty.output
    assert f"Added from {folder}" in first.output
    assert "No folder added this time; the library holds 1 document(s)." in again.output
    assert "No documents added yet" not in again.output


def test_missing_tk_names_the_desktop_app_not_a_test_console(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import builtins

    real_import = builtins.__import__

    def without_tk(name: str, *args: object, **kwargs: object) -> object:
        if name == "archiv.ui.tk_product":
            raise ModuleNotFoundError("No module named 'tkinter'", name="tkinter")
        return real_import(name, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(builtins, "__import__", without_tk)

    result = CliRunner().invoke(app, ["ui", "--home", str(tmp_path / "library")])

    assert result.exit_code == 1
    assert "the desktop app needs Tk" in result.stderr
    assert "sudo dnf install python3-tkinter" in result.stderr
    assert "test console" not in result.stderr


def test_every_command_is_in_a_help_panel_with_everyday_use_first() -> None:
    # Typer builds its own command classes, so the tree is read by shape, not by type.
    group: Any = typer.main.get_command(app)
    commands: dict[str, Any] = group.commands
    visible = [name for name, command in commands.items() if not command.hidden]
    listed = [name for names in HELP_PANELS.values() for name in names]

    assert sorted(listed) == sorted(visible), "HELP_PANELS must list every command once"
    assert next(iter(HELP_PANELS)) == "Everyday use"
    assert visible[:4] == ["setup", "add", "find", "ask"]


def test_help_shows_everyday_use_before_anything_else() -> None:
    result = CliRunner().invoke(app, ["--help"], env={"COLUMNS": "100"})

    assert result.exit_code == 0, result.output
    # Rich can add terminal styling and draw the panels with Unicode or ASCII borders.
    lines = Text.from_ansi(result.output).plain.splitlines()
    titles = [line.strip(" ╭─╮+-") for line in lines]
    command_panels = {*HELP_PANELS, "Commands"}
    assert [title for title in titles if title in command_panels] == list(HELP_PANELS)


def _tiny_png() -> bytes:
    import io

    from PIL import Image

    buffer = io.BytesIO()
    Image.new("RGB", (8, 8), "white").save(buffer, format="PNG")
    return buffer.getvalue()


def _add_to(library: Path, source: Path) -> str:
    result = CliRunner().invoke(app, ["add", str(source), "--home", str(library)])
    assert result.exit_code == 0, result.output
    return result.output


def test_a_word_file_whose_pictures_were_not_read_is_named(tmp_path: Path) -> None:
    from docx import Document

    (tmp_path / "picture.png").write_bytes(_tiny_png())
    folder = tmp_path / "Documents"
    folder.mkdir()
    for name, pictures in (("plain.docx", 0), ("pictures.docx", 2)):
        document = Document()
        document.add_paragraph("Ordinary text.")
        for _ in range(pictures):  # the same picture twice is stored, and counted, once
            document.add_picture(str(tmp_path / "picture.png"))
        document.save(str(folder / name))

    output = _add_to(tmp_path / "library", folder)

    assert "  pictures.docx: 1 picture(s) inside it were not read" in output
    assert "plain.docx" not in output


def test_an_office_lock_file_is_called_what_it_is(tmp_path: Path) -> None:
    folder = tmp_path / "Documents"
    folder.mkdir()
    (folder / "note.md").write_text("A note.", encoding="utf-8")
    (folder / "~$report.docx").write_bytes(b"x")

    output = _add_to(tmp_path / "library", folder)

    assert "~$report.docx: a temporary file Office leaves beside an open document" in output
    assert "does not read .docx" not in output


def test_status_calls_picture_reading_failed_only_when_a_page_needed_it(tmp_path: Path) -> None:
    from format_matrix_support import build_blank_pdf, build_pdf

    for name, content, failed in (("typed", build_pdf(), 0), ("scan", build_blank_pdf(), 1)):
        path = tmp_path / f"{name}.pdf"
        path.write_bytes(content)
        library = tmp_path / name
        _add_to(library, path)
        status = CliRunner().invoke(app, ["status", "--home", str(library)])
        # Picture reading is off in tests, so a page without text stays unread.
        assert f"{1 - failed} completed, {failed} failed" in status.output, status.output


def test_add_says_how_many_scanned_pages_were_over_the_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from archiv import user_cli
    from archiv.contracts import ProcessingEvidence

    manifest = tmp_path / "status.json"
    manifest.write_text(
        json.dumps({"source_kind": "pdf", "complete": False, "pages": [], "pages_over_limit": 7}),
        encoding="utf-8",
    )
    item = ProcessingEvidence(
        processor="archiv.visual-ocr",
        processor_version="1",
        status="succeeded",
        output_kind="visual-ocr-manifest",
        output_path=str(manifest),
    )
    words = user_cli._visual_text_lost(item, cast(Any, None))  # pyright: ignore[reportPrivateUsage]
    assert words == "7 scanned page(s) were not read (the limit is 250 in one PDF)"
