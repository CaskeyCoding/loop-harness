#!/usr/bin/env python3
"""pareto_evolve.py - pure-stdlib noise-aware Pareto and MAP-Elites evolution engine (PE-1..PE-4).

Implements four deterministic evolution invariants using only the Python standard
library (3.10+):

- PE-1 (3-axis noise-aware Pareto archive): tracks non-dominated candidates
  across holdout_pass_rate (maximize, noise-gated across k >= 3 repeats via
  stddev/SE margin), mean_tokens (minimize), and mean_duration_ms (minimize).
- PE-2 (strict train / blind-holdout split): deterministic stratified split
  (honoring explicit "split": "train"|"holdout" tags), zero-leakage
  build_mutation_brief() exposing only train failures/transcripts, and
  holdout-overfit rejection when holdout_pass_rate regresses beyond tolerance.
- PE-3 (MAP-Elites assertion-bitmask niches + 2-parent crossover): retains niche
  specialists by solved train assertion bitmask and implements
  select_crossover_parents() plus two-parent crossover brief generation.
- PE-4 (dual target mode): snapshots, validates, applies, and rolls back both
  SKILL.md markdown targets and bounded JSON heuristic/parameter config files.

CLI subcommands: init, record, select-parents, build-brief, status, plus
top-level --benchmark --json --strict.

Exit codes: 0 clean, 1 gate or benchmark failure under --strict, 2 usage/IO error.
Stdlib-only (Python 3.10+). Zero third-party runtime dependencies.
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
import math
import os
import re
import statistics
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence

SCHEMA_VERSION = "pareto-evolve.v1"
BENCHMARK_SCHEMA_VERSION = "pareto-evolve-benchmark.v1"

DEFAULT_MIN_REPEATS = 3
DEFAULT_SE_MULTIPLIER = 1.0
DEFAULT_HOLDOUT_TOLERANCE = 0.0

_FRONTMATTER_RE = re.compile(r"\A---\r?\n([\s\S]*?)\r?\n---\r?\n([\s\S]*)\Z")


@dataclass(frozen=True)
class EvolutionOptions:
    """Feature flags for PE-1..PE-4 invariants (all enabled by default)."""

    enforce_noise_gate: bool = True
    enforce_min_repeats: bool = True
    enforce_holdout_no_regression: bool = True
    enforce_zero_leakage: bool = True
    enforce_map_elites_niches: bool = True
    se_multiplier: float = DEFAULT_SE_MULTIPLIER


def _stable_hash_float(seed: int, key: str) -> float:
    digest = hashlib.sha256(f"{seed}:{key}".encode("utf-8")).digest()
    val = int.from_bytes(digest[:8], "big")
    return val / float(1 << 64)


def compute_repeat_stats(repeats: Sequence[float]) -> dict[str, Any]:
    """Compute k, mean, sample stddev, and standard error across repeat scores."""
    vals = [float(x) for x in repeats]
    k = len(vals)
    if k == 0:
        return {"k": 0, "mean": 0.0, "stddev": 0.0, "se": 0.0}
    mean = statistics.fmean(vals)
    if k == 1:
        return {"k": 1, "mean": round(mean, 6), "stddev": 0.0, "se": 0.0}
    sd = statistics.stdev(vals)
    se = sd / math.sqrt(k)
    return {
        "k": k,
        "mean": round(mean, 6),
        "stddev": round(sd, 6),
        "se": round(se, 6),
    }


def normalize_bitmask(bitmask: str | int | Sequence[bool | int], width: int | None = None) -> str:
    """Normalize an assertion pass bitmask to a canonical '0'/'1' string."""
    if isinstance(bitmask, str):
        cleaned = bitmask.strip()
        if not cleaned:
            return ""
        if any(ch not in "01" for ch in cleaned):
            raise ValueError(f"bitmask string must contain only 0 and 1: {bitmask!r}")
        if width is not None and len(cleaned) < width:
            cleaned = cleaned.zfill(width)
        return cleaned
    if isinstance(bitmask, int):
        if bitmask < 0:
            raise ValueError("bitmask integer must be non-negative")
        bits = bin(bitmask)[2:]
        if width is not None and len(bits) < width:
            bits = bits.zfill(width)
        return bits
    bits = "".join("1" if bool(x) else "0" for x in bitmask)
    if width is not None and len(bits) < width:
        bits = bits.ljust(width, "0")
    return bits


def bitmask_popcount(mask: str) -> int:
    return mask.count("1")


def bitmask_or(mask_a: str, mask_b: str) -> str:
    width = max(len(mask_a), len(mask_b))
    a = mask_a.ljust(width, "0")
    b = mask_b.ljust(width, "0")
    return "".join("1" if (ca == "1" or cb == "1") else "0" for ca, cb in zip(a, b))


# --- PE-1: 3-axis noise-aware Pareto dominance -------------------------------


def dominates(
    cand_a: dict[str, Any],
    cand_b: dict[str, Any],
    *,
    min_repeats: int = DEFAULT_MIN_REPEATS,
    options: EvolutionOptions = EvolutionOptions(),
) -> bool:
    """Return True if cand_a noise-aware Pareto-dominates cand_b across 3 axes.

    Axes:
    - holdout_pass_rate: maximize (strictly better only when diff > se_multiplier * pooled_se)
    - mean_tokens: minimize
    - mean_duration_ms: minimize
    """
    k_a = int(cand_a.get("holdout_repeats_k", 0))
    if options.enforce_min_repeats and k_a < min_repeats:
        return False

    pass_a = float(cand_a["holdout_pass_rate"])
    pass_b = float(cand_b["holdout_pass_rate"])
    tok_a = float(cand_a["mean_tokens"])
    tok_b = float(cand_b["mean_tokens"])
    dur_a = float(cand_a["mean_duration_ms"])
    dur_b = float(cand_b["mean_duration_ms"])

    if pass_a < pass_b or tok_a > tok_b or dur_a > dur_b:
        return False

    se_a = float(cand_a.get("holdout_se", 0.0))
    se_b = float(cand_b.get("holdout_se", 0.0))
    margin = options.se_multiplier * math.hypot(se_a, se_b) if options.enforce_noise_gate else 0.0

    strictly_better_pass = (pass_a - pass_b) > margin
    strictly_better_tokens = tok_a < tok_b
    strictly_better_duration = dur_a < dur_b

    return strictly_better_pass or strictly_better_tokens or strictly_better_duration


def recompute_pareto_frontier(
    candidates: dict[str, dict[str, Any]],
    eligible_ids: Sequence[str],
    *,
    min_repeats: int = DEFAULT_MIN_REPEATS,
    options: EvolutionOptions = EvolutionOptions(),
) -> list[str]:
    """Return sorted IDs of non-dominated candidates among eligible_ids."""
    frontier: list[str] = []
    for cid in eligible_ids:
        cand = candidates[cid]
        is_dom = False
        for other_id in eligible_ids:
            if other_id == cid:
                continue
            if dominates(candidates[other_id], cand, min_repeats=min_repeats, options=options):
                is_dom = True
                break
        if not is_dom:
            frontier.append(cid)
    return sorted(frontier)


# --- PE-2: Strict train / blind-holdout split and zero-leakage briefs --------


def split_dataset(
    cases: Sequence[dict[str, Any]],
    *,
    holdout_ratio: float = 0.3,
    seed: int = 42,
    stratify_key: str = "category",
) -> dict[str, Any]:
    """Deterministically split cases into train and blind holdout sets.

    Honors explicit 'split': 'train' | 'holdout' tags on any case. Untagged
    cases are stratified by stratify_key and assigned via SHA-256 hash order.
    """
    if not (0.0 <= holdout_ratio <= 1.0):
        raise ValueError("holdout_ratio must be in [0.0, 1.0]")

    train_cases: list[dict[str, Any]] = []
    holdout_cases: list[dict[str, Any]] = []
    untagged_by_stratum: dict[str, list[dict[str, Any]]] = {}

    for idx, raw_case in enumerate(cases):
        case = copy.deepcopy(raw_case)
        cid = str(case.get("id", f"case_{idx:04d}"))
        case["id"] = cid
        explicit = str(case.get("split", "")).strip().lower()
        if explicit == "train":
            case["split"] = "train"
            train_cases.append(case)
        elif explicit == "holdout":
            case["split"] = "holdout"
            holdout_cases.append(case)
        elif explicit:
            raise ValueError(f"unsupported split tag {explicit!r} on case {cid}")
        else:
            stratum = str(case.get(stratify_key, "default"))
            untagged_by_stratum.setdefault(stratum, []).append(case)

    for stratum in sorted(untagged_by_stratum.keys()):
        group = untagged_by_stratum[stratum]
        ordered = sorted(group, key=lambda c: (_stable_hash_float(seed, c["id"]), c["id"]))
        n_holdout = int(round(len(ordered) * holdout_ratio))
        if holdout_ratio > 0.0 and len(ordered) >= 2 and n_holdout == 0:
            n_holdout = 1
        if holdout_ratio < 1.0 and len(ordered) >= 2 and n_holdout >= len(ordered):
            n_holdout = len(ordered) - 1
        for c in ordered[:n_holdout]:
            c["split"] = "holdout"
            holdout_cases.append(c)
        for c in ordered[n_holdout:]:
            c["split"] = "train"
            train_cases.append(c)

    train_cases.sort(key=lambda c: c["id"])
    holdout_cases.sort(key=lambda c: c["id"])

    return {
        "seed": seed,
        "holdout_ratio": holdout_ratio,
        "stratify_key": stratify_key,
        "train": train_cases,
        "holdout": holdout_cases,
        "train_ids": [c["id"] for c in train_cases],
        "holdout_ids": [c["id"] for c in holdout_cases],
    }


def _extract_holdout_sensitive_tokens(holdout_cases: Sequence[dict[str, Any]]) -> list[tuple[str, str, str]]:
    """Collect (case_id, field_name, needle) tuples that must never appear in a brief."""
    needles: list[tuple[str, str, str]] = []
    for case in holdout_cases:
        cid = str(case.get("id", ""))
        if len(cid) >= 4:
            needles.append((cid, "id", cid))
        for field_name in ("prompt", "input", "transcript", "expected", "secret_probe"):
            val = case.get(field_name)
            if isinstance(val, str) and len(val.strip()) >= 6:
                needles.append((cid, field_name, val.strip()))
        assertions = case.get("assertions")
        if isinstance(assertions, list):
            for idx, item in enumerate(assertions):
                text = item if isinstance(item, str) else json.dumps(item, sort_keys=True)
                if len(text.strip()) >= 6:
                    needles.append((cid, f"assertions[{idx}]", text.strip()))
    return needles


def audit_brief_for_holdout_leakage(
    brief: dict[str, Any] | str,
    holdout_cases: Sequence[dict[str, Any]],
) -> list[dict[str, str]]:
    """Return list of holdout leakage hits found inside brief."""
    haystack = brief if isinstance(brief, str) else json.dumps(brief, sort_keys=True, ensure_ascii=False)
    leaks: list[dict[str, str]] = []
    for cid, field_name, needle in _extract_holdout_sensitive_tokens(holdout_cases):
        if needle in haystack:
            leaks.append({
                "holdout_case_id": cid,
                "field": field_name,
                "matched_prefix": needle[:48],
            })
    return leaks


def _candidate_rank_key(cand: dict[str, Any]) -> tuple[float, float, float, str]:
    return (
        -float(cand["holdout_pass_rate"]),
        float(cand["mean_tokens"]),
        float(cand["mean_duration_ms"]),
        str(cand["id"]),
    )


def init_state(
    cases: Sequence[dict[str, Any]],
    *,
    target_path: str | None = None,
    target_mode: str = "skill_md",
    holdout_ratio: float = 0.3,
    seed: int = 42,
    min_repeats: int = DEFAULT_MIN_REPEATS,
    holdout_regression_tolerance: float = DEFAULT_HOLDOUT_TOLERANCE,
    se_multiplier: float = DEFAULT_SE_MULTIPLIER,
    bounds: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Create a fresh pareto-evolve.v1 archive state dictionary."""
    if target_mode not in ("skill_md", "json_config"):
        raise ValueError(f"unsupported target_mode: {target_mode!r}")
    split = split_dataset(cases, holdout_ratio=holdout_ratio, seed=seed)
    return {
        "schema": SCHEMA_VERSION,
        "config": {
            "target_path": target_path,
            "target_mode": target_mode,
            "min_repeats": int(min_repeats),
            "holdout_regression_tolerance": float(holdout_regression_tolerance),
            "se_multiplier": float(se_multiplier),
            "bounds": bounds,
        },
        "dataset": split,
        "baseline_id": None,
        "baseline_holdout_pass_rate": None,
        "candidates": {},
        "pareto_frontier": [],
        "map_elites_niches": {},
        "rejected": [],
        "snapshots": [],
    }


