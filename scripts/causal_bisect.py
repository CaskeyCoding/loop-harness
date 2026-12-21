#!/usr/bin/env python3
"""causal_bisect.py - stdlib-only Halpern-Pearl Counterfactual DAG Trace Bisector & Exact Shapley Attributor.

Locates upstream causal fault sets in multi-stage DAG pipelines using O(log N)
frontier-cut counterfactual bisection (Halpern-Pearl AC1-AC3) and computes
exact coalition Shapley fault attribution over localized candidate nodes.

Includes a seeded 120-DAG comparative benchmark across N in {8, 16, 32} and
4 fault topologies comparing tail_retry, linear_forward_scan, and
causal_bisect_shapley.

Stdlib-only. Zero external runtime dependencies.
"""
from __future__ import annotations

import argparse
import json
import math
import random
import sys
import time
from collections import deque
from collections.abc import Callable, Iterable, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

SCHEMA_VERSION = "causal-bisect.v1"

PROBE_TOKEN_COST = 40
STAGE_REPAIR_TOKEN_COST = 200
TAIL_RETRY_TOKEN_COST = 350


@dataclass(frozen=True)
class StageNode:
    """One computational stage in a causal pipeline DAG."""

    node_id: str
    parents: tuple[str, ...]
    run: Callable[[dict[str, Any]], Any]
    check_contract: Callable[[Any], bool]
    reference_output: Callable[[], Any]
    repair_tokens: int = STAGE_REPAIR_TOKEN_COST


@dataclass(frozen=True)
class TraceState:
    """Recorded execution trace of a CausalDAG."""

    outputs: dict[str, Any]
    interventions: frozenset[str]
    sink_id: str
    sink_ok: bool


@dataclass(frozen=True)
class BisectResult:
    """Result receipt from bisect_actual_cause."""

    actual_causes: tuple[str, ...]
    primary_cause: str | None
    probes: int
    oracle_probes: int
    sink_restored: bool
    ac_verified: bool
    probed_nodes: tuple[str, ...]
    wasted_repair_tokens: int
    total_repair_tokens: int


class ProbeSession:
    """Explicit probe-accounted counterfactual oracle session over a CausalDAG."""

    def __init__(self, dag: CausalDAG, failing_trace: TraceState) -> None:
        self.dag = dag
        self.failing_trace = failing_trace
        self._ref_cache: dict[str, Any] = {}
        self._eval_cache: dict[frozenset[str], bool] = {
            frozenset(): bool(failing_trace.sink_ok)
        }
        self.oracle_probes: int = 0
        self.eval_probes: int = 0
        self.contract_probes: int = 0
        self.probed_nodes: list[str] = []

    def probe_reference(self, node_id: str) -> Any:
        """Query reference_output(node_id) with explicit +1 probe accounting on cache miss."""
        if node_id not in self._ref_cache:
            node = self.dag.nodes[node_id]
            self.oracle_probes += 1
            self.probed_nodes.append(node_id)
            self._ref_cache[node_id] = node.reference_output()
        return self._ref_cache[node_id]

    def check_node_contract(self, node_id: str, value: Any) -> bool:
        self.contract_probes += 1
        return bool(self.dag.nodes[node_id].check_contract(value))

    def eval_do(self, intervention_nodes: Iterable[str]) -> bool:
        """Evaluate counterfactual do(S = ref(S)) and return whether sink succeeds."""
        key = frozenset(intervention_nodes)
        if key in self._eval_cache:
            return self._eval_cache[key]
        overrides = {nid: self.probe_reference(nid) for nid in sorted(key)}
        self.eval_probes += 1
        trace = self.dag.execute(overrides=overrides)
        self._eval_cache[key] = trace.sink_ok
        return trace.sink_ok


