#!/usr/bin/env python3
"""Stdlib-only unit, algebraic property, mutant, and 120-DAG benchmark tests for scripts/causal_bisect.py."""
from __future__ import annotations

import importlib.util
import io
import json
import math
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _load_module():
    path = ROOT / "scripts" / "causal_bisect.py"
    spec = importlib.util.spec_from_file_location("loop_harness_causal_bisect", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


C = _load_module()


def _make_chain_dag(n: int, fault_idx: int | None, call_log: list[str] | None = None):
    nodes = []
    for i in range(n):
        nid = f"n{i}"
        parents = () if i == 0 else (f"n{i - 1}",)
        if i == 0:
            if fault_idx == 0:
                run_fn = lambda inputs: {"bad": True}
            else:
                run_fn = lambda inputs: {"bad": False}
        elif i == fault_idx:
            run_fn = lambda inputs, p=f"n{i - 1}": {"bad": True}
        else:
            run_fn = lambda inputs, p=f"n{i - 1}": {"bad": bool(inputs[p]["bad"])}

        def _make_ref(name: str):
            def _ref():
                if call_log is not None:
                    call_log.append(name)
                return {"bad": False}
            return _ref

        check_fn = (lambda st: not bool(st["bad"])) if i == n - 1 else (lambda st: True)
        nodes.append(
            C.StageNode(
                node_id=nid,
                parents=parents,
                run=run_fn,
                check_contract=check_fn,
                reference_output=_make_ref(nid),
            )
        )
    return C.CausalDAG(nodes, sink_id=f"n{n - 1}")


def _make_symmetric_diamond(mode: str, *, include_dummy: bool = False):
    """Build a symmetric 2-fault diamond: mode='conjunctive' (AND-fault) or 'disjunctive' (OR-fault)."""
    nodes = [
        C.StageNode(
            node_id="src",
            parents=(),
            run=lambda inputs: {"bad": False},
            check_contract=lambda st: True,
            reference_output=lambda: {"bad": False},
        ),
        C.StageNode(
            node_id="a",
            parents=("src",),
            run=lambda inputs: {"bad": True},
            check_contract=lambda st: True,
            reference_output=lambda: {"bad": False},
        ),
        C.StageNode(
            node_id="b",
            parents=("src",),
            run=lambda inputs: {"bad": True},
            check_contract=lambda st: True,
            reference_output=lambda: {"bad": False},
        ),
    ]
    if include_dummy:
        nodes.append(
            C.StageNode(
                node_id="dummy",
                parents=("src",),
                run=lambda inputs: {"bad": False},
                check_contract=lambda st: True,
                reference_output=lambda: {"bad": False},
            )
        )
    merge_parents = ("a", "b", "dummy") if include_dummy else ("a", "b")
    if mode == "conjunctive":
        merge_run = lambda inputs: {"bad": bool(inputs["a"]["bad"]) and bool(inputs["b"]["bad"])}
    else:
        merge_run = lambda inputs: {"bad": bool(inputs["a"]["bad"]) or bool(inputs["b"]["bad"])}

    nodes.append(
        C.StageNode(
            node_id="merge",
            parents=merge_parents,
            run=merge_run,
            check_contract=lambda st: not bool(st["bad"]),
            reference_output=lambda: {"bad": False},
        )
    )
    return C.CausalDAG(nodes, sink_id="merge")


class CausalDAGAndBisectTests(unittest.TestCase):
    def test_dag_validation_rejects_cycles_and_missing_refs(self) -> None:
        n1 = C.StageNode("a", ("b",), lambda i: 1, lambda s: True, lambda: 1)
        n2 = C.StageNode("b", ("a",), lambda i: 1, lambda s: True, lambda: 1)
        with self.assertRaises(ValueError):
            C.CausalDAG([n1, n2], sink_id="b")

        n3 = C.StageNode("a", ("missing",), lambda i: 1, lambda s: True, lambda: 1)
        with self.assertRaises(ValueError):
            C.CausalDAG([n3], sink_id="a")

        n4 = C.StageNode("a", (), lambda i: 1, lambda s: True, lambda: 1)
        with self.assertRaises(ValueError):
            C.CausalDAG([n4], sink_id="unknown")

    def test_chain_bisection_logarithmic_probe_bound_and_oracle_accounting(self) -> None:
        for n in (8, 16, 32):
            bound = math.ceil(math.log2(n)) + 2
            for fault_idx in (0, 1, n // 2, n - 2, n - 1):
                oracle_calls: list[str] = []
                dag = _make_chain_dag(n, fault_idx, call_log=oracle_calls)
                trace = dag.execute()
                self.assertFalse(trace.sink_ok)
                # Executing the failing trace never calls the reference oracle
                self.assertEqual(len(oracle_calls), 0)

                res = C.bisect_actual_cause(dag, trace)
                self.assertEqual(res.actual_causes, (f"n{fault_idx}",))
                self.assertEqual(res.primary_cause, f"n{fault_idx}")
                self.assertTrue(res.sink_restored)
                self.assertTrue(res.ac_verified)
                self.assertLessEqual(res.probes, bound)
                self.assertLessEqual(res.oracle_probes, bound)
                # Exact probe accounting: oracle_probes equals actual oracle invocations
                self.assertEqual(res.oracle_probes, len(oracle_calls))

    def test_healthy_trace_uses_zero_probes(self) -> None:
        oracle_calls: list[str] = []
        dag = _make_chain_dag(16, None, call_log=oracle_calls)
        trace = dag.execute()
        self.assertTrue(trace.sink_ok)
        res = C.bisect_actual_cause(dag, trace)
        self.assertEqual(res.actual_causes, ())
        self.assertEqual(res.probes, 0)
        self.assertEqual(res.oracle_probes, 0)
        self.assertEqual(len(oracle_calls), 0)

    def test_tree_topology_single_fault_logarithmic(self) -> None:
        # 15-node binary tree with single fault at leaf L6
        nodes = []
        fault_node = "t11"
        for i in range(14, -1, -1):
            nid = f"t{i}"
            left_idx = 2 * i + 1
            right_idx = 2 * i + 2
            parents = tuple(f"t{c}" for c in (left_idx, right_idx) if c < 15)
            if not parents:
                run_fn = (lambda inputs: {"bad": True}) if nid == fault_node else (lambda inputs: {"bad": False})
            else:
                run_fn = lambda inputs, ps=parents: {"bad": any(inputs[p]["bad"] for p in ps)}
            nodes.append(
                C.StageNode(
                    node_id=nid,
                    parents=parents,
                    run=run_fn,
                    check_contract=(lambda st: not bool(st["bad"])) if i == 0 else (lambda st: True),
                    reference_output=lambda: {"bad": False},
                )
            )
        dag = C.CausalDAG(nodes, sink_id="t0")
        trace = dag.execute()
        self.assertFalse(trace.sink_ok)
        res = C.bisect_actual_cause(dag, trace)
        self.assertEqual(res.actual_causes, (fault_node,))
        self.assertTrue(res.sink_restored)
        self.assertLessEqual(res.probes, math.ceil(math.log2(15)) + 2)

    def test_both_diamond_modes_localize_both_faults(self) -> None:
        for mode in ("conjunctive", "disjunctive"):
            dag = _make_symmetric_diamond(mode, include_dummy=True)
            trace = dag.execute()
            self.assertFalse(trace.sink_ok)
            res = C.bisect_actual_cause(dag, trace)
            self.assertEqual(frozenset(res.actual_causes), frozenset({"a", "b"}))
            self.assertTrue(res.sink_restored)


class ShapleyAxiomTests(unittest.TestCase):
    def test_efficiency_symmetry_and_dummy_axioms_on_diamonds(self) -> None:
        for mode in ("conjunctive", "disjunctive"):
            dag = _make_symmetric_diamond(mode, include_dummy=True)
            trace = dag.execute()
            phi = C.shapley_fault_attribution(dag, trace, ["a", "b", "dummy", "src"])
            # Efficiency: sum(phi) == 1.0 when restoring candidates fixes sink
            self.assertAlmostEqual(sum(phi.values()), 1.0, places=9)
            # Symmetry: phi_a == phi_b == 0.5
            self.assertAlmostEqual(phi["a"], 0.5, places=9)
            self.assertAlmostEqual(phi["b"], 0.5, places=9)
            # Null-player / dummy axiom: phi_dummy == 0.0 and phi_src == 0.0
            self.assertAlmostEqual(phi["dummy"], 0.0, places=9)
            self.assertAlmostEqual(phi["src"], 0.0, places=9)

    def test_full_coalition_zero_edge_case(self) -> None:
        # Unfixable sink (candidates do not include the faulty sink node) -> v(N) == 0
        dag = _make_chain_dag(6, fault_idx=5)
        trace = dag.execute()
        self.assertFalse(trace.sink_ok)
        phi = C.shapley_fault_attribution(dag, trace, ["n1", "n2", "n3"])
        self.assertEqual(phi, {"n1": 0.0, "n2": 0.0, "n3": 0.0})
        self.assertEqual(C.shapley_fault_attribution(dag, trace, []), {})

    def test_mutant_sensitivity_removing_one_fault_breaks_symmetry(self) -> None:
        # Mutate diamond so only 'a' is faulty (OR-fault merge); Shapley must give phi_a=1.0, phi_b=0.0
        nodes = [
            C.StageNode("src", (), lambda i: {"bad": False}, lambda s: True, lambda: {"bad": False}),
            C.StageNode("a", ("src",), lambda i: {"bad": True}, lambda s: True, lambda: {"bad": False}),
            C.StageNode("b", ("src",), lambda i: {"bad": False}, lambda s: True, lambda: {"bad": False}),
            C.StageNode(
                "merge",
                ("a", "b"),
                lambda i: {"bad": i["a"]["bad"] or i["b"]["bad"]},
                lambda s: not s["bad"],
                lambda: {"bad": False},
            ),
        ]
        dag = C.CausalDAG(nodes, sink_id="merge")
        trace = dag.execute()
        phi = C.shapley_fault_attribution(dag, trace, ["a", "b"])
        self.assertAlmostEqual(phi["a"], 1.0, places=9)
        self.assertAlmostEqual(phi["b"], 0.0, places=9)


class Experiment4ABenchmarkTests(unittest.TestCase):
    def test_120_dag_benchmark_metrics_determinism_and_cli(self) -> None:
        r1 = C.run_dag_benchmark(seed=20261221)
        r2 = C.run_dag_benchmark(seed=20261221)
        self.assertEqual(r1["dags_total"], 120)
        self.assertEqual(r1["strategies"], r2["strategies"])
        self.assertEqual(r1["by_topology"], r2["by_topology"])
        self.assertEqual(r1["by_depth"], r2["by_depth"])

        tail = r1["strategies"]["tail_retry"]
        lin = r1["strategies"]["linear_forward_scan"]
        cbs = r1["strategies"]["causal_bisect_shapley"]

        self.assertEqual(tail["exact_localization_count"], 0)
        self.assertEqual(cbs["exact_localization_count"], 120)
        self.assertEqual(cbs["exact_localization_accuracy_pct"], 100.0)
        self.assertEqual(r1["shapley_efficiency_verified"], 120)

        # O(log N) strictly beats linear scan on mean probes and wasted repair tokens
        self.assertLess(cbs["mean_probes"], lin["mean_probes"])
        self.assertLess(cbs["mean_wasted_repair_tokens"], lin["mean_wasted_repair_tokens"])
        self.assertLess(cbs["mean_wasted_repair_tokens"], tail["mean_wasted_repair_tokens"])

        # Chain bisect max probes bounded by ceil(log2 N) + 2 at every depth
        for depth_n in (8, 16, 32):
            cmax = r1["chain_max_bisect_probes_by_depth"][str(depth_n)]
            self.assertLessEqual(cmax, math.ceil(math.log2(depth_n)) + 2)

        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = C.main(["--benchmark", "--json", "--seed", "20261221"])
        self.assertEqual(rc, 0)
        parsed = json.loads(buf.getvalue())
        self.assertEqual(parsed["dags_total"], 120)
        self.assertEqual(parsed["strategies"]["causal_bisect_shapley"]["exact_localization_accuracy_pct"], 100.0)


if __name__ == "__main__":
    unittest.main()
