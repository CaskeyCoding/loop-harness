#!/usr/bin/env python3
"""hypercheck.py - stdlib-only relational hyperproperty and mutant-adequacy verifier.

Provides deterministic relational combinators (monotonicity, permutation
invariance, idempotence, conservation, non-interference), fail-closed
non-vacuity and mutant-killing adequacy checks, and a built-in 12-kernel
benchmark comparing 0D point tests against relational hyperchecks.

Stdlib-only. Zero external runtime dependencies.
"""
from __future__ import annotations

import argparse
import dis
import json
import math
import posixpath
import random
import re
import sys
import time
import urllib.parse
from collections.abc import Callable, Iterable, Sequence
from dataclasses import asdict, dataclass
from decimal import Decimal
from typing import Any


class HypercheckFailure(AssertionError):
    """Raised when a relational hyperproperty finds a counterexample witness."""

    def __init__(
        self,
        *,
        property_name: str,
        x: Any,
        x_prime: Any,
        y: Any,
        y_prime: Any,
        seed: int,
        trial_index: int = 0,
        detail: str = "",
    ) -> None:
        self.property_name = property_name
        self.x = x
        self.x_prime = x_prime
        self.y = y
        self.y_prime = y_prime
        self.seed = seed
        self.trial_index = trial_index
        self.detail = detail
        self.witness = (x, x_prime, y, y_prime)
        suffix = f" ({detail})" if detail else ""
        super().__init__(
            f"Hypercheck '{property_name}' failed at trial #{trial_index} "
            f"(seed={seed}){suffix}.\n"
            f"  x       = {x!r}\n"
            f"  x_prime = {x_prime!r}\n"
            f"  y       = {y!r}\n"
            f"  y_prime = {y_prime!r}"
        )


class VacuityError(AssertionError):
    """Raised when a contract precondition fires fewer than min_witnesses times."""

    def __init__(
        self,
        message: str,
        *,
        witnesses: int = 0,
        min_witnesses: int = 1,
    ) -> None:
        self.witnesses = witnesses
        self.min_witnesses = min_witnesses
        super().__init__(message)


class AdequacyError(AssertionError):
    """Raised when mutant-killing adequacy falls below 100% or no mutants are given."""

    def __init__(
        self,
        message: str,
        *,
        surviving_mutants: tuple[str, ...] = (),
        killed_mutants: tuple[str, ...] = (),
        witnesses: int = 0,
    ) -> None:
        self.surviving_mutants = surviving_mutants
        self.killed_mutants = killed_mutants
        self.total_mutants = len(surviving_mutants) + len(killed_mutants)
        self.kill_rate = (
            len(killed_mutants) / self.total_mutants if self.total_mutants else 0.0
        )
        self.witnesses = witnesses
        super().__init__(message)


@dataclass(frozen=True)
class CheckResult:
    """Structured receipt returned by a passing relational combinator."""

    property_name: str
    passed: bool
    trials: int
    witnesses: int
    seed: int


@dataclass(frozen=True)
class AdequacyReport:
    """Structured receipt returned by verify_spec_adequacy on 100% mutant kill."""

    witnesses: int
    total_mutants: int
    killed_mutants: tuple[str, ...]
    surviving_mutants: tuple[str, ...]
    kill_rate: float


def _default_eq(a: Any, b: Any) -> bool:
    if isinstance(a, float) and math.isnan(a):
        return False
    if isinstance(b, float) and math.isnan(b):
        return False
    return bool(a == b)


def _shallow_copy(value: Any) -> Any:
    if isinstance(value, list):
        return list(value)
    if isinstance(value, dict):
        return dict(value)
    if isinstance(value, set):
        return set(value)
    return value


def _validate_trials(trials: int, min_witnesses: int) -> None:
    if trials < 0:
        raise ValueError(f"trials must be non-negative, got {trials}")
    if min_witnesses < 1:
        raise ValueError(f"min_witnesses must be >= 1, got {min_witnesses}")


def _shrink_monotonic(
    fn: Callable[[Any], Any],
    le_in: Callable[[Any, Any], bool],
    le_out: Callable[[Any, Any], bool],
    x: Any,
    x_prime: Any,
    y: Any,
    y_prime: Any,
) -> tuple[Any, Any, Any, Any]:
    """Deterministically shrink integer monotonic counterexamples while preserving failure."""
    if (
        isinstance(x, int)
        and not isinstance(x, bool)
        and isinstance(x_prime, int)
        and not isinstance(x_prime, bool)
    ):
        lo, hi = x, x_prime
        for _ in range(32):
            if hi - lo <= 1:
                break
            mid = lo + (hi - lo) // 2
            try:
                if le_in(lo, mid):
                    ym = fn(mid)
                    if not le_out(y, ym):
                        hi, y_prime = mid, ym
                        continue
                if le_in(mid, hi):
                    ym = fn(mid)
                    if not le_out(ym, y_prime):
                        lo, y = mid, ym
                        continue
            except Exception:
                break
            break
        return lo, hi, y, y_prime
    return x, x_prime, y, y_prime


def _shrink_idempotent(
    fn: Callable[[Any], Any],
    cmp_eq: Callable[[Any, Any], bool],
    x: Any,
    y: Any,
    y_prime: Any,
) -> tuple[Any, Any, Any]:
    """Deterministically shrink string/list idempotence counterexamples."""
    if isinstance(x, str) and len(x) > 1:
        cur, cur_y, cur_yp = x, y, y_prime
        for _ in range(32):
            improved = False
            candidates = [cur[1:], cur[:-1]] if len(cur) > 1 else []
            for cand in candidates:
                try:
                    cy = fn(cand)
                    cyp = fn(cy)
                    if not cmp_eq(cy, cyp):
                        cur, cur_y, cur_yp = cand, cy, cyp
                        improved = True
                        break
                except Exception:
                    continue
            if not improved:
                break
        return cur, cur_y, cur_yp
    return x, y, y_prime


def _shrink_non_interference(
    fn: Callable[[Any, Any], Any],
    project_public: Callable[[Any], Any],
    cmp_eq: Callable[[Any, Any], bool],
    pub: Any,
    s1: Any,
    s2: Any,
    y: Any,
    y_prime: Any,
) -> tuple[Any, Any, Any, Any]:
    """Deterministically shrink list secret payloads to a minimal leaking witness."""
    cur_s1, cur_s2, cur_y, cur_yp = s1, s2, y, y_prime
    if isinstance(cur_s2, list) and len(cur_s2) > 1:
        for item in cur_s2:
            cand = [item]
            try:
                cy = project_public(fn(_shallow_copy(pub), _shallow_copy(cur_s1)))
                cyp = project_public(fn(_shallow_copy(pub), _shallow_copy(cand)))
                if not cmp_eq(cy, cyp):
                    cur_s2, cur_y, cur_yp = cand, cy, cyp
                    break
            except Exception:
                continue
    if isinstance(cur_s1, list) and len(cur_s1) > 1:
        for item in cur_s1:
            cand = [item]
            try:
                cy = project_public(fn(_shallow_copy(pub), _shallow_copy(cand)))
                cyp = project_public(fn(_shallow_copy(pub), _shallow_copy(cur_s2)))
                if not cmp_eq(cy, cyp):
                    cur_s1, cur_y, cur_yp = cand, cy, cyp
                    break
            except Exception:
                continue
    return cur_s1, cur_s2, cur_y, cur_yp