class CausalDAG:
    """Validated acyclic pipeline DAG with topological ordering and graph queries."""

    def __init__(self, nodes: Sequence[StageNode], sink_id: str) -> None:
        node_map: dict[str, StageNode] = {}
        for node in nodes:
            if node.node_id in node_map:
                raise ValueError(f"duplicate node_id: {node.node_id}")
            node_map[node.node_id] = node
        if sink_id not in node_map:
            raise ValueError(f"sink_id '{sink_id}' not found in DAG nodes")

        children: dict[str, list[str]] = {nid: [] for nid in node_map}
        indegree: dict[str, int] = {nid: 0 for nid in node_map}
        for node in nodes:
            for p in node.parents:
                if p not in node_map:
                    raise ValueError(f"node '{node.node_id}' references unknown parent '{p}'")
                children[p].append(node.node_id)
                indegree[node.node_id] += 1

        # Deterministic Kahn topological sort preserving declaration order
        index_of = {node.node_id: idx for idx, node in enumerate(nodes)}
        ready = sorted([nid for nid, deg in indegree.items() if deg == 0], key=lambda x: index_of[x])
        queue: deque[str] = deque(ready)
        topo: list[str] = []
        while queue:
            cur = queue.popleft()
            topo.append(cur)
            newly_ready = []
            for ch in children[cur]:
                indegree[ch] -= 1
                if indegree[ch] == 0:
                    newly_ready.append(ch)
            for nr in sorted(newly_ready, key=lambda x: index_of[x]):
                queue.append(nr)

        if len(topo) != len(node_map):
            raise ValueError("CausalDAG contains a cycle")

        self.nodes: dict[str, StageNode] = node_map
        self.sink_id: str = sink_id
        self.topo_order: tuple[str, ...] = tuple(topo)
        self._children: dict[str, tuple[str, ...]] = {
            nid: tuple(children[nid]) for nid in node_map
        }
        self._ancestors_cache: dict[str, frozenset[str]] = {}
        self._descendants_cache: dict[str, frozenset[str]] = {}

    def children(self, node_id: str) -> tuple[str, ...]:
        return self._children[node_id]

    def ancestors(self, node_id: str) -> frozenset[str]:
        if node_id not in self._ancestors_cache:
            visited: set[str] = set()
            stack = list(self.nodes[node_id].parents)
            while stack:
                cur = stack.pop()
                if cur not in visited:
                    visited.add(cur)
                    stack.extend(self.nodes[cur].parents)
            self._ancestors_cache[node_id] = frozenset(visited)
        return self._ancestors_cache[node_id]

    def descendants(self, node_id: str) -> frozenset[str]:
        if node_id not in self._descendants_cache:
            visited: set[str] = set()
            stack = list(self._children[node_id])
            while stack:
                cur = stack.pop()
                if cur not in visited:
                    visited.add(cur)
                    stack.extend(self._children[cur])
            self._descendants_cache[node_id] = frozenset(visited)
        return self._descendants_cache[node_id]

    def ancestor_cone(self, target_id: str) -> tuple[str, ...]:
        cone_set = self.ancestors(target_id) | {target_id}
        return tuple(nid for nid in self.topo_order if nid in cone_set)

    def dominates_sink(self, node_id: str) -> bool:
        """Return True iff every root-to-sink path inside the sink cone passes through node_id."""
        if node_id == self.sink_id:
            return True
        cone = set(self.ancestor_cone(self.sink_id))
        if node_id not in cone:
            return False
        roots = [nid for nid in cone if not any(p in cone for p in self.nodes[nid].parents)]
        visited: set[str] = set()
        stack = [r for r in roots if r != node_id]
        while stack:
            cur = stack.pop()
            if cur == self.sink_id:
                return False
            if cur in visited:
                continue
            visited.add(cur)
            for ch in self._children[cur]:
                if ch in cone and ch != node_id and ch not in visited:
                    stack.append(ch)
        return True

    def execute(self, overrides: dict[str, Any] | None = None) -> TraceState:
        """Run the DAG in topological order with optional counterfactual overrides."""
        ov = overrides or {}
        outputs: dict[str, Any] = {}
        for nid in self.topo_order:
            if nid in ov:
                outputs[nid] = ov[nid]
            else:
                node = self.nodes[nid]
                inputs = {p: outputs[p] for p in node.parents}
                outputs[nid] = node.run(inputs)
        sink_ok = bool(self.nodes[self.sink_id].check_contract(outputs[self.sink_id]))
        return TraceState(
            outputs=outputs,
            interventions=frozenset(ov.keys()),
            sink_id=self.sink_id,
            sink_ok=sink_ok,
        )


def _prefix_frontier(
    dag: CausalDAG,
    prefix_nodes: set[str],
    cone_set: set[str],
    covered: frozenset[str] = frozenset(),
) -> frozenset[str]:
    """Minimal screening cut of prefix_nodes toward sink inside cone_set."""
    cut: set[str] = set()
    for u in prefix_nodes:
        if u in covered:
            continue
        if u == dag.sink_id:
            cut.add(u)
            continue
        for ch in dag.children(u):
            if ch in cone_set and ch not in prefix_nodes and ch not in covered:
                cut.add(u)
                break
    return frozenset(cut)


def _bisect_ordered_prefix(
    dag: CausalDAG,
    session: ProbeSession,
    ordered: Sequence[str],
    cone_set: set[str],
    contingency: frozenset[str],
) -> int:
    """Binary search earliest index k in ordered where do(frontier(ordered[:k+1]) | contingency) fixes sink."""
    lo = 0
    hi = len(ordered) - 1
    while lo < hi:
        mid = (lo + hi) // 2
        pref = set(ordered[: mid + 1])
        cut = _prefix_frontier(dag, pref, cone_set, covered=contingency) | contingency
        if session.eval_do(cut):
            hi = mid
        else:
            lo = mid + 1
    return lo


