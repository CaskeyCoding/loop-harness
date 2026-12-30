#!/usr/bin/env python3
"""Stdlib-only unit, benchmark, CLI, and planted-mutant tests for scripts/pareto_evolve.py."""
from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MODULE_PATH = ROOT / "scripts" / "pareto_evolve.py"


def _load_module(path: Path = MODULE_PATH, name: str = "loop_harness_pareto_evolve"):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


PE = _load_module()


def _sample_cases():
    return [
        {
            "id": "t_01",
            "split": "train",
            "category": "a",
            "prompt": "Solve train task 1",
            "assertions": ["assert_train_1"],
        },
        {
            "id": "t_02",
            "split": "train",
            "category": "a",
            "prompt": "Solve train task 2",
            "assertions": ["assert_train_2"],
        },
        {
            "id": "t_03",
            "split": "train",
            "category": "b",
            "prompt": "Solve train task 3",
            "assertions": ["assert_train_3"],
        },
        {
            "id": "h_secret_01",
            "split": "holdout",
            "category": "a",
            "prompt": "SECRET_HOLDOUT_PROMPT_XYZ_101",
            "assertions": ["SECRET_HOLDOUT_ASSERT_909"],
            "transcript": "SECRET_HOLDOUT_TRANSCRIPT_505",
        },
        {
            "id": "h_secret_02",
            "split": "holdout",
            "category": "b",
            "prompt": "SECRET_HOLDOUT_PROMPT_QRS_202",
            "assertions": ["SECRET_HOLDOUT_ASSERT_808"],
        },
    ]


