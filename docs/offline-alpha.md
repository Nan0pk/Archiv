# User-ready Fedora alpha (0.1.0a7)

Archiv `0.1.0a7` packages explainable natural-language retrieval, bounded source-location verification, grounded questions, and cited-report workflows behind a simple everyday command surface. `archiv ui` opens the task-oriented document-library application for ingestion, search, grounded questions, reports, recovery, and settings. The retained command test console is available to maintainers as `archiv ui --diagnostic`; see [Archiv desktop and diagnostic console](test-console.md). Desktop dependencies (`python3-tkinter`, `xdg-utils`) are installed by the Fedora installer. Installation may download Fedora and Python packages. After installation, adding, searching, asking, reporting, model configuration, verification, backup, and restore require no external network access, cloud login, telemetry endpoint, or online provider model.

## One-command Fedora installation

```bash
curl -fsSL https://raw.githubusercontent.com/Nan0pk/Archiv/main/tools/install-fedora.sh | bash
```

The installer:

- checks that the host is Fedora;
- installs Python, LibreOffice Writer, Poppler, and required transfer tools;
- resolves the requested Git ref to an immutable commit SHA;
- downloads and validates the source archive structure;
- records the exact commit and downloaded archive SHA-256 in `install.json`;
- includes the `pdf` add-on, which reads PDFs line by line, with tables, and Urdu and Arabic in reading order;
- installs into a versioned virtual environment under `~/.local/share/archiv-alpha/versions/`;
- exposes `archiv` and `archiv-mcp` through `~/.local/bin`;
- runs `archiv doctor` before reporting success.

No shell activation is required. Upgrading installs the new version, updates symlinks atomically, and preserves existing Archiv data and older versions.

## Everyday workflow

Create a small public-safe vault and exercise the complete interface:

```bash
archiv sample-vault "$HOME/Archiv-Sample"
archiv add "$HOME/Archiv-Sample"
archiv find "unique fixture marker" --json > matches.json
archiv source --citation-file matches.json --citation-number 1
archiv model configure --endpoint http://127.0.0.1:11434 --model llama3
archiv ask "What decision was recorded, and which findings support it?" --explain-retrieval
archiv report "Report the decision and each finding" --explain-retrieval
archiv status
```

`archiv add` accepts one supported file or a directory, preserves each canonical original, creates normalized evidence, and refreshes the FTS5 search index automatically.

`archiv find` performs literal local full-text retrieval and prints readable source names, native locators, and excerpts. A phrase that runs over the end of a line is found too, with each line listed. Every result is revalidated against the canonical original and normalized evidence before display.

`archiv source` accepts a lowercase canonical object SHA-256 or an explicit citation selected from a JSON citation, find result, ask result, or report manifest. It independently revalidates the citation, canonical hash, normalized metadata, and bounded storage path before returning a read-only local location. It never executes the source, follows an external symlink, opens a URL, or provides generic filesystem browsing.

`archiv ask` performs grounded natural-language QA over local evidence. It derives bounded query variants locally, merges and ranks results deterministically, sends only validated evidence passages to the configured local model, rejects an answer that cites a passage it was not given, and stores durable run and retrieval evidence under `ARCHIV_HOME/runs/ask/`. The answer is shown with each cited passage beside it. A statement without a source is marked, and so is a number that Archiv did not find in the cited passage. Archiv cannot check that a passage says what the answer says.

Model-assisted `archiv report "objective"` uses the same natural-language retrieval package for model synthesis and report citations. Model-disabled, unreachable, timeout, and invalid-response conditions fail closed without a hidden fallback. Deterministic excerpt reporting occurs only when `--deterministic` is explicitly passed. Every successful report is reopened, structurally validated, and rendered before success is reported. That covers the file, its sources and their exact text, not whether the model's findings are right; the report says so itself.

`--explain-retrieval` shows the local strategy, derived terms, recognized concepts, candidate count, selected sources, native locators, scores, and ranks. No model or network call is used to rewrite the query.

`archiv status` shows the Archiv home, document and ingestion counts, index state, ask and report run outcomes, and explicit model configuration without changing state.

All everyday commands use readable output by default. Add `--json` for automation.

## Privacy-safe diagnostics

`archiv diagnostics-export archiv-support.json` previews an allow-listed, sanitized support bundle and writes it only after confirmation. It excludes document names, paths, excerpts, prompts, model endpoints, credentials, raw errors, configuration, and environment variables. Review the preview before sharing it; see [Privacy-safe diagnostics and issue reports](diagnostics.md) for the exact fields and reporting guidance.

## Storage integrity and migrations

Archiv checks SQLite integrity and foreign keys, schema compatibility, referenced object hashes, and required derived evidence. Schema migrations are transactional and create a pre-migration database recovery point without replacing an earlier one. Keep that recovery point until the migrated home and a fresh backup have been verified; see [Storage architecture and operational integrity](architecture.md#operational-integrity).

## Bounded ingestion resources

Ingestion applies common fail-closed limits before expensive parsing and additional format-specific bounds. Parser subprocesses also have CPU, memory, and wall-time ceilings; inputs that exceed a limit fail rather than continuing without a bound. See the [enforced resource budget](security/threat-model.md#enforced-resource-budget) and [format-specific ingestion behavior](ingestion.md).

## Private beta trial

Private-corpus beta evidence must follow the frozen [private local-corpus beta trial protocol](trial-protocol-v1.md): use consented or lawful synthetic material, an isolated encrypted Fedora environment, loopback-only models, the prescribed corpus and hardware cells, interruption recovery checks, and a manually reviewed sanitized aggregate. Raw private trial material and per-question evidence are not publishable.

## Model configuration and safety

Model access is strictly loopback-only over HTTP on `127.0.0.1`, `localhost`, or `::1`:

```bash
archiv model status
archiv model configure --endpoint http://127.0.0.1:11434 --model local-model-name
archiv model test
archiv model disable
```

Archiv opens that address directly: web-proxy settings such as `http_proxy` are ignored, and a redirect is refused. Remote hosts, HTTPS tunnels, embedded credentials, query parameters, fragments, and unexpected paths are rejected. API keys are never stored in plain-text configuration files; environment variables are supported. There is no cloud fallback.

## Host acceptance script

`scripts/accept_host.py` runs end-to-end acceptance checks over generated public-safe fixtures or an optional local folder, recording only safe operational metadata:

```bash
python scripts/accept_host.py --output acceptance-report.json
```

No private filenames or document contents are stored in acceptance reports.

## Backup, export, and restore

```bash
archiv backup "$HOME/archiv-backup.zip"
archiv export "$HOME/archiv-portable.zip"
archiv restore "$HOME/archiv-backup.zip" --home "$HOME/Restored-Archiv"
```

Archives include durable SQLite metadata, immutable originals, normalized evidence, ask and report run evidence, outputs, and configuration.

## Release evidence and limitations

The frozen public field trial retrieves every required source for all 22 questions at evidence limit 8, with 22/22 structurally valid citation packages, zero fabricated identifiers, full deterministic completeness and honesty, unchanged original hashes, and a successful sanitized `archiv source` citation probe.

Archiv remains alpha software. The deterministic public fixture isolates retrieval and validation; it does not prove the quality of a user's chosen local model. Private local corpus/model testing remains an operator-run activity. Critical decisions still require human review of the preserved source content and context.