def check_monotonic(
    fn: Callable[[Any], Any],
    gen_pair: Callable[[random.Random], tuple[Any, Any]],
    le_in: Callable[[Any, Any], bool],
    le_out: Callable[[Any, Any], bool],
    trials: int = 1000,
    seed: int = 0,
    *,
    min_witnesses: int = 1,
) -> CheckResult:
    """Verify: forall (x, x_prime): le_in(x, x_prime) => le_out(fn(x), fn(x_prime))."""
    _validate_trials(trials, min_witnesses)
    rng = random.Random(seed)
    witnesses = 0
    for idx in range(trials):
        x, x_prime = gen_pair(rng)
        if not le_in(x, x_prime):
            continue
        witnesses += 1
        y = fn(_shallow_copy(x))
        y_prime = fn(_shallow_copy(x_prime))
        if not le_out(y, y_prime):
            sx, sx_p, sy, sy_p = _shrink_monotonic(
                fn, le_in, le_out, x, x_prime, y, y_prime
            )
            raise HypercheckFailure(
                property_name="monotonic",
                x=sx,
                x_prime=sx_p,
                y=sy,
                y_prime=sy_p,
                seed=seed,
                trial_index=idx,
                detail="le_in(x, x_prime) held but le_out(y, y_prime) failed",
            )
    if witnesses < min_witnesses:
        raise VacuityError(
            f"check_monotonic precondition fired {witnesses} time(s) "
            f"(minimum required: {min_witnesses})",
            witnesses=witnesses,
            min_witnesses=min_witnesses,
        )
    return CheckResult(
        property_name="monotonic",
        passed=True,
        trials=trials,
        witnesses=witnesses,
        seed=seed,
    )


def check_permutation_invariant(
    fn: Callable[[Any], Any],
    gen_seq: Callable[[random.Random], Any],
    permute: Callable[[Any, random.Random], Any],
    trials: int = 1000,
    seed: int = 0,
    *,
    min_witnesses: int = 1,
    eq: Callable[[Any, Any], bool] | None = None,
) -> CheckResult:
    """Verify: forall seq: fn(seq) == fn(permute(seq))."""
    _validate_trials(trials, min_witnesses)
    rng = random.Random(seed)
    cmp_eq = eq or _default_eq
    witnesses = 0
    for idx in range(trials):
        x = gen_seq(rng)
        x_prime = permute(_shallow_copy(x), rng)
        witnesses += 1
        y = fn(_shallow_copy(x))
        y_prime = fn(_shallow_copy(x_prime))
        if not cmp_eq(y, y_prime):
            raise HypercheckFailure(
                property_name="permutation_invariant",
                x=x,
                x_prime=x_prime,
                y=y,
                y_prime=y_prime,
                seed=seed,
                trial_index=idx,
                detail="output changed under input permutation",
            )
    if witnesses < min_witnesses:
        raise VacuityError(
            f"check_permutation_invariant ran {witnesses} witness(es) "
            f"(minimum required: {min_witnesses})",
            witnesses=witnesses,
            min_witnesses=min_witnesses,
        )
    return CheckResult(
        property_name="permutation_invariant",
        passed=True,
        trials=trials,
        witnesses=witnesses,
        seed=seed,
    )


def check_idempotent(
    fn: Callable[[Any], Any],
    gen_one: Callable[[random.Random], Any],
    trials: int = 1000,
    seed: int = 0,
    *,
    min_witnesses: int = 1,
    eq: Callable[[Any, Any], bool] | None = None,
) -> CheckResult:
    """Verify: forall x: fn(fn(x)) == fn(x)."""
    _validate_trials(trials, min_witnesses)
    rng = random.Random(seed)
    cmp_eq = eq or _default_eq
    witnesses = 0
    for idx in range(trials):
        x = gen_one(rng)
        witnesses += 1
        y = fn(_shallow_copy(x))
        y_prime = fn(_shallow_copy(y))
        if not cmp_eq(y, y_prime):
            sx, sy, sy_p = _shrink_idempotent(fn, cmp_eq, x, y, y_prime)
            raise HypercheckFailure(
                property_name="idempotent",
                x=sx,
                x_prime=sy,
                y=sy,
                y_prime=sy_p,
                seed=seed,
                trial_index=idx,
                detail="fn(fn(x)) != fn(x)",
            )
    if witnesses < min_witnesses:
        raise VacuityError(
            f"check_idempotent ran {witnesses} witness(es) "
            f"(minimum required: {min_witnesses})",
            witnesses=witnesses,
            min_witnesses=min_witnesses,
        )
    return CheckResult(
        property_name="idempotent",
        passed=True,
        trials=trials,
        witnesses=witnesses,
        seed=seed,
    )


def check_conserved(
    fn: Callable[[Any], Any],
    gen_one: Callable[[random.Random], Any],
    total_fn: Callable[[Any], float | int | Decimal],
    tol: float = 1e-9,
    trials: int = 1000,
    seed: int = 0,
    *,
    min_witnesses: int = 1,
) -> CheckResult:
    """Verify: forall x: |total_fn(fn(x)) - total_fn(x)| <= tol with finite totals."""
    _validate_trials(trials, min_witnesses)
    if tol < 0 or not math.isfinite(tol):
        raise ValueError(f"tol must be finite and non-negative, got {tol}")
    rng = random.Random(seed)
    witnesses = 0
    for idx in range(trials):
        x = gen_one(rng)
        witnesses += 1
        y = fn(_shallow_copy(x))
        total_in = total_fn(x)
        total_out = total_fn(y)
        in_f = float(total_in)
        out_f = float(total_out)
        if not (math.isfinite(in_f) and math.isfinite(out_f)) or abs(out_f - in_f) > tol:
            raise HypercheckFailure(
                property_name="conserved",
                x=x,
                x_prime=total_in,
                y=y,
                y_prime=total_out,
                seed=seed,
                trial_index=idx,
                detail=f"total drifted from {total_in!r} to {total_out!r} (tol={tol})",
            )
    if witnesses < min_witnesses:
        raise VacuityError(
            f"check_conserved ran {witnesses} witness(es) "
            f"(minimum required: {min_witnesses})",
            witnesses=witnesses,
            min_witnesses=min_witnesses,
        )
    return CheckResult(
        property_name="conserved",
        passed=True,
        trials=trials,
        witnesses=witnesses,
        seed=seed,
    )


