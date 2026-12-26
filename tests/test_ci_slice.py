#!/usr/bin/env python3
"""Stdlib-only unit, property, benchmark, mutant, and CLI tests for scripts/ci_slice.py."""
from __future__ import annotations

import importlib.util
import io
import json
import os
import random
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _load_module():
    path = ROOT / "scripts" / "ci_slice.py"
    spec = importlib.util.spec_from_file_location("loop_harness_ci_slice", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


CS = _load_module()


class PythonFixtureSlicingTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.repo = Path(self._td.name)
        CS.build_synthetic_python_repo(self.repo)
        self.graph = CS.build_dependency_graph(self.repo)

    def tearDown(self) -> None:
        self._td.cleanup()

    def test_leaf_and_transitive_multi_hop_closure(self) -> None:
        res = CS.compute_slice(self.graph, ["src/pkg/math_leaf.py"])
        self.assertEqual(res["schema"], CS.SCHEMA_VERSION)
        self.assertEqual(res["mode"], "sliced")
        self.assertEqual(
            res["selected_unit_tests"],
            ["tests/test_math.py", "tests/test_pkg_reexport.py", "tests/test_service.py"],
        )
        self.assertNotIn("tests/test_isolated.py", res["selected_unit_tests"])
        self.assertNotIn("tests/test_helper_importlib.py", res["selected_unit_tests"])
        self.assertGreater(res["pruned_unit_pct"], 0.0)
        # Witness path for 3-hop service test goes math_leaf -> core -> service -> test_service
        self.assertEqual(
            res["witness_paths"]["tests/test_service.py"],
            [
                "src/pkg/math_leaf.py",
                "src/pkg/core.py",
                "src/pkg/service.py",
                "tests/test_service.py",
            ],
        )

    def test_subprocess_cli_and_importlib_references(self) -> None:
        res_cli = CS.compute_slice(self.graph, ["scripts/cli_tool.py"])
        self.assertEqual(res_cli["mode"], "sliced")
        self.assertEqual(res_cli["selected_unit_tests"], ["tests/test_cli_subprocess.py"])
        self.assertEqual(
            res_cli["witness_paths"]["tests/test_cli_subprocess.py"],
            ["scripts/cli_tool.py", "tests/test_cli_subprocess.py"],
        )

        res_imp = CS.compute_slice(self.graph, ["tooling/helper_mod.py"])
        self.assertEqual(res_imp["mode"], "sliced")
        self.assertEqual(res_imp["selected_unit_tests"], ["tests/test_helper_importlib.py"])

    def test_cs1_global_roots_and_unknown_extension_escalation(self) -> None:
        roots = [
            "pyproject.toml",
            "setup.cfg",
            "requirements-dev.txt",
            "tests/conftest.py",
            "settings.json",
            "tooling/local_ci.py",
            "scripts/local_ci.py",
            ".github/workflows/ci.yml",
            "deploy/migrate.sql",
            "scripts/run.sh",
        ]
        for path in roots:
            res = CS.compute_slice(self.graph, [path])
            self.assertEqual(res["mode"], "full", f"expected full escalation for {path}")
            self.assertTrue(res["escalation_reasons"], f"missing escalation reason for {path}")
            self.assertEqual(res["selected_unit_tests"], list(self.graph.unit_tests))
            self.assertEqual(res["pruned_unit_pct"], 0.0)

    def test_docs_only_diff_prunes_all_tests(self) -> None:
        res = CS.compute_slice(self.graph, ["README.md", "docs/guide.md"])
        self.assertEqual(res["mode"], "docs_only")
        self.assertEqual(res["selected_unit_tests"], [])
        self.assertEqual(res["selected_e2e_tests"], [])
        self.assertEqual(res["pruned_unit_pct"], 100.0)


class NextJsFixtureSlicingTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.repo = Path(self._td.name)
        CS.build_synthetic_nextjs_repo(self.repo)
        # Add extra modules exercising export-from, dynamic import(), require(), CSS, and index.ts
        extra = {
            "src/lib/barrel/helper.ts": "export const val = 42;\n",
            "src/lib/barrel/index.ts": "export { val } from './helper';\n",
            "src/lib/theme.css": ".box { color: red; }\n",
            "src/lib/lazyLoader.ts": (
                "import './theme.css';\n"
                "export async function load() { return import('./barrel'); }\n"
                "export const req = require('./math');\n"
            ),
            "tests/unit/lazyLoader.test.ts": (
                "import { load } from '@/lib/lazyLoader';\n"
                "export const run = load;\n"
            ),
        }
        for rel, content in extra.items():
            target = self.repo / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
        self.graph = CS.build_dependency_graph(self.repo)

    def tearDown(self) -> None:
        self._td.cleanup()

    def test_export_from_dynamic_import_require_css_and_index_resolution(self) -> None:
        res_barrel = CS.compute_slice(self.graph, ["src/lib/barrel/helper.ts"])
        self.assertEqual(res_barrel["mode"], "sliced")
        self.assertEqual(res_barrel["selected_unit_tests"], ["tests/unit/lazyLoader.test.ts"])
        self.assertEqual(res_barrel["selected_e2e_tests"], [])

        res_css = CS.compute_slice(self.graph, ["src/lib/theme.css"])
        self.assertEqual(res_css["mode"], "sliced")
        self.assertEqual(res_css["selected_unit_tests"], ["tests/unit/lazyLoader.test.ts"])

        res_req = CS.compute_slice(self.graph, ["src/lib/math.ts"])
        self.assertEqual(
            res_req["selected_unit_tests"],
            ["tests/unit/lazyLoader.test.ts", "tests/unit/math.test.ts"],
        )

    def test_route_to_e2e_mapping_and_content_blog_not_docs_only(self) -> None:
        res_metrics = CS.compute_slice(self.graph, ["src/lib/format.ts"])
        self.assertEqual(res_metrics["mode"], "sliced")
        self.assertEqual(res_metrics["selected_unit_tests"], ["tests/unit/metricCard.test.tsx"])
        self.assertEqual(res_metrics["selected_e2e_tests"], ["tests/e2e/metrics.spec.ts"])
        self.assertEqual(
            res_metrics["witness_paths"]["tests/e2e/metrics.spec.ts"],
            [
                "src/lib/format.ts",
                "src/components/MetricCard.tsx",
                "src/app/lab/metrics/page.tsx",
                "tests/e2e/metrics.spec.ts",
            ],
        )

        # Route group (viz) maps src/app/lab/(viz)/atlas/page.tsx -> /lab/atlas
        res_atlas = CS.compute_slice(self.graph, ["src/lib/atlasData.ts"])
        self.assertEqual(res_atlas["selected_e2e_tests"], ["tests/e2e/atlas.spec.ts"])

        # content/blog/*.md is tested content, never docs_only
        res_blog = CS.compute_slice(self.graph, ["content/blog/hello.md"])
        self.assertEqual(res_blog["mode"], "sliced")
        self.assertEqual(res_blog["selected_unit_tests"], ["tests/unit/blogIndex.test.ts"])
        self.assertEqual(res_blog["selected_e2e_tests"], ["tests/e2e/blog-post.spec.ts"])

        # Pure docs outside content/blog -> docs_only
        res_docs = CS.compute_slice(self.graph, ["README.md", "docs/notes.md"])
        self.assertEqual(res_docs["mode"], "docs_only")
        self.assertEqual(res_docs["selected_unit_tests"], [])
        self.assertEqual(res_docs["selected_e2e_tests"], [])

    def test_cs1_frontend_global_roots(self) -> None:
        for path in (
            "package.json",
            "package-lock.json",
            "tsconfig.json",
            "next.config.ts",
            "playwright.config.ts",
            "vitest.config.ts",
            "src/app/layout.tsx",
            "src/app/globals.css",
        ):
            res = CS.compute_slice(self.graph, [path])
            self.assertEqual(res["mode"], "full", f"expected full for {path}")
            self.assertEqual(res["selected_unit_tests"], list(self.graph.unit_tests))
            self.assertEqual(res["selected_e2e_tests"], list(self.graph.e2e_tests))


class CS3JoinSemilatticePropertyTests(unittest.TestCase):
    def test_homomorphism_across_32_random_subset_pairs(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            py_root = Path(td) / "py"
            ts_root = Path(td) / "ts"
            CS.build_synthetic_python_repo(py_root)
            CS.build_synthetic_nextjs_repo(ts_root)
            graphs = [
                CS.build_dependency_graph(py_root),
                CS.build_dependency_graph(ts_root),
            ]
            rng = random.Random(20261225)
            checked_pairs = 0

            for graph in graphs:
                pool = list(graph.all_files)
                for _ in range(16):
                    k_a = rng.randint(0, 4)
                    k_b = rng.randint(0, 4)
                    a_files = rng.sample(pool, k_a)
                    b_files = rng.sample(pool, k_b)

                    slice_a = CS.compute_slice(graph, a_files)
                    slice_b = CS.compute_slice(graph, b_files)
                    joined = CS.merge_slices(slice_a, slice_b)
                    direct = CS.compute_slice(graph, sorted(set(a_files) | set(b_files)))

                    for key in (
                        "mode",
                        "changed_files",
                        "escalation_reasons",
                        "impacted_modules",
                        "selected_unit_tests",
                        "selected_e2e_tests",
                        "total_unit_tests",
                        "total_e2e_tests",
                        "pruned_unit_pct",
                        "pruned_e2e_pct",
                    ):
                        self.assertEqual(
                            joined[key],
                            direct[key],
                            f"CS-3 mismatch on {key} for A={a_files}, B={b_files}",
                        )

                    # Commutativity and idempotence
                    rev_joined = CS.merge_slices(slice_b, slice_a)
                    self.assertEqual(joined["mode"], rev_joined["mode"])
                    self.assertEqual(joined["selected_unit_tests"], rev_joined["selected_unit_tests"])
                    self.assertEqual(joined["selected_e2e_tests"], rev_joined["selected_e2e_tests"])
                    idem = CS.merge_slices(slice_a, slice_a)
                    self.assertEqual(idem["mode"], slice_a["mode"])
                    self.assertEqual(idem["selected_unit_tests"], slice_a["selected_unit_tests"])
                    checked_pairs += 1

            self.assertGreaterEqual(checked_pairs, 32)


class PlantedMutantKillTests(unittest.TestCase):
    def test_six_of_six_soundness_weakening_mutants_killed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            py_root = Path(td) / "py"
            ts_root = Path(td) / "ts"
            CS.build_synthetic_python_repo(py_root)
            CS.build_synthetic_nextjs_repo(ts_root)

            def _eval(repo: Path, changed: list[str], opts: CS.SliceOptions) -> dict:
                g = CS.build_dependency_graph(repo, options=opts)
                return CS.compute_slice(g, changed, options=opts)

            canonical = CS.SliceOptions()
            mutants = [
                (
                    "mutant_1_drop_cs1_global_root",
                    lambda: _eval(ts_root, ["package.json"], canonical)["mode"] == "full",
                    lambda: _eval(
                        ts_root,
                        ["package.json"],
                        CS.SliceOptions(enable_cs1_global_root=False),
                    )["mode"] == "full",
                ),
                (
                    "mutant_2_depth1_only_no_transitive",
                    lambda: "tests/test_service.py"
                    in _eval(py_root, ["src/pkg/math_leaf.py"], canonical)["selected_unit_tests"],
                    lambda: "tests/test_service.py"
                    in _eval(
                        py_root,
                        ["src/pkg/math_leaf.py"],
                        CS.SliceOptions(enable_transitive_closure=False),
                    )["selected_unit_tests"],
                ),
                (
                    "mutant_3_drop_at_alias",
                    lambda: "tests/unit/metricCard.test.tsx"
                    in _eval(ts_root, ["src/lib/format.ts"], canonical)["selected_unit_tests"],
                    lambda: "tests/unit/metricCard.test.tsx"
                    in _eval(
                        ts_root,
                        ["src/lib/format.ts"],
                        CS.SliceOptions(enable_at_alias=False),
                    )["selected_unit_tests"],
                ),
                (
                    "mutant_4_drop_subprocess_cli_refs",
                    lambda: "tests/test_cli_subprocess.py"
                    in _eval(py_root, ["scripts/cli_tool.py"], canonical)["selected_unit_tests"],
                    lambda: "tests/test_cli_subprocess.py"
                    in _eval(
                        py_root,
                        ["scripts/cli_tool.py"],
                        CS.SliceOptions(enable_subprocess_cli_refs=False),
                    )["selected_unit_tests"],
                ),
                (
                    "mutant_5_drop_e2e_route_mapping",
                    lambda: "tests/e2e/metrics.spec.ts"
                    in _eval(ts_root, ["src/components/MetricCard.tsx"], canonical)["selected_e2e_tests"],
                    lambda: "tests/e2e/metrics.spec.ts"
                    in _eval(
                        ts_root,
                        ["src/components/MetricCard.tsx"],
                        CS.SliceOptions(enable_e2e_route_mapping=False),
                    )["selected_e2e_tests"],
                ),
                (
                    "mutant_6_ignore_unknown_extensions",
                    lambda: _eval(py_root, ["deploy/migrate.sql"], canonical)["mode"] == "full",
                    lambda: _eval(
                        py_root,
                        ["deploy/migrate.sql"],
                        CS.SliceOptions(escalate_unknown_extensions=False),
                    )["mode"] == "full",
                ),
            ]

            killed = 0
            for name, canonical_ok, mutant_ok in mutants:
                self.assertTrue(canonical_ok(), f"canonical engine failed soundness check for {name}")
                self.assertFalse(mutant_ok(), f"mutant {name} was not killed")
                if canonical_ok() and not mutant_ok():
                    killed += 1

            self.assertEqual(killed, 6)


class BenchmarkAndCLITests(unittest.TestCase):
    def test_24_scenario_benchmark_100_percent_recall(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = CS.main(["--benchmark", "--json", "--strict"])
        self.assertEqual(rc, 0)
        rep = json.loads(buf.getvalue())
        self.assertEqual(rep["schema"], CS.BENCHMARK_SCHEMA_VERSION)
        self.assertEqual(rep["scenarios_total"], 24)
        self.assertEqual(rep["scenarios_passed"], 24)
        self.assertEqual(rep["false_negatives"], 0)
        self.assertEqual(rep["recall"], 1.0)
        self.assertGreater(rep["mean_non_full_unit_pruned_pct"], 50.0)
        self.assertGreater(rep["mean_non_full_e2e_pruned_pct"], 50.0)

        text_buf = io.StringIO()
        with redirect_stdout(text_buf):
            rc_txt = CS.main(["--benchmark"])
        self.assertEqual(rc_txt, 0)
        self.assertIn("24/24", text_buf.getvalue())

    def test_cli_git_diff_and_replay_commits(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "git_demo"
            CS.build_synthetic_python_repo(repo)
            cfg = Path(td) / "gitconfig"
            cfg.write_text("", encoding="utf-8")
            env = {**os.environ, "GIT_CONFIG_GLOBAL": str(cfg), "GIT_CONFIG_NOSYSTEM": "1"}

            def _git(*args: str) -> None:
                subprocess.run(
                    ["git", *args],
                    cwd=str(repo),
                    env=env,
                    check=True,
                    capture_output=True,
                    text=True,
                )

            _git("init", "-b", "main")
            _git("config", "user.name", "ci-slice-test")
            _git("config", "user.email", "test@example.invalid")
            _git("add", ".")
            _git("commit", "-m", "initial")

            (repo / "README.md").write_text("# Updated docs\n", encoding="utf-8")
            _git("commit", "-am", "docs update")

            (repo / "src" / "pkg" / "isolated.py").write_text(
                "def ping():\n    return 'pong2'\n", encoding="utf-8"
            )
            _git("commit", "-am", "leaf edit")

            buf_slice = io.StringIO()
            with redirect_stdout(buf_slice):
                rc = CS.main(
                    ["--repo", str(repo), "--base", "HEAD~1", "--head", "HEAD", "--json", "--strict"]
                )
            self.assertEqual(rc, 0)
            data = json.loads(buf_slice.getvalue())
            self.assertEqual(data["mode"], "sliced")
            self.assertIn("tests/test_isolated.py", data["selected_unit_tests"])

            # --strict exits 1 on CS-1 full escalation
            buf_strict = io.StringIO()
            with redirect_stdout(buf_strict):
                rc_full = CS.main(["--repo", str(repo), "--files", "pyproject.toml", "--json", "--strict"])
            self.assertEqual(rc_full, 1)
            self.assertEqual(json.loads(buf_strict.getvalue())["mode"], "full")

            # --replay-commits
            buf_replay = io.StringIO()
            with redirect_stdout(buf_replay):
                rc_rep = CS.main(["--repo", str(repo), "--replay-commits", "2", "--json"])
            self.assertEqual(rc_rep, 0)
            rep = json.loads(buf_replay.getvalue())
            self.assertEqual(rep["commits_analyzed"], 2)
            self.assertEqual(rep["mode_counts"]["docs_only"], 1)
            self.assertEqual(rep["mode_counts"]["sliced"], 1)


if __name__ == "__main__":
    unittest.main()
