# Release notes

## Unreleased

### Privacy

- **If your computer uses a web proxy, update.** With `http_proxy` set, questions for the
  model on your own computer, with the passages they need, were sent to that proxy instead.
  Archiv now goes straight to the model and refuses to be redirected. What was affected, and
  what to do on 0.1.0a7 or earlier: `docs/known-issues.md`.

### Questions and reports

- The model is now given enough of each document to answer from. Before, it got exactly one
  passage per document, which is often one line or one spreadsheet cell: the heading above
  the answer, or the word "Security" without the amount beside it. Now a match comes with its
  table row and column headings, or the lines around it, and a document may supply several
  matches. On a new set of everyday questions, the text sent held 20 of 23 needed facts
  instead of 7 (`docs/field-trial.md`).
- `report` now works with an answer in the model's own words. Before, it failed unless the
  model copied every passage word for word. The report numbers only the sources the model
  cited, and each label is tied to its passage when it is written.
- `ask` and `report` say plainly what was checked: that a cited passage exists and is
  unchanged, not that it says what the answer says. `ask` prints the cited passage under the
  answer; a report has it in its appendix. For a table cell, both show the part of its row
  that was sent. They mark a statement without a source, and a number that Archiv did not find
  in the cited passage. Passages the model did not cite are no longer listed as "Verified
  Sources", but both still name everything that was sent. A label or a heading typed by the
  model itself can no longer pass for one of Archiv's.
- `report --deterministic` finds a request in ordinary words, not only an exact phrase.
- The question sent to the model is kept short enough for a small model. Eight full PDF pages
  used to be sent whole, more than Ollama keeps by default on an ordinary computer, and the
  end was cut off without a word. A long passage is now cut to the part that matters, marked
  with "…".
- Questions about large spreadsheets are much faster: 1.3 seconds instead of 38 before the
  model is asked, for a sheet of 5,000 rows. The stored files were read again for every match.

### First-run setup