def check_non_interference(
    fn: Callable[[Any, Any], Any],
    gen_pub: Callable[[random.Random], Any],
    gen_secret_pair: Callable[[random.Random], tuple[Any, Any]],
    project_public: Callable[[Any], Any],
    trials: int = 1000,
    seed: int = 0,
    *,
    min_witnesses: int = 1,
    eq: Callable[[Any, Any], bool] | None = None,
) -> CheckResult:
    """Verify: forall pub, (s1, s2): project_public(fn(pub, s1)) == project_public(fn(pub, s2))."""
    _validate_trials(trials, min_witnesses)
    rng = random.Random(seed)
    cmp_eq = eq or _default_eq
    witnesses = 0
    for idx in range(trials):
        pub = gen_pub(rng)
        s1, s2 = gen_secret_pair(rng)
        witnesses += 1
        out1 = fn(_shallow_copy(pub), _shallow_copy(s1))
        out2 = fn(_shallow_copy(pub), _shallow_copy(s2))
        y = project_public(out1)
        y_prime = project_public(out2)
        if not cmp_eq(y, y_prime):
            ss1, ss2, sy, sy_p = _shrink_non_interference(
                fn, project_public, cmp_eq, pub, s1, s2, y, y_prime
            )
            raise HypercheckFailure(
                property_name="non_interference",
                x=(pub, ss1),
                x_prime=(pub, ss2),
                y=sy,
                y_prime=sy_p,
                seed=seed,
                trial_index=idx,
                detail="public projection differed across secret inputs",
            )
    if witnesses < min_witnesses:
        raise VacuityError(
            f"check_non_interference ran {witnesses} witness(es) "
            f"(minimum required: {min_witnesses})",
            witnesses=witnesses,
            min_witnesses=min_witnesses,
        )
    return CheckResult(
        property_name="non_interference",
        passed=True,
        trials=trials,
        witnesses=witnesses,
        seed=seed,
    )


def _extract_witness_count(result: Any) -> int:
    if isinstance(result, CheckResult):
        return result.witnesses
    if isinstance(result, int) and not isinstance(result, bool):
        return result
    if isinstance(result, Sequence) and not isinstance(result, (str, bytes)):
        if result and all(isinstance(item, CheckResult) for item in result):
            return sum(item.witnesses for item in result)
    raise VacuityError(
        "Contract did not return a CheckResult, sequence of CheckResults, or "
        "integer witness count; failing closed against vacuous verification.",
        witnesses=0,
        min_witnesses=1,
    )


def verify_spec_adequacy(
    contract: Callable[..., Any],
    subject_fn: Callable[..., Any],
    mutants: Sequence[tuple[str, Callable[..., Any]]],
    *,
    min_witnesses: int = 1,
    precondition: Callable[[Any], bool] | None = None,
    samples: Iterable[Any] | None = None,
) -> AdequacyReport:
    """Verify non-vacuity and 100% mutant kill rate for a contract specification.

    Supports two contract shapes:
    1. Combinator mode (samples is None): ``contract(fn)`` runs one or more
       hypercheck combinators against ``fn`` and returns a ``CheckResult``,
       a sequence of ``CheckResult`` values, or an integer witness count.
    2. Predicate mode (samples is provided): ``precondition(sample)`` filters
       ``samples`` and ``contract(fn, sample)`` must return True for every
       active sample on ``subject_fn``, while failing on every mutant.
    """
    if min_witnesses < 1:
        raise ValueError(f"min_witnesses must be >= 1, got {min_witnesses}")

    mutant_list = list(mutants)
    if not mutant_list:
        raise AdequacyError(
            "verify_spec_adequacy requires at least one semantic mutant.",
            surviving_mutants=(),
            killed_mutants=(),
            witnesses=0,
        )

    killed: list[str] = []
    surviving: list[str] = []

    if samples is not None:
        active = [
            s for s in samples if precondition is None or bool(precondition(s))
        ]
        witnesses = len(active)
        if witnesses < min_witnesses:
            raise VacuityError(
                f"Precondition fired {witnesses} time(s), below min_witnesses={min_witnesses}",
                witnesses=witnesses,
                min_witnesses=min_witnesses,
            )
        for idx, sample in enumerate(active):
            ok = contract(subject_fn, sample)
            if ok is False:
                raise HypercheckFailure(
                    property_name="spec_adequacy",
                    x=sample,
                    x_prime=sample,
                    y=False,
                    y_prime=True,
                    seed=0,
                    trial_index=idx,
                    detail="reference subject_fn failed contract predicate",
                )
        for name, mutant_fn in mutant_list:
            mutant_killed = False
            for sample in active:
                try:
                    verdict = contract(mutant_fn, sample)
                except VacuityError:
                    raise
                except (
                    HypercheckFailure,
                    AssertionError,
                    ValueError,
                    TypeError,
                    ZeroDivisionError,
                ):
                    mutant_killed = True
                    break
                if verdict is False:
                    mutant_killed = True
                    break
            if mutant_killed:
                killed.append(name)
            else:
                surviving.append(name)
    else:
        res = contract(subject_fn)
        witnesses = _extract_witness_count(res)
        if witnesses < min_witnesses:
            raise VacuityError(
                f"Contract observed {witnesses} witness(es), below min_witnesses={min_witnesses}",
                witnesses=witnesses,
                min_witnesses=min_witnesses,
            )
        for name, mutant_fn in mutant_list:
            try:
                verdict = contract(mutant_fn)
            except VacuityError:
                raise
            except (
                HypercheckFailure,
                AssertionError,
                ValueError,
                TypeError,
                ZeroDivisionError,
            ):
                killed.append(name)
            else:
                if verdict is False:
                    killed.append(name)
                else:
                    surviving.append(name)

    if surviving:
        raise AdequacyError(
            f"Mutant-killing adequacy failed: {len(surviving)}/{len(mutant_list)} "
            f"mutant(s) survived: {', '.join(surviving)}",
            surviving_mutants=tuple(surviving),
            killed_mutants=tuple(killed),
            witnesses=witnesses,
        )

    return AdequacyReport(
        witnesses=witnesses,
        total_mutants=len(mutant_list),
        killed_mutants=tuple(killed),
        surviving_mutants=(),
        kill_rate=1.0,
    )


