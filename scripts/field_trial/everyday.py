"""Everyday documents: did retrieval pick them, and does the sent text hold the facts?

No model is involved. The yardstick is what picking the same number of documents
at random would score, worked out exactly rather than sampled.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from math import comb
from pathlib import Path
from typing import cast

from archiv.search import retrieve_evidence
from field_trial.common import load_benchmark
from field_trial.fixtures import generate_public_corpus, source_maps
from field_trial.scoring import count_needed_facts, run_command, sent_texts

EVERYDAY_BENCHMARK = Path(__file__).resolve().parents[2] / "benchmarks/field_trial/everyday.json"


def random_pick_chance(corpus_size: int, needed: int, picked: int) -> float:
    """Chance that `picked` documents taken at random include all `needed` ones."""

    if needed > picked:
        return 0.0
    return comb(corpus_size - needed, picked - needed) / comb(corpus_size, picked)


def run_everyday_trial(command: Sequence[str], workspace: Path) -> dict[str, object]:
    benchmark = load_benchmark(EVERYDAY_BENCHMARK)
    corpus = workspace / "everyday-corpus"
    home = workspace / "everyday-home"
    manifest = generate_public_corpus(benchmark, corpus)
    add = run_command([*command, "add", str(corpus), "--home", str(home), "--json"])
    if add["returncode"] != 0:
        raise RuntimeError(f"everyday indexing failed: {add['stderr']}")
    _, by_filename = source_maps(benchmark)
    limit = int(cast(int, benchmark["evidence_limit"]))
    questions: list[dict[str, object]] = []
    needing = all_picked = present_total = fact_total = 0
    chance_total = 0.0
    for question in cast(Sequence[Mapping[str, object]], benchmark["questions"]):
        package = retrieve_evidence(str(question["question"]), home=home, evidence_limit=limit)
        results = package.results
        picked = sorted({by_filename[item.citation.source_name] for item in results})
        needed = set(cast(Sequence[str], question["expected_sources"]))
        present, total = count_needed_facts(question, sent_texts(package))
        if needed:
            needing += 1
            all_picked += needed <= set(picked)
            chance_total += random_pick_chance(len(manifest), len(needed), len(picked))
        present_total += present
        fact_total += total
        questions.append(
            {
                "question_id": question["id"],
                "kind": question["kind"],
                "picked_documents": picked,
                "every_needed_document_picked": needed <= set(picked) if needed else None,
                "needed_facts_present": present,
                "needed_fact_count": total,
            }
        )
    return {
        "benchmark_id": benchmark["benchmark_id"],
        "corpus_document_count": len(manifest),
        "question_count": len(questions),
        "evidence_limit": limit,
        "questions_needing_documents": needing,
        "questions_with_every_needed_document": all_picked,
        "random_pick_questions_with_every_needed_document": round(chance_total, 2),
        "needed_facts_present": present_total,
        "needed_fact_count": fact_total,
        "questions": questions,
    }
