#!/usr/bin/env python3
"""Stdlib-only unit, property, git-replay, and benchmark tests for scripts/patch_commute.py."""
from __future__ import annotations

import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _load_module():
    path = ROOT / "scripts" / "patch_commute.py"
    spec = importlib.util.spec_from_file_location("loop_harness_patch_commute", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


P = _load_module()


class EffectConeExtractionTests(unittest.TestCase):
    def test_python_effect_cone_atoms(self) -> None:
        patch_writer = P.Patch.from_mapping(
            "writer",
            {
                "core/engine.py": (
                    "ALLOWED = frozenset({'a', 'b'})\n"
                    "def run_job(x, retries=2):\n"
                    "    return {'job_status': 'ok', 'elapsed_ms': x}\n",
                    "ALLOWED = frozenset({'a', 'b', 'c'})\n"
                    "def run_job(x, mode, retries=5):\n"
                    "    return {'job_status': 'ok', 'duration_ms': x}\n",
                )
            },
        )
        cone = P.extract_effect_cone(patch_writer)
        self.assertIn("const:engine:ALLOWED", cone.writes)
        self.assertTrue(any(a.startswith("sig:run_job:(2,3,") for a in cone.writes))
        self.assertIn("dict_key:run_job:elapsed_ms", cone.writes)
        self.assertIn("engine.ALLOWED", cone.symbols_changed)
        self.assertIn("engine.run_job", cone.symbols_changed)

        patch_reader = P.Patch.from_mapping(
            "reader",
            {
                "api/jobs.py": (
                    "from core.engine import ALLOWED, run_job\n",
                    "from core.engine import ALLOWED, run_job\n"
                    "def handle(x):\n"
                    "    if 'a' in ALLOWED:\n"
                    "        res = run_job(x)\n"
                    "        return res['elapsed_ms']\n",
                )
            },
        )
        rcone = P.extract_effect_cone(patch_reader)
        self.assertIn("call:run_job:1", rcone.reads)
        self.assertIn("read_const:ALLOWED", rcone.reads)
        self.assertIn("sub_key:elapsed_ms", rcone.reads)
        self.assertIn("dict_key:run_job:elapsed_ms", rcone.reads)

    def test_ts_and_json_effect_cone_extraction(self) -> None:
        ts_patch = P.Patch.from_mapping(
            "ts_writer",
            {
                "web/models.ts": (
                    "export interface Card { cardId: string; subtitleText: string; }\n"
                    "export function renderCard(id: string) { return id; }\n",
                    "export interface Card { cardId: string; summaryLine: string; }\n"
                    "export function renderCard(id: string, locale: string) { return id + locale; }\n",
                )
            },
        )
        tcone = P.extract_effect_cone(ts_patch)
        self.assertIn("ts_field:Card:subtitleText", tcone.writes)
        self.assertTrue(any(a.startswith("ts_sig:renderCard:(2,2,") for a in tcone.writes))

        json_patch = P.Patch.from_mapping(
            "json_writer",
            {
                "config/app.json": (
                    '{"limits": {"daily_cap": 100}, "tiers": ["free", "pro"]}\n',
                    '{"limits": {"weekly_cap": 700}, "tiers": ["free", "pro", "team"]}\n',
                )
            },
        )
        jcone = P.extract_effect_cone(json_patch)
        self.assertIn("json_path:limits.daily_cap", jcone.writes)
        self.assertIn("json_path:tiers", jcone.writes)
        self.assertEqual(len(jcone.allowlist_deltas), 1)
        self.assertEqual(jcone.allowlist_deltas[0].added_items, frozenset({"team"}))


class CommutativityDiamondTests(unittest.TestCase):
    def test_symmetry_of_check_commutativity(self) -> None:
        patch_a = P.Patch.from_mapping(
            "A",
            {
                "core/calc.py": (
                    "def score(a, b):\n    return a + b\n",
                    "def score(a, b, weight):\n    return (a + b) * weight\n",
                )
            },
        )
        patch_b = P.Patch.from_mapping(
            "B",
            {
                "app/view.py": (
                    "from core.calc import score\n",
                    "from core.calc import score\n\ndef show():\n    return score(1, 2)\n",
                )
            },
        )
        v_ab = P.check_commutativity(patch_a, patch_b)
        v_ba = P.check_commutativity(patch_b, patch_a)
        self.assertTrue(v_ab.disjoint_files)
        self.assertEqual(v_ab.verdict, "non_commuting")
        self.assertEqual(v_ba.verdict, "non_commuting")
        self.assertEqual(v_ab.findings[0].direction, "A->B")
        self.assertEqual(v_ba.findings[0].direction, "B->A")

    def test_mutant_sensitivity_breaking_vs_optional_param(self) -> None:
        caller = P.Patch.from_mapping(
            "caller",
            {
                "app/caller.py": (
                    "from core.api import compute\n",
                    "from core.api import compute\n\ndef f():\n    return compute(1, 2)\n",
                )
            },
        )
        breaking = P.Patch.from_mapping(
            "breaking",
            {
                "core/api.py": (
                    "def compute(a, b):\n    return a + b\n",
                    "def compute(a, b, scale):\n    return (a + b) * scale\n",
                )
            },
        )
        safe_optional = P.Patch.from_mapping(
            "safe",
            {
                "core/api.py": (
                    "def compute(a, b):\n    return a + b\n",
                    "def compute(a, b, scale=1):\n    return (a + b) * scale\n",
                )
            },
        )
        self.assertEqual(P.check_commutativity(breaking, caller).verdict, "non_commuting")
        self.assertEqual(P.check_commutativity(safe_optional, caller).verdict, "commutes")

    def test_syntactic_overlap_flagged_explicitly(self) -> None:
        a = P.Patch.from_mapping("A", {"shared.py": ("X = 1\n", "X = 2\n")})
        b = P.Patch.from_mapping("B", {"shared.py": ("X = 1\n", "X = 3\n")})
        v = P.check_commutativity(a, b)
        self.assertFalse(v.disjoint_files)
        self.assertEqual(v.syntactic_overlap_files, ("shared.py",))
        self.assertEqual(v.verdict, "non_commuting")
        self.assertEqual(v.findings[0].hazard_class, "syntactic_file_overlap")

    def test_write_write_lockstep_skew_and_symmetric_control(self) -> None:
        a = P.Patch.from_mapping(
            "A",
            {
                "schema/roles.json": (
                    '{"roles": ["viewer", "editor", "admin"]}\n',
                    '{"roles": ["viewer", "editor", "admin", "auditor"]}\n',
                )
            },
        )
        b_skewed = P.Patch.from_mapping(
            "B_skew",
            {
                "auth/roles.py": (
                    "ROLES = frozenset({'viewer', 'editor', 'admin'})\n",
                    "ROLES = frozenset({'viewer', 'editor', 'admin', 'owner'})\n",
                )
            },
        )
        b_matching = P.Patch.from_mapping(
            "B_match",
            {
                "auth/roles.py": (
                    "ROLES = frozenset({'viewer', 'editor', 'admin'})\n",
                    "ROLES = frozenset({'viewer', 'editor', 'admin', 'auditor'})\n",
                )
            },
        )
        v_skew = P.check_commutativity(a, b_skewed)
        v_match = P.check_commutativity(a, b_matching)
        self.assertEqual(v_skew.verdict, "non_commuting")
        self.assertTrue(any(f.hazard_class == "write_write_lockstep" for f in v_skew.findings))
        self.assertEqual(v_match.verdict, "commutes")


class SyntheticBenchmarkAndGitReplayTests(unittest.TestCase):
    def test_synthetic_benchmark_thresholds_and_cli(self) -> None:
        report = P.run_synthetic_benchmark()
        self.assertEqual(report.total_pairs, 36)
        self.assertEqual(report.collision_pairs, 24)
        self.assertEqual(report.control_pairs, 12)
        self.assertEqual(report.disjoint_verified_pairs, 36)
        self.assertEqual(report.baseline_collisions_caught, 0)
        self.assertGreaterEqual(report.analyzer_recall_pct, 95.0)
        self.assertEqual(report.analyzer_true_positives, 24)
        self.assertEqual(report.analyzer_false_positives, 0)
        self.assertEqual(report.analyzer_fp_rate_pct, 0.0)
        self.assertLess(report.runtime_ms, 250.0)

        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = P.main(["--benchmark", "--json"])
        self.assertEqual(rc, 0)
        parsed = json.loads(buf.getvalue())
        sb = parsed["synthetic_benchmark"]
        self.assertEqual(sb["total_pairs"], 36)
        self.assertEqual(sb["analyzer_true_positives"], 24)
        self.assertEqual(sb["analyzer_false_positives"], 0)

    def test_real_git_merge_clean_while_patch_commute_catches_collision_and_history_replay(self) -> None:
        if shutil.which("git") is None:
            self.fail("git binary required for disjoint merge verification")
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cfg = tmp / "gitconfig"
            cfg.write_text("", encoding="utf-8")
            env = {**os.environ, "GIT_CONFIG_GLOBAL": str(cfg), "GIT_CONFIG_NOSYSTEM": "1"}
            repo = tmp / "repo"
            repo.mkdir()

            def git(*args: str) -> subprocess.CompletedProcess[str]:
                return subprocess.run(
                    ["git", *args],
                    cwd=str(repo),
                    env=env,
                    check=True,
                    capture_output=True,
                    text=True,
                )

            git("init")
            git("config", "user.name", "loop-harness-test")
            git("config", "user.email", "test@example.invalid")
            (repo / "core").mkdir()
            (repo / "app").mkdir()
            (repo / "core" / "pricing.py").write_text(
                "def quote_price(units, unit_cost):\n    return units * unit_cost\n",
                encoding="utf-8",
            )
            (repo / "app" / "checkout.py").write_text(
                "from core.pricing import quote_price\n\ndef existing():\n    return 0\n",
                encoding="utf-8",
            )
            git("add", ".")
            git("commit", "-m", "base")
            base_branch = git("rev-parse", "--abbrev-ref", "HEAD").stdout.strip()

            # Branch A changes signature in core/pricing.py
            git("checkout", "-b", "branch-a")
            (repo / "core" / "pricing.py").write_text(
                "def quote_price(units, unit_cost, currency):\n    return (units * unit_cost, currency)\n",
                encoding="utf-8",
            )
            git("commit", "-am", "add required currency param")

            # Branch B adds 2-arg call in app/checkout.py (disjoint file!)
            git("checkout", base_branch)
            git("checkout", "-b", "branch-b")
            (repo / "app" / "checkout.py").write_text(
                "from core.pricing import quote_price\n\ndef existing():\n    return 0\n\ndef bill(n):\n    return quote_price(n, 10)\n",
                encoding="utf-8",
            )
            git("commit", "-am", "add bill caller")

            # Real git merge succeeds with 0 syntactic conflicts!
            merge_proc = git("merge", "--no-edit", "branch-a")
            self.assertEqual(merge_proc.returncode, 0)

            # Meanwhile, linearizing the two commits in history replay flags the disjoint pair
            git("checkout", base_branch)
            (repo / "core" / "pricing.py").write_text(
                "def quote_price(units, unit_cost, currency):\n    return (units * unit_cost, currency)\n",
                encoding="utf-8",
            )
            git("commit", "-am", "c1: signature change")
            (repo / "app" / "checkout.py").write_text(
                "from core.pricing import quote_price\n\ndef existing():\n    return 0\n\ndef bill(n):\n    return quote_price(n, 10)\n",
                encoding="utf-8",
            )
            git("commit", "-am", "c2: caller in disjoint file")

            head_before = git("rev-parse", "HEAD").stdout.strip()
            status_before = git("status", "--porcelain").stdout

            replay = P.scan_git_history(repo, max_commits=10, window=2, label="temp_repo")
            self.assertEqual(replay["status"], "ok")
            self.assertGreaterEqual(replay["disjoint_pairs_scanned"], 1)
            self.assertGreaterEqual(replay["flagged_pairs"], 1)
            self.assertIn("signature_drift", replay["by_hazard_class"])

            # Verify strictly read-only and anonymized output
            self.assertEqual(git("rev-parse", "HEAD").stdout.strip(), head_before)
            self.assertEqual(git("status", "--porcelain").stdout, status_before)
            serialized = json.dumps(replay)
            self.assertNotIn("core/pricing.py", serialized)
            self.assertNotIn("app/checkout.py", serialized)
            self.assertNotIn("c1: signature change", serialized)


if __name__ == "__main__":
    unittest.main()