# ---------------------------------------------------------------------------
# Experiment 1.1: 12-Kernel Benchmark (0D Point Tests vs Hypercheck)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class KernelBenchmarkSpec:
    """One kernel in the 12-kernel 0D-vs-hypercheck benchmark."""

    kernel_id: str
    bug_class: str
    combinator: str
    buggy_fn: Callable[..., Any]
    fixed_fn: Callable[..., Any]
    point_test_fn: Callable[[Callable[..., Any]], None]
    hypercheck_fn: Callable[[Callable[..., Any]], CheckResult]
    mutants: tuple[tuple[str, Callable[..., Any]], ...]


@dataclass(frozen=True)
class KernelBenchmarkResult:
    kernel_id: str
    bug_class: str
    combinator: str
    point_test_passed_green: bool
    point_test_lines_hit: int
    point_test_lines_total: int
    point_test_line_coverage_pct: float
    hypercheck_caught_bug: bool
    hypercheck_fixed_passed: bool
    mutants_killed: int
    mutants_total: int
    witness_summary: str
    runtime_ms: float


@dataclass(frozen=True)
class BenchmarkReport:
    kernels_total: int
    point_tests_passed_green: int
    point_test_line_coverage_pct: float
    hypercheck_bugs_caught: int
    fixed_kernels_verified: int
    mutants_killed: int
    mutants_total: int
    mutant_kill_rate_pct: float
    runtime_ms: float
    kernels: tuple[KernelBenchmarkResult, ...]


def _measure_function_line_coverage(
    target_fn: Callable[..., Any],
    runner: Callable[[], None],
) -> tuple[int, int]:
    """Measure executed vs executable body lines of target_fn using stdlib sys.settrace."""
    code = target_fn.__code__
    # Collect executable bytecode line numbers excluding the def header line.
    line_starts = [ln for _, ln in dis.findlinestarts(code) if ln is not None]
    executable = {ln for ln in line_starts if ln > code.co_firstlineno}
    if not executable:
        executable = set(line_starts)

    hit: set[int] = set()
    prev_trace = sys.gettrace()

    def _tracer(frame: Any, event: str, arg: Any) -> Any:
        if frame.f_code is code and event == "line":
            hit.add(frame.f_lineno)
        return _tracer

    sys.settrace(_tracer)
    try:
        runner()
    finally:
        sys.settrace(prev_trace)

    covered = len(hit & executable)
    return covered, len(executable)


# --- Kernel 1: Hysteresis cliff (monotonicity) ---


def _k01_buggy(state: tuple[float, int]) -> int:
    score, prior_tier = state
    effective = score
    if prior_tier == 1 and score >= 0.85:
        effective = score - 0.15
    if effective >= 0.75:
        return 2
    if effective >= 0.45:
        return 1
    return 0


def _k01_fixed(state: tuple[float, int]) -> int:
    score, prior_tier = state
    threshold_t2 = 0.75 if prior_tier >= 2 else 0.78
    if score >= threshold_t2:
        return 2
    if score >= 0.45:
        return 1
    return 0


def _k01_point_tests(fn: Callable[[tuple[float, int]], int]) -> None:
    assert fn((0.20, 0)) == 0
    assert fn((0.60, 0)) == 1
    assert fn((0.80, 1)) == 2
    assert fn((0.95, 1)) == 2


def _k01_hypercheck(fn: Callable[[tuple[float, int]], int]) -> CheckResult:
    def gen_pair(rng: random.Random) -> tuple[tuple[float, int], tuple[float, int]]:
        prior = rng.choice((0, 1, 2))
        a = rng.uniform(0.0, 1.0)
        b = rng.uniform(a, 1.0)
        return (a, prior), (b, prior)

    return check_monotonic(
        fn,
        gen_pair,
        le_in=lambda p1, p2: p1[1] == p2[1] and p1[0] <= p2[0],
        le_out=lambda y1, y2: y1 <= y2,
        trials=600,
        seed=101,
    )


# --- Kernel 2: Caution 2->3 precedence inversion (monotonicity) ---


def _k02_buggy(state: tuple[int, bool]) -> int:
    cautions, is_hard = state
    if cautions >= 3:
        return 1
    if cautions >= 1 and is_hard:
        return 3 if cautions >= 2 else 2
    if cautions >= 1:
        return 1
    return 0


def _k02_fixed(state: tuple[int, bool]) -> int:
    cautions, is_hard = state
    if cautions >= 1 and is_hard:
        return 3 if cautions >= 2 else 2
    if cautions >= 1:
        return 1
    return 0


def _k02_point_tests(fn: Callable[[tuple[int, bool]], int]) -> None:
    assert fn((0, False)) == 0
    assert fn((1, False)) == 1
    assert fn((1, True)) == 2
    assert fn((2, True)) == 3
    assert fn((3, False)) == 1


def _k02_hypercheck(fn: Callable[[tuple[int, bool]], int]) -> CheckResult:
    def gen_pair(rng: random.Random) -> tuple[tuple[int, bool], tuple[int, bool]]:
        hard = rng.choice((False, True))
        a = rng.randint(0, 5)
        b = rng.randint(a, 6)
        return (a, hard), (b, hard)

    return check_monotonic(
        fn,
        gen_pair,
        le_in=lambda p1, p2: p1[1] == p2[1] and p1[0] <= p2[0],
        le_out=lambda y1, y2: y1 <= y2,
        trials=400,
        seed=102,
    )


# --- Kernel 3: Float-order rounding flip (permutation invariance) ---


def _k03_buggy(values: list[float]) -> float:
    total = 0.0
    for val in values:
        total += val
    return round(total, 2)


def _k03_first_element_weighted(values: list[float]) -> float:
    if not values:
        return 0.0
    # Add left to right by hand: from Python 3.12, sum() compensates float
    # rounding, which would hide the order dependence this mutant plants.
    total = 0.0
    for val in values:
        total += val
    return round(values[0] * 0.0 + total, 2)


def _k03_fixed(values: list[float]) -> float:
    total = sum((Decimal(str(val)) for val in values), Decimal("0"))
    return float(round(total, 2))


def _k03_point_tests(fn: Callable[[list[float]], float]) -> None:
    assert fn([]) == 0.0
    assert fn([1.25, 2.50, 0.25]) == 4.0


def _k03_hypercheck(fn: Callable[[list[float]], float]) -> CheckResult:
    def gen_seq(rng: random.Random) -> list[float]:
        big = float(10**16)
        small = rng.choice((0.1, 0.2, 0.3, 0.4, 0.6))
        return [big, -big, small, small, 0.05]

    def permute(seq: list[float], rng: random.Random) -> list[float]:
        out = list(seq)
        rng.shuffle(out)
        return out

    return check_permutation_invariant(fn, gen_seq, permute, trials=300, seed=103)


# --- Kernel 4: Private-route prefix leak (non-interference) ---

