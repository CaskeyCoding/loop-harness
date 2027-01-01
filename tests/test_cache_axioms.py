#!/usr/bin/env python3
"""Stdlib-only unit, benchmark, CLI, and planted-mutant tests for scripts/cache_axioms.py."""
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
MODULE_PATH = ROOT / "scripts" / "cache_axioms.py"


def _load_module(path: Path = MODULE_PATH, name: str = "loop_harness_cache_axioms"):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


CA = _load_module()


class CacheAxiomControlTests(unittest.TestCase):
    def test_ca1_volatile_prefix_violations_and_day_bucket_allowance(self) -> None:
        clean = CA.evaluate_ca1(
            "# System Rules\nEffective date: 2026-12-30\nService port: localhost:3000\n"
            "Contrast floor: 4.5:1\n<!-- DYNAMIC_TAIL -->\nNow: 2026-12-30T08:27:26Z (5m ago, pid=8842)"
        )
        self.assertTrue(clean.passed)
        self.assertEqual(len(clean.violations), 0)
        self.assertGreaterEqual(clean.metrics["day_bucketed_dates_allowed"], 1)

        bad_iso = CA.evaluate_ca1("Header 2026-12-30T08:27:26-05:00\n# System Rules")
        self.assertFalse(bad_iso.passed)
        self.assertEqual(bad_iso.violations[0].axiom, "CA-1")
        self.assertEqual(bad_iso.violations[0].kind, "wall_clock_timestamp")

        bad_hhmm = CA.evaluate_ca1("Status refreshed 09:15 UTC\n# System Rules")
        self.assertFalse(bad_hhmm.passed)
        self.assertEqual(bad_hhmm.violations[0].kind, "wall_clock_timestamp")

        bad_age = CA.evaluate_ca1("Cache warm 12s ago and synced 2h ago\n# System Rules")
        self.assertFalse(bad_age.passed)
        self.assertEqual(bad_age.violations[0].kind, "relative_age")
        self.assertEqual(len(bad_age.violations), 2)

        bad_pid_port = CA.evaluate_ca1("Worker pid=44120 bound to 127.0.0.1:52991\n# Rules")
        self.assertFalse(bad_pid_port.passed)
        kinds = {v.kind for v in bad_pid_port.violations}
        self.assertIn("volatile_pid", kinds)
        self.assertIn("ephemeral_port", kinds)

        bad_marker = CA.evaluate_ca1("VOLATILE: ephemeral token\nsession_id=sess_abc123\n# Rules")
        self.assertFalse(bad_marker.passed)
        self.assertTrue(all(v.kind == "volatile_marker" for v in bad_marker.violations))

    def test_ca2_nondeterministic_serialization_and_offsets(self) -> None:
        clean = CA.evaluate_ca2('{"a":1,"b":2}', '{"a":1,"b":2}')
        self.assertTrue(clean.passed)
        self.assertEqual(clean.metrics["shared_prefix_bytes"], 13)
        self.assertEqual(clean.metrics["shared_prefix_ratio"], 1.0)
        self.assertIsNone(clean.metrics["first_divergence_offset"])

        jitter = CA.evaluate_ca2('{"a":1,"b":2}', '{"b":2,"a":1}')
        self.assertFalse(jitter.passed)
        self.assertEqual(jitter.violations[0].axiom, "CA-2")
        self.assertEqual(jitter.violations[0].kind, "dict_set_ordering_jitter")
        self.assertEqual(jitter.metrics["first_divergence_offset"], 2)
        self.assertEqual(jitter.metrics["shared_prefix_bytes"], 2)
        self.assertLess(jitter.metrics["shared_prefix_ratio"], 0.25)

        drift = CA.evaluate_ca2("prefix_stable_v1", "prefix_stable_v2")
        self.assertFalse(drift.passed)
        self.assertEqual(drift.violations[0].kind, "prefix_byte_drift")
        self.assertEqual(drift.metrics["first_divergence_offset"], 15)
        self.assertEqual(drift.metrics["shared_prefix_bytes"], 15)

    def test_ca3_tool_schema_canonical_order_and_cross_run_stability(self) -> None:
        tools_ok = [
            {"description": "A", "inputSchema": {"properties": {"x": {"type": "string"}}, "type": "object"}, "name": "alpha"},
            {"description": "B", "inputSchema": {"properties": {"y": {"type": "integer"}}, "type": "object"}, "name": "beta"},
        ]
        clean = CA.evaluate_ca3(tools_ok, list(tools_ok))
        self.assertTrue(clean.passed)
        self.assertIsNone(clean.metrics["first_divergence_offset"])
        self.assertEqual(clean.metrics["shared_prefix_ratio"], 1.0)

        unsorted_names = CA.evaluate_ca3([tools_ok[1], tools_ok[0]])
        self.assertFalse(unsorted_names.passed)
        self.assertEqual(unsorted_names.violations[0].kind, "non_canonical_tool_order")

        unsorted_keys = CA.evaluate_ca3([{"name": "alpha", "description": "A"}])
        self.assertFalse(unsorted_keys.passed)
        self.assertEqual(unsorted_keys.violations[0].kind, "non_canonical_schema_keys")

        cross_run_drift = CA.evaluate_ca3(tools_ok, [tools_ok[1], tools_ok[0]])
        self.assertFalse(cross_run_drift.passed)
        self.assertEqual(cross_run_drift.violations[0].kind, "tool_order_drift_across_runs")
        self.assertIsNotNone(cross_run_drift.metrics["first_divergence_offset"])

    def test_ca4_tail_isolation_blocks_and_text_markers(self) -> None:
        clean_blocks = CA.evaluate_ca4(
            [
                {"id": "rules", "kind": "system_rules", "content": "Always verify."},
                {"id": "tools", "kind": "tool_schemas", "content": "[]"},
                {"id": "cut", "kind": "cache_breakpoint", "content": ""},
                {"id": "recall", "kind": "recall_digest", "content": "Recent memory."},
                {"id": "ctx", "kind": "additionalContext", "content": "Turn metadata."},
            ]
        )
        self.assertTrue(clean_blocks.passed)

        interleaved = CA.evaluate_ca4(
            [
                {"id": "rules", "kind": "system_rules", "content": "Always verify."},
                {"id": "ctx", "kind": "additionalContext", "content": "Turn metadata."},
                {"id": "tools", "kind": "tool_schemas", "content": "[]"},
            ]
        )
        self.assertFalse(interleaved.passed)
        self.assertEqual(interleaved.violations[0].axiom, "CA-4")
        self.assertEqual(interleaved.violations[0].kind, "dynamic_before_static_anchor")

        before_boundary = CA.evaluate_ca4(
            [
                {"id": "rules", "kind": "system_rules", "content": "Rules."},
                {"id": "recall", "kind": "live_recall", "content": "Digest."},
                {"id": "cut", "kind": "static_boundary", "content": ""},
            ]
        )
        self.assertFalse(before_boundary.passed)
        self.assertEqual(before_boundary.violations[0].kind, "dynamic_before_boundary")

    def test_ca4_recognizes_only_generic_dynamic_markers(self) -> None:
        """Pin the generic names so a project-specific alias cannot return unnoticed."""
        headings = ("Live Recall", "Recall Digest", "Turn Context", "Dynamic Context")
        tags = ("additionalContext", "additional_context", "recall_digest", "live_recall", "dynamic_context")
        markers = [f"# {h}" for h in headings] + [f"<{t}>" for t in tags] + ["additionalContext: x"]
        for marker in markers:
            with self.subTest(marker=marker):
                res = CA.evaluate_ca4(f"{marker}\nnote\n# System Rules\nBe brief.\n")
                self.assertEqual([v.kind for v in res.violations], ["dynamic_before_static_anchor"])

        # Exact sets: adding any project-specific marker, heading or block kind fails here.
        self.assertEqual(
            CA._TEXT_DYNAMIC_MARKER_RE.pattern,
            "(?:" + "|".join(f"<{t}>" for t in tags)
            + r"|\badditionalContext\s*:"
            + r"|^#{1,3}\s+(?:" + "|".join(headings) + r")\b)",
        )
        self.assertEqual(
            CA.DYNAMIC_KINDS,
            {
                "additionalcontext",
                "additional_context",
                "recall_digest",
                "live_recall",
                "turn_context",
                "dynamic",
                "dynamic_tail",
                "dynamic_context",
                "ephemeral",
                "user_turn",
                "session_state",
            },
        )

        # A project-named recall heading or kind gets no special treatment.
        self.assertTrue(CA.evaluate_ca4("# Acme Notes recall\nnote\n# System Rules\nBe brief.\n").passed)
        self.assertTrue(
            CA.evaluate_ca4(
                [{"id": "a", "kind": "acme_notes_recall"}, {"id": "b", "kind": "system_rules"}]
            ).passed
        )