class ParetoEvolveCoreTests(unittest.TestCase):
    def test_pe1_noise_aware_dominance_and_min_repeats(self) -> None:
        state = PE.init_state(_sample_cases(), min_repeats=3)
        r0 = PE.record_candidate(
            state,
            {
                "id": "base",
                "holdout_repeats": [0.80, 0.80, 0.80],
                "mean_tokens": 1000,
                "mean_duration_ms": 500,
                "train_assertion_bitmask": "100",
            },
        )
        self.assertTrue(r0["promoted"])

        # Fewer than 3 repeats must be rejected
        r_short = PE.record_candidate(
            state,
            {
                "id": "too_few",
                "holdout_repeats": [0.95, 0.95],
                "mean_tokens": 500,
                "mean_duration_ms": 200,
                "train_assertion_bitmask": "111",
            },
        )
        self.assertFalse(r_short["promoted"])
        self.assertEqual(r_short["status"], "rejected_insufficient_repeats")

        # Noisy candidate with tiny mean bump inside SE must not evict base
        PE.record_candidate(
            state,
            {
                "id": "noisy",
                "holdout_repeats": [0.72, 0.82, 0.92],
                "mean_tokens": 1000,
                "mean_duration_ms": 500,
                "train_assertion_bitmask": "100",
            },
        )
        self.assertIn("base", state["pareto_frontier"])
        self.assertIn("noisy", state["pareto_frontier"])

        # Clean high-accuracy candidate with tighter tokens dominates both
        PE.record_candidate(
            state,
            {
                "id": "strict_winner",
                "holdout_repeats": [0.92, 0.93, 0.94],
                "mean_tokens": 900,
                "mean_duration_ms": 450,
                "train_assertion_bitmask": "110",
            },
        )
        self.assertEqual(state["pareto_frontier"], ["strict_winner"])

    def test_pe2_split_zero_leakage_and_overfit_rejection(self) -> None:
        untagged = [{"id": f"c_{i}", "category": "x" if i < 6 else "y"} for i in range(12)]
        sp_a = PE.split_dataset(untagged, holdout_ratio=0.25, seed=99)
        sp_b = PE.split_dataset(untagged, holdout_ratio=0.25, seed=99)
        self.assertEqual(sp_a["train_ids"], sp_b["train_ids"])
        self.assertEqual(sp_a["holdout_ids"], sp_b["holdout_ids"])
        self.assertTrue(set(sp_a["train_ids"]).isdisjoint(set(sp_a["holdout_ids"])))

        state = PE.init_state(_sample_cases(), min_repeats=3, holdout_regression_tolerance=0.0)
        PE.record_candidate(
            state,
            {
                "id": "base",
                "holdout_repeats": [0.85, 0.85, 0.85],
                "mean_tokens": 1000,
                "mean_duration_ms": 500,
                "train_results": [
                    {"case_id": "t_01", "passed": True, "transcript": "ok"},
                    {"case_id": "t_02", "passed": False, "transcript": "failed t_02"},
                    {"case_id": "h_secret_01", "passed": False, "transcript": "SECRET_HOLDOUT_TRANSCRIPT_505"},
                ],
            },
        )
        # Overfit candidate: perfect train, regressed holdout -> rejected
        r_over = PE.record_candidate(
            state,
            {
                "id": "overfit",
                "parent_ids": ["base"],
                "train_pass_rate": 1.0,
                "holdout_repeats": [0.70, 0.72, 0.71],
                "mean_tokens": 800,
                "mean_duration_ms": 300,
                "train_assertion_bitmask": "111",
            },
        )
        self.assertFalse(r_over["promoted"])
        self.assertEqual(r_over["status"], "rejected_holdout_regression")
        self.assertNotIn("overfit", state["pareto_frontier"])

        # Brief must never contain holdout ids, prompts, assertions, or transcripts
        brief = PE.build_mutation_brief(state, parent_ids=["base"])
        brief_json = json.dumps(brief)
        self.assertTrue(brief["holdout_redacted"])
        self.assertNotIn("h_secret_01", brief_json)
        self.assertNotIn("SECRET_HOLDOUT_PROMPT_XYZ_101", brief_json)
        self.assertNotIn("SECRET_HOLDOUT_ASSERT_909", brief_json)
        self.assertNotIn("SECRET_HOLDOUT_TRANSCRIPT_505", brief_json)
        self.assertEqual(len(PE.audit_brief_for_holdout_leakage(brief, state["dataset"]["holdout"])), 0)

    def test_pe3_map_elites_niches_and_crossover_parents(self) -> None:
        state = PE.init_state(_sample_cases(), min_repeats=3)
        PE.record_candidate(
            state,
            {
                "id": "parent_high",
                "holdout_repeats": [0.90, 0.90, 0.90],
                "mean_tokens": 1200,
                "mean_duration_ms": 600,
                "train_assertion_bitmask": "110",
            },
        )
        # Dominated on tokens/latency/holdout, but holds unique bitmask 001
        r_niche = PE.record_candidate(
            state,
            {
                "id": "parent_niche",
                "holdout_repeats": [0.90, 0.90, 0.90],
                "mean_tokens": 1500,
                "mean_duration_ms": 800,
                "train_assertion_bitmask": "001",
            },
        )
        self.assertTrue(r_niche["niche_won"])
        self.assertEqual(state["map_elites_niches"]["001"], "parent_niche")
        self.assertEqual(state["candidates"]["parent_niche"]["status"], "niche_elite")

        sel = PE.select_crossover_parents(state, strategy="auto")
        self.assertEqual(sel["mode_selected"], "complementary_bitmask")
        self.assertEqual(sel["parent_a"]["id"], "parent_high")
        self.assertEqual(sel["parent_b"]["id"], "parent_niche")
        self.assertEqual(sel["combined_bitmask"], "111")
        self.assertEqual(sel["bitmask_gain"], 1)

        brief = PE.build_mutation_brief(state, parent_ids=["parent_high", "parent_niche"])
        self.assertEqual(brief["brief_kind"], "crossover")
        self.assertEqual(brief["crossover_diff"]["only_parent_b_passes"], ["t_03"])

    def test_pe4_dual_target_snapshot_validate_apply_rollback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tdir = Path(td)
            snaps = tdir / "snapshots"

            skill = tdir / "SKILL.md"
            orig_md = "---\nname: test-skill\ndescription: Clean test skill\n---\n\n# Body\nKeep deterministic.\n"
            skill.write_text(orig_md, encoding="utf-8")
            orig_md_sha = PE.sha256_bytes(skill.read_bytes())

            bad_res = PE.apply_target(skill, "---\nname: only-name\n---\n\nBody", "skill_md", snaps)
            self.assertFalse(bad_res["applied"])
            self.assertTrue(bad_res["rolled_back"])
            self.assertEqual(PE.sha256_bytes(skill.read_bytes()), orig_md_sha)

            good_res = PE.apply_target(
                skill,
                "---\nname: test-skill\ndescription: Updated skill\n---\n\n# Body\nBetter prompt.\n",
                "skill_md",
                snaps,
            )
            self.assertTrue(good_res["applied"])
            rb = PE.rollback_target(skill, good_res["snapshot"])
            self.assertTrue(rb["restored"])
            self.assertEqual(PE.sha256_bytes(skill.read_bytes()), orig_md_sha)

            cfg = tdir / "params.json"
            orig_json = json.dumps({"k": 3, "alpha": 0.5}, sort_keys=True)
            cfg.write_text(orig_json, encoding="utf-8")
            orig_json_sha = PE.sha256_bytes(cfg.read_bytes())
            bounds = {
                "k": {"type": "int", "min": 1, "max": 10},
                "alpha": {"type": "float", "min": 0.0, "max": 1.0},
            }
            bad_cfg = PE.apply_target(cfg, json.dumps({"k": 50, "alpha": 0.5}), "json_config", snaps, bounds=bounds)
            self.assertFalse(bad_cfg["applied"])
            self.assertEqual(PE.sha256_bytes(cfg.read_bytes()), orig_json_sha)

            good_cfg = PE.apply_target(cfg, json.dumps({"k": 5, "alpha": 0.25}), "json_config", snaps, bounds=bounds)
            self.assertTrue(good_cfg["applied"])
            rb_cfg = PE.rollback_target(cfg, good_cfg["snapshot"])
            self.assertTrue(rb_cfg["restored"])
            self.assertEqual(PE.sha256_bytes(cfg.read_bytes()), orig_json_sha)