_K04_EXCLUDED = ("/admin", "/internal", "/account")


def _k04_buggy(pub_rows: list[tuple[str, int]], secret_rows: list[tuple[str, int]]) -> list[tuple[str, int]]:
    totals: dict[str, int] = {}
    for raw_path, views in pub_rows + secret_rows:
        path = raw_path.rstrip("/") or "/"
        if any(path == p or path.startswith(p + "/") for p in _K04_EXCLUDED):
            continue
        totals[path] = totals.get(path, 0) + views
    return sorted(totals.items(), key=lambda kv: (-kv[1], kv[0]))[:10]


def _k04_normalize(raw_path: str) -> str:
    cleaned = raw_path.strip().split("?", 1)[0].split("#", 1)[0]
    cleaned = urllib.parse.unquote(cleaned).replace("\\", "/")
    cleaned = re.sub(r"/+", "/", cleaned)
    if not cleaned.startswith("/"):
        cleaned = "/" + cleaned
    resolved = posixpath.normpath(cleaned)
    if not resolved.startswith("/"):
        resolved = "/" + resolved
    return resolved.lower()


def _k04_fixed(pub_rows: list[tuple[str, int]], secret_rows: list[tuple[str, int]]) -> list[tuple[str, int]]:
    totals: dict[str, int] = {}
    for raw_path, views in pub_rows + secret_rows:
        path = _k04_normalize(raw_path)
        if any(path == p or path.startswith(p + "/") for p in _K04_EXCLUDED):
            continue
        totals[path] = totals.get(path, 0) + views
    return sorted(totals.items(), key=lambda kv: (-kv[1], kv[0]))[:10]


def _k04_point_tests(
    fn: Callable[[list[tuple[str, int]], list[tuple[str, int]]], list[tuple[str, int]]]
) -> None:
    out = fn([("/blog/post/", 20), ("/", 50)], [("/admin/kpis", 999)])
    assert out == [("/", 50), ("/blog/post", 20)]


def _k04_hypercheck(
    fn: Callable[[list[tuple[str, int]], list[tuple[str, int]]], list[tuple[str, int]]]
) -> CheckResult:
    def gen_pub(rng: random.Random) -> list[tuple[str, int]]:
        return [
            ("/blog/alpha", rng.randint(10, 50)),
            ("/docs/guide", rng.randint(51, 90)),
        ]

    def gen_secret_pair(
        rng: random.Random,
    ) -> tuple[list[tuple[str, int]], list[tuple[str, int]]]:
        variant = rng.choice(
            (
                "//admin/kpis",
                "/Admin/panel",
                "/admin?debug=1",
                "/blog/../internal/secret",
                "/%61dmin/users",
                "/account#tokens",
            )
        )
        return [], [(variant, rng.randint(500, 1000))]

    return check_non_interference(
        fn, gen_pub, gen_secret_pair, project_public=lambda rows: rows, trials=300, seed=104
    )


# --- Kernel 5: Path slash collapse non-idempotence (idempotence) ---


def _k05_buggy(path: str) -> str:
    if not path:
        return "/"
    collapsed = path.replace("//", "/")
    return collapsed.rstrip("/") or "/"


def _k05_fixed(path: str) -> str:
    if not path:
        return "/"
    collapsed = re.sub(r"/+", "/", path)
    return collapsed.rstrip("/") or "/"


def _k05_point_tests(fn: Callable[[str], str]) -> None:
    assert fn("") == "/"
    assert fn("//blog/post/") == "/blog/post"
    assert fn("/") == "/"


def _k05_hypercheck(fn: Callable[[str], str]) -> CheckResult:
    def gen_one(rng: random.Random) -> str:
        slashes = "/" * rng.randint(1, 5)
        tail = "/" * rng.randint(0, 3)
        seg = rng.choice(("blog", "docs", "lab"))
        return f"{slashes}{seg}{slashes}item{tail}"

    return check_idempotent(fn, gen_one, trials=300, seed=105)


# --- Kernel 6: Weight-sum drift under cascading caps (conservation) ---


def _k06_buggy(weights: list[float]) -> list[float]:
    cap = 0.40
    capped = [min(w, cap) for w in weights]
    excess = sum(weights) - sum(capped)
    uncapped = [i for i, w in enumerate(weights) if w < cap]
    if excess > 0 and uncapped:
        share = excess / len(uncapped)
        for i in uncapped:
            capped[i] = min(cap, capped[i] + share)
    return capped


def _k06_fixed(weights: list[float]) -> list[float]:
    cap = 0.40
    out = list(weights)
    for _ in range(len(out) + 1):
        excess = 0.0
        uncapped: list[int] = []
        for i, w in enumerate(out):
            if w > cap + 1e-12:
                excess += w - cap
                out[i] = cap
            elif w < cap - 1e-12:
                uncapped.append(i)
        if excess <= 1e-12 or not uncapped:
            break
        share = excess / len(uncapped)
        for i in uncapped:
            out[i] += share
    return out


def _k06_point_tests(fn: Callable[[list[float]], list[float]]) -> None:
    assert abs(sum(fn([0.25, 0.25, 0.25, 0.25])) - 1.0) < 1e-9
    out = fn([0.55, 0.15, 0.15, 0.15])
    assert abs(sum(out) - 1.0) < 1e-9
    assert max(out) <= 0.40 + 1e-9


def _k06_hypercheck(fn: Callable[[list[float]], list[float]]) -> CheckResult:
    def gen_one(rng: random.Random) -> list[float]:
        # 4 buckets (4 * 0.40 = 1.60 >= 1.0 so conservation under 0.40 cap is always feasible)
        raw = [rng.uniform(0.01, 1.0) for _ in range(4)]
        raw[0] += rng.uniform(1.0, 3.0)
        raw[1] += rng.uniform(0.5, 1.5)
        total = sum(raw)
        return [v / total for v in raw]

    return check_conserved(fn, gen_one, total_fn=sum, tol=1e-9, trials=400, seed=106)


# --- Kernel 7: NaN threshold bypass (monotonicity / fail-closed) ---


def _k07_buggy(score: float) -> bool:
    if score > 0.75:
        return True
    return False


def _k07_fixed(score: float) -> bool:
    if math.isnan(score) or score > 0.75:
        return True
    return False


def _k07_point_tests(fn: Callable[[float], bool]) -> None:
    assert fn(0.25) is False
    assert fn(0.90) is True