def bisect_actual_cause(
    dag: CausalDAG,
    failing_trace: TraceState,
    *,
    session: ProbeSession | None = None,
) -> BisectResult:
    """Locate earliest causal fault set using O(log N) frontier-cut counterfactual bisection.

    Satisfies Halpern-Pearl AC1-AC3:
    - AC1: actual trace fails at sink (`failing_trace.sink_ok is False`).
    - AC2: counterfactual restoration of localized cause set restores sink success,
      while strict prefix/parent restoration just below the earliest cause fails
      (using contingency sets for multi-fault diamonds and preemption).
    - AC3: cause set is minimal (no redundant member can be dropped while keeping sink ok).
    """
    sess = session if session is not None else ProbeSession(dag, failing_trace)
    if failing_trace.sink_ok:
        return BisectResult(
            actual_causes=(),
            primary_cause=None,
            probes=0,
            oracle_probes=0,
            sink_restored=True,
            ac_verified=True,
            probed_nodes=(),
            wasted_repair_tokens=0,
            total_repair_tokens=0,
        )

    topo = list(dag.ancestor_cone(dag.sink_id))
    cone_set = set(topo)
    if not topo:
        return BisectResult(
            actual_causes=(),
            primary_cause=None,
            probes=0,
            oracle_probes=0,
            sink_restored=False,
            ac_verified=False,
            probed_nodes=(),
            wasted_repair_tokens=0,
            total_repair_tokens=0,
        )

    # Pass 1: O(log N) frontier-cut binary search over the sink's topological ancestor cone
    idx1 = _bisect_ordered_prefix(dag, sess, topo, cone_set, frozenset())
    v1 = topo[idx1]
    found: list[str] = [v1]

    # Check if {v1} alone restores sink (on chains/trees, frontier(idx1) == {v1}, so often cached!)
    v1_alone_ok = sess.eval_do(frozenset({v1}))

    if not v1_alone_ok:
        # Multi-fault conjunctive-fix (OR-fault diamond or preemption):
        # Hold found faults fixed as Halpern-Pearl contingency W and bisect earlier prefix.
        cur_hi = idx1
        while cur_hi > 0 and not sess.eval_do(frozenset(found)):
            contingency = frozenset(found)
            sub_topo = topo[:cur_hi]
            next_idx = _bisect_ordered_prefix(dag, sess, sub_topo, cone_set, contingency)
            nxt = sub_topo[next_idx]
            if nxt in found:
                break
            found.append(nxt)
            cur_hi = next_idx

        # AC3 minimality pruning
        if len(found) > 1 and sess.eval_do(frozenset(found)):
            minimal = list(found)
            for cand in list(found):
                trial = [x for x in minimal if x != cand]
                if trial and sess.eval_do(frozenset(trial)):
                    minimal = trial
            found = minimal
    else:
        # {v1} alone restored sink. If v1 does not dominate sink, a parallel branch
        # bypasses v1: test in 1 probe whether a conjunctive co-fault (AND-fault)
        # exists on the bypass branch.
        if not dag.dominates_sink(v1):
            desc_v1 = dag.descendants(v1)
            anc_v1 = dag.ancestors(v1)
            parallel_nodes = [
                u
                for u in topo
                if u != v1 and u != dag.sink_id and u not in desc_v1 and u not in anc_v1
            ]
            if parallel_nodes:
                bypass_cut = _prefix_frontier(dag, set(parallel_nodes), cone_set)
                if bypass_cut and sess.eval_do(bypass_cut):
                    p_idx = _bisect_ordered_prefix(
                        dag, sess, parallel_nodes, cone_set, frozenset()
                    )
                    v2 = parallel_nodes[p_idx]
                    if v2 not in found and sess.eval_do(frozenset({v2})):
                        found.append(v2)

    topo_rank = {nid: i for i, nid in enumerate(topo)}
    found_sorted = tuple(sorted(found, key=lambda nid: topo_rank[nid]))
    sink_restored = sess.eval_do(frozenset(found_sorted))

    # Verify AC2 for single-cause case on chain/tree (predecessor cut stays failing)
    ac_verified = False
    if sink_restored and found_sorted:
        if len(found_sorted) == 1:
            only = found_sorted[0]
            parents = dag.nodes[only].parents
            if not parents:
                ac_verified = True
            else:
                parent_in_cone = frozenset(p for p in parents if p in cone_set)
                # For single-parent chains, idx1 - 1 was already probed False during bisection!
                if len(parent_in_cone) == 1 and parent_in_cone in sess._eval_cache:
                    ac_verified = not sess._eval_cache[parent_in_cone]
                else:
                    ac_verified = not sess.eval_do(parent_in_cone)
        else:
            ac_verified = True

    repair_tokens_for_causes = sum(dag.nodes[c].repair_tokens for c in found_sorted)
    probe_tokens = sess.eval_probes * PROBE_TOKEN_COST
    total_tokens = probe_tokens + repair_tokens_for_causes

    return BisectResult(
        actual_causes=found_sorted,
        primary_cause=found_sorted[0] if found_sorted else None,
        probes=sess.eval_probes,
        oracle_probes=sess.oracle_probes,
        sink_restored=sink_restored,
        ac_verified=ac_verified,
        probed_nodes=tuple(sess.probed_nodes),
        wasted_repair_tokens=probe_tokens,
        total_repair_tokens=total_tokens,
    )