class ParetoEvolveCLIAndMutantTests(unittest.TestCase):
    def test_cli_subcommands_end_to_end(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tdir = Path(td)
            ds = tdir / "dataset.json"
            state_path = tdir / "archive.json"
            brief_path = tdir / "brief.json"
            ds.write_text(json.dumps(_sample_cases()), encoding="utf-8")

            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = PE.main(["init", "--state", str(state_path), "--dataset", str(ds), "--json"])
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(buf.getvalue())["holdout_count"], 2)

            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = PE.main([
                    "record", "--state", str(state_path),
                    "--id", "c1", "--holdout-repeats", "0.85", "0.86", "0.87",
                    "--tokens", "1200", "--duration-ms", "600", "--bitmask", "110", "--json",
                ])
            self.assertEqual(rc, 0)
            self.assertTrue(json.loads(buf.getvalue())["promoted"])

            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = PE.main([
                    "record", "--state", str(state_path),
                    "--id", "c2", "--holdout-repeats", "0.86", "0.86", "0.86",
                    "--tokens", "700", "--duration-ms", "350", "--bitmask", "001", "--json",
                ])
            self.assertEqual(rc, 0)

            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = PE.main(["select-parents", "--state", str(state_path), "--json"])
            self.assertEqual(rc, 0)
            sel = json.loads(buf.getvalue())
            self.assertEqual(sel["combined_bitmask"], "111")

            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = PE.main(["build-brief", "--state", str(state_path), "--out", str(brief_path), "--json"])
            self.assertEqual(rc, 0)
            brief = json.loads(brief_path.read_text(encoding="utf-8"))
            self.assertTrue(brief["holdout_redacted"])
            self.assertNotIn("SECRET_HOLDOUT_PROMPT_XYZ_101", brief_path.read_text(encoding="utf-8"))

            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = PE.main(["status", "--state", str(state_path), "--json"])
            self.assertEqual(rc, 0)
            st = json.loads(buf.getvalue())
            self.assertEqual(st["candidates_total"], 2)

    def test_benchmark_strict_and_temp_copy_mutants_killed(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = PE.main(["--benchmark", "--json", "--strict"])
        self.assertEqual(rc, 0)
        rep = json.loads(buf.getvalue())
        self.assertEqual(rep["schema"], "pareto-evolve-benchmark.v1")
        self.assertEqual(rep["checks_passed"], rep["checks_total"])
        self.assertGreaterEqual(rep["mutants_killed"], 4)
        self.assertEqual(rep["mutants_killed"], rep["mutants_total"])

        # Also plant 4 source-level mutants in temporary copies and verify each is killed
        orig_bytes = MODULE_PATH.read_bytes()
        orig_hash = hashlib.sha256(orig_bytes).hexdigest()
        orig_text = orig_bytes.decode("utf-8")

        mutants = [
            (
                "src_mutant_noise_gate",
                "enforce_noise_gate: bool = True",
                "enforce_noise_gate: bool = False",
            ),
            (
                "src_mutant_min_repeats",
                "enforce_min_repeats: bool = True",
                "enforce_min_repeats: bool = False",
            ),
            (
                "src_mutant_holdout_no_regression",
                "enforce_holdout_no_regression: bool = True",
                "enforce_holdout_no_regression: bool = False",
            ),
            (
                "src_mutant_zero_leakage",
                "enforce_zero_leakage: bool = True",
                "enforce_zero_leakage: bool = False",
            ),
        ]

        with tempfile.TemporaryDirectory() as td:
            for name, target, replacement in mutants:
                self.assertIn(target, orig_text)
                mp = Path(td) / f"{name}.py"
                mp.write_text(orig_text.replace(target, replacement, 1), encoding="utf-8")
                mod = _load_module(mp, f"test_pe_{name}")
                mrep = mod.run_benchmark()
                self.assertLess(
                    mrep["checks_passed"],
                    mrep["checks_total"],
                    f"source mutant {name} survived clean benchmark checks",
                )

        self.assertEqual(hashlib.sha256(MODULE_PATH.read_bytes()).hexdigest(), orig_hash)


if __name__ == "__main__":
    unittest.main()