def _k07_hypercheck(fn: Callable[[float], bool]) -> CheckResult:
    def gen_pair(rng: random.Random) -> tuple[float, float]:
        a = rng.uniform(0.0, 1.0)
        b = float("nan") if rng.random() < 0.25 else rng.uniform(a, 1.0)
        return a, b

    def le_in(a: float, b: float) -> bool:
        if math.isnan(b):
            return True
        if math.isnan(a):
            return False
        return a <= b

    return check_monotonic(
        fn,
        gen_pair,
        le_in=le_in,
        le_out=lambda y1, y2: int(y1) <= int(y2),
        trials=300,
        seed=107,
    )


# --- Kernel 8: Boundary off-by-one fee cliff (monotonicity) ---


def _k08_buggy(amount: float) -> float:
    if amount <= 100.0:
        return round(amount * 0.10, 4)
    return round(10.0 + (amount - 110.0) * 0.20, 4)


def _k08_fixed(amount: float) -> float:
    if amount <= 100.0:
        return round(amount * 0.10, 4)
    return round(10.0 + (amount - 100.0) * 0.20, 4)


def _k08_point_tests(fn: Callable[[float], float]) -> None:
    assert fn(50.0) == 5.0
    assert 25.0 <= fn(200.0) <= 35.0


def _k08_hypercheck(fn: Callable[[float], float]) -> CheckResult:
    def gen_pair(rng: random.Random) -> tuple[float, float]:
        a = rng.uniform(90.0, 115.0)
        b = rng.uniform(a, 125.0)
        return a, b

    return check_monotonic(
        fn,
        gen_pair,
        le_in=lambda a, b: a <= b,
        le_out=lambda y1, y2: y1 <= y2,
        trials=400,
        seed=108,
    )


# --- Kernel 9: Vacuous lock guard bypass (monotonicity in lock state) ---


def _k09_buggy(state: tuple[str, bool]) -> bool:
    role, is_locked = state
    if role == "admin" or not is_locked:
        return True
    return False


def _k09_fixed(state: tuple[str, bool]) -> bool:
    role, is_locked = state
    if is_locked:
        return False
    return role in ("admin", "user")


def _k09_point_tests(fn: Callable[[tuple[str, bool]], bool]) -> None:
    assert fn(("admin", False)) is True
    assert fn(("user", False)) is True
    assert fn(("user", True)) is False


def _k09_hypercheck(fn: Callable[[tuple[str, bool]], bool]) -> CheckResult:
    def gen_pair(rng: random.Random) -> tuple[tuple[str, bool], tuple[str, bool]]:
        role = rng.choice(("admin", "user"))
        return (role, False), (role, True)

    return check_monotonic(
        fn,
        gen_pair,
        le_in=lambda p1, p2: p1[0] == p2[0] and (not p1[1]) and p2[1],
        le_out=lambda allowed_open, allowed_locked: (not allowed_locked)
        and int(allowed_locked) <= int(allowed_open),
        trials=200,
        seed=109,
    )


# --- Kernel 10: Cache key double-encoding non-idempotence (idempotence) ---


def _k10_buggy(raw: str) -> str:
    cleaned = raw.strip().lower()
    return cleaned.replace(":", "::")


def _k10_fixed(raw: str) -> str:
    cleaned = raw.strip().lower()
    return re.sub(r":+", ":", cleaned)


def _k10_point_tests(fn: Callable[[str], str]) -> None:
    assert fn(" UserKey ") == "userkey"
    assert fn("item") == "item"


def _k10_hypercheck(fn: Callable[[str], str]) -> CheckResult:
    def gen_one(rng: random.Random) -> str:
        prefix = rng.choice(("user", "acct", "svc"))
        sep = rng.choice((":", "::", "-"))
        suffix = rng.choice(("42", "east", "prod"))
        return f" {prefix}{sep}{suffix} "

    return check_idempotent(fn, gen_one, trials=300, seed=110)


# --- Kernel 11: Top-K tie-break order leak (permutation invariance) ---


def _k11_buggy(items: list[tuple[str, int]]) -> list[tuple[str, int]]:
    return sorted(items, key=lambda pair: -pair[1])[:3]


def _k11_fixed(items: list[tuple[str, int]]) -> list[tuple[str, int]]:
    return sorted(items, key=lambda pair: (-pair[1], pair[0]))[:3]


def _k11_point_tests(fn: Callable[[list[tuple[str, int]]], list[tuple[str, int]]]) -> None:
    rows = [("a", 10), ("b", 30), ("c", 20), ("d", 5)]
    assert fn(rows) == [("b", 30), ("c", 20), ("a", 10)]


def _k11_hypercheck(fn: Callable[[list[tuple[str, int]]], list[tuple[str, int]]]) -> CheckResult:
    def gen_seq(rng: random.Random) -> list[tuple[str, int]]:
        scores = [rng.choice((10, 20, 30)) for _ in range(6)]
        return [(f"k{i}", sc) for i, sc in enumerate(scores)]

    def permute(seq: list[tuple[str, int]], rng: random.Random) -> list[tuple[str, int]]:
        out = list(seq)
        rng.shuffle(out)
        return out

    return check_permutation_invariant(fn, gen_seq, permute, trials=300, seed=111)


# --- Kernel 12: Ledger cent-split rounding loss (conservation) ---


def _k12_buggy(inp: tuple[int, list[int]]) -> tuple[int, list[int]]:
    total_cents, weights = inp
    if not weights:
        return total_cents, []
    w_sum = sum(weights)
    shares = [int(total_cents * w / w_sum) for w in weights]
    return total_cents, shares


def _k12_fixed(inp: tuple[int, list[int]]) -> tuple[int, list[int]]:
    total_cents, weights = inp
    if not weights:
        return total_cents, []
    w_sum = sum(weights)
    raw = [(total_cents * w) / w_sum for w in weights]
    shares = [int(math.floor(v)) for v in raw]
    remainder = total_cents - sum(shares)
    order = sorted(range(len(weights)), key=lambda i: (-(raw[i] - shares[i]), i))
    for i in order[:remainder]:
        shares[i] += 1
    return total_cents, shares


def _k12_point_tests(fn: Callable[[tuple[int, list[int]]], tuple[int, list[int]]]) -> None:
    assert fn((100, [])) == (100, [])
    assert fn((100, [1, 1])) == (100, [50, 50])
    assert fn((100, [1, 3])) == (100, [25, 75])


def _k12_hypercheck(fn: Callable[[tuple[int, list[int]]], tuple[int, list[int]]]) -> CheckResult:
    def gen_one(rng: random.Random) -> tuple[int, list[int]]:
        total = rng.randint(1, 500)
        weights = [rng.randint(1, 9) for _ in range(rng.randint(2, 6))]
        return total, weights

    def total_fn(val: tuple[int, list[int]]) -> int:
        # Input is (total_cents, weights) -> total_cents; output is (total_cents, shares) -> sum(shares)
        return val[0]

    # Use explicit conservation over output sum vs input total_cents.
    def _wrap(inp: tuple[int, list[int]]) -> tuple[int, list[int]]:
        _, shares = fn(inp)
        return sum(shares), shares

    return check_conserved(_wrap, gen_one, total_fn=total_fn, tol=0.0, trials=400, seed=112)