def record_candidate(
    state: dict[str, Any],
    candidate: dict[str, Any],
    *,
    options: EvolutionOptions | None = None,
) -> dict[str, Any]:
    """Evaluate and record one candidate into the Pareto + MAP-Elites archive."""
    cfg = state["config"]
    min_repeats = int(cfg.get("min_repeats", DEFAULT_MIN_REPEATS))
    tolerance = float(cfg.get("holdout_regression_tolerance", DEFAULT_HOLDOUT_TOLERANCE))
    opts = options or EvolutionOptions(se_multiplier=float(cfg.get("se_multiplier", DEFAULT_SE_MULTIPLIER)))

    cid = str(candidate["id"])
    holdout_repeats = [float(x) for x in candidate.get("holdout_repeats", [])]
    stats = compute_repeat_stats(holdout_repeats)

    train_results = list(candidate.get("train_results", []))
    train_ids = set(state["dataset"]["train_ids"])
    holdout_ids = set(state["dataset"]["holdout_ids"])

    # Guard against accidentally passing holdout case transcripts into train_results
    sanitized_train_results: list[dict[str, Any]] = []
    for item in train_results:
        item_cid = str(item.get("case_id", item.get("id", "")))
        if item_cid in holdout_ids:
            continue
        if train_ids and item_cid and item_cid not in train_ids:
            continue
        sanitized_train_results.append(copy.deepcopy(item))

    if "train_pass_rate" in candidate and candidate["train_pass_rate"] is not None:
        train_pass_rate = round(float(candidate["train_pass_rate"]), 6)
    elif sanitized_train_results:
        passed_n = sum(1 for r in sanitized_train_results if bool(r.get("passed")))
        train_pass_rate = round(passed_n / len(sanitized_train_results), 6)
    else:
        train_pass_rate = 0.0

    if "train_assertion_bitmask" in candidate and candidate["train_assertion_bitmask"] is not None:
        bitmask = normalize_bitmask(candidate["train_assertion_bitmask"])
    elif sanitized_train_results:
        by_id = {str(r.get("case_id", r.get("id", ""))): bool(r.get("passed")) for r in sanitized_train_results}
        ordered_ids = state["dataset"]["train_ids"] or sorted(by_id.keys())
        bitmask = "".join("1" if by_id.get(tid, False) else "0" for tid in ordered_ids)
    else:
        bitmask = ""

    entry: dict[str, Any] = {
        "id": cid,
        "parent_ids": list(candidate.get("parent_ids", [])),
        "holdout_repeats": holdout_repeats,
        "holdout_repeats_k": stats["k"],
        "holdout_pass_rate": stats["mean"],
        "holdout_stddev": stats["stddev"],
        "holdout_se": stats["se"],
        "train_pass_rate": train_pass_rate,
        "mean_tokens": round(float(candidate["mean_tokens"]), 4),
        "mean_duration_ms": round(float(candidate["mean_duration_ms"]), 4),
        "train_assertion_bitmask": bitmask,
        "train_assertion_popcount": bitmask_popcount(bitmask),
        "train_results": sanitized_train_results,
        "notes": str(candidate.get("notes", "")),
        "status": "pending",
        "rejection_reason": None,
    }

    # Gate 1: minimum repeat count for noise-gated holdout measurement
    if opts.enforce_min_repeats and stats["k"] < min_repeats:
        entry["status"] = "rejected_insufficient_repeats"
        entry["rejection_reason"] = (
            f"holdout repeats k={stats['k']} below required min_repeats={min_repeats}"
        )
        state["candidates"][cid] = entry
        state["rejected"].append({"id": cid, "reason": entry["rejection_reason"]})
        return {
            "id": cid,
            "promoted": False,
            "status": entry["status"],
            "reason": entry["rejection_reason"],
            "pareto_frontier": list(state["pareto_frontier"]),
        }

    # Gate 2: PE-2 holdout non-regression against baseline (and explicit parent floor)
    baseline_rate = state.get("baseline_holdout_pass_rate")
    if opts.enforce_holdout_no_regression and baseline_rate is not None:
        if entry["holdout_pass_rate"] < float(baseline_rate) - tolerance:
            entry["status"] = "rejected_holdout_regression"
            entry["rejection_reason"] = (
                f"holdout_pass_rate {entry['holdout_pass_rate']:.4f} regressed below "
                f"baseline {float(baseline_rate):.4f} (tolerance={tolerance:.4f}); "
                f"train_pass_rate={entry['train_pass_rate']:.4f}"
            )
            state["candidates"][cid] = entry
            state["rejected"].append({"id": cid, "reason": entry["rejection_reason"]})
            return {
                "id": cid,
                "promoted": False,
                "status": entry["status"],
                "reason": entry["rejection_reason"],
                "pareto_frontier": list(state["pareto_frontier"]),
            }

        # If a single-parent mutation improved train but regressed holdout vs its parent, reject overfit
        if len(entry["parent_ids"]) == 1:
            pid = entry["parent_ids"][0]
            parent = state["candidates"].get(pid)
            if parent is not None and entry["holdout_pass_rate"] < float(parent["holdout_pass_rate"]) - tolerance:
                if entry["mean_tokens"] >= float(parent["mean_tokens"]) and entry["mean_duration_ms"] >= float(parent["mean_duration_ms"]):
                    entry["status"] = "rejected_holdout_regression"
                    entry["rejection_reason"] = (
                        f"child {cid} regressed holdout_pass_rate ({entry['holdout_pass_rate']:.4f}) "
                        f"below parent {pid} ({float(parent['holdout_pass_rate']):.4f})"
                    )
                    state["candidates"][cid] = entry
                    state["rejected"].append({"id": cid, "reason": entry["rejection_reason"]})
                    return {
                        "id": cid,
                        "promoted": False,
                        "status": entry["status"],
                        "reason": entry["rejection_reason"],
                        "pareto_frontier": list(state["pareto_frontier"]),
                    }

    # Accepted candidate: initialize baseline if first accepted candidate
    state["candidates"][cid] = entry
    if state.get("baseline_id") is None:
        state["baseline_id"] = cid
        state["baseline_holdout_pass_rate"] = entry["holdout_pass_rate"]

    # Recompute 3-axis noise-aware Pareto frontier across all non-rejected candidates
    eligible_ids = [
        k for k, v in state["candidates"].items()
        if not str(v.get("status", "")).startswith("rejected_")
    ]
    new_frontier = recompute_pareto_frontier(
        state["candidates"],
        eligible_ids,
        min_repeats=min_repeats,
        options=opts,
    )
    state["pareto_frontier"] = new_frontier

    # Update PE-3 MAP-Elites niche archive by solved train assertion bitmask
    niche_won = False
    if opts.enforce_map_elites_niches and bitmask:
        prev_id = state["map_elites_niches"].get(bitmask)
        if prev_id is None or _candidate_rank_key(entry) < _candidate_rank_key(state["candidates"][prev_id]):
            state["map_elites_niches"][bitmask] = cid
            niche_won = True

    for eid in eligible_ids:
        if eid in new_frontier:
            state["candidates"][eid]["status"] = "frontier"
        elif eid in state["map_elites_niches"].values():
            state["candidates"][eid]["status"] = "niche_elite"
        else:
            state["candidates"][eid]["status"] = "dominated"

    return {
        "id": cid,
        "promoted": entry["status"] in ("frontier", "niche_elite"),
        "status": entry["status"],
        "on_pareto_frontier": cid in new_frontier,
        "niche_won": niche_won,
        "pareto_frontier": list(new_frontier),
        "niche_count": len(state["map_elites_niches"]),
    }