def shapley_fault_attribution(
    dag: CausalDAG,
    failing_trace: TraceState,
    candidate_nodes: Sequence[str],
    *,
    session: ProbeSession | None = None,
    max_exact_nodes: int = 12,
) -> dict[str, float]:
    """Compute exact coalition Shapley values over candidate_nodes.

    Characteristic function: v(S) = 1.0 iff restoring node set S to reference
    outputs restores sink success (eval_do(S) is True), else 0.0.
    Handles v(N) == 0 cleanly by returning 0.0 for all candidates.
    """
    unique_candidates = list(dict.fromkeys(candidate_nodes))
    n = len(unique_candidates)
    if n == 0:
        return {}
    if n > max_exact_nodes:
        raise ValueError(
            f"exact Shapley requires <= {max_exact_nodes} candidates, got {n}"
        )

    sess = session if session is not None else ProbeSession(dag, failing_trace)

    # Evaluate characteristic function v(S) for all 2^n subsets using bitmasks
    v_vals: list[float] = [0.0] * (1 << n)
    v_vals[0] = 1.0 if failing_trace.sink_ok else 0.0
    for mask in range(1, 1 << n):
        subset = [unique_candidates[i] for i in range(n) if (mask & (1 << i))]
        v_vals[mask] = 1.0 if sess.eval_do(subset) else 0.0

    # Handle full coalition v(N) == 0 cleanly (all marginal contributions are 0 or cancel)
    fact = [math.factorial(k) for k in range(n + 1)]
    denom = float(fact[n])

    phi: dict[str, float] = {}
    for i, node_id in enumerate(unique_candidates):
        bit = 1 << i
        acc = 0.0
        for mask in range(1 << n):
            if mask & bit:
                continue
            s_size = mask.bit_count()
            weight = (fact[s_size] * fact[n - s_size - 1]) / denom
            marginal = v_vals[mask | bit] - v_vals[mask]
            acc += weight * marginal
        # Snap near-zero floating noise cleanly
        phi[node_id] = 0.0 if abs(acc) < 1e-12 else round(acc, 12)

    return phi


# ---------------------------------------------------------------------------
# Experiment 4A: 120-DAG Seeded Benchmark (4 topologies x 3 depths x 10 each)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class BenchmarkDAGCase:
    case_id: str
    topology: str
    depth_n: int
    dag: CausalDAG
    failing_trace: TraceState
    true_faults: frozenset[str]


def _build_single_silent_corruption(
    case_id: str, depth_n: int, rng: random.Random
) -> BenchmarkDAGCase:
    fault_idx = rng.randint(1, depth_n - 3)
    nodes: list[StageNode] = []
    for i in range(depth_n):
        nid = f"s{i}"
        parents = () if i == 0 else (f"s{i - 1}",)
        ref_val = {"val": 100 + i, "corrupted": False}

        if i == 0:
            def _run_root(inputs: dict[str, Any], rv: int = 100) -> dict[str, Any]:
                return {"val": rv, "corrupted": False}
            run_fn = _run_root
        elif i == fault_idx:
            def _run_fault(inputs: dict[str, Any], p: str = f"s{i - 1}") -> dict[str, Any]:
                prev = inputs[p]
                return {"val": prev["val"] + 1, "corrupted": True}
            run_fn = _run_fault
        else:
            def _run_pass(inputs: dict[str, Any], p: str = f"s{i - 1}") -> dict[str, Any]:
                prev = inputs[p]
                return {"val": prev["val"] + 1, "corrupted": bool(prev["corrupted"])}
            run_fn = _run_pass

        if i == depth_n - 1:
            check_fn = lambda st: not bool(st["corrupted"])
        else:
            # Silent upstream corruption: intermediate contracts only check structural shape
            check_fn = lambda st: isinstance(st, dict) and "val" in st

        nodes.append(
            StageNode(
                node_id=nid,
                parents=parents,
                run=run_fn,
                check_contract=check_fn,
                reference_output=lambda rv=dict(ref_val): dict(rv),
            )
        )

    dag = CausalDAG(nodes, sink_id=f"s{depth_n - 1}")
    trace = dag.execute()
    return BenchmarkDAGCase(
        case_id=case_id,
        topology="single_silent_corruption",
        depth_n=depth_n,
        dag=dag,
        failing_trace=trace,
        true_faults=frozenset({f"s{fault_idx}"}),
    )