def build_benchmark_kernels() -> tuple[KernelBenchmarkSpec, ...]:
    """Return the 12 seeded decision kernels for Experiment 1.1."""
    return (
        KernelBenchmarkSpec(
            kernel_id="k01_hysteresis_cliff",
            bug_class="hysteresis_cliff",
            combinator="check_monotonic",
            buggy_fn=_k01_buggy,
            fixed_fn=_k01_fixed,
            point_test_fn=_k01_point_tests,
            hypercheck_fn=_k01_hypercheck,
            mutants=(
                ("buggy_hysteresis_drop", _k01_buggy),
                (
                    "inverted_high_tier",
                    lambda s: 1 if s[0] > 0.90 else _k01_fixed(s),
                ),
            ),
        ),
        KernelBenchmarkSpec(
            kernel_id="k02_caution_2_to_3_inversion",
            bug_class="caution_precedence_inversion",
            combinator="check_monotonic",
            buggy_fn=_k02_buggy,
            fixed_fn=_k02_fixed,
            point_test_fn=_k02_point_tests,
            hypercheck_fn=_k02_hypercheck,
            mutants=(
                ("buggy_caution_ge3_downgrade", _k02_buggy),
                (
                    "drop_caution_ge4_to_zero",
                    lambda s: 0 if s[0] >= 4 else _k02_fixed(s),
                ),
            ),
        ),
        KernelBenchmarkSpec(
            kernel_id="k03_float_order_rounding_flip",
            bug_class="float_order_rounding_flip",
            combinator="check_permutation_invariant",
            buggy_fn=_k03_buggy,
            fixed_fn=_k03_fixed,
            point_test_fn=_k03_point_tests,
            hypercheck_fn=_k03_hypercheck,
            mutants=(
                ("naive_float_sum", _k03_buggy),
                ("first_element_weighted", _k03_first_element_weighted),
            ),
        ),
        KernelBenchmarkSpec(
            kernel_id="k04_private_route_prefix_leak",
            bug_class="private_route_prefix_leak",
            combinator="check_non_interference",
            buggy_fn=_k04_buggy,
            fixed_fn=_k04_fixed,
            point_test_fn=_k04_point_tests,
            hypercheck_fn=_k04_hypercheck,
            mutants=(
                ("unnormalized_prefix_filter", _k04_buggy),
                (
                    "drop_lowercase_normalization",
                    lambda pub, sec: sorted(
                        (
                            (p, v)
                            for p, v in (
                                (re.sub(r"/+", "/", r.split("?")[0].split("#")[0]), v)
                                for r, v in pub + sec
                            )
                            if not any(
                                p == ex or p.startswith(ex + "/")
                                for ex in _K04_EXCLUDED
                            )
                        ),
                        key=lambda kv: (-kv[1], kv[0]),
                    )[:10],
                ),
            ),
        ),
        KernelBenchmarkSpec(
            kernel_id="k05_slash_collapse_non_idempotent",
            bug_class="single_pass_non_idempotence",
            combinator="check_idempotent",
            buggy_fn=_k05_buggy,
            fixed_fn=_k05_fixed,
            point_test_fn=_k05_point_tests,
            hypercheck_fn=_k05_hypercheck,
            mutants=(
                ("single_replace_double_slash", _k05_buggy),
                (
                    "append_trailing_slash_toggle",
                    lambda p: _k05_fixed(p) + "/" if not p.endswith("/") else _k05_fixed(p),
                ),
            ),
        ),
        KernelBenchmarkSpec(
            kernel_id="k06_weight_sum_drift",
            bug_class="cascading_cap_weight_drift",
            combinator="check_conserved",
            buggy_fn=_k06_buggy,
            fixed_fn=_k06_fixed,
            point_test_fn=_k06_point_tests,
            hypercheck_fn=_k06_hypercheck,
            mutants=(
                ("single_pass_clip", _k06_buggy),
                (
                    "shrink_all_by_1pct",
                    lambda ws: [w * 0.99 for w in _k06_fixed(ws)],
                ),
            ),
        ),
        KernelBenchmarkSpec(
            kernel_id="k07_nan_threshold_bypass",
            bug_class="nan_comparison_bypass",
            combinator="check_monotonic",
            buggy_fn=_k07_buggy,
            fixed_fn=_k07_fixed,
            point_test_fn=_k07_point_tests,
            hypercheck_fn=_k07_hypercheck,
            mutants=(
                ("raw_gt_without_isnan", _k07_buggy),
                (
                    "inverted_block_above_095",
                    lambda x: False if (not math.isnan(x) and x > 0.95) else _k07_fixed(x),
                ),
            ),
        ),
        KernelBenchmarkSpec(
            kernel_id="k08_boundary_off_by_one",
            bug_class="boundary_off_by_one_cliff",
            combinator="check_monotonic",
            buggy_fn=_k08_buggy,
            fixed_fn=_k08_fixed,
            point_test_fn=_k08_point_tests,
            hypercheck_fn=_k08_hypercheck,
            mutants=(
                ("off_by_ten_base_offset", _k08_buggy),
                (
                    "off_by_one_base_offset",
                    lambda a: round(a * 0.10, 4)
                    if a <= 100.0
                    else round(10.0 + (a - 101.0) * 0.20, 4),
                ),
            ),
        ),
        KernelBenchmarkSpec(
            kernel_id="k09_vacuous_lock_guard",
            bug_class="vacuous_guard_bypass",
            combinator="check_monotonic",
            buggy_fn=_k09_buggy,
            fixed_fn=_k09_fixed,
            point_test_fn=_k09_point_tests,
            hypercheck_fn=_k09_hypercheck,
            mutants=(
                ("admin_bypasses_lock", _k09_buggy),
                ("always_allow", lambda _s: True),
            ),
        ),
        KernelBenchmarkSpec(
            kernel_id="k10_cache_key_non_idempotent",
            bug_class="cache_double_escape",
            combinator="check_idempotent",
            buggy_fn=_k10_buggy,
            fixed_fn=_k10_fixed,
            point_test_fn=_k10_point_tests,
            hypercheck_fn=_k10_hypercheck,
            mutants=(
                ("double_colon_escape", _k10_buggy),
                ("prepend_version_tag", lambda s: "v1:" + _k10_fixed(s)),
            ),
        ),
        KernelBenchmarkSpec(
            kernel_id="k11_tiebreak_order_leak",
            bug_class="nondeterministic_tiebreak",
            combinator="check_permutation_invariant",
            buggy_fn=_k11_buggy,
            fixed_fn=_k11_fixed,
            point_test_fn=_k11_point_tests,
            hypercheck_fn=_k11_hypercheck,
            mutants=(
                ("score_only_sort", _k11_buggy),
                ("unsorted_prefix_slice", lambda xs: list(xs)[:3]),
            ),
        ),
        KernelBenchmarkSpec(
            kernel_id="k12_ledger_split_conservation",
            bug_class="floor_rounding_mass_loss",
            combinator="check_conserved",
            buggy_fn=_k12_buggy,
            fixed_fn=_k12_fixed,
            point_test_fn=_k12_point_tests,
            hypercheck_fn=_k12_hypercheck,
            mutants=(
                ("floor_truncation_loss", _k12_buggy),
                (
                    "drop_last_cent",
                    lambda inp: (
                        inp[0],
                        [
                            max(0, s - (1 if i == 0 else 0))
                            for i, s in enumerate(_k12_fixed(inp)[1])
                        ],
                    ),
                ),
            ),
        ),
    )


