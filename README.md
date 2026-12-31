<div align="center">

# Archiv

**Search your own documents, ask questions about them, and compare each answer with its sources.**

[![Licence: Apache 2.0](https://img.shields.io/badge/licence-Apache--2.0-blue.svg)](LICENSE)
[![Fast checks](https://github.com/Nan0pk/Archiv/actions/workflows/fast-checks.yml/badge.svg)](https://github.com/Nan0pk/Archiv/actions/workflows/fast-checks.yml)
[![Version](https://img.shields.io/badge/version-0.1.0a7-orange.svg)](pyproject.toml)
[![Python](https://img.shields.io/badge/python-3.12%2B-3776ab.svg)](pyproject.toml)

</div>

---

Archiv is for a private person or a small office with a folder of contracts, letters, reports,
scans and spreadsheets. Point it at the folder. It keeps a copy of every file exactly as it was
and builds a search index next to it. You get exact search, the place each match came from,
and, if you run a language model on your own computer, written answers and Word reports with
their sources. It is an early alpha, tested on Fedora Linux, and used from a terminal or a
desktop window.

## What it does and does not do

**It does:**

- Keep your originals unchanged, stored read-only.
- Find exact words and phrases, and name the page, line, sheet cell or slide.
- Answer a question, or write a Word report, from passages of your own documents.
- Check that every cited passage was given to the model, exists and is unchanged.
- Back up everything that cannot be rebuilt.

**It does not:**

- **Check that a passage says what the answer says.** A model can get this wrong. The cited
  passages are printed beside the answer. Compare them before you rely on it.
- Write answers without a model. Search works without one.
- Search by meaning. `archiv find` matches the words you type.
- Download or start a model for you.
- Read every file type, or all of every file. See [What it reads](#what-it-reads).

Your documents stay on your computer, with the exceptions under [Privacy](#privacy).

## See it work

A real session on a sample folder that Archiv can make for you, with home paths shortened to
`~`. One file in that folder is of a kind Archiv does not read, so it is named and left out.

```text
$ archiv sample-vault ~/Archiv-Sample
Sample vault: ~/Archiv-Sample

$ archiv add ~/Archiv-Sample
Added: 3 file(s) (3 new, 0 duplicate)
Rejected unsupported: 1
Not added, because Archiv does not read this kind of file:
  sample-vault-manifest.json: Archiv does not read .json files
Indexed: 3 document(s), 9 passage(s)
Archiv home: ~/.local/share/archiv

$ archiv find "unique fixture marker"
Found 3 verified match(es)
1. decision.txt — line 2
   The unique fixture marker identifies the bounded alpha demonstration.
2. research.md — line 3
   The unique fixture marker is deliberately repeated across files.
3. operations.txt — line 2
   The unique fixture marker links this source to the other sample records.

$ archiv find "unique fixture marker" --json > matches.json

$ archiv source --citation-file matches.json --citation-number 1
Source: decision.txt
Type: text/plain (txt)
Object: 1631dd6162a7bef4bbf383903cf72e8f5364b597c7cd17e1617eeaa774a70a45
Location: line 2
Preserved file: ~/.local/share/archiv/originals/sha256/16/1631dd6162a7bef4bbf383903cf72e8f5364b597c7cd17e1617eeaa774a70a45
Validated: immutable original and citation
Mode: read-only

$ archiv status
Archiv home: ~/.local/share/archiv
Documents: 3
Ingestions: 3 succeeded, 0 duplicate, 0 failed, 0 partially searchable
Search index: 3 document(s), 9 passage(s)
Reports: 0 succeeded, 0 other
Ask runs: 0 succeeded, 0 other
Model: none chosen; search works without one, and `archiv setup` chooses one
```

With a small model on the same computer (`llama3.2:3b`), a question looks like this:

```text
$ archiv ask "What must remain unchanged?"
Question: What must remain unchanged?

Answer:
  Canonical originals must remain unchanged to maintain integrity and consistency. [1]

Sources Cited:
 [1] operations.txt — line 3
     Operational finding: canonical originals must remain unchanged.

Archiv checked that these passages exist and are unchanged. It cannot check that a passage says what the answer says. Compare them before you rely on the answer.
The model was also given 5 passage(s) it did not cite: operations.txt, research.md

Model: openai-compatible-loopback (llama3.2:3b)
Answered by: a model running on this machine
Run ID: 4cff2c4404a543208b21d7c36aed0528
```

Compare the two. The passage does not say "to maintain integrity and consistency": the model
added that. This is why the passage is printed. A statement without a source is marked
"(no source given)". "Check These First" lists those, and numbers that Archiv did not find in the
cited passage.

## Install

Archiv is tested on **Fedora**; other Linux systems are not covered. It needs **Python 3.12 or
newer**. Read the install script before you run it:

```bash
curl -fsSL https://raw.githubusercontent.com/Nan0pk/Archiv/main/tools/install-fedora.sh -o install-fedora.sh
less install-fedora.sh
bash install-fedora.sh
```

The script uses `sudo dnf` to install what Archiv needs for reports, scans and the desktop
window (LibreOffice, Tesseract with English, Arabic and Urdu, Poppler and a few others). It then
installs Archiv in its own folder under `~/.local/share/archiv-alpha/` and puts the `archiv`
command in `~/.local/bin`. More detail: [Fedora alpha](docs/offline-alpha.md).

## Quick start

```bash
archiv setup
```

It asks where to keep the library (pick a disk with room: it holds a copy of every document),
which folder of documents to add, and which model to use. It looks for Ollama, LM Studio and
llama.cpp servers on your computer, and you can skip this step. `archiv doctor` shows what is
installed and working. Prefer a window to a terminal? Run `archiv ui`.

Then use your library:

```bash
archiv add ~/Documents/contracts     # add more files at any time
archiv find "notice period"          # exact search, no model needed
archiv status                        # what is stored
archiv backup ~/archiv-backup.zip    # bring it back with `archiv restore`
```

With a model, try these on the sample folder from above:

```bash
archiv ask "What decision was recorded, and which findings support it?"
archiv report "Report the decision and each finding"
```

A report is a Word file. It may be written in the model's own words; the sources and their
exact text are in an appendix, with a list of whatever else was sent to the model.
`archiv report --deterministic` uses no model and lists the passages themselves.

To set the model by hand, use the name your model server gives it:

```bash
archiv model configure --endpoint http://127.0.0.1:11434 --model llama3
```

## How an answer is made

1. Archiv works out what to search for, without a model.
2. It picks up to 8 documents (change this with `--max-sources`). From each it takes the best
   matches and what surrounds them: the table row with its headings, or nearby lines. A long
   page is cut to the relevant part. In total about 6,000 bytes of text are used.
3. It checks each passage against the stored original.
4. The model gets your question and those passages, with file names and places.
5. Archiv refuses a reply that cites a passage the model was not given, and shows the rest
   beside its sources.

Add `--explain-retrieval` to `ask` or `report` to see what was picked and what was left out.
More in [search and citations](docs/search.md).

## What it reads

<!-- formats:start -->
<sub>This block is written by `scripts/generate_readme_blocks.py` from `docs/format-compatibility.json` and the wording in `FAMILIES` in that script. Edit those, not the block.</sub>

**45 file types** in 20 families are accepted. The support level of each family is as recorded in the matrix: ✅ **Full** or 🟡 **Partial**. The last column names the main limit, and `archiv formats TYPE` lists them all.

| Kind | Extensions | Support | How the text is read | Worth knowing |
| --- | --- | --- | --- | --- |
| Plain text | `.txt` `.md` | ✅ Full | Read directly | A citation points to a line |
| PDF | `.pdf` | ✅ Full | Read directly | Scanned pages need Tesseract and Poppler; Urdu and Arabic need the `pdf` add-on (below) |
| Word | `.docx` | ✅ Full | Read directly | Text inside tracked insertions and content controls is not read |
| Word, old format | `.doc` | 🟡 Partial | Read directly | No styles, comments, tracked changes or table structure |
| Rich Text Format | `.rtf` | 🟡 Partial | Read directly | Headers, footers, footnotes and tables are dropped |
| Excel | `.xlsx` | 🟡 Partial | Read directly | Charts, images, comments and pivot state are not read |
| Excel, old format | `.xls` | 🟡 Partial | Read directly | Only the last calculated value of a formula; no charts |
| PowerPoint | `.pptx` | ✅ Full | Read directly | Hidden slides are read and marked; alt text, comments and SmartArt are not read |
| PowerPoint, old format | `.ppt` | 🟡 Partial | Read directly | No speaker notes or animation; slide numbers may differ after edits; damaged files are read through sandboxed LibreOffice when it is installed |
| OpenDocument text | `.odt` `.ott` `.odm` `.otm` `.fodt` | ✅ Full | Read directly | Layout, frames and styles are not rebuilt |
| OpenDocument spreadsheet | `.ods` `.ots` `.fods` | 🟡 Partial | Read directly | Charts and pivot state are not read |
| OpenDocument presentation | `.odp` `.otp` `.fodp` | 🟡 Partial | Read directly | Chart values are not read; hidden slides are read and marked |
| OpenDocument drawing | `.odg` `.otg` `.fodg` | ✅ Full | Read directly | Vector shapes are not rebuilt; the text in them is searchable |
| OpenDocument formula | `.odf` | ✅ Full | Read directly | The formula source is kept; no rendered equation |
| OpenDocument database | `.odb` | 🟡 Partial | Details only, no text | Only the names of database objects are searchable |
| InPage (Urdu) | `.inp` | 🟡 Partial | Read directly | Text only; page layout is not rebuilt |
| Images | `.png` `.jpg` `.jpeg` `.gif` `.bmp` `.tiff` `.tif` `.webp` | 🟡 Partial | Local OCR, when Tesseract and its language data are installed | Needs Tesseract and language data; without them the picture is kept but has no text |
| SVG drawings | `.svg` | ✅ Full | Read directly | Text drawn as shapes is not read |
| Audio | `.wav` | 🟡 Partial | Details only, no text | Details only; the sound is not transcribed |
| Archives | `.zip` `.tar` `.tar.gz` `.tgz` `.tar.bz2` `.tbz2` `.tar.xz` `.txz` | ✅ Full | Read directly | Opened up to 8 levels and 128 MB; encrypted archives are not opened |

Turned away before any parsing: `.docm` (macro-enabled Word document), `.mp3` (compressed audio). Anything else is refused as unsupported.
<!-- formats:end -->

Scans and photos are read on your computer while they are added, when Tesseract is installed.
Set `ARCHIV_OCR=off` to switch that off. Text read this way is labelled as such.

## Limits

The full list is in [known issues](docs/known-issues.md).

- **Wrong answers with real sources happen.** Asked about things that were not in a real
  collection, one small model invented an answer and cited real passages for it in 2 of 8 runs
  ([field notes](docs/field-notes-2026-08-24-real-world-corpus-retest.md)). The "Check These
  First" list catches only some mistakes.
- **The installer leaves out the `pdf` add-on, and Urdu, Arabic, Persian and Hebrew PDFs need
  it.** With it, their words are stored the way they are read and typed; hyphenated numbers are
  stored as printed. Without it, words come out broken or out of order, worst in Nastaliq Urdu.
  The add-on also gives better layout and tables.
- **PDFs added before version 0.1.0a8 keep their old text** until you rebuild them
  ([how, and what it changes](docs/known-issues.md)).
- **Some formats are only partly read.** See the 🟡 rows above.
- **Run one `archiv add` at a time** on a library. If the power fails during a large add, run
  it again.
- **Move a library with `backup` and `restore`.** A folder copied by hand cannot be searched.
- **Big folders take care.** `archiv add` holds files back when memory is short.

## Privacy

Archiv's model setting accepts only an address on your own computer. It connects to it
directly, never through a web proxy, and refuses to be redirected. The 0.1.0a7 release and
earlier ones sent questions to a web proxy if one was set; see [known issues](docs/known-issues.md).

Archiv's own commands send document text off your computer only from an
[evaluation archive](#testing-with-an-online-model), or through
[`archiv memory`](#memory-an-optional-separate-track) with a model command that you name. A
program you connect through `archiv-mcp` ([MCP server](docs/mcp.md)) receives the text it asks
for, and where that goes is up to the program. Face analysis is off until you run
`archiv faces opt-in`. `archiv diagnostics-export` shows every field of a support file before
saving it ([diagnostics](docs/diagnostics.md)).

## Testing with an online model

**This is for testing only.** It lets you try Archiv with an online model of similar ability to
a local one when you have no local model at hand. **The text of your documents leaves your
computer in this mode.** Make a separate library for it (with `--home`), called an evaluation
archive, and put no private or confidential documents in it.

It is off unless that archive is marked with
`archiv model evaluation enable --acknowledge-documents-leave-this-machine` and pointed at a
provider with `archiv model configure-remote-evaluation`. It also needs an API key in an
environment variable and a spending limit (`archiv model spend set`).

- **What is sent:** your question or report request, fixed instructions, and the passages
  described under [How an answer is made](#how-an-answer-is-made), with file names and places.
  A reply that cannot be used may be asked for again, up to three times in all. Original files
  and the index are not sent.
- **What sends it:** `ask`, `report` (not with `--deterministic`), `model calibrate`, `run` when
  its task asks for a model, and questions in the desktop window.
- **Backups carry the mark** and the provider settings, not the key. A restored copy sends
  again once the key is set. `archiv model evaluation disable` removes the mark;
  `archiv model disable` removes the model settings.
- **For automated tests,** `ARCHIV_EVALUATION_ARCHIVE=1` treats every archive as marked. Do
  not leave it set in a shell you use for private documents.

## Evidence that it works

These figures measure which text is picked for the model, not how well a model answers. Both
sets are small and invented.

- **Everyday documents:** 24 questions over 41 documents. All needed documents were picked for
  19 of 21 answerable questions (picking at random: about 2). The text sent held 20 of 23
  needed facts. An AI agent that had read the search code wrote this set, so it is not an
  independent test.
- **First set:** the text sent held 36 of 37 needed facts. Its "all documents found" score says
  little, because it takes up to 8 of only 12 documents.

Run them with `python scripts/run_field_trial.py --public --output field-trial-artifacts`; see
the [field-trial method](docs/field-trial.md). Reading of scans is measured separately in the
[OCR baseline](docs/ocr-benchmark-report.md).

## Memory, an optional separate track

`archiv memory build` records the names and repeated phrases in your documents and how they
appear together, without a model. `archiv memory ask` answers from that record through a model
command that you name. **If that command talks to an online service, your document text goes
there.** This track is still being evaluated: [design](docs/institutional-memory-design.md).

## Commands

Most commands accept `--json` for output a program can read, and `--home PATH` to use another
library. Without `--home`, Archiv uses `$ARCHIV_HOME`, then the library chosen in setup, then
`~/.local/share/archiv`. `archiv COMMAND --help` shows the options of a command.

<details>
<summary><b>Every command</b>, grouped by what it is for</summary>

<br>

<!-- commands:start -->
<sub>This block is written by `scripts/generate_readme_blocks.py` from the `archiv` command tree and the wording in `SUMMARY_OVERRIDES` in that script. Edit those, not the block.</sub>

#### Everyday use

| Command | What it does |
| --- | --- |
| `archiv setup` | Guided first run: choose the library location, add documents, pick a model. |
| `archiv add SOURCE` | Add supported files and immediately refresh the local search index. |
| `archiv find QUERY` | Find exact text and show readable, independently validated citations. |
| `archiv ask QUERY` | Ask a question; get an answer with the passages it cites, for you to compare. |
| `archiv source [OBJECT_SHA256]` | Locate one independently verified preserved source without opening it. |
| `archiv report QUERY` | Write a Word report on a request, with its sources and their exact text. |
| `archiv status` | Show the useful state of the local archive without changing it. |
| `archiv ui` | Open Archiv's task-oriented desktop application. |

#### Files and formats

| Command | What it does |
| --- | --- |
| `archiv ingest SOURCE` | Validate and ingest one file into immutable local storage. |
| `archiv formats [SUFFIX]` | Show which file formats Archiv accepts and what it verifies for each. |
| `archiv benchmark-ocr` | Compare local OCR candidates on the same lawful corpus. |
| `archiv rebuild-derived DIGEST` | Delete only one object's derived data and rebuild it from the original. |
| `archiv rebuild-search-index` | Atomically rebuild the replaceable SQLite FTS5 index. |
| `archiv search QUERY` | Search normalized text and emit validated exact citations. |
| `archiv process` | Drain and process pending deep-tier background queue jobs. |

#### Images, faces and the entity graph

These read the same preserved originals and derived text as everything else. None of them can create, edit or replace an original.

| Command | What it does |
| --- | --- |
| `archiv images rebuild-index` | Rebuild the SQLite image embedding index from canonical objects. |
| `archiv images find-similar` | Find indexed images that look like the given image. |
| `archiv images duplicates` | Refuse duplicate grouping until an evidence-backed replacement is available. |
| `archiv images status` | Show the status of the image embedding index. |
| `archiv faces opt-in` | Turn on biometric face analysis. It stays off until you do this. |
| `archiv faces opt-out` | Disable biometric face analysis. |
| `archiv faces status` | Show face analysis configuration and database statistics. |
| `archiv faces scan` | Scan ingested image objects for faces and update person clusters. |
| `archiv faces list` | List all detected face clusters and their attribution status. |
| `archiv faces forget [CLUSTER_ID]` | First-class erasure: permanently purge biometric vectors and detections. |
| `archiv who TARGET` | Attribution and identity lifecycle for face clusters (never auto-asserts). |
| `archiv graph rebuild` | Rebuild the SQLite entity graph from canonical objects, derived segments, and faces. |
| `archiv graph stats` | Show summary statistics of entities, relationships, and evidence edges. |
| `archiv graph query` | Query across photographs and mentioning documents. |
| `archiv graph entity TARGET` | Inspect complete 360-degree graph profile and evidence citations of an entity. |

#### Memory (separate, optional track)

See [the design](docs/institutional-memory-design.md). `archiv memory build` uses no model unless you pass `--model-label` (that slow option reads every document through a model). `archiv memory ask` always uses one: the `--model-cmd` you give it decides where document text goes; see the privacy section of the README. A first run: `archiv add ./folder`, then `archiv memory build`, then `archiv memory ask "your question" --model-cmd "<a command that reads a prompt on standard input and prints the answer>" --model-label <its name>`. Setting `ARCHIV_MODEL_CMD` and `ARCHIV_MODEL_LABEL` once saves typing both each time; answers are stored under that name, so change it when the command changes. The meaning vectors need the embedding model files to be on this machine already: in the folder named by `ARCHIV_EMBED_CACHE` when that is set, otherwise in `~/.cache/archiv/fastembed` (or under `XDG_CACHE_HOME`), and failing that in `/tmp/fastembed_cache`, which many systems empty on every restart; Archiv never downloads them. Without them the build still finishes, says that the meaning vectors were skipped, and questions use text search and names only.

| Command | What it does |
| --- | --- |
| `archiv memory build` | Store what the collection mentions and how it connects, and its meaning vectors. |
| `archiv memory ask QUESTION` | Answer a question from what the memory holds, with a cited source for every claim. |
| `archiv memory probe` | Ask random questions drawn from the data and set each answer beside plain search. |

#### A model on your own machine

| Command | What it does |
| --- | --- |
| `archiv model configure` | Configure an OpenAI-compatible HTTP model server bound to loopback. |
| `archiv model configure-loopback` | Configure a loopback-only OpenAI-compatible endpoint without fallback. |
| `archiv model status` | Show the currently configured local model adapter status. |
| `archiv model show` | Show the exact persisted model policy; absence means disabled. |
| `archiv model test` | Test connectivity to the configured local model server. |
| `archiv model disable` | Disable local model integration. |
| `archiv model profiles` | List the hardware a prediction can be made for, and where each figure came from. |
| `archiv model calibrate` | Measure what a question costs here, and how the configured model answers it. |

#### A model off this machine (evaluation archives only)

For testing only. Read [Testing with an online model](#testing-with-an-online-model) first: these commands can send document text off your computer.

| Command | What it does |
| --- | --- |
| `archiv model evaluation status` | Show whether this archive is marked for evaluation, and what was agreed to. |
| `archiv model evaluation enable` | Mark this archive for evaluation. Requires the explicit acknowledgement flag. |
| `archiv model evaluation disable` | Remove the evaluation mark, so nothing may be sent off this machine again. |
| `archiv model configure-remote-evaluation` | Point Archiv at a model outside this machine, for evaluation without local hardware. |
| `archiv model spend set` | Record what this archive may spend, and what the provider charges. |
| `archiv model spend status` | Show the ceiling, what has been spent against it, and whether prompts can be counted. |
| `archiv model spend reset` | Clear the recorded spend. Use only when it no longer matches what you are billed. |

#### Keeping and moving your data

| Command | What it does |
| --- | --- |
| `archiv backup OUTPUT` | Create a verified durable-state backup excluding rebuildable indexes. |
| `archiv export OUTPUT` | Create a portable verified durable-state export. |
| `archiv restore ARCHIVE_PATH` | Restore durable state into an empty home and rebuild search indexes. |
| `archiv sample-vault OUTPUT` | Create a deterministic synthetic cross-file vault. |

#### Tasks, checks and reports

| Command | What it does |
| --- | --- |
| `archiv doctor` | Check the deterministic minimum development environment. |
| `archiv version` | Print the installed Archiv version. |
| `archiv run TASK_PATH` | Run one bounded deterministic task and record terminal evidence. |
| `archiv verify RUN_ID` | Independently revalidate one prior task run by ID. |
| `archiv generate-report QUERY OUTPUT` | Generate a cited DOCX and report success only after validation. |
| `archiv verify-report DOCX_PATH MANIFEST_PATH` | Verify package structure, citations, and optional rendering. |
| `archiv source-marker` | Run and independently validate the exact source-marker task. |
| `archiv diagnostics-export DESTINATION` | Preview every diagnostics field, then optionally save the support bundle. |
<!-- commands:end -->

</details>

## For developers

```bash
uv venv --python 3.12 .venv && uv pip install -e '.[dev]' && source .venv/bin/activate
ruff format --check . && ruff check . && pyright --pythonpath .venv/bin/python
pytest -q && archiv doctor --json
```

Read [CONTRIBUTING.md](CONTRIBUTING.md) and [CLAUDE.md](CLAUDE.md) first. Never commit private
documents or credentials ([policy](docs/public-repository-policy.md)).
`python scripts/generate_readme_blocks.py` rewrites the two generated tables here.

More: [architecture](docs/architecture.md) · [work queue](docs/plan/README.md) ·
[roadmap](docs/roadmap.md) · [release notes](docs/release-notes.md) ·
[security policy](SECURITY.md) · [code of conduct](CODE_OF_CONDUCT.md)

## Licence

[Apache License 2.0](LICENSE). [Why this licence](docs/decisions/license-apache-2-0.md).
