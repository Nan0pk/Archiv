from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from rtl_pdf_support import Page, drawn

from archiv import __version__ as ARCHIV_VERSION

REPO_ROOT = Path(__file__).parents[1].resolve()
INSTALLER = REPO_ROOT / "tools" / "install-fedora.sh"


def test_installer_refuses_python_older_than_the_supported_minimum(tmp_path: Path) -> None:
    """An unsupported interpreter must fail early with readable guidance.

    Without this check the installer builds a virtual environment and only
    fails deep inside pip's resolver, where the real cause is buried.
    """

    # Make the real interpreter report an unsupported version. The guard runs
    # before any other installer step, so nothing else is disturbed.
    shim = tmp_path / "shim"
    shim.mkdir()
    (shim / "sitecustomize.py").write_text(
        "import sys\n\nsys.version_info = (3, 11, 2, 'final', 0)\n",
        encoding="utf-8",
    )

    env = dict(os.environ)
    env["PYTHONPATH"] = str(shim)

    result = subprocess.run(
        [
            "bash",
            str(INSTALLER),
            "--source",
            str(REPO_ROOT),
            "--prefix",
            str(tmp_path / "archiv-alpha"),
            "--bin-dir",
            str(tmp_path / "target-bin"),
            "--skip-system-packages",
        ],
        capture_output=True,
        text=True,
        env=env,
        timeout=300,
    )

    assert result.returncode == 1, result.stdout + result.stderr
    assert "requires Python 3.12 or newer" in result.stderr
    # It must fail before creating anything.
    assert not (tmp_path / "archiv-alpha" / "versions").exists()


def test_fedora_installer_local_source_and_upgrade(tmp_path: Path) -> None:
    prefix = tmp_path / "archiv-alpha"
    bin_dir = tmp_path / "bin"
    home = tmp_path / "archiv-home"

    env = dict(os.environ)
    env["ARCHIV_HOME"] = str(home)

    # Simulate the prior 0.1.0a4 release already installed.
    old_version_dir = prefix / "versions" / "0.1.0a4"
    old_version_dir.mkdir(parents=True, exist_ok=True)
    (old_version_dir / "marker.txt").write_text("old-version-marker", encoding="utf-8")

    subprocess.run(
        [
            "bash",
            str(INSTALLER),
            "--source",
            str(REPO_ROOT),
            "--prefix",
            str(prefix),
            "--bin-dir",
            str(bin_dir),
            "--skip-system-packages",
        ],
        cwd=REPO_ROOT,
        env=env,
        check=True,
    )

    archiv_bin = bin_dir / "archiv"
    assert archiv_bin.is_file()

    ver_res = subprocess.run(
        [str(archiv_bin), "version"], capture_output=True, text=True, check=True
    )
    assert ver_res.stdout.strip() == ARCHIV_VERSION

    doc_res = subprocess.run(
        [str(archiv_bin), "doctor", "--json"], capture_output=True, text=True, check=True
    )
    assert json.loads(doc_res.stdout)["status"] == "ok"

    # The installed copy, not this checkout, reads an Urdu PDF so that typed words find it.
    page = Page()
    page.draw(drawn(["کرایہ", "ہر", "ماہ", "ادا", "ہوگا"]), x=60, y=700)
    pdf = page.save(tmp_path / "lease.pdf")
    subprocess.run([str(archiv_bin), "add", str(pdf)], env=env, check=True, timeout=120)
    found = subprocess.run(
        [str(archiv_bin), "find", "کرایہ ہر ماہ"],
        capture_output=True,
        text=True,
        env=env,
        check=True,
        timeout=120,
    )
    assert "کرایہ ہر ماہ ادا ہوگا" in found.stdout

    install_json_path = prefix / "install.json"
    assert install_json_path.is_file()
    meta = json.loads(install_json_path.read_text(encoding="utf-8"))
    assert meta["version"] == ARCHIV_VERSION
    assert "source_commit" in meta

    assert (old_version_dir / "marker.txt").is_file()
    assert (old_version_dir / "marker.txt").read_text(encoding="utf-8") == "old-version-marker"

    current_symlink = prefix / "current"
    assert current_symlink.resolve() == (prefix / "versions" / ARCHIV_VERSION).resolve()


def test_a_failed_install_keeps_the_version_you_had(tmp_path: Path) -> None:
    installed = tmp_path / "archiv-alpha" / "versions" / "9.9.9"
    installed.mkdir(parents=True)
    (installed / "marker.txt").write_text("working copy", encoding="utf-8")
    broken = tmp_path / "broken-source"
    broken.mkdir()
    (broken / "pyproject.toml").write_text(
        '[project]\nname = "archiv-core"\nversion = "9.9.9"\n[build-system]\nrequires = "wrong"\n',
        encoding="utf-8",
    )
    result = subprocess.run(
        ["bash", str(INSTALLER), "--source", str(broken), "--skip-system-packages"]
        + ["--prefix", str(tmp_path / "archiv-alpha"), "--bin-dir", str(tmp_path / "bin")],
        capture_output=True,
        text=True,
        timeout=300,
    )

    assert result.returncode != 0
    assert "The version you had is still in place" in result.stderr
    assert (installed / "marker.txt").read_text(encoding="utf-8") == "working copy"
    assert [path.name for path in installed.parent.iterdir()] == ["9.9.9"]