class CacheAxiomsBenchmarkAndCLITests(unittest.TestCase):
    def test_benchmark_28_scenarios_100pct_recall_0pct_fp(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = CA.main(["--benchmark", "--json", "--strict"])
        self.assertEqual(rc, 0)
        rep = json.loads(buf.getvalue())
        self.assertEqual(rep["schema"], "cache-axioms-benchmark.v1")
        self.assertGreaterEqual(rep["scenarios_total"], 24)
        self.assertEqual(rep["scenarios_passed"], rep["scenarios_total"])
        self.assertEqual(rep["recall"], 1.0)
        self.assertEqual(rep["false_positive_rate"], 0.0)
        self.assertEqual(rep["false_negatives"], 0)
        self.assertEqual(rep["false_positives"], 0)

    def test_cli_prefix_a_and_prefix_b_strict_exit_codes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p_a = Path(td) / "a.txt"
            p_b = Path(td) / "b.txt"
            p_a.write_text('{"alpha":1,"beta":2}\n', encoding="utf-8")
            p_b.write_text('{"beta":2,"alpha":1}\n', encoding="utf-8")

            buf = io.StringIO()
            with redirect_stdout(buf):
                rc_bad = CA.main(["--prefix-a", str(p_a), "--prefix-b", str(p_b), "--json", "--strict"])
            self.assertEqual(rc_bad, 1)
            payload = json.loads(buf.getvalue())
            self.assertEqual(payload["schema"], "cache-axioms.v1")
            self.assertFalse(payload["passed"])
            self.assertEqual(payload["axioms"]["CA-2"]["metrics"]["first_divergence_offset"], 2)

            p_b.write_text('{"alpha":1,"beta":2}\n', encoding="utf-8")
            buf2 = io.StringIO()
            with redirect_stdout(buf2):
                rc_ok = CA.main(["--prefix-a", str(p_a), "--prefix-b", str(p_b), "--json", "--strict"])
            self.assertEqual(rc_ok, 0)
            self.assertTrue(json.loads(buf2.getvalue())["passed"])


class PlantedMutantKillTests(unittest.TestCase):
    def test_four_axiom_weakening_mutants_in_temp_copies_are_caught(self) -> None:
        orig_bytes = MODULE_PATH.read_bytes()
        orig_hash = hashlib.sha256(orig_bytes).hexdigest()
        orig_text = orig_bytes.decode("utf-8")

        mutants = [
            (
                "mutant_ca1_disable_relative_age",
                "enforce_relative_age: bool = True",
                "enforce_relative_age: bool = False",
            ),
            (
                "mutant_ca2_disable_prefix_determinism",
                "enforce_prefix_determinism: bool = True",
                "enforce_prefix_determinism: bool = False",
            ),
            (
                "mutant_ca3_disable_cross_run_tools",
                "enforce_cross_run_tools: bool = True",
                "enforce_cross_run_tools: bool = False",
            ),
            (
                "mutant_ca4_disable_tail_isolation",
                "enforce_tail_isolation: bool = True",
                "enforce_tail_isolation: bool = False",
            ),
        ]

        killed = 0
        with tempfile.TemporaryDirectory() as td:
            for name, target, replacement in mutants:
                self.assertIn(target, orig_text, f"mutant anchor missing for {name}")
                mutated_path = Path(td) / f"{name}.py"
                mutated_path.write_text(orig_text.replace(target, replacement, 1), encoding="utf-8")
                mod = _load_module(mutated_path, f"test_mutant_{name}")
                rep = mod.run_benchmark()
                self.assertGreater(
                    rep["false_negatives"],
                    0,
                    f"mutant {name} survived benchmark without false negatives",
                )
                killed += 1

        self.assertEqual(killed, 4)
        self.assertEqual(hashlib.sha256(MODULE_PATH.read_bytes()).hexdigest(), orig_hash)


if __name__ == "__main__":
    unittest.main()