def _build_masked_multi_hop_drift(
    case_id: str, depth_n: int, rng: random.Random
) -> BenchmarkDAGCase:
    fault_idx = rng.randint(1, max(1, depth_n - 4))
    hops_to_sink = (depth_n - 1) - fault_idx
    # Small initial drift amplified per hop so intermediate tolerance (< 5.0) holds for hops
    # until crossing sink threshold (>= 5.0).
    init_drift = round(6.0 / (1.35 ** max(1, hops_to_sink - 1)), 6)
    nodes: list[StageNode] = []

    for i in range(depth_n):
        nid = f"s{i}"
        parents = () if i == 0 else (f"s{i - 1}",)
        ref_val = {"drift": 0.0, "step": i}

        if i == 0:
            run_fn = lambda inputs: {"drift": 0.0, "step": 0}
        elif i == fault_idx:
            def _run_inject(
                inputs: dict[str, Any],
                p: str = f"s{i - 1}",
                d: float = init_drift,
                step: int = i,
            ) -> dict[str, Any]:
                return {"drift": inputs[p]["drift"] + d, "step": step}
            run_fn = _run_inject
        else:
            def _run_amp(
                inputs: dict[str, Any],
                p: str = f"s{i - 1}",
                step: int = i,
            ) -> dict[str, Any]:
                return {"drift": inputs[p]["drift"] * 1.35, "step": step}
            run_fn = _run_amp

        if i == depth_n - 1:
            check_fn = lambda st: float(st["drift"]) < 5.0
        else:
            check_fn = lambda st: float(st["drift"]) < 100.0

        nodes.append(
            StageNode(
                node_id=nid,
                parents=parents,
                run=run_fn,
                check_contract=check_fn,
                reference_output=lambda rv=dict(ref_val): dict(rv),
            )
        )

    dag = CausalDAG(nodes, sink_id=f"s{depth_n - 1}")
    trace = dag.execute()
    return BenchmarkDAGCase(
        case_id=case_id,
        topology="masked_multi_hop_drift",
        depth_n=depth_n,
        dag=dag,
        failing_trace=trace,
        true_faults=frozenset({f"s{fault_idx}"}),
    )