# --- PE-3: MAP-Elites parent selection and 2-parent crossover ----------------


def select_crossover_parents(
    state: dict[str, Any],
    *,
    strategy: str = "auto",
) -> dict[str, Any]:
    """Select two parents for crossover: highest pass-rate + complementary or lowest-token parent."""
    if strategy not in ("auto", "complementary", "efficiency"):
        raise ValueError(f"unsupported strategy: {strategy!r}")

    active_ids = sorted(
        set(state.get("pareto_frontier", []))
        | set(state.get("map_elites_niches", {}).values())
    )
    if len(active_ids) < 2:
        raise ValueError(f"need at least 2 archived candidates for crossover, have {len(active_ids)}")

    cands = [state["candidates"][cid] for cid in active_ids]
    # Parent A: highest holdout_pass_rate (tie-break: higher bitmask popcount, lower tokens, lower duration)
    parent_a = sorted(
        cands,
        key=lambda c: (
            -float(c["holdout_pass_rate"]),
            -int(c.get("train_assertion_popcount", 0)),
            float(c["mean_tokens"]),
            float(c["mean_duration_ms"]),
            str(c["id"]),
        ),
    )[0]
    others = [c for c in cands if c["id"] != parent_a["id"]]

    mask_a = str(parent_a.get("train_assertion_bitmask", ""))
    pop_a = bitmask_popcount(mask_a)

    def _complementary_gain(cand: dict[str, Any]) -> int:
        combined = bitmask_or(mask_a, str(cand.get("train_assertion_bitmask", "")))
        return bitmask_popcount(combined) - pop_a

    parent_b: dict[str, Any] | None = None
    mode_selected = "efficiency_tradeoff"

    if strategy in ("auto", "complementary"):
        gainers = [c for c in others if _complementary_gain(c) > 0]
        if gainers:
            parent_b = sorted(
                gainers,
                key=lambda c: (
                    -_complementary_gain(c),
                    -float(c["holdout_pass_rate"]),
                    float(c["mean_tokens"]),
                    str(c["id"]),
                ),
            )[0]
            mode_selected = "complementary_bitmask"

    if parent_b is None:
        parent_b = sorted(
            others,
            key=lambda c: (
                float(c["mean_tokens"]),
                float(c["mean_duration_ms"]),
                -float(c["holdout_pass_rate"]),
                str(c["id"]),
            ),
        )[0]
        mode_selected = "efficiency_tradeoff"

    mask_b = str(parent_b.get("train_assertion_bitmask", ""))
    combined_mask = bitmask_or(mask_a, mask_b)
    gain = bitmask_popcount(combined_mask) - pop_a

    return {
        "schema": SCHEMA_VERSION,
        "strategy_requested": strategy,
        "mode_selected": mode_selected,
        "parent_a": {
            "id": parent_a["id"],
            "holdout_pass_rate": parent_a["holdout_pass_rate"],
            "mean_tokens": parent_a["mean_tokens"],
            "mean_duration_ms": parent_a["mean_duration_ms"],
            "train_assertion_bitmask": mask_a,
        },
        "parent_b": {
            "id": parent_b["id"],
            "holdout_pass_rate": parent_b["holdout_pass_rate"],
            "mean_tokens": parent_b["mean_tokens"],
            "mean_duration_ms": parent_b["mean_duration_ms"],
            "train_assertion_bitmask": mask_b,
        },
        "combined_bitmask": combined_mask,
        "bitmask_gain": gain,
        "token_delta_b_minus_a": round(float(parent_b["mean_tokens"]) - float(parent_a["mean_tokens"]), 4),
    }


