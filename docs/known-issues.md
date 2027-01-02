# Known issues

## An answer can still say something its source does not

- **What Archiv checks:** that every passage an answer cites was really given to the model,
  exists in your library, and is unchanged since you added it.
- **What it does not check:** that the passage says what the model claims. A small model on
  your own computer does get this wrong. Asked about things that were not in a real
  collection, one invented an answer and cited real passages for it in 2 of 8 runs
  ([notes, section 2.2](field-notes-2026-08-24-real-world-corpus-retest.md)).
- **What helps:** `ask` prints each cited passage beside the answer, and a report has them in
  its appendix. Both mark a statement that has no source, and a number that Archiv did not
  find in the cited passage. Those marks find some mistakes, not all: a wrong statement
  without a number, or with a number that is also in the passage, is not noticed. Of a long
  page only the relevant part is sent, but the number is looked for in the whole page. In a
  table without headings, an amount in the first row can pass as the cell's own when it looks
  like a heading, such as "Rs 4500" or "2000 GBP". One or two digits straight after a letter
  ("Q1", "EUR15") are not checked.
- A number can also be marked although it is there in another form: 2026 when the passage
  says "12.2026", or 450 when a line of data says "Alice,450,200".
- Compare the passage with the answer before you rely on it.

## Diagnostics export

- Schema `1` reports aggregate counts, not which document failed. This is intentional;
  support should suggest general recovery steps without requesting private source data.
- Platform and package versions may fingerprint an unusual installation, and aggregate
  counts disclose approximate library activity. Review the complete preview before saving.
- A destination must be a new file; the exporter refuses to overwrite an existing file.
- Database corruption is represented only as `unreadable`; raw SQLite errors are withheld.

## Image metadata and GPS coordinates

- EXIF metadata extraction preserves GPS coordinates when present in image headers.
  This extracted metadata is stored strictly within derived artifacts (`previews/metadata.json`)
  which are reconstructible and user-deletable.
- Diagnostics export (`archiv diagnostics-export`) operates strictly on aggregate system
  metrics and never includes document metadata, text segments, or GPS coordinates.

## Offline-alpha `egress-denied` failed intermittently on pull requests (fixed for commit refs)