def run_benchmark() -> BenchmarkReport:
    """Execute the 12-kernel benchmark comparing 0D point tests against hypercheck."""
    t_start = time.perf_counter()
    specs = build_benchmark_kernels()
    results: list[KernelBenchmarkResult] = []
    total_lines_hit = 0
    total_lines = 0
    total_mutants_killed = 0
    total_mutants = 0

    for spec in specs:
        k_start = time.perf_counter()
        point_ok = True
        try:
            lines_hit, lines_total = _measure_function_line_coverage(
                spec.buggy_fn, lambda s=spec: s.point_test_fn(s.buggy_fn)
            )
        except AssertionError:
            point_ok = False
            lines_hit, lines_total = 0, 1
        total_lines_hit += lines_hit
        total_lines += lines_total

        caught_bug = False
        witness_summary = "none"
        try:
            spec.hypercheck_fn(spec.buggy_fn)
        except HypercheckFailure as exc:
            caught_bug = True
            witness_summary = (
                f"trial={exc.trial_index} seed={exc.seed} "
                f"y={exc.y!r} vs y_prime={exc.y_prime!r}"
            )

        fixed_passed = False
        adequacy = verify_spec_adequacy(
            spec.hypercheck_fn,
            spec.fixed_fn,
            spec.mutants,
            min_witnesses=50,
        )
        fixed_passed = True
        total_mutants_killed += len(adequacy.killed_mutants)
        total_mutants += adequacy.total_mutants

        k_ms = round((time.perf_counter() - k_start) * 1000.0, 2)
        cov_pct = round((lines_hit / lines_total) * 100.0, 2) if lines_total else 0.0
        results.append(
            KernelBenchmarkResult(
                kernel_id=spec.kernel_id,
                bug_class=spec.bug_class,
                combinator=spec.combinator,
                point_test_passed_green=point_ok,
                point_test_lines_hit=lines_hit,
                point_test_lines_total=lines_total,
                point_test_line_coverage_pct=cov_pct,
                hypercheck_caught_bug=caught_bug,
                hypercheck_fixed_passed=fixed_passed,
                mutants_killed=len(adequacy.killed_mutants),
                mutants_total=adequacy.total_mutants,
                witness_summary=witness_summary,
                runtime_ms=k_ms,
            )
        )

    total_ms = round((time.perf_counter() - t_start) * 1000.0, 2)
    agg_cov = round((total_lines_hit / total_lines) * 100.0, 2) if total_lines else 0.0
    kill_pct = (
        round((total_mutants_killed / total_mutants) * 100.0, 2)
        if total_mutants
        else 0.0
    )

    return BenchmarkReport(
        kernels_total=len(results),
        point_tests_passed_green=sum(1 for r in results if r.point_test_passed_green),
        point_test_line_coverage_pct=agg_cov,
        hypercheck_bugs_caught=sum(1 for r in results if r.hypercheck_caught_bug),
        fixed_kernels_verified=sum(1 for r in results if r.hypercheck_fixed_passed),
        mutants_killed=total_mutants_killed,
        mutants_total=total_mutants,
        mutant_kill_rate_pct=kill_pct,
        runtime_ms=total_ms,
        kernels=tuple(results),
    )


def format_benchmark_report(report: BenchmarkReport) -> str:
    lines = [
        "hypercheck 12-kernel benchmark (0D point tests vs relational hyperproperties)",
        (
            f"  point_tests_passed_green : {report.point_tests_passed_green}/{report.kernels_total}\n"
            f"  point_test_line_coverage : {report.point_test_line_coverage_pct:.2f}%\n"
            f"  hypercheck_bugs_caught   : {report.hypercheck_bugs_caught}/{report.kernels_total}\n"
            f"  fixed_kernels_verified   : {report.fixed_kernels_verified}/{report.kernels_total}\n"
            f"  mutants_killed           : {report.mutants_killed}/{report.mutants_total} "
            f"({report.mutant_kill_rate_pct:.2f}%)\n"
            f"  runtime_ms               : {report.runtime_ms:.2f} ms"
        ),
        "",
        "  Kernel                              | 0D Green | Line Cov | HC Caught | Mutants | ms",
        "  ------------------------------------+----------+----------+-----------+---------+------",
    ]
    for k in report.kernels:
        lines.append(
            f"  {k.kernel_id:<35} | "
            f"{'PASS' if k.point_test_passed_green else 'FAIL':<8} | "
            f"{k.point_test_line_coverage_pct:>6.1f}%  | "
            f"{'CAUGHT' if k.hypercheck_caught_bug else 'MISSED':<9} | "
            f"{k.mutants_killed}/{k.mutants_total:<5} | "
            f"{k.runtime_ms:>5.1f}"
        )
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        description="Stdlib-only relational hyperproperty verifier and 12-kernel benchmark."
    )
    ap.add_argument(
        "--benchmark",
        action="store_true",
        help="Run the 12-kernel 0D-vs-hypercheck comparative benchmark.",
    )
    ap.add_argument(
        "--json",
        action="store_true",
        dest="json_stdout",
        help="Emit benchmark report as deterministic JSON.",
    )
    return ap


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if not args.benchmark:
        build_parser().print_help()
        return 0
    report = run_benchmark()
    if args.json_stdout:
        payload = asdict(report)
        sys.stdout.write(json.dumps(payload, indent=2, sort_keys=True) + "\n")
    else:
        print(format_benchmark_report(report))
    all_caught = (
        report.hypercheck_bugs_caught == report.kernels_total
        and report.fixed_kernels_verified == report.kernels_total
        and report.mutants_killed == report.mutants_total
    )
    return 0 if all_caught else 1


if __name__ == "__main__":
    raise SystemExit(main())