def test_an_upgrade_that_does_not_run_leaves_the_old_version_in_use(tmp_path: Path) -> None:
    prefix = tmp_path / "archiv-alpha"
    old = prefix / "versions" / "9.9.8"
    old.mkdir(parents=True)
    (prefix / "current").symlink_to(old)
    source = tmp_path / "source"
    source.mkdir()
    (source / "pyproject.toml").write_text(
        '[project]\nname = "archiv-core"\nversion = "9.9.9"\n', encoding="utf-8"
    )
    # A stand-in for python3: the environment it makes has an `archiv` that always fails.
    fake = tmp_path / "fake-bin" / "python3"
    fake.parent.mkdir()
    fake.write_text(
        '#!/bin/bash\nif [[ "$1 $2" == "-m venv" ]]; then\n'
        '  mkdir -p "$3/bin"\n'
        "  printf '#!/bin/bash\\nexit 0\\n' > \"$3/bin/python\"\n"
        "  printf '#!/bin/bash\\nexit 1\\n' > \"$3/bin/archiv\"\n"
        '  chmod +x "$3"/bin/*\nelse\n'
        f'  exec "{sys.executable}" "$@"\nfi\n',
        encoding="utf-8",
    )
    fake.chmod(0o755)
    result = subprocess.run(
        ["bash", str(INSTALLER), "--source", str(source), "--skip-system-packages"]
        + ["--prefix", str(prefix), "--bin-dir", str(tmp_path / "bin")],
        capture_output=True,
        text=True,
        env={**os.environ, "PATH": f"{fake.parent}{os.pathsep}{os.environ['PATH']}"},
        timeout=300,
    )

    assert result.returncode != 0
    assert "does not run, so it was not put to use" in result.stderr
    assert (prefix / "current").resolve() == old


@pytest.mark.parametrize(
    ("before", "told"),
    [("nothing", False), ("without the add-on", True), ("with the add-on", False)],
)
def test_an_upgrade_says_that_stored_pdfs_keep_their_old_text(
    tmp_path: Path, before: str, told: bool
) -> None:
    prefix = tmp_path / "archiv-alpha"
    if before != "nothing":
        python = prefix / "versions" / "9.9.8" / "bin" / "python"
        python.parent.mkdir(parents=True)
        # Stands in for the old copy's Python, asked whether it has the PDF reader.
        python.write_text(
            f"#!/bin/bash\nexit {0 if before == 'with the add-on' else 1}\n", encoding="utf-8"
        )
        python.chmod(0o755)
        (prefix / "current").symlink_to(python.parents[1])
    source = tmp_path / "source"
    source.mkdir()
    (source / "pyproject.toml").write_text(
        '[project]\nname = "archiv-core"\nversion = "9.9.9"\n', encoding="utf-8"
    )
    # A stand-in for python3: the environment it makes only pretends to install and run.
    fake = tmp_path / "fake-bin" / "python3"
    fake.parent.mkdir()
    fake.write_text(
        '#!/bin/bash\nif [[ "$1 $2" == "-m venv" ]]; then\n'
        '  mkdir -p "$3/bin"\n'
        "  for name in python archiv; do\n"
        "    printf '#!/bin/bash\\nexit 0\\n' > \"$3/bin/$name\"\n"
        '    chmod +x "$3/bin/$name"\n  done\nelse\n'
        f'  exec "{sys.executable}" "$@"\nfi\n',
        encoding="utf-8",
    )
    fake.chmod(0o755)

    result = subprocess.run(
        ["bash", str(INSTALLER), "--source", str(source), "--skip-system-packages"]
        + ["--prefix", str(prefix), "--bin-dir", str(tmp_path / "bin")],
        capture_output=True,
        text=True,
        env={**os.environ, "PATH": f"{fake.parent}{os.pathsep}{os.environ['PATH']}"},
        timeout=300,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert ("PDFs already in your library keep their old text" in result.stdout) is told
    assert "archiv setup" in result.stdout


def _requested_urls(tmp_path: Path, ref: str) -> list[str]:
    """Run the installer with a stand-in curl that records each URL and then fails."""
    bin_dir = tmp_path / "fake-bin"
    bin_dir.mkdir()
    log = tmp_path / "curl.log"
    fake = bin_dir / "curl"
    fake.write_text(
        '#!/bin/bash\nfor a in "$@"; do [[ "$a" == http* ]] && echo "$a" >> '
        f'"{log}"; done\nexit 22\n',
        encoding="utf-8",
    )
    fake.chmod(0o755)
    env = dict(os.environ)
    env["PATH"] = f"{bin_dir}{os.pathsep}{env['PATH']}"
    for name in ("GITHUB_TOKEN", "GH_TOKEN"):
        env.pop(name, None)
    subprocess.run(
        [
            "bash",
            str(INSTALLER),
            "--ref",
            ref,
            "--prefix",
            str(tmp_path / "archiv-alpha"),
            "--bin-dir",
            str(tmp_path / "target-bin"),
            "--skip-system-packages",
        ],
        capture_output=True,
        text=True,
        env=env,
        timeout=300,
    )
    return log.read_text(encoding="utf-8").split() if log.exists() else []


def test_installer_downloads_a_full_commit_sha_without_the_api_lookup(tmp_path: Path) -> None:
    sha = "0123456789abcdef0123456789abcdef01234567"
    urls = _requested_urls(tmp_path, sha)
    assert not any("api.github.com" in url for url in urls)
    assert any(url.endswith(f"/archive/{sha}.tar.gz") for url in urls)


def test_installer_still_resolves_a_branch_name_through_the_api(tmp_path: Path) -> None:
    urls = _requested_urls(tmp_path, "main")
    assert urls and "api.github.com" in urls[0]