- `tools/install-fedora.sh` resolved every `--ref` through
  `https://api.github.com/repos/<repo>/commits/<ref>`. Inside the container built by
  [`.github/offline-alpha.Dockerfile`](../.github/offline-alpha.Dockerfile) that request
  is **unauthenticated** (no token may reach a pull-request build; see
  [Contributing](../CONTRIBUTING.md) and `scripts/audit_ci_trust.py`). GitHub allows 60
  such requests an hour per address, shared across its hosted runners; when the limit was
  hit the API returned `403` and the installer failed with
  `JSONDecodeError: Expecting value: line 1 column 1 (char 0)`. Seen on #123, and three
  times on 2026-11-17 and 2026-11-18 (#280 twice, #287).
- The workflow passes a full 40-character commit SHA. Since 0.1.0a7 the installer uses a
  full SHA as it is, without the lookup, and downloads
  `https://github.com/<repo>/archive/<sha>.tar.gz` directly, which is not counted against
  that limit and still fails if the commit does not exist
  (`tests/test_upgrade_and_installer.py`). A branch or tag name is still looked up, so a
  user installing `--ref main` without a token can still meet the limit.

General alpha limitations remain documented in [Offline alpha](offline-alpha.md) and the
[format compatibility matrix](format-compatibility.json).

## A `config/model.json` written after S02 is rejected by an earlier Archiv build

- `ModelConfig` gained a `provenance` field (`src/archiv/model_adapter.py`), derived from
  `adapter` and written into `config/model.json` by `save_model_config`.
- Reading is forward-compatible in the direction that matters day to day: a `model.json`
  written *before* this change has no `provenance` key and still loads, taking the derived
  value. `tests/test_model_boundary.py::test_existing_model_json_without_provenance_still_loads`
  covers this.
- The reverse does not hold. `ModelConfig` subclasses `StrictModel`
  (`src/archiv/contracts.py`, `extra="forbid"`), so an earlier build reading a file this
  build wrote fails with `provenance | Extra inputs are not permitted
  [type=extra_forbidden]` rather than ignoring the unknown key.
- This is reachable in practice because `config` is one of `DURABLE_DIRECTORIES`
  (`src/archiv/archive.py`), so `model.json` travels inside portable archives and backups.
  Restoring a new archive into an older installation hits it.
- No remedy is planned. [Architecture](architecture.md) already states Archiv never
  performs an in-place downgrade, so this is consistent with the documented contract
  rather than a departure from it. The recovery is to delete `config/model.json` and
  re-run `archiv model configure`, which loses no canonical data: the file is policy, not
  evidence, and originals are untouched.

## Two `archiv add` runs on one archive can both report a new original

- Whether a candidate is a duplicate is decided in `src/archiv/ingestion/service.py` by
  asking the database whether that content has already been ingested successfully. That
  question is asked in the ordered commit phase, so within one `archiv add` the answer
  does not depend on which parallel worker happened to finish first — which is the race
  this replaced, and which could report every copy of a file as a duplicate of an
  original it never recorded.
- The read is not in the same transaction as the write that follows it. Two separate
  `archiv add` processes running against the same archive at the same time can therefore
  each see no successful ingestion and each record itself as a new original.
- The earlier code closed that window incidentally, because it also consulted whether the
  bytes were already on disk, and the per-digest file lock serialised that. Removing that
  term was necessary to fix the single-process race, so this is a deliberate trade: a
  reproducible fault inside one run — 8 failures in 30 runs on one machine and about 1
  in 10 on another, and it broke the required check on
  [#131](https://github.com/Nan0pk/Archiv/pull/131) — exchanged for a narrower one that
  needs two concurrent runs on the same archive. The rate is a property of the machine,
  not of the bug; both measurements are given so neither reads as the true frequency.
- Consequences are a wrong "new originals" count and some duplicated expansion work. Not
  corruption: originals stay content-addressed, containment rows are written with
  `INSERT OR REPLACE`, and processing evidence is keyed on the digest.
- No remedy is planned yet, because it is not known whether concurrent adds against one
  archive is a scenario Archiv intends to support, and no test covers it. Deciding that
  is the prerequisite for fixing it: the fix would be to make the check and the insert
  one transaction, which needs the pending-row states thought through.

## Two claims on `main` that the code does not support

Recorded here because they cannot be corrected where they were made. The squash commit
[`b5fa9bd`](https://github.com/Nan0pk/Archiv/commit/b5fa9bd) and the body of
[#131](https://github.com/Nan0pk/Archiv/pull/131) both state things that are not true of
the code they describe. Rewriting history on `main` is worse than leaving an uncorrected
record, so the correction lives forward, here.

This repository exists because a record said work was finished that was not. Leaving that
same kind of statement standing in the record is the failure itself, not a wording
problem, which is why it is written down rather than let go.

**Claim one: that the parallel-add fix rebuilds derived artifacts.** The message says
"the old check treated the content as a duplicate and skipped rebuilding derived
artifacts. It is now treated as not yet ingested and the work is done."

It is not. Measured twice, by instrumenting the run: for a digest whose only earlier
ingestion failed, `derive_artifacts` is called **zero** times and `reuse_derived_artifacts`
once, and the evidence is recorded as `skipped` / `derived-existing`. That decision is
made in `prepare_candidate` in `src/archiv/ingestion/service.py`, which the change never
touched.

What the change does do for that case is real and worth having: the ingestion is recorded
as a new original rather than a duplicate, and archive and PDF attachment expansion now
run. Under the earlier code that ordering recorded zero originals *and* never expanded
the archive at all.

**Claim two: that the desktop gap was closed in the console.** The message says "The
desktop console now reads the origin out of the run's own JSON and says so in its status
line… The step allowed recording that as a known gap instead; surfacing it is better and
was not much more work."

The step pointed at `question_argv` in `src/archiv/ui/product.py`, whose only caller is
`src/archiv/ui/tk_product.py` — the window `archiv ui` opens with no flags. The stamp went
into `src/archiv/ui/tk_console.py`, which is the diagnostic view behind `--diagnostic`.
Half the named gap was closed; the half ordinary users see was not, and nothing was
recorded. The default window was corrected afterwards, so the code is now right in both
places — but the sentence on `main` was not true when it was written.

## The request field names for a paid model are unverified

`src/archiv/model_adapter.py` sends `max_tokens` to cap the reply, and
`src/archiv/cost_control.py` reads `usage.prompt_tokens` and `usage.completion_tokens`
back to record what was spent. Both follow the wire format the adapter already targeted.

Neither has been checked against a real provider, because no request has ever been sent
from this project's development environment. Newer OpenAI models expect
`max_completion_tokens` rather than `max_tokens`, and a request using the older name may
be rejected or the cap silently ignored — in which case the reply is unbounded and the
recorded spend understates it.

Check both on the first real call: that the cap is honoured, and that the usage block
arrives in the shape the recorder expects. Until then, the reply cap is an intention
rather than a measured behaviour.

## What a calibration run cannot measure here, and why

`archiv model calibrate` records what one grounded question costs. Three of the numbers
step S08 asks for are written as refusals to measure rather than as figures, and this is
not a gap to be closed by trying harder:

- **Time to first token.** Both adapters ask for a whole reply rather than a stream, so
  there is no first token to time.
- **Prompt-processing rate, and generation rate, separately.** Telling them apart needs
  the time to first token above. What can be measured without it — reply tokens divided
  by the whole wall clock, prompt processing included — is recorded instead, under a name
  that says so.
- **Answer quality.** It is copied from a field-trial run's scored results, or it is
  absent with a reason. It is never computed here. There is one definition in this
  project of whether an answer was good; a second one would eventually disagree with the
  first, and then two numbers would both claim to be the quality.

Streaming would make the first two measurable. It would also mean a second request shape
on the one path where document text leaves the machine, which is not a change to make in
passing.

Separately: **no calibration run has ever measured a paid model.** Everything exercised
so far used a stand-in that answers instantly. The timings are real timings of that
stand-in, which is to say they measure this machine and this archive, not a provider.

## `cost.json` has had three shapes, and each says which it is

The cost record at `runs/ask/<id>/cost.json` has been rewritten twice, and each version
number is meaningful:

- **Version 1** (step S07) — the pre-flight numbers alone, at the top level.
- **Version 2** (step S07A) — one decision, allowed or refused and why, with those
  numbers nested under `preflight`.
- **Version 3** (step S07B) — one record per attempt under `attempts`, because the gate
  runs per attempt, with the run's `outcome` above them.

Anything reading these files should treat the version as meaningful rather than assuming
a shape. Versions 1 and 2 each existed on `main` for about one commit, so it is unlikely
any archive holds one — but "unlikely" is not "cannot", which is why this is written down
rather than assumed away.

**`result.json` was not versioned again**, although step S07B added a field to it
(`text_may_have_been_sent`). The distinction is whether a reader can be misled: an added
field leaves every existing field exactly where it was, so code looking for `status`
still finds it. `cost.json` version 2 moved the numbers a version 1 reader was looking
for, which is the case a version number exists to warn about.

## `Unmeasured.status` can say `externally_blocked`, and nothing ever says it

`src/archiv/calibration.py` allows three reasons a number is absent:
`not_measurable`, `not_measured` and `externally_blocked`. Only the first two are ever
produced. The third was included to match the shape
`benchmarks/field_trial/public-results.json` already uses for a blocked cell, but a
calibration run against an archive that refuses the model comes out as `not_measured`,
with the per-question `run_status` carrying `blocked_by_policy` instead.

Nothing is lost — the information is in the artefact either way — but an option no code
path produces is an invitation to assume it means something. Either produce it for a
policy refusal or drop it.

## Every runtime prediction rests on one anchor, not two

Step S09 requires each predicted runtime to be built from two independent estimates: a
published throughput figure, and a ceiling derived from the machine's memory bandwidth and
the size of the model file. Where they disagree by more than 30%, that disagreement is
supposed to be reported as the honest uncertainty rather than averaged away.

The second estimate is implemented and tested. No row in `docs/plan/hardware-profiles.json`
carries a memory bandwidth figure, so it is never actually computed: every prediction says
`not_derivable` for its second anchor and rests on the published figure alone.

The reason is that the vendor pages publishing memory bandwidth are unreachable from the
environment the table was built in, and a bandwidth number recalled from memory is not a
cited number — which is the one thing this table exists to avoid. Adding bandwidth figures
from a reachable, citable source would close this, and would also make the disagreement
threshold do something.

## A published throughput figure can be the wrong column

`docs/plan/hardware-profiles.json` records four processor-only rows from a source that
publishes mainline `llama.cpp` and `ik_llama.cpp` results side by side, in adjacent
columns. The first version of that table took the fork's column and labelled it mainline,
inflating prompt-reading figures by up to five times and producing a wrong conclusion about
which half of a question's wait dominates. Review caught it by opening the page.

Nothing in the repository can catch that class of error: the figures are plausible, the
URL is correct, the date is correct, and only reading the source shows the mistake. Any
future row added to that table needs the same treatment — a person or a reviewer opening
the page and checking which column was taken — and the row's `backend` field exists to
make the answer explicit rather than assumed.

## Image similarity degrades as two images' colour balance converges

`archiv images find-similar` finds near-duplicate images by comparing colour and edge
statistics. Measured on generated fixtures — one image filed four ways, against unrelated
images:

| Content | Lowest true match | Highest unrelated | Gap |
|---|---|---|---|
| Maximally distinct palettes | 0.9994 | 0.9000 | 0.0994 |
| Pictures sharing a colour character | 1.0000 | 0.9903 | 0.0097 |
| Light pages of dark text | 1.0000 | 1.0000 | 0.0000 |

The middle row is the important one, and the first version of this entry did not have it.
Measuring only the two extremes made the gap look like a property of documents versus
photographs, and a floor of 0.99 looked safe. It is not: with pictures that share a colour
character — three different outdoor scenes, sky over ground — 0.99 admits a quarter of the
unrelated pairs, and a photograph of a tree comes back as a match for a photograph of
three people. The floor is now 0.995, the midpoint of the gap in the tightest class that
separates at all.

What decides it is how close two images' overall colour balance is, on a continuum. Light
pages of dark text are the extreme, where there is no gap at all and no threshold can
work. Documents are not a special case; they are the end of the scale.

So the case usually given for wanting this feature — the same scan filed in four folders —
is the case it cannot serve. The terminal output says so under every result table. The
`--json` output carries scores without that warning, so a caller reading it
programmatically has no way to be told.

This is a property of the embedder, not of the floor, and no floor can fix it. Fixing it
needs features that respond to layout and text rather than colour.

## `archiv images duplicates` is disabled while its replacement is built

The old duplicate surface used the same colour-and-edge similarity with a worse
consequence: it named things as duplicates rather than merely ranking them by similarity.
Given three clearly different generated document pages — an invoice, a contract of sale
and a medical report — the old path reported one group containing all three, with
similarities of 0.9999 to the lead. Unrelated pages can reach 1.0000, so raising the
threshold cannot make that method safe.

The proposed spread guard was also withdrawn. Genuine copies can bunch as tightly as a
corpus the scorer cannot distinguish, so low spread does not establish that grouping is
wrong. The measurements and rejected guard remain recorded in
`docs/plan/steps/S10A.md`.

The owner chose option 3 on 2026-09-12: use different evidence for different jobs. The
full decision is `docs/plan/decisions/S10A-image-similarity-method.md`.

Step S10B therefore disables the user-facing grouping path while the replacement is
built. `archiv images duplicates` exits with a refusal and emits no duplicate groups;
with `--json` it reports `status = "refused"`, reason `unsafe_similarity_method`, and an
empty `duplicate_groups` list. Exact-content duplicate tracking during ingestion is
unchanged.

The limitation itself is not fixed yet. Photograph near-copies still need a separately
measured perceptual method, document duplicates need document evidence such as normalized
text, and unsupported cases must continue to refuse rather than fall back to the old
colour score.

## `docs/capability-expansion-plan.md` no longer claims a verified status it did not have

This was open from the plan's own first commit until step S14: the document carried
"Status: Implemented … verified with comprehensive acceptance tests" against milestones
whose measurements were never produced. `CLAUDE.md` names that overclaiming under
**Evidence** as the reason the work queue exists at all.

Step S14 rewrote the blockquote and the closing line under the milestone table to say
plainly that the milestones were merged but not all independently verified, and added
`scripts/audit_status_claims.py` (exercised by
`tests/test_documentation_coverage.py::test_no_plan_status_line_claims_done_without_its_artefact`)
so a documentation status line claiming completion without a nearby test path, script, or
measured-report reference fails the fast-checks gate.

One specific claim in the document was corrected earlier, during step S10, because that
step made it flatly false: it said "You can find pictures by description", and the surface
answering those queries has been deleted. The rest of the document's substance (as opposed
to its status claims) has still not been line-by-line audited against what the code does,
so read its content as a record of what was intended, not of what was delivered — only the
completion claim itself is now corrected.

## Code scanning: the old startup failures, and the three warnings it now reports

`.github/workflows/codeql.yml` ran once and succeeded, on 2026-07-30 on the commit that
added it (`c3a8c3b`), with zero results. Every run after that until 2026-11-12 ended in
`startup_failure`: GitHub refused it before any job started, so nothing was scanned. The
cause is on the runs' own web pages (not in the API): the steps
`github/codeql-action/init@<sha>` and `github/codeql-action/analyze@<sha>` were "not
allowed" under the repository's allowed-actions patterns, which then were `actions/*` and
`github/codeql-action@*`; the second does not cover an action in a sub-folder of that
repository. Code scanning default setup was ruled out (`code-scanning/default-setup`
reports `not-configured`). The allow-list now also has `github/codeql-action/*`, and the
workflow has run and finished on `main` since 2026-11-16 (the scheduled run on `ec21072`,
then the push of `c4b9cf6`).

Its first scans reported three warnings, all in test or harness code, not in `src/archiv`.
They were still open on GitHub as of 2026-11-17; dismissing them (reasons below) is a repository-settings step:

- `py/incomplete-url-substring-sanitization`, twice, in
  `tests/test_remote_evaluation_provenance.py` and `tests/test_remote_evaluation_adapter.py`.
  Both lines are test assertions that a warning message names `api.openai.com`; neither
  sanitizes a URL. False positives.
- `py/polynomial-redos` in `scripts/field_trial/fixtures.py`, the stand-in model server the
  field trial uses. Only the public trial starts that server (`run_public_trial`), so its
  regular expression only reads prompts Archiv builds from the generated corpus and the
  benchmark's questions. No user text reaches that regular expression.

## OpenDocument and InPage UTF-16 XML declaration bypass repaired in S16A

- The earlier `parse_odf_xml` and InPage mapping reader searched raw bytes for
  `<!DOCTYPE` and `<!ENTITY`. UTF-16 bypassed that search while the parser still
  decoded the input and expanded its entities.
- Found by the reviewer of pull request #177 (step S15), who confirmed on `main` that a
  UTF-16 OpenDocument part with two nested entities was accepted and expanded. The
  remaining bound is the XML library's own expansion-ratio protection (about 100 times
  the part's size) plus each reader's member-size limit.
- S16A moves the encoding-aware check already used by Word and Excel into
  `src/archiv/xml_safety.py`. All four readers now stop at the start of a DTD or entity
  declaration. Comments and CDATA containing declaration-like text remain valid.
- `tests/test_xml_declarations.py` covers UTF-8, UTF-16 with a BOM, and both UTF-16
  byte orders without a BOM. It exercises content and manifest parts through ODT
  ingestion, checks that rejected inputs create no stored original or derivative,
  and verifies ordinary Unicode, predefined entities, and mapping behavior.
- Existing archives are not automatically revalidated. This repairs the acceptance
  check for new parsing; it does not impose a new general parser time limit.

## CoWork source-contract drift and the limits of the transport check

- The `current CoWork compatibility` job in `.github/workflows/field-trial.yml` checks
  CoWork-OS `main`, and began failing after the change reached CoWork's `main`
  at `dcba08b` (the merge of their pull request #239, 2026-09-26 13:29 UTC). The text
  quoted below is as of CoWork `main` at `eff5d12`, the revision inspected.
  `scripts/check_cowork_source_contract.py` required the exact
  text `const PROTOCOL_VERSION = "2024-11-05"` in CoWork's
  `src/electron/mcp/client/MCPServerConnection.ts`. That line now reads
  `const PROTOCOL_VERSION = "2025-06-18"`, next to a new list,
  `SUPPORTED_MCP_PROTOCOL_VERSIONS = ["2025-06-18", "2025-03-26", "2024-11-05"]`.
- This is the early warning working as designed (see
  [CoWork integration](cowork-os-integration.md)). The job is not a required check. The
  `pinned CoWork compatibility` job, which tests the locked revision, still passes.
- The source checker now reads the inspected revision's classic protocol declaration
  instead of requiring the old spelling. It accepts tool-name mapping and options in
  the manager's call, while still requiring returned results and forwarded arguments.
  The probe sends the version it finds, requires agreement, and records both versions.
  The independent verifier checks them against the source report and the pinned lock.
- Local transport and outside-workbench verification passed on current CoWork revision
  `a7c9956eb48a69722ef8787133968739f3411a68`, requesting and negotiating `2025-06-18`,
  and on pinned revision `8c01f1271722a5bb5b8d68ee76b8c68353a564bd`, requesting and
  negotiating `2024-11-05`. These runs used generated documents and the real upstream
  transport. The lock was not changed.
- Current CoWork also tries optional `server/discover` negotiation before the classic
  handshake in its connection manager. The probe does not instantiate that manager and
  does not exercise discovery or its restart fallback. A passing classic-handshake test
  does not establish compatibility of those paths or the complete desktop workbench.
- **2026-11-13: second drift, two more checks.** The job was already failing on
  2026-11-11 on `stdio_transport:...process.env` and
  `mcp_connection:return result as MCPCallResult`. The CoWork revision read to find out
  why was `main` at `a9cbb87`; which CoWork commit introduced the change was not looked up.
  There, `StdioTransport.ts` writes `...withoutVaultTokens(process.env)`: the server process
  gets the inherited environment without `OP_SERVICE_ACCOUNT_TOKEN`, `OP_CONNECT_TOKEN`,
  `BWS_ACCESS_TOKEN`, `BW_SESSION`, `BW_CLIENTID`, `BW_CLIENTSECRET`, `BW_PASSWORD` and any
  name starting with `OP_SESSION_` (sign-in tokens of two password managers), and then the
  server's own `env`. Nothing under `src/archiv` reads any of those names.
  `MCPServerConnection.ts` writes `return redactMcpCallResult(result as MCPCallResult)`:
  the result is returned, and text in it that equals a value CoWork fetched from a password
  manager is masked. The checker now accepts these two spellings as well as the pinned
  ones, and nothing looser. It does not test those two functions themselves. On the pull
  request that made this change, the `current CoWork compatibility` job checked out CoWork
  `a9cbb87` and every step passed, including the transport probe and the check of its
  evidence outside CoWork. The lock was not changed.
- **2026-11-17:** after [#282](https://github.com/Nan0pk/Archiv/pull/282) the job passes
  on `main` again; the whole `Field trial` workflow succeeded on `c4b9cf6`.
- **2026-12-31: third drift.** The job had been failing since 2026-12-27. The CoWork revision
  read was `main` at `a0f1ab7`. `StdioTransport.ts` opens a fourth channel to the server it
  starts, but only for CoWork's own Salesforce server; every other server still gets the same
  three pipes. `MCPServerConnection.ts` keeps the masked result in a constant and returns it
  at the end of the same method. It returns an error instead only when a tool asks for a
  "write receipt", which no Archiv tool does. The checker accepts these two spellings and
  nothing looser. The transport also imports the `uuid` package now, so the `current` jobs
  install that one package, in the version CoWork asks for and without install scripts.
  With both changes the source check, the transport probe and the check of its evidence
  passed on `a0f1ab7`, run in a cloud container. The lock was not changed.
- Future upstream drift can still fail this early-warning check; investigate it rather
  than skipping the job. Changing the pinned revision remains a separate manual decision.

## Excel reader: silent losses and slow cases the S16 review found

Found by the distinguished review of S16 (#180), on workbooks generated in the review
container. None of these is new with S16 except where it says so. None is fixed by it.

- **Incorrect worksheet dimensions used to silently drop cells.** A sheet declaring
  `A1:A1` but holding a cell at `C9` lost `C9` because openpyxl trusted the declared
  bounds. S16B records actual cell bounds in the existing XML pass and gives both
  workbook views the same explicit bounds. The tests in `tests/test_ooxml_recovery.py`
  check recovery, formulas, hidden markers, source hashes, search citations and refusal
  before storage when padding exceeds the position budget. Existing derivatives are
  not automatically rebuilt; run `archiv rebuild-derived` to recover their missing cells.
- **Repeated sheet entries are refused.** A 210 KB workbook that lists one sheet 200
  times, where that sheet declares 40,000 merged ranges, took 383 seconds, because
  openpyxl parsed the merged ranges again for every entry. S16C refuses a workbook that
  points more than one worksheet entry at the same sheet part, before openpyxl loads it.
  Normal spreadsheet applications give each worksheet its own part, so this affects
  malformed or hand-built files only. Repeated chart and drawing references are still
  allowed and cached.
- **"Bounded" is not "fast", and the budget is now a deadline.** The S16 reader was
  measured at about 2.5 times slower per cell than the reader it replaced: 10.8 seconds
  against 4.3 seconds for 200,000 cells. A workbook that uses the whole 5,000,000-position
  budget before being refused can take minutes. S16C runs the complete Excel read in a
  disposable process and stops it after the existing 60 seconds
  (`MAX_TIMEOUT_SECONDS` in `src/archiv/ingestion/limits.py`, which now has a caller).
  The child also carries the existing 60 CPU-second, 1 GiB address-space and 128 MiB
  output-file limits. A timed-out or killed worker leaves no original, no derived data
  and no searchable content; the failure is recorded.

S16C raises the Excel extractor version from 3 to 4. That field is recorded by the
compatibility export and nothing reads it to mark derivatives stale, so existing Excel
derived data is left as it is. Do not run `archiv rebuild-derived` on a workbook this
change now refuses: it deletes the existing derived root before normalizing, so the old
derived evidence is destroyed and the rebuild then fails. Rebuild only a workbook that
still ingests.

What this does not do: it is process isolation with resource limits, not a sandbox
against hostile code. The worker inherits the application environment and installed
packages, and it adds no network calls of its own. It requires a POSIX system, so Excel
ingestion now fails with a clear limit error on Windows, which Archiv does not support.

## PowerPoint reader: gaps the S17 review found

Found by the distinguished review of S17, on decks generated in the review container.
None of these loses content that the reader before S17 read; each is a place the S17
reader still does less than a reader could.

- **Notes pages are only partly read.** Only the top-level text shapes on a notes page
  are read. A group or a table on a notes page is dropped without a record of the loss,
  and a hidden shape on a notes page is not marked `hidden`. Real notes pages rarely hold
  either, but nothing detects one. Reading notes pages with the same shape walker as
  slides would close this; that needs a queue step.
- **The declaration check exists three times.** The Word, Excel and PowerPoint readers
  each carry an almost identical copy of the code that refuses DTD and entity
  declarations. They behave the same today; a fix made to one copy could miss the
  others. Moving it into one shared module, as S17 did for chart text, would remove the
  risk.

## OpenDocument reader: what S18 added, and what remains

S18 made the OpenDocument reader recover text tables, presentation and drawing tables,
and speaker notes as structure instead of flattened paragraphs.

- **Text tables are now structured.** A `table:table` yields one segment per non-empty
  cell with `table`, `row` and `column`, plus a `NormalizedTable`. Paragraphs inside a
  table are no longer also emitted as ordinary paragraphs, and a paragraph inside a
  note body is no longer emitted separately. Paragraph numbers after either shift, and
  heading numbers shift when a heading was inside a table. A table nested inside a cell
  is refused rather than flattened; producers that nest tables now fail with a
  malformed-input error.
- **Presentation tables and notes are now read.** A `draw:frame/table:table` yields cell
  segments and a `NormalizedTable`; `presentation:notes` yields speaker-note segments
  and the page furniture is skipped by its `presentation:class`. A drawing page reuses
  the same reader, so a table there is located by `page` instead of `slide`. A table or
  group on a notes page is still dropped, and a hidden shape on a notes page is not
  marked.
- **S18A added the rest of the parity surface.** Hyperlink targets and footnote or
  endnote structure; spreadsheet hyperlink targets, merged-range state, and hidden
  sheet, row and column markers; and presentation chart content, group structure,
  hidden-slide and hidden-shape markers, and placeholder roles are recorded in the
  next section.

The OpenDocument processor version moves from 3 to 4. Existing derivatives are not
rebuilt automatically; `archiv rebuild-derived` changes the derived hash, and citations
made against the earlier derivative then fail closed. Rebuild a document only when its
new citations are wanted.

## OpenDocument reader: what S18A added, and what remains

S18A reads the link targets and structural state that S18 left out. Locator keys and
derived segments changed for text, spreadsheet, presentation and drawing documents.

- **Text link targets and notes are now structure.** The display text of a `text:a`
  stays in the paragraph or cell text, and its target becomes a separate segment with a
  `hyperlink` number. A `text:note` of class `footnote` or `endnote` is removed from the
  surrounding paragraph text, including its citation marker, and its body is read after
  the document body with a `footnote` or `endnote` prefix. A note is located by its
  stored `text:id`, or by its 1-based position among notes of that class when the id is
  absent. Tables and links inside a note body keep the note prefix. A note class other
  than `footnote` or `endnote` stays inline rather than being dropped.
- **Spreadsheet state now mirrors the Excel reader.** The anchor of a merged range
  carries `merged` with its range, and a covered cell yields no segment. Hidden sheets
  are read from a `table:display` of false on the table's style, and hidden rows or
  columns from a `table:visibility` of `collapse` or `filter`; every affected cell and
  its link target carries `hidden`. A hidden sheet marker wins over a row or column
  marker. A repeated row or column that also declares a span is refused rather than
  expanded into overlapping ranges.
- **Presentation and drawing structure is now read.** Chart text is read from the
  embedded object part named by `draw:object`: title, axis titles, and series names
  resolved from the chart's own data table. A missing, external or non-chart object is
  skipped, and a flat-XML document has no object part to read. A `draw:g` adds a
  dot-separated `grouped_shape` path to each child without consuming a page object
  number. A hidden slide or page, and a shape on a layer whose `draw:display` is `none`,
  keep their text and are marked with `hidden`. `presentation:class` becomes a
  `placeholder` role in the same vocabulary the PowerPoint reader uses where the roles
  correspond. Drawing pages reuse the reader with `page` in place of `slide`.
- **What remains.** Charts contribute their title, axis titles and series names, not the
  plotted values or category labels; a series label whose cell address cannot be
  resolved is skipped. OpenDocument comments, annotations, alternative text, SmartArt
  equivalents, embedded non-chart objects and presentation animation semantics are not
  read. Speaker notes are still read only from top-level text frames on a notes page; a
  table or group there is dropped, and a hidden shape there is not marked. Spreadsheet
  charts, pivot state and cell comments remain outside the spreadsheet reader. Issue
  #206 (formula-only spreadsheet cells and frame text order) is still separate.
  Hidden-state styles and layer sets must be declared directly in `content.xml`;
  `styles.xml`, inherited styles and animation-driven visibility are not resolved.
- **The OpenDocument processor version moves from 4 to 5.** Existing derivatives are not
  rebuilt automatically; `archiv rebuild-derived` changes the derived hash, and citations
  made against the earlier derivative then fail closed. Rebuild a document only when its
  new citations are wanted.

## The entity graph is rebuilt in full the first time it is asked for after a change

`archiv add` used to rebuild the whole entity graph after every batch. It now leaves the
graph alone and each graph command rebuilds it first, only if the documents, their derived
text or the face index have changed since it was built. The graph is never answered from an
out-of-date copy, which is what S13 requires. What was measured on a run that was meant to add
9,634 supported mixed-format files (old Word files, spreadsheets, PDFs, pictures), 1,000 at
a time. Six batches finished, about 6,600 documents, before the seventh was killed:

- **Time.** The graph rebuild took 69 s at the first 1,000 files, 123 s at 5,000 and 194 s
  at 6,000. Its time grew with the collection; its share of each batch stayed between 49 and
  67 percent (the six batches: 65, 49, 67, 59, 60 and 60 percent). The graph file grew from
  673 MB to 1.7 GB. With the graph left out of `add`, three new batches took 38 s and 125 s
  for 1,000 files each and 30 s for 634 files, and the main `add` process peaked at 280 to
  358 MB (one worker reached 1.1 GB). Re-adding a batch already stored took 280 s and peaked
  at 3.1 GB, 258 s of it re-indexing documents that were already indexed.
- **Memory, before the second change below.** The same batch step was killed by the kernel
  at 7.9 GB while adding the seventh batch. Run alone on the 6,630 documents then stored,
  under an 8 GB limit, `rebuild_graph` was killed again at 8.37 GB after 2 minutes 9
  seconds. The rebuild kept every node and every edge, with its citations, in memory until
  the end.

**The rebuild now writes as it goes.** `rebuild_graph` builds the graph in a working file in
the home's temporary folder, one document at a time. An edge that turns up again in a later
document is merged as before: the highest confidence wins, a citation is added unless that
document and place is already cited, and a confirmed edge stays confirmed. The working file
replaces the old graph in one step at the end.
- **Same graph.** The old and the new builder were run on the same collections and every node
  and edge was compared, in stored order, citations included: a generated collection (two
  files with one name, a name seen twice in one passage, photographs, a confirmed name that
  the text also mentions, an unconfirmed face cluster, an unreadable document, a document
  that fails half way; run twice, the second time writing out after every edge), 1,864 stored
  Word files (53,939 nodes, 671,836 edges) and 1,091 stored mixed office documents, from 1,112
  files (9,498 nodes, 148,884 edges). All three were identical.
- **Memory.** On the 1,864 Word files the new builder's process peaked at 167 MB (the old
  one at 1.7 GB). On the whole mixed collection, 9,061 stored documents from 9,634 supported
  files (the rest failed or were duplicates), it built 77,292 nodes and 3,873,385 edges,
  with the process peaking at 1,034 MB inside a 3 GB limit; the graph file is 3.5 GB. What
  the builder holds at once is one document's text, up to 20,000 edges waiting to be
  written, and any one edge with all of its citations (and, for a confirmed name, all the
  edges of the mention it replaces). What caused the 1,034 MB peak was not looked into; the
  largest derived document there is 198 MB on disk.
- **Time.** It is slower than the old builder, which kept everything in memory: 82 to 85 s
  against 34 to 38 s on the 1,864 Word files (about 2.4 times as long), 7 s against 5 s on
  the mixed 1,091, and 489 s (about 8 minutes) on the whole collection. The cost is mostly
  re-reading edges already written, and writing them out.
- **Not measured.** The old builder on the whole collection (it was only tried up to 6,630
  documents, where it was killed above 8 GB); a rebuild with photographs and confirmed names
  on anything larger than the generated collection.

**What is still wrong.** The first graph command after a change still reads every document
again, and on the whole 9,634 files that takes about 8 minutes with nothing shown while it
runs. It would be quicker to add only the documents that are new. A rebuild that is killed
(by the kernel, or by power loss) leaves its working file, up to the size of the graph, in
the home's temporary folder, and the integrity check reports it as an orphan; any error the
rebuild can catch removes it. While it runs, the old graph and the working file both exist: on
the whole collection that is about 7 GB of disk at once. The institutional-memory path never reads this graph, and its
design replaces the pattern matching that feeds it.

**On upgrading.** A graph built before this change has no record of what it was built from,
so the first graph command after upgrading rebuilds it in full, taking the time above.

**What this changes in S13.** S13 asked that `archiv add` leave the entity graph reflecting
every object it just ingested. It now does so on first use rather than at add time.
`tests/test_index_freshness.py::test_add_refreshes_the_image_index_and_graph` still passes
unchanged, and `tests/test_graph_lazy_rebuild.py` adds tests that the graph is not rebuilt
by `add`, is rebuilt once after a change, is not rebuilt when nothing changed, and equals
an explicit rebuild. `tests/test_graph_bounded_rebuild.py` checks the cases above and that
writing out after every few edges gives the same graph, and that a failed write stops the
rebuild, keeps the old graph and leaves no working file.

## A folder add may lose its last finished files from the ledger if the power fails during it

`archiv add` on a folder used to wait for the disk after every file's database records. That
wait was 91 percent of the 12 ms it took to save one file's records, and in a real add, with
the workers also writing, 23 to 26 ms per file. It happened one file at a time, in the one
process that cannot be spread over workers, so 1,500 Word files took 36 to 40 seconds with
the machine mostly idle. Inside `ArchivDatabase.bulk_write` the writes no longer wait for the
disk after each file, and one sync ends the block. The same 1,500 files took 4.7 to 4.9
seconds, with the same stored objects, the same rows in every table and the same search index.

**What is different.** When `add` returns, everything it wrote has been synced, as before. If
the power fails or the kernel crashes *during* an add of several files, the files finished
since SQLite last synced on its own may be missing from the ledger. It syncs by itself about
every 1,000 pages of log, and a Word file takes roughly 11 pages (measured on 60 files), so
on the order of 90 files of that kind. The ledger stays consistent, and running `add` again
finishes them, because files already stored are recognised. A killed or interrupted process
loses nothing. Adding a single file keeps the full sync, and so do the original and derived
files, which were never synced one by one.

**The choice that was made.** Keeping the one connection open but leaving every write fully
synced has no such window and cost 4.1 ms per file (against 12 ms before and 0.76 ms now).
If a lost tail is not acceptable for the ledger, `bulk_write` can keep the full sync by
removing the `synchronous = NORMAL` setting; the speed-up is then about threefold, not tenfold.

**Not tested.** An actual power cut, and systems other than the laptop it was measured on.

## A folder add holds big files back when memory is short, and the biggest ones still run mostly one at a time

`archiv add` on a folder used to start files in path order, all at once, in eight long-lived
workers. Two things went wrong on a mixed collection. Slow files near the end of the list left
most workers idle (one scanned PDF took 32 seconds while the rest waited). And a few files take
far more memory than their size suggests: one 27 MB spreadsheet took 2.9 GB, a 12 MB PDF
took 3.0 GB while a 14 MB scanned PDF took 131 MB, and a worker never gives memory back, so
eight workers sat at 4.9 GB with nothing big running. Eight big files at once needed more than
7 GB, which a memory limit then killed.

**What it does now** (`src/archiv/ingestion/scheduling.py`, used by `_add_sources`):
- The biggest files start first. For zip-based formats the size once unpacked is used.
- Files of 1 MB or more each get a forked process of their own that ends with the file, so
  their memory goes back to the system. A forked process costs about 3 ms to start (measured
  with a trivial task). Smaller files share long-lived workers. Fork is used on purpose: a
  spawned or forkserver process runs the program's main module again before it starts its
  task, which would make every program that calls the folder add in-process need a main guard.
- At most two files of 8 MB or more run at once, and nothing new starts while less than 3 GB is
  available or while the files already running could still grow into it. Each running file
  keeps a reserve until it ends (3 GB for a big file, 400 MB for a sizable one, measured). The
  figure is the machine's available memory, or the room under a memory limit if there is one
  (real memory only, not file cache). If nothing is running, one file always starts.
- A finished worker no longer sends the whole document text back to the main process; the text
  is already on disk and committing never used it. For a big spreadsheet that copy was 2.7 to
  4.3 GB.

**Measured** (one laptop, 24 threads, 8 workers; old and new runs interleaved):
- 346 mixed files (PDFs, scanned images, Word files), three runs each: 52.4, 55.1 and 53.5 s
  against 69.1, 69.2 and 71.2 s (the ranges do not overlap), with 6.2 to 6.3 cores busy against
  4.5, and real memory at 2.9 GB against 4.5 GB. The add's own report was the same every time
  (2 failed, 317 new, 27 duplicates).
- A 480-file sample that includes four 16 to 27 MB spreadsheets and several 6 to 14 MB PDFs. The
  old code with 8 workers was killed in a 7 GB limit at 7.49 GB of real memory, and with only 2
  workers it passed 7.2 GB. The new code finishes in that limit: real memory peak 4.5 GB, no
  memory-pressure event, 375 s (the same files in one process took 713 s).
- The same records come out. Against a single process on that sample: the same 418 stored
  objects, the same ingestion statuses, the same search index (389 documents, 4.2 million
  passages) and the same 35 unreadable files (33 old `.ppt`, 2 `.txt`). The text files under
  `derived/` are byte-identical except for 13 that are content stored under more than one name
  in the sample: the file records one of the names, and which one was already a race (see the
  comment in `commit_candidate`). The ledger records every name.

**What is still wrong.**
- It is cautious. In the 480-file run the add held files back for 216 of about 250 seconds and
  used 2.2 cores. Size cannot tell a 14 MB scanned PDF (slow, 131 MB) from a
  27 MB spreadsheet (fast, 2.9 GB), so both wait behind the same limit and the slow one can end
  up last.
- A worker that read a text-heavy PDF used to reach 3 GB: `pdfplumber`, which `normalize_pdf` uses
  for words, lines and tables, kept every character and layout object of every page for as long
  as the document was open. For a 12 MB PDF (42,948 line segments) `normalize()` peaked at 2,951 MB.
  Pages are now closed once read: the same file peaks at 243 MB, the largest peak in a 100-PDF
  sample fell from 2,951 MB to 289 MB, and the normalized output is byte-identical for all 100.
  Time: 152 s to 142 s for the 100, one run each and not interleaved, so no speed-up is claimed.
  The reserve the scheduler keeps for a big file (3 GB) was set by this PDF and by a 27 MB
  spreadsheet (2.9 GB); spreadsheets still need it, and it is not changed here. (An earlier version of this entry blamed the PDF reader `pypdf`; that was a guess.)
  Reading 100 sample PDFs' text took 49.7 s with `pypdf` and 6.0 s with `pypdfium2`; see the Arabic
  entry below before switching readers.
- A spreadsheet is stored as one passage per cell, so one 27 MB file becomes 1.18 million
  passages, and indexing them happens in the one process that cannot be spread over workers.
  Loading those passages into the search index took 28.0 s in a separate benchmark and takes
  13.0 s with batched inserts and a 64 MB page cache. For the 480-file sample the search-index
  step went from 121.4 s to 83.9 s when the index is built from scratch, and from 88.1 s to
  59.4 s for the second half added to a home (one run each, not interleaved), with an identical
  index. The storage of one passage per cell is not changed.
- Memory is read from `/proc` and the cgroup files, so on a system without them nothing is held
  back. Only Linux was tried. Workers are forked, which Python 3.12 reports as deprecated when
  the parent already has threads; the older long-lived pool did the same.

## `archiv status` counts partly searchable files differently from `archiv add`

`archiv add` counts and names a file as partly searchable when a processing step was skipped,
failed or stopped part-way in a way that left text unsearchable: a picture's text, PDF pages
with no text layer, a recording's speech, or a locked archive's contents. `archiv status`
still counts any file with any skipped step, and only skipped ones. So a PDF with text on
every page, or a copy of a file already added, appears there as "partially searchable"
although it is fully searchable; and a picture whose text reading failed does not appear there
at all.

`status` reads its count from the database, and telling the two apart needs each file's
picture-reading record and, for a PDF read before Tesseract was installed, its text. Doing
that on every `status` run would be slow on a large library. The fix is to store whether text
was lost when the file is added. This is tracker item 10 in
`docs/field-notes-2026-08-28-real-world-corpus-third-run.md`;
`tests/test_user_cli.py::test_add_does_not_flag_a_native_text_pdf_as_degraded` pins the
remaining `status` count so the gap stays visible.

## Arabic-script text in PDFs was stored mirror-spelled (repaired; older libraries need a rebuild)

**What was wrong.** With the optional `pdf` add-on, every Urdu, Arabic, Persian or Hebrew word
from a PDF was stored with its letters backwards, often as display shapes (Unicode U+FB50 to
U+FEFF) that no keyboard types. Typed words found nothing. On a seeded sample of 100 PDFs from
the test collection, 75 of the 96 with text were Arabic-script, and the stored words agreed with
two independent readers' only 0.02 to 0.03. On one of them, 40 typed words found 0 documents.

**What happens now.** `src/archiv/ingestion/pdf_rtl.py` puts the letters of such pages in reading
order from their positions, replaces display shapes by ordinary letters, and reads the right
column first. Where a PDF attaches the real text to its shapes, as Chrome and LibreOffice do, that
text is used; Nastaliq Urdu cannot be read without it. Table cells get the same treatment. Page
numbers, boxes and originals are as before. The owner accepted on 31 December 2026 that the stored
text, and so the citations to it, change.

**Measured** with the add-on, on 36 PDFs in Urdu, Arabic, Persian and Hebrew made for this with
Chrome, LibreOffice and ReportLab in four typefaces, against the text they were made from (vowel
marks and spelling variants of one letter not counted as errors): 0.95 or more of the words are
right in 35 of them, and the last uses a typeface without some Urdu letters. Before, 0.04 to 0.12
were right. Of the 1,136 PDFs in Mozilla's public pdf.js test collection, 17 hold right-to-left
text and changed. The owner's own collection, which the first figures come from, was not available
here, so **the repair has not been measured on it**.

**What you need to do.**
- PDFs already in a library keep their old text. Run `archiv add --rebuild-derived` on their
  folder again. For a single document, run `archiv rebuild-derived` with its identifier and then
  `archiv rebuild-search-index`; without the second step it still cannot be found. Citations
  saved from the old text of such a PDF then no longer validate, and have to be made again.
- The Fedora installer includes the `pdf` add-on since 31 December 2026. A copy installed before
  that, or with a plain `pip install`, does not have it: run the installer again, or install
  `archiv-core[pdf]`. Without it, `pypdf` reads the page:
  display shapes are now replaced there too, but words can be split, joined or misplaced, and
  numbers moved. On the same files 0.00 to 0.89 of the words were right, worst for Nastaliq.

**What is still not right.**
- A Nastaliq PDF without the real text attached gives gaps (`�`), because its shapes do not say
  which letter they are. The same goes for any font that does not name its letters.
- Some programs name a letter's look-alike: `ی` (Persian) for `ي` (Arabic), or `ھ` for `ه`. The
  stored word then has that letter, and a search for the other spelling does not find it.
- The invisible joiner in Persian words such as `کتاب‌ها` is not drawn, so a blank is stored.
- A number with hyphens or a plus sign (a date, a phone number, a range) is stored the way the
  page shows it. In right-to-left text some programs print `12-05-2024` as `2024-05-12`; that is
  then what is stored. Numbers with only blanks between them are read from right to left, and a
  sign such as `%` or `$` can end up on the other side of its number. A minus sign printed after
  a number (`45000-`) is stored in front of it.
- A line with both English and right-to-left words has no certain order. Archiv goes by the
  page, the majority of the words and a leading label such as `Owner:`, and can be wrong.
- Rows of long labels and long values without lines around them can look like two columns, so
  all the labels are read first and then all the values. Short labels and amounts stay together.
- A vowel mark placed exactly between two letters may be given to the wrong one of them.
- Slanted or sideways right-to-left text is still stored backwards.

## The `pdf` add-on read many ordinary pages worse than no add-on (fixed)

Found on 31 December 2026, before the installer included the add-on. Copies that had the add-on
before then have PDFs stored this way until the rebuild described above.

**What was wrong**
- An ordinary one-column page was often cut in half: the left halves of its lines were stored
  first, then the right halves. A page counted as two columns unless one single long word covered
  its middle.
- Rows of labels and amounts were taken for two columns, so `Security deposit` and its `90,000`
  were stored apart. `archiv ask` could then be given the amount of another row.
- In small or tightly set print, the words of a line were joined into one, which no search finds.
- One page that the add-on could not read made `archiv add` refuse the whole file.

**What happens now**
- Two columns are lines that all leave the same gap near the middle of the page, with running
  text on both sides. A line across that gap, or a label with its amount, stays whole.
- The gap that separates two words depends on the size of the letters.
- A page is stored line by line only if at least 95% of the words that `pypdf` finds on it are
  there. If not, or if the add-on fails on it, it is stored whole, as without the add-on. The
  stored document lists such pages under `pages_read_without_layout`.

**Measured** on Mozilla's public pdf.js collection, against Poppler's `pdftotext`. Counted were the
pages on which it gives 30 or more different three-word runs, and copies of one paper were
counted once: 121 files. Averaged by page and then by file, 0.72 of its
three-word runs are found with the add-on and 0.70 without; of its words, 0.87 with and without.
On the runs, 14 files are better by more than 0.05, 8 worse by more than 0.05, and 99 in between.
Every file of the 1,136 that is read without the add-on is read with it.

**What is still not right**
- A row with a label and its amount is known by a short label and an amount that is mostly digits,
  beside another such row or with a very short label. Directly below two columns of text, with no
  full-width line between, a single row with a longer label, or a value in words, can still be
  stored apart. In two columns of text, a paragraph whose short last line is mostly digits can still be
  joined to the line beside it.
- A form with long labels and long answers, without lines around them, can be read as two columns:
  all the labels first and then all the answers, so an answer is stored apart from its label. Two
  such rows are enough when they are at least half of the rows that stand together, and eight are
  enough however many short rows stand with them. Short answers in words among them are then
  stored apart too. Check an answer from such a form against the PDF.
- The 95% check trusts `pypdf`. Where `pypdf` itself reads a page badly, the page is stored whole
  although line by line would be better. A heading with spaced-out letters can have the same effect;
  its page is then cited as a whole.
- In a book's index, short lines of two columns can be stored as one line. Beside a chart or a
  figure, so can full lines, when the column with the figure has fewer than eight full lines of
  text and more short ones than that.
- Line numbers printed in the margin are stored as part of the line.
- Print made bold by drawing it twice gives doubled letters on a page with right-to-left text.
- Reading takes longer: a book of 352 pages took 19 seconds instead of 2.

## A phrase over the end of a line was not found (fixed)

Text files, and PDFs read with the `pdf` add-on, are stored line by line, so that a citation
points to a line. `archiv find` looked inside one line at a time, so a phrase that ran over the
end of a line was not found. On a made-up one-page lease read this way, 81 of its 106 six-word
phrases were found; now all are. Each line that holds a part of the phrase is listed as a match of
its own, with its own citation. The desktop window, `archiv search` and the MCP search tool do the
same. `archiv ask` and reports do not: they search inside one line at a time. `ask` also sends the
model the lines around a match.

- A word split by a hyphen at the end of a line is still not found as one word, and a phrase is not
  found across a line that has no words, such as `-----`.
- In a library of a million lines, a search for two of the commonest words, such as `of the`,
  took 2.7 seconds; for rarer words the extra time was too short to notice.

## Words printed across the middle of a PDF page were dropped (fixed)

With the `pdf` add-on, a page whose text stands on both sides of the middle, with no long word
across it, is read as two columns. A short word printed over the middle was in neither column and
was left out, in any language, without a word about it. It now goes to the side that holds its
centre. In Mozilla's pdf.js test collection of 1,136 PDFs this brings back 989 words in 86 of
them; no word was lost, 1,005 are unchanged, 17 are the right-to-left files above, and 28 cannot be
read by the old or the new version. PDFs already added need the
same rebuild as above to get their missing words.

## Typer 0.29 broke the desktop window's command forms (fixed)

Typer 0.29.0 (released 9 November 2026) changed how a command describes its options, so the
desktop window's console showed plain text boxes where file pickers and drop-downs belong.
Archiv held Typer below 0.29 until `src/archiv/ui/console_schema.py` could read both forms
([#294](https://github.com/Nan0pk/Archiv/pull/294)). It now allows `typer>=0.12,<0.31`.

## Memory: building without a model over a collection that was read by a model

- `archiv memory build` (no `--model-label`) replaces the names and connections of every
  document it covers, but it does not clear the table of forms a model confirmed to be the
  same thing. If a collection was first built with `--model-label`, those confirmations stay
  in force and keep joining those names wherever the new build finds them again. The plain
  build now says how many such confirmations are still in force. Start a fresh home (or delete
  `indexes/memory.sqlite3`) when switching between the two builds. Deleting that file also
  deletes every model answer stored in it, so a later build with a model pays for them again.

## Memory: a question on a very large collection took 7 to 15 seconds before the model (measured on `6747d2b`)

- On the largest collection measured (126,382 passages, 146,018 things, 4.9 million
  connections) answering a question took 7.4 to 14.7 seconds and 1.1 to 1.6 GB on four
  questions before the report step's model time is added. Measured on `6747d2b` with the walk
  going one step out from the starting names, which is the default since 2026-11-17; how that
  time splits between loading and the walk was measured only for two steps. Every question
  loads all passages into memory.
- Two steps out (the earlier default, still available to code that calls `walk(hops=2)`)
  took 20 to 22 seconds and 3.4 GB on the same collection, most of it the walk reading the
  connections. On the measuring kit's question sets, replayed against a memory built from
  spaCy names (not the repeated-phrase graph `archiv memory build` makes by default), one step
  handed the same exact-word and other-form passages as two, no question lower. The rest of
  the places moved in opposite directions on the two sets: passages reached only through the
  web or by meaning 192.5 to 165 on the heavy set but 352 to 371 on the light set, and
  passages holding only one word of a name 205 to 227.5 and 67 to 58.5. Whether reports read worse with one step was not judged: a blind comparison pack
  was prepared and the owner chose the faster default without it. In that pack's 20 reports
  (10 questions each way) sentences without a citation numbered 5 with one step and 2 with
  two.
- The passages are kept in a file next to the search index (`search.passages-40.json`). It is
  rewritten when the index file changes and is safe to delete. It holds a full copy of the
  passages' text outside the index, so deleting it is part of removing a collection from disk.
  No command removes a single document's text from the index today, so nothing else needs to
  remove it.

## Memory: vectors made before the weights hash was recorded

- Vectors are now saved with a SHA-256 of the embedding model's `.onnx` files, and vectors made
  by the same model name but different weight files are not reused (they are made again).
- Vectors saved earlier carry no hash and are still accepted by name alone, as before. A hash is
  recorded only when the vectors are made from scratch: adding documents to a collection whose
  vectors have no hash keeps reusing those rows and leaves the file unhashed, because the old rows
  were not checked. To stamp an existing collection, delete `indexes/memory-passages.npy` and
  `indexes/memory-passages.ids.json` and run `archiv memory build` again.
- If the vectors on disk were made by different weights, `archiv memory ask` does not use them.
  It now says so in a note under the answer (and under `notes` with `--json`); answers then rely
  on text search and names only until `archiv memory build` is run again.
- The hash covers the `.onnx` files only, not the tokenizer files next to them.

## Memory: what a question says when it had less to work with, and what it still cannot tell

- `archiv memory ask` adds a note under the answer (`notes` with `--json`) when the memory was
  never built, when documents were added or changed after the last build, when there are no
  meaning vectors or they could not be used, when some passages have no vector, when the model's
  first answer could not be read, and when the model returned no report. `archiv memory probe`
  writes the same notes into each probe file.
- Text added after the last build can be left out of an answer even when it holds the exact
  words asked for. When meaning vectors are in use, exact matches are ordered by how close their
  vector is to the question, a passage with no vector is placed last, and only the first of
  them fit. The note says the answer may be missing something; it does not say what.
- Answers are stored under the model name (`--model-label` or `ARCHIV_MODEL_LABEL`). If the
  command is changed and the name is not, answers from the earlier model are reused.
- A memory built before this was added carries no record of what it covered. A question then
  says that it cannot be checked, once per question, until `archiv memory build` is run again.
- The record is of which passages existed at build time. It does not notice a memory database
  that was edited by hand or copied in from another collection with the same passages.
- A model command that fails (it cannot be started, exits with an error, or takes longer than
  15 minutes) now ends the command with one sentence and exit code 1. During
  `archiv memory build --model-label`, the documents finished before the failure are kept and
  the next run carries on from them, as before.

## Damaged old `.ppt` files are read through LibreOffice, and that reading is LibreOffice's

- Our own `.ppt` reader refuses a file when a record claims to be longer than the record
  that contains it. In a 480-file sample of a private collection that was 33 of its 53 `.ppt`
  files.
  From 0.1.0a7 such a file is converted to `.pptx` by LibreOffice inside bubblewrap (no
  network, read-only system, private throwaway home and profile; 60 CPU seconds, 4 GiB of
  address space, 180 seconds) and read by the `.pptx` reader. Every segment carries
  `origin: libreoffice_conversion`. Any other refusal (encryption, a truncated header, a
  broken container) is unchanged, and without both LibreOffice (with its presentation
  component, `libreoffice-impress` on Fedora) and `bwrap` the file stays refused.
- Checked on those 33 files: all 33 converted and read, at most 10.4 seconds and 971 MB
  resident each. Independently of LibreOffice, the text records each file holds were found
  by their byte pattern (without trusting the damaged record lengths); leaving out the twelve
  words of PowerPoint's own template placeholders, at least 98.4% of each file's words (median
  100%) appear in Archiv's reading. One file held only placeholder text. This shows the text
  is there, not that its order, slide numbers or shape numbers match the original deck.
- Slide and shape numbers come from the converted file, so they may differ from the numbers
  our own reader would give an undamaged copy of the same deck.

## The OCR sandbox could see the user's session and files (fixed in 0.1.0a7)

- `src/archiv/ingestion/visual_ocr.py` ran Tesseract and the PDF renderer inside bubblewrap
  with no network, but with the whole system visible read-only and the parent's environment.
  Checked on 2026-11-18: from inside, a process could connect to the user's session bus
  (`/run/user/<uid>/bus`) and the service manager's socket, and read files under `/home` and
  `/mnt`, so a program that took over the OCR tool through a hostile image could have asked
  the user's session to start something outside the sandbox.
- Both external tools now share `src/archiv/ingestion/sandbox.py`: `/run`, `/home`, `/mnt`,
  `/media`, `/tmp` and `/var/tmp` are hidden, IPC, process list and host name are not
  shared, and the environment holds only `PATH`, the locale, `TESSDATA_PREFIX`,
  `OMP_THREAD_LIMIT` and a private `HOME`. Inputs and the work folder are bound back in, and a
  `TESSDATA_PREFIX` folder is exposed read-only. With the archive
  under `/home`, every derived file was identical before and after
  (`tests/test_sandbox_hides_session.py` checks the hiding). `ARCHIV_OCR_SANDBOX=off` still
  runs the tools without a sandbox and with the full environment, as before.
- Exercised: OCR of four photographs and four PNG images, a text-less PDF generated at test
  time (rendered by `pdftoppm`, then OCR), and a two-frame TIFF generated at test time; each
  derived `document.json` and every other derived file was identical to the old code's, and
  no extra files appeared. Two further PDFs had native text and did not reach OCR. The
  sandbox tests skip in CI (no working bubblewrap there) and ran only on a Fedora machine.
- SVG files were rendered by `resvg` with no sandbox at all, both for OCR and for the
  thumbnail. Both renders now go through the same sandboxed runner. Checked only by
  `tests/test_sandbox_hides_session.py` (a stand-in records that both calls go through the
  runner with the original's folder bound in and the output inside the work folder): `resvg`
  was not installed on the machine used, so a real SVG render inside the sandbox was not run.
- Hiding `/home`, `/mnt` and `/media` (since #289) also hid tools installed there, such as a
  `resvg` from `cargo install` or a user-local Tesseract: they could not start inside the
  sandbox, so OCR or SVG rendering failed quietly and the file was stored without text. The
  tool's own folder is now bound back in read-only (`executable_binds` in `sandbox.py`;
  `tests/test_sandbox_hides_session.py`). A tool whose libraries or data also live under a
  hidden folder can still fail; install Tesseract, Poppler, LibreOffice and `resvg` from
  Fedora packages. In 0.1.0a7 (released before this fix) every tool under those folders
  fails.

## Questions for the local model went to a web proxy when one was set (fixed after 0.1.0a7)

- With `http_proxy` set, `archiv ask`, `archiv report`, `archiv model test` and
  `archiv model calibrate` sent their request to that proxy instead of straight to the model
  on this computer. The proxy received the question, the file names and the passages. If it
  answered, Archiv showed that answer as coming from "a model running on this machine". The
  search for local models in `archiv setup` and the desktop app went through the proxy too.
- It did not happen when `no_proxy` listed `127.0.0.1` (or whichever address the model was
  configured with) exactly. Writing it as `127.0.0.0/8` did not help: Python does not read
  address ranges there.
- Archiv now opens the address directly: proxy settings are ignored, and a redirect from the
  local server is refused. Checked with a stand-in proxy and a stand-in model on one machine,
  before and after (`tests/test_local_model_is_direct.py`). The hosted model of an
  [evaluation archive](../README.md#testing-with-an-online-model) still uses the proxy settings, as
  reaching the internet may need them.
- **On 0.1.0a7 or earlier**, if your computer uses a web proxy, add `127.0.0.1` to `no_proxy`
  before using any command that asks a model.

## Plain text that is not UTF-8 is refused

- A `.txt` or `.md` file must decode as UTF-8; anything else is refused, as before. In a
  480-file sample of a private collection that was 2 text files.
- Reading such files with an automatically detected encoding was considered (decision 13) and
  declined on measurement. The detector tried was `charset-normalizer` 3.5.2. It was given
  220 generated texts: one sentence-sized source text for each of 11 language and code-page
  pairs (French, German and Spanish in cp1252; Polish and Czech in cp1250; Russian in cp1251
  and KOI8-R; Arabic cp1256; Greek cp1253; Turkish cp1254; Hebrew cp1255), cut to 6, 12, 25,
  60 and 150 words, four random cuts each (seed 20261117).
  - Taking its best guess: 165 decoded correctly and 55 decoded to the wrong text, with no
    refusal. French and Spanish in cp1252 were read as cp1250 in 14 and 13 of 20 cases,
    which silently changes accented letters.
  - Accepting only when every candidate it reports gives the same text: 23 right, 3 wrong,
    194 refused. Accepting when the candidates close to the best agree: 47 right, 6 wrong,
    167 refused.
  - Its own scores do not separate right from wrong guesses: every right guess and at least
    three quarters of the wrong ones had a "chaos" score of 0, and "coherence" medians were
    0.58 (right) and 0.55 (wrong).
  - The two refused files in the private sample were reported as cp1250, the code page the
    detector most often confuses with cp1252.
- Wrong text in the index is worse than a refusal: it cannot be found by its real words and
  nothing says it is wrong. A way for the user to name the encoding of a file was not built.

## Status shows 0 documents on an archive made by an older version, until something writes to it

- `archiv status` never changes the archive, so on an archive created by 0.1.0a6 it does not
  bring the database up to date first. Until the first `archiv add` (or another command that
  writes), it reports `Documents: 0` and `Warning: metadata database: no such table:
  ingestion_failures`, although `find` already works. Checked on 2026-11-18 with an archive
  made by the 0.1.0a6 commit (`ff206b5`): after one `archiv add` the counts were right and
  old and new documents were both found.

## An archive folder copied or moved by hand cannot be searched

- The search index records each document's absolute path. A copy of an archive folder at a
  new path finds nothing from its old documents: every citation fails with "normalized path
  is not canonical for the object", and adding new files does not repair it. Moving an
  archive works through `archiv backup` and `archiv restore` into the new folder, which
  rewrites the recorded paths and rebuilds the index (checked on 2026-11-18).

## Adding the same ZIP, tar or PDF again does not repeat what was left out of it

- A container that was already added is not opened again, so the second `archiv add` reports
  it as a duplicate and does not name the files left out the first time. `archiv add
  --rebuild-derived` opens it again and names them.

## Word files and scanned PDFs already in a library keep what was left out of them

Fixed for files added after the change of 1 January 2027, but not for those already in a library:

- Word text inside text-direction marks (`w:dir`, `w:bdo`) and smart tags (`w:smartTag`, written
  by older Word versions) was left out without a message
  ([#333](https://github.com/Nan0pk/Archiv/issues/333)).
- No scanned page was read in a PDF of more than 250 pages, even when only one page was scanned.
  The limit of 250 now counts only the scanned pages. In a PDF with more of those, the first 250
  are read and `archiv add` says how many were not
  ([#332](https://github.com/Nan0pk/Archiv/issues/332)). Reading that many takes time: about
  eight minutes for 250 scanned pages in one test.
- `archiv status` counted a PDF with text on every page as a failed queue job
  ([#335](https://github.com/Nan0pk/Archiv/issues/335)).

Run `archiv add --rebuild-derived` on the folder again to repair them. Citations saved from a file
whose stored text changes then no longer validate, and have to be made again.

Pictures inside Word files are still not read. `archiv add` now names such a file as only partly
searchable and says how many pictures it has, without knowing whether they hold any text
([#334](https://github.com/Nan0pk/Archiv/issues/334)).

## Which passages are chosen for a question can still be wrong

- Words in a few short neighbouring paragraphs count as standing together, even when the
  paragraphs are about different things. Files like that can push out the one file with the
  answer when it holds fewer of the words.
- A row of a CSV file is one line of text among others, not a table row, and can lose to
  sentences that hold the same words.
- Questions of very common words take longer and need more memory than before 1 January 2027: on
  200,000 generated passages, 3.2 s against 1.7 s for eight such words, 1.1 s against 0.45 s for
  one such word with two rarer ones, and 340 MB against 139 MB at most.