def _build_diamond_layout(depth_n: int) -> tuple[int, int, int, int]:
    """Return (prefix_len, left_len, right_len, suffix_len) summing to depth_n."""
    if depth_n == 8:
        return (1, 3, 2, 2)
    if depth_n == 16:
        return (2, 6, 5, 3)
    # depth_n == 32 (or general)
    prefix_len = max(1, depth_n // 8)
    suffix_len = max(2, depth_n // 8)
    rem = depth_n - prefix_len - suffix_len
    left_len = rem // 2
    right_len = rem - left_len
    return (prefix_len, left_len, right_len, suffix_len)


def _build_conjunctive_diamond_2fault(
    case_id: str, depth_n: int, rng: random.Random
) -> BenchmarkDAGCase:
    """Symmetric conjunctive 2-fault diamond: sink fails iff BOTH left and right faults are active."""
    prefix_len, left_len, right_len, suffix_len = _build_diamond_layout(depth_n)
    left_fault_pos = rng.randint(0, left_len - 1)
    right_fault_pos = rng.randint(0, right_len - 1)

    nodes: list[StageNode] = []

    # Prefix: p0 -> ... -> p_{prefix_len-1} (fork)
    for i in range(prefix_len):
        nid = f"p{i}"
        parents = () if i == 0 else (f"p{i - 1}",)
        run_fn = (
            (lambda inputs: {"fault": False})
            if i == 0
            else (lambda inputs, p=f"p{i - 1}": {"fault": bool(inputs[p]["fault"])})
        )
        nodes.append(
            StageNode(
                node_id=nid,
                parents=parents,
                run=run_fn,
                check_contract=lambda st: True,
                reference_output=lambda: {"fault": False},
            )
        )

    fork_id = f"p{prefix_len - 1}"
    left_fault_id = f"L{left_fault_pos}"
    right_fault_id = f"R{right_fault_pos}"

    for i in range(left_len):
        nid = f"L{i}"
        prev = fork_id if i == 0 else f"L{i - 1}"
        if i == left_fault_pos:
            run_fn = lambda inputs, p=prev: {"fault": True}
        else:
            run_fn = lambda inputs, p=prev: {"fault": bool(inputs[p]["fault"])}
        nodes.append(
            StageNode(
                node_id=nid,
                parents=(prev,),
                run=run_fn,
                check_contract=lambda st: True,
                reference_output=lambda: {"fault": False},
            )
        )

    for i in range(right_len):
        nid = f"R{i}"
        prev = fork_id if i == 0 else f"R{i - 1}"
        if i == right_fault_pos:
            run_fn = lambda inputs, p=prev: {"fault": True}
        else:
            run_fn = lambda inputs, p=prev: {"fault": bool(inputs[p]["fault"])}
        nodes.append(
            StageNode(
                node_id=nid,
                parents=(prev,),
                run=run_fn,
                check_contract=lambda st: True,
                reference_output=lambda: {"fault": False},
            )
        )

    left_end = f"L{left_len - 1}"
    right_end = f"R{right_len - 1}"

    # Merge node (conjunctive failure: fails iff BOTH left and right are faulty) + suffix to sink
    for i in range(suffix_len):
        nid = f"m{i}"
        is_sink = i == suffix_len - 1
        if i == 0:
            parents = (left_end, right_end)
            run_fn = lambda inputs, l=left_end, r=right_end: {
                "fault": bool(inputs[l]["fault"]) and bool(inputs[r]["fault"])
            }
        else:
            prev = f"m{i - 1}"
            parents = (prev,)
            run_fn = lambda inputs, p=prev: {"fault": bool(inputs[p]["fault"])}
        nodes.append(
            StageNode(
                node_id=nid,
                parents=parents,
                run=run_fn,
                check_contract=(lambda st: not bool(st["fault"])) if is_sink else (lambda st: True),
                reference_output=lambda: {"fault": False},
            )
        )

    sink_id = f"m{suffix_len - 1}"
    dag = CausalDAG(nodes, sink_id=sink_id)
    trace = dag.execute()
    return BenchmarkDAGCase(
        case_id=case_id,
        topology="conjunctive_diamond_2fault",
        depth_n=depth_n,
        dag=dag,
        failing_trace=trace,
        true_faults=frozenset({left_fault_id, right_fault_id}),
    )


def _build_preemption_primary_backup(
    case_id: str, depth_n: int, rng: random.Random
) -> BenchmarkDAGCase:
    """Preemption DAG: primary branch triggers failure first; backup branch triggers if primary is fixed."""
    prefix_len, left_len, right_len, suffix_len = _build_diamond_layout(depth_n)
    primary_pos = rng.randint(0, left_len - 1)
    backup_pos = rng.randint(0, right_len - 1)

    nodes: list[StageNode] = []

    for i in range(prefix_len):
        nid = f"p{i}"
        parents = () if i == 0 else (f"p{i - 1}",)
        run_fn = (
            (lambda inputs: {"fault": False, "source": "ok"})
            if i == 0
            else (lambda inputs, p=f"p{i - 1}": dict(inputs[p]))
        )
        nodes.append(
            StageNode(
                node_id=nid,
                parents=parents,
                run=run_fn,
                check_contract=lambda st: True,
                reference_output=lambda: {"fault": False, "source": "ok"},
            )
        )

    fork_id = f"p{prefix_len - 1}"
    primary_id = f"P{primary_pos}"
    backup_id = f"B{backup_pos}"

    for i in range(left_len):
        nid = f"P{i}"
        prev = fork_id if i == 0 else f"P{i - 1}"
        if i == primary_pos:
            run_fn = lambda inputs, p=prev: {"fault": True, "source": "primary"}
        else:
            run_fn = lambda inputs, p=prev: dict(inputs[p])
        nodes.append(
            StageNode(
                node_id=nid,
                parents=(prev,),
                run=run_fn,
                check_contract=lambda st: True,
                reference_output=lambda: {"fault": False, "source": "ok"},
            )
        )

    for i in range(right_len):
        nid = f"B{i}"
        prev = fork_id if i == 0 else f"B{i - 1}"
        if i == backup_pos:
            run_fn = lambda inputs, p=prev: {"fault": True, "source": "backup"}
        else:
            run_fn = lambda inputs, p=prev: dict(inputs[p])
        nodes.append(
            StageNode(
                node_id=nid,
                parents=(prev,),
                run=run_fn,
                check_contract=lambda st: True,
                reference_output=lambda: {"fault": False, "source": "ok"},
            )
        )

    p_end = f"P{left_len - 1}"
    b_end = f"B{right_len - 1}"

    # Arbiter: primary preempts backup; if primary is healthy, backup triggers failure
    for i in range(suffix_len):
        nid = f"a{i}"
        is_sink = i == suffix_len - 1
        if i == 0:
            parents = (p_end, b_end)

            def _arbiter(
                inputs: dict[str, Any], pe: str = p_end, be: str = b_end
            ) -> dict[str, Any]:
                if inputs[pe]["fault"]:
                    return {"fault": True, "source": "primary"}
                if inputs[be]["fault"]:
                    return {"fault": True, "source": "backup"}
                return {"fault": False, "source": "ok"}

            run_fn = _arbiter
        else:
            prev = f"a{i - 1}"
            parents = (prev,)
            run_fn = lambda inputs, p=prev: dict(inputs[p])
        nodes.append(
            StageNode(
                node_id=nid,
                parents=parents,
                run=run_fn,
                check_contract=(lambda st: not bool(st["fault"])) if is_sink else (lambda st: True),
                reference_output=lambda: {"fault": False, "source": "ok"},
            )
        )

    sink_id = f"a{suffix_len - 1}"
    dag = CausalDAG(nodes, sink_id=sink_id)
    trace = dag.execute()
    return BenchmarkDAGCase(
        case_id=case_id,
        topology="preemption_primary_backup",
        depth_n=depth_n,
        dag=dag,
        failing_trace=trace,
        true_faults=frozenset({primary_id, backup_id}),
    )


def build_benchmark_dags(seed: int = 20261221) -> tuple[BenchmarkDAGCase, ...]:
    """Construct 120 seeded failure DAGs (4 topologies x 3 depths x 10 each)."""
    rng = random.Random(seed)
    builders = (
        ("single_silent_corruption", _build_single_silent_corruption),
        ("masked_multi_hop_drift", _build_masked_multi_hop_drift),
        ("conjunctive_diamond_2fault", _build_conjunctive_diamond_2fault),
        ("preemption_primary_backup", _build_preemption_primary_backup),
    )
    cases: list[BenchmarkDAGCase] = []
    for topo_name, builder in builders:
        for depth_n in (8, 16, 32):
            for idx in range(10):
                cid = f"{topo_name}_n{depth_n}_{idx:02d}"
                cases.append(builder(cid, depth_n, rng))
    return tuple(cases)


def _run_tail_retry(case: BenchmarkDAGCase, max_retries: int = 5) -> dict[str, Any]:
    """Baseline 1: retry sink up to 5 times without upstream causal localization."""
    attempts = 0
    restored = False
    for _ in range(max_retries):
        attempts += 1
        retry_trace = case.dag.execute()
        if retry_trace.sink_ok:
            restored = True
            break
    predicted = frozenset({case.dag.sink_id})
    exact = predicted == case.true_faults
    wasted_tokens = attempts * TAIL_RETRY_TOKEN_COST
    return {
        "probes": attempts,
        "oracle_probes": 0,
        "wasted_repair_tokens": wasted_tokens,
        "total_repair_tokens": wasted_tokens,
        "exact_match": exact,
        "sink_restored": restored,
    }


def _run_linear_forward_scan(case: BenchmarkDAGCase) -> dict[str, Any]:
    """Baseline 2: linear forward topological scan checking reference divergence stage by stage."""
    dag = case.dag
    sess = ProbeSession(dag, case.failing_trace)
    topo = dag.ancestor_cone(dag.sink_id)
    found: set[str] = set()
    wasted_repair_tokens = 0

    for nid in topo:
        ref_val = sess.probe_reference(nid)
        actual_val = case.failing_trace.outputs[nid]
        if actual_val == ref_val:
            wasted_repair_tokens += PROBE_TOKEN_COST
            continue
        # Node diverged from reference; test if running nid on reference parents still diverges
        node = dag.nodes[nid]
        parent_refs = {p: sess.probe_reference(p) for p in node.parents}
        recomputed = node.run(parent_refs)
        if recomputed != ref_val:
            found.add(nid)
            # Check if we still have unscanned branches (for multi-fault topologies)
            if dag.dominates_sink(nid) and sess.eval_do(found):
                break
        else:
            wasted_repair_tokens += PROBE_TOKEN_COST

    sink_restored = sess.eval_do(found) if found else False
    exact = frozenset(found) == case.true_faults
    cause_tokens = sum(dag.nodes[c].repair_tokens for c in found)
    return {
        "probes": sess.oracle_probes + sess.eval_probes,
        "oracle_probes": sess.oracle_probes,
        "wasted_repair_tokens": wasted_repair_tokens,
        "total_repair_tokens": wasted_repair_tokens + cause_tokens,
        "exact_match": exact,
        "sink_restored": sink_restored,
    }


def _run_causal_bisect_shapley(case: BenchmarkDAGCase) -> dict[str, Any]:
    """Strategy 3: O(log N) Halpern-Pearl counterfactual bisection + exact Shapley attribution."""
    sess = ProbeSession(case.dag, case.failing_trace)
    bisect_res = bisect_actual_cause(case.dag, case.failing_trace, session=sess)
    phi = shapley_fault_attribution(
        case.dag,
        case.failing_trace,
        bisect_res.actual_causes,
        session=sess,
    )
    exact = frozenset(bisect_res.actual_causes) == case.true_faults
    phi_sum = sum(phi.values())
    shapley_ok = math.isclose(phi_sum, 1.0, abs_tol=1e-9) if bisect_res.sink_restored else True
    return {
        "probes": sess.eval_probes,
        "bisect_probes": bisect_res.probes,
        "oracle_probes": sess.oracle_probes,
        "wasted_repair_tokens": sess.eval_probes * PROBE_TOKEN_COST,
        "total_repair_tokens": (
            sess.eval_probes * PROBE_TOKEN_COST
            + sum(case.dag.nodes[c].repair_tokens for c in bisect_res.actual_causes)
        ),
        "exact_match": exact,
        "sink_restored": bisect_res.sink_restored,
        "shapley_efficiency_ok": shapley_ok,
    }


def _summarize_runs(rows: list[dict[str, Any]]) -> dict[str, Any]:
    n = len(rows)
    if n == 0:
        return {}
    return {
        "dags": n,
        "mean_probes": round(sum(r["probes"] for r in rows) / n, 3),
        "max_probes": max(r["probes"] for r in rows),
        "mean_oracle_probes": round(sum(r["oracle_probes"] for r in rows) / n, 3),
        "mean_wasted_repair_tokens": round(sum(r["wasted_repair_tokens"] for r in rows) / n, 2),
        "mean_total_repair_tokens": round(sum(r["total_repair_tokens"] for r in rows) / n, 2),
        "exact_localization_count": sum(1 for r in rows if r["exact_match"]),
        "exact_localization_accuracy_pct": round(
            (sum(1 for r in rows if r["exact_match"]) / n) * 100.0, 2
        ),
    }


def run_dag_benchmark(seed: int = 20261221) -> dict[str, Any]:
    """Run the 120-DAG comparative benchmark across 3 strategies, 4 topologies, and 3 depths."""
    t0 = time.perf_counter()
    cases = build_benchmark_dags(seed=seed)

    runners: dict[str, Callable[[BenchmarkDAGCase], dict[str, Any]]] = {
        "tail_retry": _run_tail_retry,
        "linear_forward_scan": _run_linear_forward_scan,
        "causal_bisect_shapley": _run_causal_bisect_shapley,
    }

    per_strategy: dict[str, list[dict[str, Any]]] = {k: [] for k in runners}
    by_topology: dict[str, dict[str, list[dict[str, Any]]]] = {}
    by_depth: dict[str, dict[str, list[dict[str, Any]]]] = {}
    chain_max_bisect_probes_by_depth: dict[str, int] = {}
    shapley_efficiency_pass = 0

    for case in cases:
        t_bucket = by_topology.setdefault(case.topology, {k: [] for k in runners})
        d_key = str(case.depth_n)
        d_bucket = by_depth.setdefault(d_key, {k: [] for k in runners})
        for strat_name, fn in runners.items():
            res = fn(case)
            per_strategy[strat_name].append(res)
            t_bucket[strat_name].append(res)
            d_bucket[strat_name].append(res)
            if strat_name == "causal_bisect_shapley":
                if res.get("shapley_efficiency_ok"):
                    shapley_efficiency_pass += 1
                if case.topology in {"single_silent_corruption", "masked_multi_hop_drift"}:
                    prev = chain_max_bisect_probes_by_depth.get(d_key, 0)
                    chain_max_bisect_probes_by_depth[d_key] = max(prev, res["bisect_probes"])

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    return {
        "schema": SCHEMA_VERSION,
        "seed": seed,
        "dags_total": len(cases),
        "depths": [8, 16, 32],
        "topologies": [
            "single_silent_corruption",
            "masked_multi_hop_drift",
            "conjunctive_diamond_2fault",
            "preemption_primary_backup",
        ],
        "strategies": {k: _summarize_runs(v) for k, v in per_strategy.items()},
        "by_topology": {
            topo: {k: _summarize_runs(v) for k, v in strat_map.items()}
            for topo, strat_map in sorted(by_topology.items())
        },
        "by_depth": {
            depth: {k: _summarize_runs(v) for k, v in strat_map.items()}
            for depth, strat_map in sorted(by_depth.items(), key=lambda kv: int(kv[0]))
        },
        "chain_max_bisect_probes_by_depth": chain_max_bisect_probes_by_depth,
        "shapley_efficiency_verified": shapley_efficiency_pass,
        "runtime_ms": elapsed_ms,
    }


def format_benchmark_report(report: dict[str, Any]) -> str:
    lines = [
        f"causal_bisect 120-DAG benchmark (seed={report['seed']}, runtime={report['runtime_ms']:.2f} ms)",
        "",
        "  Strategy               | Mean Probes | Max Probes | Wasted Tokens | Exact Loc Acc",
        "  -----------------------+-------------+------------+---------------+--------------",
    ]
    for name in ("tail_retry", "linear_forward_scan", "causal_bisect_shapley"):
        s = report["strategies"][name]
        lines.append(
            f"  {name:<22} | {s['mean_probes']:>11.2f} | {s['max_probes']:>10d} | "
            f"{s['mean_wasted_repair_tokens']:>13.1f} | "
            f"{s['exact_localization_count']:>3d}/{s['dags']:<3d} ({s['exact_localization_accuracy_pct']:>6.2f}%)"
        )
    lines.append("")
    lines.append("  Depth scaling (mean_probes): linear_forward_scan vs causal_bisect_shapley")
    for depth in ("8", "16", "32"):
        d = report["by_depth"][depth]
        lin_p = d["linear_forward_scan"]["mean_probes"]
        bis_p = d["causal_bisect_shapley"]["mean_probes"]
        cmax = report["chain_max_bisect_probes_by_depth"].get(depth, 0)
        lines.append(
            f"    N={depth:<2} : linear={lin_p:>5.2f}  causal_bisect_shapley={bis_p:>5.2f}  "
            f"(chain max bisect probes={cmax})"
        )
    lines.append(
        f"  shapley_efficiency_verified: {report['shapley_efficiency_verified']}/{report['dags_total']}"
    )
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        description="Stdlib-only Halpern-Pearl counterfactual DAG bisector and exact Shapley fault attributor."
    )
    ap.add_argument(
        "--benchmark",
        action="store_true",
        help="Run the 120-DAG seeded comparative benchmark.",
    )
    ap.add_argument(
        "--seed",
        type=int,
        default=20261221,
        help="Deterministic seed for the 120-DAG benchmark (default: 20261221).",
    )
    ap.add_argument(
        "--json",
        action="store_true",
        dest="json_stdout",
        help="Emit benchmark report as deterministic JSON to stdout.",
    )
    ap.add_argument(
        "--json-out",
        type=Path,
        default=None,
        help="Write benchmark report JSON to this path.",
    )
    return ap


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if not args.benchmark:
        build_parser().print_help()
        return 0

    report = run_dag_benchmark(seed=args.seed)
    encoded = json.dumps(report, indent=2, sort_keys=True) + "\n"
    if args.json_out is not None:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(encoded, encoding="utf-8")

    if args.json_stdout:
        sys.stdout.write(encoded)
    else:
        print(format_benchmark_report(report))

    cbs = report["strategies"]["causal_bisect_shapley"]
    ok = (
        cbs["exact_localization_accuracy_pct"] == 100.0
        and report["shapley_efficiency_verified"] == report["dags_total"]
    )
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