- New `archiv setup` asks where to keep the library, which documents to add, and which AI
  model to use, then configures itself. It lists every model offered by Ollama, LM Studio and
  llama.cpp servers on this computer (llama.cpp's port 8080 is new), accepts a server address
  typed by hand, and asks the chosen model one tiny question before calling it ready. For a
  bare `.gguf` file it shows how to serve it; Archiv still never downloads or starts a model.
  The installer now ends by pointing at it.
- The library location chosen in setup or the desktop app is remembered for every later
  command. Before, the desktop app forgot a non-default location at the next launch and
  started first-run again. A remembered folder that has gone missing stops with a plain
  message instead of quietly starting an empty library elsewhere.
- The desktop app's first-run page and Settings now have a model chooser with "Look again",
  manual entry, and model-file guidance. Before, it offered only the first model of the first
  server it found, and nothing at all when none was running.

### Sandboxing

- SVG rendering (`resvg`), which had no sandbox at all, now runs inside the same sandbox as
  OCR (#290).
- Tools installed under `/home`, `/mnt` or `/media` start inside the sandbox again: 0.1.0a7
  hid those folders without binding the tool's own folder back in (#290).

### Desktop app (`archiv ui`)

- Search and questions show readable results instead of raw JSON. Command text used to
  reach the window from a background thread; with Fedora's own Python and Tk that worked,
  but with a separately downloaded Python build (as `uv` installs) it never appeared at all.
  It now goes through the window's own thread. An empty search says so instead of doing
  nothing.
- The library is a scrollable table with a count (10,274 files opened in 0.12 s instead of
  0.69 s, and every file is reachable; column widths follow the font size); the sidebar shows
  the archive folder's name instead of a full path that pushed the navigation off the window;
  the status line spans the window; an archive built
  from the command line opens straight to the library; the "Sources" page, which promised an
  action the app did not have, is gone.

### First-run messages

- `archiv add` names every file it did not add, or added only in part, and says why: damaged,
  a kind of file Archiv does not read, or text it could not search (a picture's text, PDF pages
  with no text layer, a recording's speech, a locked archive's contents), with the reason, such
  as Tesseract not being installed. Before, it gave only counts. More than ten of one kind are
  summed up by file type; `--json` lists every one.
- `archiv add` counts a file as partly searchable exactly when text was left out: a step was
  skipped, failed or stopped part-way in a way that left text unsearchable. A PDF with text on
  every page, and a copy of a file already added, used to be counted although nothing was
  lost; a picture whose text reading failed used to be counted as fully searchable. `archiv
  status` still counts the old way; see `docs/known-issues.md`.
- `archiv add` names the files it leaves out from inside a ZIP, a tar or a PDF's attachments
  (`papers.zip/data.xyz`), with the reason. A damaged file inside no longer makes the whole
  ZIP count as not added: the rest is added. Before, unread files were skipped without a word.
- Files from inside a ZIP, tar or PDF added to a library that already had a search index can
  be found straight away. Before, they were stored but not put in the index.
- A damaged PDF no longer prints a bare library warning such as `EOF marker not found` before
  Archiv's own output.
- Running `archiv setup` again no longer says "No documents added yet" when the library
  already holds documents; it says how many it holds. When files could not be added, it
  points at the list `add` printed instead of at `archiv status`, which does not list them.
- `archiv status` names the model and where it runs (`llama3.2:3b on this computer`) instead
  of the internal adapter name.
- `archiv` and `archiv --help` group the commands the way the README does, everyday use
  first.
- Without Tk, `archiv ui` says the desktop app needs it, and how to install it on Fedora,
  instead of naming the maintainers' test console.
- `archiv restore` says that a backup is damaged, instead of showing a crash report.
- The installer switches to a new version only after that version has run. When installing
  the same version again fails, it puts the old copy back. Before, that copy was deleted first,
  so a failed download left you without a working program.
- Pictures inside a ZIP, tar or PDF now reach an existing picture index. Before, similar-picture
  search missed them until the index was rebuilt.

### Search

- `archiv find` says when `--limit` cut the list (`Showing 20 of 1,687 matches.`) instead of
  `Found 20 verified match(es)`. With `--json` the same note goes to standard error.
- `archiv find` also finds a phrase that runs over the end of a line. Each line that holds a part
  of it is listed with its own citation.

### PDF reading

- **Urdu, Arabic, Persian and Hebrew PDFs can now be found by typing ordinary words**, with the
  optional `pdf` add-on. Their words used to be stored backwards. PDFs already in your library
  keep the old text until you run `archiv add --rebuild-derived` on their folder again; citations
  saved from the old text then stop validating. What was measured, and what is still
  not right: `docs/known-issues.md`.
- **The installer now includes the `pdf` add-on.** PDFs you add from now on are stored line by
  line, with tables, instead of page by page, so a citation points to the line. PDFs already in
  your library are not touched until you rebuild them. The installer tells you so when it applies.
  Adding PDFs takes longer: a book of 352 pages took 19 seconds instead of 2.
- With the add-on, many ordinary pages were read badly: lines in the wrong order, amounts apart
  from their labels, words joined, or the whole file refused. That is fixed; rebuild PDFs that
  were added with the add-on.
- With the same add-on, a short word printed across the middle of a page was left out in some
  PDFs, in any language. It is kept now. The same rebuild brings back what is missing.
- pypdf is updated from 7.0.0 to 7.4.2. Some PDFs store bookmark titles and comments as UTF-8
  text; these now read correctly (`Café résumé`) instead of garbled (`ï»¿CafÃ© rÃ©sumÃ©`).
  Text derived from such files therefore changes after `rebuild-derived`, and saved answers
  citing it may then stop validating.

## 0.1.0a7 (release candidate, 2026-11-18)

An alpha release candidate. Beta readiness still needs the owner-run trials and the
two-person privacy review in `docs/definition-of-done.md`. Audio, video and the face steps
(S19 to S27) are deferred to after this release (`docs/plan/DECISIONS.md`, decision 13).

### Upgrading from 0.1.0a6

- Open an existing archive in place: the first command that writes to it (for example
  `archiv add`) brings its database up to date, and older documents stay searchable. Checked
  on an archive made by the 0.1.0a6 commit from its own generated test files, one of each
  format it read (Word, Excel, PowerPoint, PDF, plain text, InPage and fourteen OpenDocument
  variants): the same 20 files matched the same search before and after the upgrade. Until
  that first write, `archiv status` shows 0 documents and a missing-table warning (see
  `docs/known-issues.md`).
- To move an archive to another folder, use `archiv backup` and `archiv restore`; a folder
  copied by hand cannot be searched (see `docs/known-issues.md`).
- The Fedora installer downloads a full 40-character commit SHA given as `--ref` directly,
  without asking GitHub's API first; a branch or tag name is still looked up there, and
  without a token that lookup can meet GitHub's limit of 60 requests an hour.
- Known limitation: tools installed under `/home`, `/mnt` or `/media` (a `cargo install`
  `resvg`, a user-local Tesseract) cannot start inside the stricter sandbox, so OCR or SVG
  rendering yields no text for those files. Install them from Fedora packages; fixed after
  this release.
- Text derived from some PDFs can change after `rebuild-derived`, because pypdf 7 reads a few
  pages differently; saved answers citing those pages may then stop validating.

### Sandboxing

- OCR now runs in the same stricter sandbox as the LibreOffice conversion: it can no longer
  reach the user's session bus or see files under `/home`, `/mnt` or `/media`, and gets only
  a minimal environment.

### Institutional memory (`archiv memory`, new)

- `archiv memory build` makes a web of the things a collection names (repeated phrases,
  abbreviations the text defines, optional meaning vectors) without any model;
  `archiv memory ask` answers a question with a cited report, handing text to a model
  command that you name (`--model-cmd`) at the question's first and last steps; where that
  command sends the text is up to you (see the README's privacy section). The design and its measurements are in
  `docs/institutional-memory-design.md`.
- A question searches its own words directly, follows the web one step out from its starting
  names by default, says when its answer had less to work with, and records the hash of the
  embedding weights with the vectors. Embedding model files are looked for in
  `~/.cache/archiv/fastembed` first; Archiv never downloads one.

### Document readers

- Word: tables, headers, footers, notes, comments and link targets (S15). Excel: stored
  formula results, links, merged ranges, hidden marks and charts, with processing limits
  across library calls and cells outside wrong sheet dimensions recovered (S16 to S16C).
  PowerPoint: tables, charts, grouped shapes, speaker notes and hidden marks (S17).
  OpenDocument: tables, speaker notes, links, notes and structural state (S18, S18A).
- XML declarations are refused whatever the encoding (S16A).
- Office lock files (`~$name.docx`) are left out of folder adds.
- Damaged old `.ppt` files are read through sandboxed LibreOffice (below).

### Models and evidence

- A model outside this machine is refused unless the archive is marked as an evaluation
  archive; every answer and report says where its model ran, records every model call, and
  refuses a paid request the archive has not budgeted for (S02 to S09).

### Speed and memory on large collections

- Folder adds start the biggest files first, give large files their own process, hold files
  back when memory is short, batch their database writes, and fill the search index a
  document at a time. Text-heavy PDFs are no longer held in memory whole. The entity graph
  is rebuilt in a working file only when asked for, instead of in memory on every add.

### User-facing

- Old `.ppt` files our own reader refuses as damaged (a record longer than the record holding
  it) are now read through LibreOffice inside a bubblewrap sandbox with no network; their text is
  labelled `origin: libreoffice_conversion`. The Fedora installer adds `libreoffice-impress`.
- A memory question follows the web one step out from its starting names by default (faster;
  same exact-word and other-form passages on the measuring kit).
- Updated the documented project maturity from pre-alpha to alpha without changing the
  independent security-review gate or operational warnings.
- Added a task-oriented desktop application for library setup, ingestion, search, grounded
  questions, reports, recovery, and settings.
- Retained the command-oriented desktop console for maintainers behind `archiv ui --diagnostic`.
- Added user-invoked CLI and desktop diagnostics export with a full pre-save preview.
- Added versioned support-bundle schema metadata, aggregate operational/validation status,
  sanitized error categories, and dependency/platform compatibility facts.
- Added privacy regression coverage and support guidance that avoids requesting archives.
- Documented redaction guarantees, residual risks, compatibility, and known issues.
- Added multimedia and format capability expansion:
  - Extensible `Extractor` registry with content-signature sniffing before file suffix checks.
  - Native raster image support (GIF, BMP, TIFF, WEBP) and hardened SVG XML parsing.
  - EXIF, IPTC, and XMP metadata extraction (captions, authors, dates). GPS coordinates, when an
    image has them, are kept in its derived, deletable metadata and never in a diagnostics export.
  - Archive recursion (ZIP, TAR) unpacking members as first-class content-addressed objects with `containment` hierarchy tracking.
  - PDF layout-aware reading order, table extraction into `NormalizedTable`, and embedded attachment ingestion.
  - A PDF page with fewer than 25 characters of native text is read with local OCR, when
    Tesseract is installed.
  - An image index (`indexes/images.sqlite3`) of colour-and-edge features for
    `archiv images find-similar`. There is no search over images by description (the old one
    was a nineteen-entry colour lookup table; see the breaking change below), and
    `archiv images duplicates` refuses to group duplicates until an evidence-backed
    replacement exists.
  - Face analysis is off until `archiv faces opt-in`, and `archiv faces forget` erases its
    data. Automatic face detection is switched off: it finds no faces until a real detector
    replaces the old skin-colour heuristic (step S24, deferred), so `archiv faces scan` adds
    nothing new. Names are never attached to a face automatically.
  - A rebuildable entity graph (`indexes/graph.sqlite3`, `archiv graph`) built from text
    matches and file metadata. A capitalised two-word phrase is a `candidate_mention`, not a
    confirmed person, and no unmeasured confidence number is shown (step S12).

### Breaking changes

- **`archiv images search <words>` is gone.** It has become `archiv images find-similar
  --image PATH`, which takes a path to an image and finds images that look like it. The
  removed command searched by text description, and the thing answering those queries was
  a nineteen-entry colour lookup table with a hash-scatter fallback, so every string
  produced confident-looking ranked results: in a corpus with no people in it, "a photo of
  a person smiling" ranked a document first. A script calling the old command will now
  fail rather than return nonsense. See `docs/plan/steps/S10.md` for the measurements.

### Reliability

- Added transactional storage schema migrations, pre-migration recovery snapshots, and shared
  database, object, and JSON-evidence integrity checks across operational workflows.
- Added fail-closed ingestion resource ceilings for input size, archives, documents, images, and
  subprocess CPU, memory, concurrency, and wall time.

### Security

- Documented the ingestion and supply-chain threat model, adversarial verification requirements,
  dependency maintenance policy, and independent-review gate.
- Added a versioned private beta trial protocol with consent, local-only execution, fixed corpus
  and hardware strata, recovery exercises, evidence thresholds, and privacy-safe aggregates.
