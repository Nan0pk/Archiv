# Real-work field-trial methodology

## Purpose

The field trial measures Archiv's real retrieval, grounding, citation validation, reporting, privacy, source integrity, and bounded source-location behavior against a frozen machine-readable benchmark. Models propose answers; deterministic validators decide whether retrieval, citations, completeness, honesty, report structure, privacy, and source integrity succeeded.

## Public benchmark

Run:

```bash
python scripts/run_field_trial.py \
  --public \
  --output field-trial-artifacts
```

The harness deterministically generates the committed synthetic corpus, ingests it into an isolated Archiv home, starts a deterministic OpenAI-compatible loopback fixture, runs all 22 benchmark questions, generates one deterministic public DOCX report, verifies source hashes, and writes sanitized JSON and Markdown results.

The fake model isolates retrieval and validation behavior. It is not evidence of real-model quality.

### What the 22 questions cannot show

Read "all documents found" with care. The corpus has only 12 documents and up to 8 are taken, so picking at random already finds many of them. The questions also use words that the retrieval code lists by hand. So the harness also records, for each question, how many of its needed facts are in the text of the passages that would be sent to the model: "Needed facts present in the text sent to the model: X of Y". A fact counts only when all its terms are there, ignoring case. This is a plain text match: it does not show that a model would read the fact correctly, and a short term can match by accident.

### Everyday documents

The same command then runs a second set, `benchmarks/field_trial/everyday.json`: about 40 invented documents that a private person or small office might keep, many of them near-misses, and 24 questions in everyday wording. No model is used. It reports:

- questions for which every needed document was picked, next to the average for picking the same number of documents at random (worked out exactly);
- needed facts present in the text sent to the model.

Measured on 31 December 2026, before and after each match was sent with what surrounds it:

| | Before | After | Documents picked at random |
|---|---|---|---|
| Everyday set: questions with every needed document picked | 19 of 21 | 19 of 21 | 2.2 of 21 on average |
| Everyday set: needed facts in the text sent | 7 of 23 | 20 of 23 | not measured |
| First set: needed facts in the text sent | 22 of 37 | 36 of 37 | not measured |

The two questions whose document was not picked ask about a "dentist" and a "water supply",
while the documents use other words. Search is literal: it finds the words that are there.

No minimum score is required. The set is small and was written by an AI agent that had read the retrieval code, so it is not an independent test. Its three unanswerable questions count in neither figure: nothing here measures whether Archiv says "I don't know".

### Retrieval, citation, and answer evidence

For every question the harness records the retrieval strategy version, bounded query variants, candidate and selected passage counts, expected-source recall, duplicate contamination, citation structure, deterministic required-fact coverage, missing-evidence honesty, contradiction acknowledgement, and unsupported claims.

On the first set, at evidence limit 8, all 22 questions must retrieve every required source. All citation packages must be structurally valid, no fabricated identifier may appear, deterministic completeness and honesty checks must pass, and original hashes must remain unchanged.

### Bounded source-location evidence

After the benchmark, a separate public-safe probe:

1. creates one disposable text fixture;
2. ingests and finds its marker through the installed `archiv` command;
3. writes the resulting citation only inside the disposable directory;
4. resolves that citation through `archiv source`;
5. requires citation revalidation, original-hash revalidation, and read-only output;
6. discards the returned local path and all source metadata;
7. records only validation booleans in public results;
8. reruns the artifact privacy scan before workflow success.

The source-navigation defect is removed only when this probe succeeds.

## Private local mode

Private processing is disabled unless the operator explicitly passes `--local-only`. Detailed private evidence stays under the ignored local trial tree. The shareable summary excludes paths, filenames, questions, excerpts, derived queries, prompts, raw model output, source names, locators, source identifiers, and segment identifiers.

A real model is used only when both an explicit loopback endpoint and model name are supplied. The harness does not autodetect, download, or silently select a provider.

## Scoring a private run

`scripts/score_trial.py` turns a private run that used a model into a spreadsheet a person
scores (`sheet`), then into a result that is safe to share (`record`): counts, shares and a
verdict, with no question, answer, file name or path. It is the tool for the real-model trial
in [`plan/steps/S18B.md`](plan/steps/S18B.md), which says how to run it and what counts as a
pass.

## Report inspection

The `Field trial` workflow renders the public report and uploads the DOCX, PDF, and page images. Structural validation remains independent of visual inspection. A release report is not accepted until the rendered pages are inspected for blank pages, clipping, overflow, unreadable tables, misplaced appendices, and leaked private data.

## Interpreting defects

Failures are classified in plain language: extraction, indexing, query construction, ranking, evidence limit, stale-version confusion, duplicate contamination, contradiction handling, model synthesis, unsupported claim, citation validation, rendering, source navigation, command friction, and latency/resource problems.

A new milestone is created only after measured results identify a remaining defect. A passing benchmark does not justify unrelated vectors, collections, synchronization, GUI work, provider expansion, or format support.