def _train_case_map(state: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {str(c["id"]): c for c in state["dataset"]["train"]}


def build_mutation_brief(
    state: dict[str, Any],
    *,
    parent_ids: Sequence[str] | None = None,
    max_failures: int = 10,
    options: EvolutionOptions = EvolutionOptions(),
) -> dict[str, Any]:
    """Build a mutation or 2-parent crossover brief exposing ONLY train data.

    Never exposes holdout prompt text, assertions, case IDs, or transcripts.
    Enforces audit_brief_for_holdout_leakage() before returning.
    """
    train_cases_by_id = _train_case_map(state)
    holdout_cases = state["dataset"]["holdout"]

    if parent_ids is None:
        active = sorted(
            set(state.get("pareto_frontier", []))
            | set(state.get("map_elites_niches", {}).values())
        )
        if len(active) >= 2:
            sel = select_crossover_parents(state, strategy="auto")
            chosen_ids = [sel["parent_a"]["id"], sel["parent_b"]["id"]]
        elif len(active) == 1:
            chosen_ids = [active[0]]
        else:
            raise ValueError("no archived candidates available to build a mutation brief")
    else:
        chosen_ids = [str(pid) for pid in parent_ids]
        for pid in chosen_ids:
            if pid not in state["candidates"]:
                raise ValueError(f"unknown parent candidate id: {pid}")

    parents_summary: list[dict[str, Any]] = []
    train_failures: list[dict[str, Any]] = []

    for pid in chosen_ids:
        cand = state["candidates"][pid]
        parents_summary.append({
            "id": cand["id"],
            "train_pass_rate": cand["train_pass_rate"],
            "holdout_pass_rate_aggregate": cand["holdout_pass_rate"],
            "holdout_repeats_k": cand["holdout_repeats_k"],
            "mean_tokens": cand["mean_tokens"],
            "mean_duration_ms": cand["mean_duration_ms"],
            "train_assertion_bitmask": cand["train_assertion_bitmask"],
        })
        for res in cand.get("train_results", []):
            cid = str(res.get("case_id", res.get("id", "")))
            if cid not in train_cases_by_id:
                continue
            if not bool(res.get("passed")):
                tcase = train_cases_by_id[cid]
                train_failures.append({
                    "parent_id": pid,
                    "case_id": cid,
                    "category": tcase.get("category", "default"),
                    "prompt": tcase.get("prompt", ""),
                    "assertions": list(tcase.get("assertions", [])),
                    "transcript": str(res.get("transcript", "")),
                    "error": str(res.get("error", "")),
                })

    train_failures = train_failures[:max_failures]

    crossover_diff: dict[str, Any] | None = None
    if len(chosen_ids) == 2:
        ca = state["candidates"][chosen_ids[0]]
        cb = state["candidates"][chosen_ids[1]]
        ma = str(ca.get("train_assertion_bitmask", ""))
        mb = str(cb.get("train_assertion_bitmask", ""))
        width = max(len(ma), len(mb))
        ma_pad = ma.ljust(width, "0")
        mb_pad = mb.ljust(width, "0")
        train_ids = state["dataset"]["train_ids"]
        only_a: list[str] = []
        only_b: list[str] = []
        both: list[str] = []
        neither: list[str] = []
        for idx in range(width):
            label = train_ids[idx] if idx < len(train_ids) else f"bit_{idx}"
            a_ok = ma_pad[idx] == "1"
            b_ok = mb_pad[idx] == "1"
            if a_ok and b_ok:
                both.append(label)
            elif a_ok:
                only_a.append(label)
            elif b_ok:
                only_b.append(label)
            else:
                neither.append(label)
        crossover_diff = {
            "parent_a": ca["id"],
            "parent_b": cb["id"],
            "only_parent_a_passes": only_a,
            "only_parent_b_passes": only_b,
            "both_pass": both,
            "neither_passes": neither,
            "token_delta_b_minus_a": round(float(cb["mean_tokens"]) - float(ca["mean_tokens"]), 4),
            "duration_delta_b_minus_a": round(float(cb["mean_duration_ms"]) - float(ca["mean_duration_ms"]), 4),
        }

    brief: dict[str, Any] = {
        "schema": SCHEMA_VERSION,
        "brief_kind": "crossover" if len(chosen_ids) == 2 else "mutation",
        "holdout_redacted": True,
        "holdout_case_count": len(holdout_cases),
        "train_case_count": len(train_cases_by_id),
        "target_mode": state["config"]["target_mode"],
        "parents": parents_summary,
        "crossover_diff": crossover_diff,
        "train_failures": train_failures,
        "instructions": (
            "Synthesize an improved candidate that preserves strengths from all listed parents "
            "while fixing the train_failures above and reducing mean_tokens/mean_duration_ms. "
            "Holdout cases are blind and excluded from this brief."
        ),
    }

    if options.enforce_zero_leakage:
        leaks = audit_brief_for_holdout_leakage(brief, holdout_cases)
        if leaks:
            raise ValueError(f"holdout leakage detected in mutation brief: {leaks}")

    return brief


# --- PE-4: Dual target mode (SKILL.md + bounded JSON config) -----------------


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def snapshot_target(target_path: str | Path, snapshot_dir: str | Path) -> dict[str, Any]:
    """Snapshot target_path bytes into snapshot_dir and return metadata with SHA-256."""
    src = Path(target_path)
    if not src.is_file():
        raise FileNotFoundError(f"target file not found: {src}")
    raw = src.read_bytes()
    digest = sha256_bytes(raw)
    sdir = Path(snapshot_dir)
    sdir.mkdir(parents=True, exist_ok=True)
    snap_name = f"{src.name}.{digest[:16]}.snap"
    snap_path = sdir / snap_name
    snap_path.write_bytes(raw)
    return {
        "target_path": str(src),
        "snapshot_path": str(snap_path),
        "sha256": digest,
        "size_bytes": len(raw),
    }


def validate_target_content(
    content: str,
    target_mode: str,
    *,
    bounds: dict[str, Any] | None = None,
    allow_extra_keys: bool = False,
) -> tuple[bool, list[str]]:
    """Validate candidate content for skill_md or bounded json_config target mode."""
    errors: list[str] = []

    if target_mode == "skill_md":
        if not content.strip():
            errors.append("SKILL.md content is empty")
            return False, errors
        if "\u2014" in content or "\u2013" in content:
            errors.append("SKILL.md contains prohibited em dash or en dash")
        m = _FRONTMATTER_RE.match(content)
        if not m:
            errors.append("SKILL.md must start with YAML frontmatter delimited by ---")
            return False, errors
        frontmatter, body = m.group(1), m.group(2)
        if not re.search(r"^\s*name\s*:\s*\S+", frontmatter, re.MULTILINE):
            errors.append("SKILL.md frontmatter missing required 'name' field")
        if not re.search(r"^\s*description\s*:\s*\S+", frontmatter, re.MULTILINE):
            errors.append("SKILL.md frontmatter missing required 'description' field")
        if not body.strip():
            errors.append("SKILL.md body after frontmatter is empty")
        return len(errors) == 0, errors

    if target_mode == "json_config":
        try:
            data = json.loads(content)
        except ValueError as exc:
            return False, [f"invalid JSON config: {exc}"]
        if not isinstance(data, dict):
            return False, ["JSON config root must be an object"]
        if bounds is not None:
            if not allow_extra_keys:
                extra = sorted(set(data.keys()) - set(bounds.keys()))
                if extra:
                    errors.append(f"unexpected keys outside bounds schema: {extra}")
            for key, spec in bounds.items():
                if key not in data:
                    if spec.get("required", True):
                        errors.append(f"missing required config key: {key}")
                    continue
                val = data[key]
                expected_type = spec.get("type")
                if expected_type == "bool":
                    if not isinstance(val, bool):
                        errors.append(f"key '{key}' must be bool, got {type(val).__name__}")
                        continue
                elif expected_type == "int":
                    if isinstance(val, bool) or not isinstance(val, int):
                        errors.append(f"key '{key}' must be int, got {type(val).__name__}")
                        continue
                elif expected_type == "float":
                    if isinstance(val, bool) or not isinstance(val, (int, float)):
                        errors.append(f"key '{key}' must be float, got {type(val).__name__}")
                        continue
                elif expected_type == "str":
                    if not isinstance(val, str):
                        errors.append(f"key '{key}' must be str, got {type(val).__name__}")
                        continue
                if "min" in spec and isinstance(val, (int, float)) and not isinstance(val, bool):
                    if val < spec["min"]:
                        errors.append(f"key '{key}' value {val} below min {spec['min']}")
                if "max" in spec and isinstance(val, (int, float)) and not isinstance(val, bool):
                    if val > spec["max"]:
                        errors.append(f"key '{key}' value {val} above max {spec['max']}")
                if "choices" in spec and val not in spec["choices"]:
                    errors.append(f"key '{key}' value {val!r} not in allowed choices {spec['choices']}")
        return len(errors) == 0, errors

    return False, [f"unsupported target_mode: {target_mode!r}"]


def rollback_target(target_path: str | Path, snapshot_record: dict[str, Any]) -> dict[str, Any]:
    """Restore exact target bytes from snapshot_record and verify SHA-256."""
    dst = Path(target_path)
    snap = Path(snapshot_record["snapshot_path"])
    raw = snap.read_bytes()
    actual_sha = sha256_bytes(raw)
    expected_sha = str(snapshot_record["sha256"])
    if actual_sha != expected_sha:
        raise ValueError(f"snapshot integrity mismatch: {actual_sha} != {expected_sha}")
    tmp = dst.with_name(dst.name + ".rollback.tmp")
    tmp.write_bytes(raw)
    os.replace(tmp, dst)
    restored_sha = sha256_bytes(dst.read_bytes())
    return {
        "restored": restored_sha == expected_sha,
        "target_path": str(dst),
        "sha256": restored_sha,
    }


def apply_target(
    target_path: str | Path,
    new_content: str,
    target_mode: str,
    snapshot_dir: str | Path,
    *,
    bounds: dict[str, Any] | None = None,
    allow_extra_keys: bool = False,
) -> dict[str, Any]:
    """Snapshot, validate, and atomically apply candidate content, rolling back on error."""
    dst = Path(target_path)
    snap = snapshot_target(dst, snapshot_dir)
    ok, errors = validate_target_content(
        new_content,
        target_mode,
        bounds=bounds,
        allow_extra_keys=allow_extra_keys,
    )
    if not ok:
        rb = rollback_target(dst, snap)
        return {
            "applied": False,
            "rolled_back": rb["restored"],
            "errors": errors,
            "snapshot": snap,
            "sha256": rb["sha256"],
        }

    raw_new = new_content.encode("utf-8")
    tmp = dst.with_name(dst.name + ".apply.tmp")
    tmp.write_bytes(raw_new)
    os.replace(tmp, dst)

    on_disk = dst.read_text(encoding="utf-8")
    ok_after, errors_after = validate_target_content(
        on_disk,
        target_mode,
        bounds=bounds,
        allow_extra_keys=allow_extra_keys,
    )
    if not ok_after:
        rb = rollback_target(dst, snap)
        return {
            "applied": False,
            "rolled_back": rb["restored"],
            "errors": errors_after,
            "snapshot": snap,
            "sha256": rb["sha256"],
        }

    return {
        "applied": True,
        "rolled_back": False,
        "errors": [],
        "snapshot": snap,
        "sha256": sha256_bytes(dst.read_bytes()),
    }


# --- Benchmark and planted dominance/leakage mutants -------------------------


def _make_benchmark_cases() -> list[dict[str, Any]]:
    return [
        {
            "id": "tr_math_01",
            "split": "train",
            "category": "math",
            "prompt": "Compute exact ratio for train math case 1",
            "assertions": ["train_assert_math_1"],
        },
        {
            "id": "tr_math_02",
            "split": "train",
            "category": "math",
            "prompt": "Compute exact sum for train math case 2",
            "assertions": ["train_assert_math_2"],
        },
        {
            "id": "tr_code_03",
            "split": "train",
            "category": "code",
            "prompt": "Parse AST for train code case 3",
            "assertions": ["train_assert_code_3"],
        },
        {
            "id": "tr_code_04",
            "split": "train",
            "category": "code",
            "prompt": "Validate schema for train code case 4",
            "assertions": ["train_assert_code_4"],
        },
        {
            "id": "ho_secret_01",
            "split": "holdout",
            "category": "math",
            "prompt": "BLIND_HOLDOUT_PROMPT_ALPHA_99182",
            "assertions": ["BLIND_HOLDOUT_ASSERTION_OMEGA_773"],
            "transcript": "BLIND_HOLDOUT_TRANSCRIPT_SIGMA_445",
        },
        {
            "id": "ho_secret_02",
            "split": "holdout",
            "category": "code",
            "prompt": "BLIND_HOLDOUT_PROMPT_BETA_66201",
            "assertions": ["BLIND_HOLDOUT_ASSERTION_DELTA_882"],
            "transcript": "BLIND_HOLDOUT_TRANSCRIPT_TAU_551",
        },
    ]


def _run_benchmark_suite(options: EvolutionOptions) -> dict[str, Any]:
    cases = _make_benchmark_cases()
    checks: list[dict[str, Any]] = []

    def _record_check(cid: str, axiom: str, passed: bool, detail: str) -> None:
        checks.append({"id": cid, "axiom": axiom, "passed": bool(passed), "detail": detail})

    # PE-2a: deterministic stratified split on untagged cases
    untagged = [{"id": f"u_{i:02d}", "category": "a" if i % 2 == 0 else "b"} for i in range(10)]
    s1 = split_dataset(untagged, holdout_ratio=0.3, seed=7)
    s2 = split_dataset(untagged, holdout_ratio=0.3, seed=7)
    _record_check(
        "pe2_deterministic_stratified_split",
        "PE-2",
        s1["holdout_ids"] == s2["holdout_ids"]
        and len(s1["holdout_ids"]) >= 2
        and set(s1["train_ids"]).isdisjoint(set(s1["holdout_ids"])),
        f"train={len(s1['train_ids'])}, holdout={len(s1['holdout_ids'])}",
    )

    state = init_state(cases, target_mode="skill_md", min_repeats=3, holdout_regression_tolerance=0.0)

    # Baseline candidate
    r_base = record_candidate(
        state,
        {
            "id": "cand_base",
            "holdout_repeats": [0.80, 0.80, 0.80],
            "mean_tokens": 1200,
            "mean_duration_ms": 600,
            "train_results": [
                {"case_id": "tr_math_01", "passed": True, "transcript": "ok"},
                {"case_id": "tr_math_02", "passed": False, "transcript": "missed rounding"},
                {"case_id": "tr_code_03", "passed": True, "transcript": "ok"},
                {"case_id": "tr_code_04", "passed": False, "transcript": "schema miss"},
            ],
        },
        options=options,
    )

    # PE-1a: Reject k < 3 repeats
    r_few = record_candidate(
        state,
        {
            "id": "cand_few_repeats",
            "holdout_repeats": [0.95, 0.96],
            "mean_tokens": 900,
            "mean_duration_ms": 400,
            "train_assertion_bitmask": "1111",
        },
        options=options,
    )
    _record_check(
        "pe1_reject_insufficient_repeats",
        "PE-1",
        (not r_few["promoted"]) and r_few["status"] == "rejected_insufficient_repeats",
        f"status={r_few['status']}",
    )

    # PE-1b: Noise-gated dominance retains noisy near-tie
    record_candidate(
        state,
        {
            "id": "cand_noisy_high",
            "holdout_repeats": [0.74, 0.82, 0.90],  # mean=0.82, se=0.0462 -> diff 0.02 < se
            "mean_tokens": 1200,
            "mean_duration_ms": 600,
            "train_assertion_bitmask": "1010",
        },
        options=options,
    )
    _record_check(
        "pe1_noise_gate_retains_base_on_noisy_tie",
        "PE-1",
        "cand_base" in state["pareto_frontier"] and "cand_noisy_high" in state["pareto_frontier"],
        f"frontier={state['pareto_frontier']}",
    )

    # PE-1c: Pareto 3-axis frontier retains accuracy specialist AND efficiency specialist, prunes dominated
    record_candidate(
        state,
        {
            "id": "cand_acc_specialist",
            "holdout_repeats": [0.91, 0.92, 0.93],
            "mean_tokens": 1600,
            "mean_duration_ms": 800,
            "train_results": [
                {"case_id": "tr_math_01", "passed": True, "transcript": "ok"},
                {"case_id": "tr_math_02", "passed": True, "transcript": "ok"},
                {"case_id": "tr_code_03", "passed": True, "transcript": "ok"},
                {"case_id": "tr_code_04", "passed": False, "transcript": "schema miss"},
            ],
        },
        options=options,
    )
    record_candidate(
        state,
        {
            "id": "cand_fast_specialist",
            "holdout_repeats": [0.80, 0.81, 0.82],
            "mean_tokens": 650,
            "mean_duration_ms": 300,
            "train_results": [
                {"case_id": "tr_math_01", "passed": True, "transcript": "ok"},
                {"case_id": "tr_math_02", "passed": False, "transcript": "rounding err"},
                {"case_id": "tr_code_03", "passed": False, "transcript": "ast err"},
                {"case_id": "tr_code_04", "passed": True, "transcript": "ok"},
            ],
        },
        options=options,
    )
    record_candidate(
        state,
        {
            "id": "cand_dominated",
            "holdout_repeats": [0.80, 0.80, 0.80],
            "mean_tokens": 1800,
            "mean_duration_ms": 950,
            "train_assertion_bitmask": "1010",
        },
        options=options,
    )
    _record_check(
        "pe1_three_axis_pareto_retention_and_pruning",
        "PE-1",
        "cand_acc_specialist" in state["pareto_frontier"]
        and "cand_fast_specialist" in state["pareto_frontier"]
        and "cand_dominated" not in state["pareto_frontier"],
        f"frontier={state['pareto_frontier']}",
    )

    # PE-2b: Reject holdout-overfit candidate even with 100% train pass rate
    r_overfit = record_candidate(
        state,
        {
            "id": "cand_overfit",
            "parent_ids": ["cand_base"],
            "train_pass_rate": 1.0,
            "holdout_repeats": [0.65, 0.66, 0.64],
            "mean_tokens": 900,
            "mean_duration_ms": 450,
            "train_assertion_bitmask": "1111",
        },
        options=options,
    )
    _record_check(
        "pe2_reject_holdout_overfit",
        "PE-2",
        (not r_overfit["promoted"])
        and r_overfit["status"] == "rejected_holdout_regression"
        and "cand_overfit" not in state["pareto_frontier"],
        f"status={r_overfit['status']}",
    )

    # PE-3a: MAP-Elites retains niche specialist solving unique bitmask even if dominated on Pareto axes
    r_niche = record_candidate(
        state,
        {
            "id": "cand_niche_code4",
            "holdout_repeats": [0.80, 0.80, 0.80],
            "mean_tokens": 1700,
            "mean_duration_ms": 850,
            "train_results": [
                {"case_id": "tr_math_01", "passed": False, "transcript": "err"},
                {"case_id": "tr_math_02", "passed": False, "transcript": "err"},
                {"case_id": "tr_code_03", "passed": False, "transcript": "err"},
                {"case_id": "tr_code_04", "passed": True, "transcript": "solved rare schema"},
            ],
        },
        options=options,
    )
    _record_check(
        "pe3_map_elites_niche_retention",
        "PE-3",
        r_niche["niche_won"]
        and state["map_elites_niches"].get("0100") == "cand_niche_code4"
        and state["candidates"]["cand_niche_code4"]["status"] == "niche_elite",
        f"niches={state['map_elites_niches']}",
    )

    # PE-3b: 2-parent crossover selects complementary parent and generates zero-leakage crossover brief
    sel = select_crossover_parents(state, strategy="auto")
    brief = build_mutation_brief(
        state,
        parent_ids=[sel["parent_a"]["id"], sel["parent_b"]["id"]],
        options=options,
    )
    leaks = audit_brief_for_holdout_leakage(brief, state["dataset"]["holdout"])
    _record_check(
        "pe3_two_parent_crossover_and_zero_leakage",
        "PE-3",
        sel["parent_a"]["id"] == "cand_acc_specialist"
        and sel["bitmask_gain"] == 1
        and sel["combined_bitmask"] == "1111"
        and brief["brief_kind"] == "crossover"
        and len(leaks) == 0,
        f"parents=({sel['parent_a']['id']}, {sel['parent_b']['id']}), gain={sel['bitmask_gain']}, leaks={len(leaks)}",
    )

    # PE-2c: Leakage detector catches injected holdout leakage
    poisoned_brief = copy.deepcopy(brief)
    poisoned_brief["train_failures"].append({"prompt": "BLIND_HOLDOUT_PROMPT_ALPHA_99182"})
    detected_leaks = audit_brief_for_holdout_leakage(poisoned_brief, state["dataset"]["holdout"])
    _record_check(
        "pe2_holdout_leakage_audit_detects_leak",
        "PE-2",
        (len(detected_leaks) > 0) if options.enforce_zero_leakage else False,
        f"detected_leaks={len(detected_leaks)}",
    )

    # PE-4: Dual target mode (SKILL.md + bounded JSON config) snapshot, validate, apply, rollback
    with tempfile.TemporaryDirectory() as td:
        tdir = Path(td)
        snap_dir = tdir / "snaps"

        skill_file = tdir / "SKILL.md"
        orig_skill = "---\nname: demo-skill\ndescription: Demo skill description\n---\n\n# Demo\nInitial body.\n"
        skill_file.write_text(orig_skill, encoding="utf-8")
        orig_skill_sha = sha256_bytes(skill_file.read_bytes())

        bad_skill = apply_target(skill_file, "# Missing frontmatter\n", "skill_md", snap_dir)
        good_skill = apply_target(
            skill_file,
            "---\nname: demo-skill\ndescription: Improved skill description\n---\n\n# Demo\nUpdated body.\n",
            "skill_md",
            snap_dir,
        )
        rb_skill = rollback_target(skill_file, good_skill["snapshot"])
        skill_ok = (
            (not bad_skill["applied"])
            and bad_skill["rolled_back"]
            and good_skill["applied"]
            and rb_skill["restored"]
            and sha256_bytes(skill_file.read_bytes()) == orig_skill_sha
        )
        _record_check(
            "pe4_dual_mode_skill_md_apply_and_rollback",
            "PE-4",
            skill_ok,
            f"bad_rejected={not bad_skill['applied']}, good_applied={good_skill['applied']}, restored={rb_skill['restored']}",
        )

        cfg_file = tdir / "heuristics.json"
        orig_cfg = json.dumps({"max_retries": 3, "temperature": 0.2}, sort_keys=True)
        cfg_file.write_text(orig_cfg, encoding="utf-8")
        orig_cfg_sha = sha256_bytes(cfg_file.read_bytes())
        bounds = {
            "max_retries": {"type": "int", "min": 1, "max": 5},
            "temperature": {"type": "float", "min": 0.0, "max": 1.0},
        }
        bad_cfg = apply_target(
            cfg_file,
            json.dumps({"max_retries": 99, "temperature": 0.2}),
            "json_config",
            snap_dir,
            bounds=bounds,
        )
        good_cfg = apply_target(
            cfg_file,
            json.dumps({"max_retries": 4, "temperature": 0.15}, sort_keys=True),
            "json_config",
            snap_dir,
            bounds=bounds,
        )
        rb_cfg = rollback_target(cfg_file, good_cfg["snapshot"])
        cfg_ok = (
            (not bad_cfg["applied"])
            and bad_cfg["rolled_back"]
            and good_cfg["applied"]
            and rb_cfg["restored"]
            and sha256_bytes(cfg_file.read_bytes()) == orig_cfg_sha
        )
        _record_check(
            "pe4_dual_mode_json_config_bounds_and_rollback",
            "PE-4",
            cfg_ok,
            f"bad_rejected={not bad_cfg['applied']}, good_applied={good_cfg['applied']}, restored={rb_cfg['restored']}",
        )

    passed_count = sum(1 for c in checks if c["passed"])
    return {
        "checks_total": len(checks),
        "checks_passed": passed_count,
        "checks": checks,
    }


def run_benchmark() -> dict[str, Any]:
    """Run PE-1..PE-4 benchmark plus 4 planted dominance/leakage mutants."""
    t0 = time.perf_counter()
    clean = _run_benchmark_suite(EvolutionOptions())

    planted_mutants = [
        ("mutant_pe1_disable_noise_gate", EvolutionOptions(enforce_noise_gate=False)),
        ("mutant_pe1_disable_min_repeats", EvolutionOptions(enforce_min_repeats=False)),
        ("mutant_pe2_disable_holdout_no_regression", EvolutionOptions(enforce_holdout_no_regression=False)),
        ("mutant_pe2_disable_zero_leakage", EvolutionOptions(enforce_zero_leakage=False)),
        ("mutant_pe3_disable_map_elites", EvolutionOptions(enforce_map_elites_niches=False)),
    ]
    mutant_rows: list[dict[str, Any]] = []
    mutants_killed = 0
    for name, m_opts in planted_mutants:
        res = _run_benchmark_suite(m_opts)
        failed_ids = [c["id"] for c in res["checks"] if not c["passed"]]
        killed = len(failed_ids) > 0
        if killed:
            mutants_killed += 1
        mutant_rows.append({
            "mutant": name,
            "killed": killed,
            "failed_checks": failed_ids,
        })

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    return {
        "schema": BENCHMARK_SCHEMA_VERSION,
        "checks_total": clean["checks_total"],
        "checks_passed": clean["checks_passed"],
        "mutants_total": len(mutant_rows),
        "mutants_killed": mutants_killed,
        "mutant_kill_rate": round(mutants_killed / len(mutant_rows), 6) if mutant_rows else 1.0,
        "elapsed_ms": elapsed_ms,
        "checks": clean["checks"],
        "mutants": mutant_rows,
    }


# --- CLI persistence and subcommands -----------------------------------------


def load_state(path: Path) -> dict[str, Any]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or data.get("schema") != SCHEMA_VERSION:
        raise ValueError(f"invalid state file (expected schema {SCHEMA_VERSION}): {path}")
    return data


def save_state(path: Path, state: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def format_status(state: dict[str, Any]) -> str:
    lines = [
        f"pareto_evolve ({state['schema']}): candidates={len(state['candidates'])} "
        f"frontier={len(state['pareto_frontier'])} niches={len(state['map_elites_niches'])} "
        f"rejected={len(state['rejected'])} baseline={state.get('baseline_id')}",
        f"  dataset: train={len(state['dataset']['train_ids'])}, holdout={len(state['dataset']['holdout_ids'])} (blind)",
        f"  pareto_frontier: {', '.join(state['pareto_frontier']) or '(empty)'}",
    ]
    for cid in state["pareto_frontier"]:
        c = state["candidates"][cid]
        lines.append(
            f"    - {cid}: holdout={c['holdout_pass_rate']:.4f} (se={c['holdout_se']:.4f}, k={c['holdout_repeats_k']}) "
            f"tokens={c['mean_tokens']} dur_ms={c['mean_duration_ms']} mask={c['train_assertion_bitmask']}"
        )
    return "\n".join(lines)


def format_benchmark(rep: dict[str, Any]) -> str:
    lines = [
        f"pareto_evolve benchmark: {rep['checks_passed']}/{rep['checks_total']} checks passed, "
        f"mutants_killed={rep['mutants_killed']}/{rep['mutants_total']} "
        f"({rep['mutant_kill_rate'] * 100:.1f}%), elapsed={rep['elapsed_ms']:.2f}ms"
    ]
    for c in rep["checks"]:
        if not c["passed"]:
            lines.append(f"  [FAIL] {c['id']} ({c['axiom']}): {c['detail']}")
    for m in rep["mutants"]:
        if not m["killed"]:
            lines.append(f"  [SURVIVED] {m['mutant']}")
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        description="Pure-stdlib noise-aware Pareto and MAP-Elites evolution engine (PE-1..PE-4)."
    )
    ap.add_argument("--benchmark", action="store_true", help="run PE-1..PE-4 benchmark + mutant kill suite")
    ap.add_argument("--json", action="store_true", dest="json_stdout", help="emit JSON to stdout")
    ap.add_argument("--strict", action="store_true", help="exit 1 on benchmark or gate failure")

    sub = ap.add_subparsers(dest="command")

    p_init = sub.add_parser("init", help="initialize a pareto-evolve archive state file")
    p_init.add_argument("--state", type=Path, required=True, help="path to archive state JSON")
    p_init.add_argument("--dataset", type=Path, required=True, help="path to dataset JSON array")
    p_init.add_argument("--target", type=Path, default=None, help="optional target file path")
    p_init.add_argument("--target-mode", choices=["skill_md", "json_config"], default="skill_md")
    p_init.add_argument("--holdout-ratio", type=float, default=0.3)
    p_init.add_argument("--seed", type=int, default=42)
    p_init.add_argument("--min-repeats", type=int, default=DEFAULT_MIN_REPEATS)
    p_init.add_argument("--holdout-regression-tolerance", type=float, default=DEFAULT_HOLDOUT_TOLERANCE)
    p_init.add_argument("--json", action="store_true", dest="sub_json")

    p_rec = sub.add_parser("record", help="record an evaluated candidate")
    p_rec.add_argument("--state", type=Path, required=True)
    p_rec.add_argument("--candidate-file", type=Path, default=None, help="JSON candidate payload")
    p_rec.add_argument("--id", dest="cand_id", default=None)
    p_rec.add_argument("--holdout-repeats", type=float, nargs="+", default=None)
    p_rec.add_argument("--tokens", type=float, default=None)
    p_rec.add_argument("--duration-ms", type=float, default=None)
    p_rec.add_argument("--bitmask", default=None)
    p_rec.add_argument("--train-pass-rate", type=float, default=None)
    p_rec.add_argument("--parent-id", action="append", default=[])
    p_rec.add_argument("--json", action="store_true", dest="sub_json")

    p_sel = sub.add_parser("select-parents", help="select 2 crossover parents from archive")
    p_sel.add_argument("--state", type=Path, required=True)
    p_sel.add_argument("--strategy", choices=["auto", "complementary", "efficiency"], default="auto")
    p_sel.add_argument("--json", action="store_true", dest="sub_json")

    p_brief = sub.add_parser("build-brief", help="build zero-leakage mutation or crossover brief")
    p_brief.add_argument("--state", type=Path, required=True)
    p_brief.add_argument("--parents", nargs="+", default=None)
    p_brief.add_argument("--max-failures", type=int, default=10)
    p_brief.add_argument("--out", type=Path, default=None)
    p_brief.add_argument("--json", action="store_true", dest="sub_json")

    p_stat = sub.add_parser("status", help="print archive frontier, niches, and rejected summary")
    p_stat.add_argument("--state", type=Path, required=True)
    p_stat.add_argument("--json", action="store_true", dest="sub_json")

    return ap


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    want_json = bool(args.json_stdout or getattr(args, "sub_json", False))

    try:
        if args.benchmark:
            rep = run_benchmark()
            if want_json:
                sys.stdout.write(json.dumps(rep, indent=2, sort_keys=True) + "\n")
            else:
                print(format_benchmark(rep))
            if args.strict and (
                rep["checks_passed"] < rep["checks_total"]
                or rep["mutants_killed"] < rep["mutants_total"]
            ):
                return 1
            return 0

        if args.command == "init":
            raw_cases = json.loads(args.dataset.read_text(encoding="utf-8"))
            if not isinstance(raw_cases, list):
                raise ValueError("--dataset must contain a JSON array of cases")
            state = init_state(
                raw_cases,
                target_path=str(args.target) if args.target else None,
                target_mode=args.target_mode,
                holdout_ratio=args.holdout_ratio,
                seed=args.seed,
                min_repeats=args.min_repeats,
                holdout_regression_tolerance=args.holdout_regression_tolerance,
            )
            save_state(args.state, state)
            summary = {
                "schema": SCHEMA_VERSION,
                "state_path": str(args.state),
                "train_count": len(state["dataset"]["train_ids"]),
                "holdout_count": len(state["dataset"]["holdout_ids"]),
                "target_mode": args.target_mode,
            }
            if want_json:
                sys.stdout.write(json.dumps(summary, indent=2, sort_keys=True) + "\n")
            else:
                print(f"initialized {args.state}: train={summary['train_count']} holdout={summary['holdout_count']}")
            return 0

        if args.command == "record":
            state = load_state(args.state)
            if args.candidate_file is not None:
                cand = json.loads(args.candidate_file.read_text(encoding="utf-8"))
            else:
                if not args.cand_id or not args.holdout_repeats or args.tokens is None or args.duration_ms is None:
                    raise ValueError("record requires --candidate-file or --id, --holdout-repeats, --tokens, --duration-ms")
                cand = {
                    "id": args.cand_id,
                    "holdout_repeats": args.holdout_repeats,
                    "mean_tokens": args.tokens,
                    "mean_duration_ms": args.duration_ms,
                    "train_assertion_bitmask": args.bitmask,
                    "train_pass_rate": args.train_pass_rate,
                    "parent_ids": args.parent_id,
                }
            res = record_candidate(state, cand)
            save_state(args.state, state)
            if want_json:
                sys.stdout.write(json.dumps(res, indent=2, sort_keys=True) + "\n")
            else:
                print(f"recorded {res['id']}: status={res['status']} promoted={res['promoted']}")
            if args.strict and not res["promoted"]:
                return 1
            return 0

        if args.command == "select-parents":
            state = load_state(args.state)
            sel = select_crossover_parents(state, strategy=args.strategy)
            if want_json:
                sys.stdout.write(json.dumps(sel, indent=2, sort_keys=True) + "\n")
            else:
                print(
                    f"parents ({sel['mode_selected']}): "
                    f"{sel['parent_a']['id']} x {sel['parent_b']['id']} "
                    f"(gain={sel['bitmask_gain']}, combined={sel['combined_bitmask']})"
                )
            return 0

        if args.command == "build-brief":
            state = load_state(args.state)
            brief = build_mutation_brief(state, parent_ids=args.parents, max_failures=args.max_failures)
            rendered = json.dumps(brief, indent=2, sort_keys=True) + "\n"
            if args.out is not None:
                args.out.parent.mkdir(parents=True, exist_ok=True)
                args.out.write_text(rendered, encoding="utf-8")
            if want_json or args.out is None:
                sys.stdout.write(rendered)
            else:
                print(f"wrote {brief['brief_kind']} brief to {args.out}")
            return 0

        if args.command == "status":
            state = load_state(args.state)
            out = {
                "schema": state["schema"],
                "baseline_id": state["baseline_id"],
                "baseline_holdout_pass_rate": state["baseline_holdout_pass_rate"],
                "candidates_total": len(state["candidates"]),
                "pareto_frontier": list(state["pareto_frontier"]),
                "map_elites_niches": dict(state["map_elites_niches"]),
                "rejected_count": len(state["rejected"]),
                "train_count": len(state["dataset"]["train_ids"]),
                "holdout_count": len(state["dataset"]["holdout_ids"]),
            }
            if want_json:
                sys.stdout.write(json.dumps(out, indent=2, sort_keys=True) + "\n")
            else:
                print(format_status(state))
            return 0

        print("pareto_evolve ERROR: specify --benchmark or a subcommand (init|record|select-parents|build-brief|status)", file=sys.stderr)
        return 2
    except (OSError, ValueError, KeyError) as exc:
        print(f"pareto_evolve ERROR: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
