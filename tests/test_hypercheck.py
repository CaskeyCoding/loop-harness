#!/usr/bin/env python3
"""Stdlib-only unit tests and Experiment 1.1 benchmark verification for scripts/hypercheck.py."""
from __future__ import annotations

import importlib.util
import io
import json
import math
import random
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _load_module():
    path = ROOT / "scripts" / "hypercheck.py"
    spec = importlib.util.spec_from_file_location("loop_harness_hypercheck", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


H = _load_module()


class HypercheckCombinatorTests(unittest.TestCase):
    def test_check_monotonic_pass_and_counterexample_witness(self) -> None:
        res = H.check_monotonic(
            fn=lambda x: 2 * x + 1,
            gen_pair=lambda rng: (a := rng.randint(-50, 50), a + rng.randint(0, 20)),
            le_in=lambda a, b: a <= b,
            le_out=lambda y1, y2: y1 <= y2,
            trials=200,
            seed=7,
        )
        self.assertTrue(res.passed)
        self.assertEqual(res.witnesses, 200)
        self.assertEqual(res.seed, 7)

        # Non-monotonic step function: drops at x >= 10
        def buggy(x: int) -> int:
            return x if x < 10 else 0

        with self.assertRaises(H.HypercheckFailure) as ctx:
            H.check_monotonic(
                fn=buggy,
                gen_pair=lambda rng: (a := rng.randint(0, 15), a + rng.randint(1, 15)),
                le_in=lambda a, b: a <= b,
                le_out=lambda y1, y2: y1 <= y2,
                trials=200,
                seed=7,
            )
        exc = ctx.exception
        self.assertEqual(exc.property_name, "monotonic")
        self.assertEqual(exc.seed, 7)
        self.assertEqual(exc.witness, (exc.x, exc.x_prime, exc.y, exc.y_prime))
        self.assertLessEqual(exc.x, exc.x_prime)
        self.assertGreater(exc.y, exc.y_prime)
        # Shrinking narrows integer witness to adjacent boundary (9, 10)
        self.assertEqual(exc.x_prime - exc.x, 1)

    def test_check_permutation_invariant_pass_and_fail(self) -> None:
        def permute(seq: list[int], rng: random.Random) -> list[int]:
            out = list(seq)
            rng.shuffle(out)
            return out

        res = H.check_permutation_invariant(
            fn=lambda xs: sorted(xs),
            gen_seq=lambda rng: [rng.randint(0, 20) for _ in range(6)],
            permute=permute,
            trials=150,
            seed=11,
        )
        self.assertTrue(res.passed)
        self.assertEqual(res.witnesses, 150)

        with self.assertRaises(H.HypercheckFailure) as ctx:
            H.check_permutation_invariant(
                fn=lambda xs: xs[0] if xs else None,
                gen_seq=lambda rng: [rng.randint(0, 50) for _ in range(5)],
                permute=permute,
                trials=150,
                seed=11,
            )
        exc = ctx.exception
        self.assertEqual(exc.property_name, "permutation_invariant")
        self.assertEqual(exc.seed, 11)
        self.assertNotEqual(exc.y, exc.y_prime)

    def test_check_idempotent_pass_and_shrunk_counterexample(self) -> None:
        res = H.check_idempotent(
            fn=lambda s: s.strip().lower(),
            gen_one=lambda rng: f"  {rng.choice(('AbC', 'xYz', 'TEST'))}  ",
            trials=100,
            seed=19,
        )
        self.assertTrue(res.passed)
        self.assertEqual(res.witnesses, 100)

        with self.assertRaises(H.HypercheckFailure) as ctx:
            H.check_idempotent(
                fn=lambda s: s.replace(":", "::"),
                gen_one=lambda rng: f"prefix{rng.choice((':', 'a:b', '::'))}suffix",
                trials=100,
                seed=19,
            )
        exc = ctx.exception
        self.assertEqual(exc.property_name, "idempotent")
        self.assertEqual(exc.x, ":")
        self.assertEqual(exc.x_prime, "::")
        self.assertEqual(exc.y, "::")
        self.assertEqual(exc.y_prime, "::::")

    def test_check_conserved_pass_and_drift_or_nan_fail(self) -> None:
        def rebalance(xs: list[float]) -> list[float]:
            total = sum(xs)
            return [total / len(xs)] * len(xs)

        res = H.check_conserved(
            fn=rebalance,
            gen_one=lambda rng: [rng.uniform(1.0, 10.0) for _ in range(4)],
            total_fn=sum,
            tol=1e-9,
            trials=100,
            seed=23,
        )
        self.assertTrue(res.passed)

        with self.assertRaises(H.HypercheckFailure) as ctx:
            H.check_conserved(
                fn=lambda xs: [x * 0.95 for x in xs],
                gen_one=lambda rng: [rng.uniform(1.0, 10.0) for _ in range(3)],
                total_fn=sum,
                tol=1e-9,
                trials=50,
                seed=23,
            )
        self.assertEqual(ctx.exception.property_name, "conserved")
        self.assertGreater(abs(ctx.exception.y_prime - ctx.exception.x_prime), 1e-9)

        with self.assertRaises(H.HypercheckFailure):
            H.check_conserved(
                fn=lambda xs: [float("nan") for _ in xs],
                gen_one=lambda rng: [1.0, 2.0],
                total_fn=sum,
                tol=1e-9,
                trials=10,
                seed=23,
            )

    def test_check_non_interference_pass_and_minimal_leak_witness(self) -> None:
        def safe_view(pub: list[str], secrets: list[str]) -> dict[str, object]:
            return {"public": sorted(pub), "secret_count": len(secrets)}

        res = H.check_non_interference(
            fn=safe_view,
            gen_pub=lambda rng: [f"/p{rng.randint(1, 5)}"],
            gen_secret_pair=lambda rng: ([], [f"/secret/{rng.randint(1, 9)}", "/admin"]),
            project_public=lambda out: out["public"],
            trials=100,
            seed=29,
        )
        self.assertTrue(res.passed)

        def leaky_view(pub: list[str], secrets: list[str]) -> dict[str, object]:
            leaked = [s for s in secrets if s.startswith("//admin")]
            return {"public": sorted(pub + leaked)}

        with self.assertRaises(H.HypercheckFailure) as ctx:
            H.check_non_interference(
                fn=leaky_view,
                gen_pub=lambda rng: ["/blog/a"],
                gen_secret_pair=lambda rng: ([], ["/ok", "//admin/kpis", "/other"]),
                project_public=lambda out: out["public"],
                trials=50,
                seed=29,
            )
        exc = ctx.exception
        self.assertEqual(exc.property_name, "non_interference")
        # Shrunk to single leaking secret row
        self.assertEqual(exc.x_prime[1], ["//admin/kpis"])
        self.assertNotEqual(exc.y, exc.y_prime)

    def test_vacuity_rejection_and_mutant_adequacy(self) -> None:
        # 0 witnesses -> VacuityError in check_monotonic
        with self.assertRaises(H.VacuityError) as vac_ctx:
            H.check_monotonic(
                fn=lambda x: x,
                gen_pair=lambda rng: (10, 5),
                le_in=lambda a, b: a <= b,
                le_out=lambda y1, y2: y1 <= y2,
                trials=50,
                seed=0,
            )
        self.assertEqual(vac_ctx.exception.witnesses, 0)

        # 0 active witnesses in verify_spec_adequacy predicate mode -> VacuityError
        with self.assertRaises(H.VacuityError) as pred_vac:
            H.verify_spec_adequacy(
                contract=lambda fn, x: fn(x) >= 0,
                subject_fn=lambda x: x,
                mutants=[("negate", lambda x: -x)],
                min_witnesses=5,
                precondition=lambda x: x > 100,
                samples=[1, 2, 3],
            )
        self.assertEqual(pred_vac.exception.witnesses, 0)

        # Surviving mutant -> AdequacyError naming surviving mutant
        def weak_contract(fn):
            return H.check_monotonic(
                fn=fn,
                gen_pair=lambda rng: (a := rng.randint(0, 5), a + rng.randint(0, 5)),
                le_in=lambda a, b: a <= b,
                le_out=lambda y1, y2: y1 <= y2,
                trials=50,
                seed=3,
            )

        with self.assertRaises(H.AdequacyError) as adq_ctx:
            H.verify_spec_adequacy(
                weak_contract,
                subject_fn=lambda x: x,
                mutants=[
                    ("killed_negate", lambda x: -x),
                    ("surviving_shift", lambda x: x + 1),
                ],
                min_witnesses=20,
            )
        self.assertEqual(adq_ctx.exception.surviving_mutants, ("surviving_shift",))
        self.assertEqual(adq_ctx.exception.killed_mutants, ("killed_negate",))
        self.assertTrue(math.isclose(adq_ctx.exception.kill_rate, 0.5))

        # 100% mutant kill -> AdequacyReport
        report = H.verify_spec_adequacy(
            contract=lambda fn, x: fn(x) == x * 2,
            subject_fn=lambda x: x * 2,
            mutants=[
                ("plus_one", lambda x: x * 2 + 1),
                ("identity", lambda x: x),
            ],
            min_witnesses=5,
            precondition=lambda x: x > 0,
            samples=range(-5, 10),
        )
        self.assertEqual(report.witnesses, 9)
        self.assertEqual(report.kill_rate, 1.0)
        self.assertEqual(report.surviving_mutants, ())

    def test_determinism_by_seed(self) -> None:
        def buggy(x: int) -> int:
            return -x if x == 17 else x

        def run_once(seed: int) -> tuple:
            try:
                H.check_monotonic(
                    fn=buggy,
                    gen_pair=lambda rng: (
                        a := rng.randint(0, 20),
                        a + rng.randint(0, 20),
                    ),
                    le_in=lambda a, b: a <= b,
                    le_out=lambda y1, y2: y1 <= y2,
                    trials=500,
                    seed=seed,
                )
            except H.HypercheckFailure as exc:
                return (exc.trial_index, exc.witness, exc.seed)
            self.fail("Expected HypercheckFailure")

        first = run_once(seed=42)
        second = run_once(seed=42)
        self.assertEqual(first, second)


class Experiment11BenchmarkTests(unittest.TestCase):
    def test_twelve_kernel_benchmark_metrics_and_cli(self) -> None:
        report = H.run_benchmark()
        self.assertEqual(report.kernels_total, 12)
        self.assertEqual(report.point_tests_passed_green, 12)
        self.assertEqual(report.point_test_line_coverage_pct, 100.0)
        self.assertEqual(report.hypercheck_bugs_caught, 12)
        self.assertEqual(report.fixed_kernels_verified, 12)
        self.assertEqual(report.mutant_kill_rate_pct, 100.0)
        self.assertGreaterEqual(report.mutants_total, 24)
        self.assertGreater(report.runtime_ms, 0.0)

        for kernel in report.kernels:
            self.assertTrue(kernel.point_test_passed_green, kernel.kernel_id)
            self.assertEqual(kernel.point_test_line_coverage_pct, 100.0, kernel.kernel_id)
            self.assertTrue(kernel.hypercheck_caught_bug, kernel.kernel_id)
            self.assertTrue(kernel.hypercheck_fixed_passed, kernel.kernel_id)
            self.assertEqual(kernel.mutants_killed, kernel.mutants_total, kernel.kernel_id)

        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = H.main(["--benchmark", "--json"])
        self.assertEqual(rc, 0)
        parsed = json.loads(buf.getvalue())
        self.assertEqual(parsed["kernels_total"], 12)
        self.assertEqual(parsed["hypercheck_bugs_caught"], 12)
        self.assertEqual(parsed["point_test_line_coverage_pct"], 100.0)
        self.assertEqual(parsed["mutant_kill_rate_pct"], 100.0)


if __name__ == "__main__":
    unittest.main()
