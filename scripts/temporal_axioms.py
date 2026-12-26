#!/usr/bin/env python3
'''temporal_axioms.py - pure-stdlib workflow protocol and crash-resume verifier.

Verifies structured workflow execution traces and finite state-machine models
(schema temporal-axioms.v1) against five deterministic axioms (TA-1..TA-5):

  - TA-1: Mutual exclusion, resource capacity, and zombie-lease safety
  - TA-2: Crash-resume idempotence across simulated step-k replay windows
  - TA-3: Bounded liveness, Tarjan SCC trap freedom, and BFS deadlock checks
  - TA-4: Causal precedence and exact-token serialization for gated actions
  - TA-5: Retry-storm backoff monotonicity and consecutive noop wakeup bounds

Stdlib-only (Python 3.10+). Zero third-party runtime dependencies.
'''
from __future__ import annotations

import argparse
import json
import sys
import time
from collections import deque
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Mapping, Sequence

SCHEMA_VERSION = 'temporal-axioms.v1'

# Canonical axiom defaults
TA1_DEFAULT_CAPACITY = 1
TA2_VALID_EFFECTS = frozenset(
    {'read_only', 'idempotent', 'check_before_act', 'non_idempotent'}
)
TA3_DEFAULT_MAX_STEPS = 50
TA4_DEFAULT_GATES: dict[str, tuple[str, ...]] = {
    'merge': ('review_go',),
    'deploy': ('attestation_pass',),
    'promote': ('spec_merged',),
}
TA5_DEFAULT_MAX_NOOP_WAKES = 3

_ACQUIRE_KINDS = frozenset({'acquire', 'lease_acquire', 'lock_acquire'})
_RELEASE_KINDS = frozenset({'release', 'lease_release', 'lock_release'})
_TTL_EXPIRE_KINDS = frozenset({'ttl_expire', 'lease_expire', 'lock_expire'})
_CRASH_KINDS = frozenset({'crash', 'timeout', 'timeout_kill', 'abort', 'kill'})
_TERMINAL_EVENT_KINDS = frozenset({'complete', 'terminate', 'done', 'succeeded', 'failed_terminal'})
_NOOP_WAKE_KINDS = frozenset({'noop_wake', 'poll_noop', 'deadline_wake', 'empty_poll'})
_WAKE_OR_POLL_KINDS = frozenset({'wake', 'poll', 'tick', 'heartbeat', 'retry', 'backoff', 'poll_retry'})
_RETRY_KINDS = frozenset({'retry', 'backoff', 'poll_retry', 'wake', 'deadline_wake', 'noop_wake'})
_PROGRESS_KINDS = frozenset(
    {
        'step',
        'work',
        'progress',
        'state_change',
        'acquire',
        'lease_acquire',
        'release',
        'lease_release',
        'review_go',
        'attestation_pass',
        'spec_merged',
        'merge',
        'deploy',
        'promote',
        'complete',
        'terminate',
        'done',
        'succeeded',
    }
)


@dataclass(frozen=True)
class Violation:
    axiom: str
    kind: str
    detail: str
    measured: float
    threshold: float
    subject: str = ''


@dataclass(frozen=True)
class AxiomResult:
    axiom: str
    passed: bool
    violations: tuple[Violation, ...] = ()
    metrics: dict[str, Any] = field(default_factory=dict)


def _event_kind(ev: Mapping[str, Any]) -> str:
    return str(ev.get('kind') or ev.get('type') or ev.get('action') or '').strip()


def _extract_token(ev: Mapping[str, Any]) -> str | None:
    for key in ('token', 'head_sha', 'head', 'sha', 'commit_sha'):
        val = ev.get(key)
        if val is not None and str(val).strip():
            return str(val).strip()
    return None


def _extract_target(ev: Mapping[str, Any]) -> str | None:
    for key in ('target', 'pr', 'repo', 'artifact', 'subject'):
        val = ev.get(key)
        if val is not None and str(val).strip():
            return f'{key}:{str(val).strip()}'
    return None


def _resource_capacity(
    resources: Mapping[str, Any],
    resource: str,
    event_override: Any = None,
) -> int:
    if event_override is not None:
        return int(event_override)
    spec = resources.get(resource)
    if isinstance(spec, Mapping):
        return int(spec.get('capacity', TA1_DEFAULT_CAPACITY))
    if isinstance(spec, (int, float)):
        return int(spec)
    return TA1_DEFAULT_CAPACITY


def _resource_ttl(
    resources: Mapping[str, Any],
    resource: str,
    event_override: Any = None,
) -> float | None:
    if event_override is not None:
        return float(event_override)
    spec = resources.get(resource)
    if isinstance(spec, Mapping) and spec.get('ttl_s') is not None:
        return float(spec['ttl_s'])
    return None


# ---------------------------------------------------------------------------
# TA-1: Mutual Exclusion, Capacity, and Zombie-Lease Safety
# ---------------------------------------------------------------------------

def evaluate_ta1(
    doc: Mapping[str, Any],
    *,
    enforce_capacity: bool = True,
    enforce_zombie_leases: bool = True,
    capacity_slack: int = 0,
) -> AxiomResult:
    '''Verify resource capacity bounds and zombie-lease freedom across a trace or model.'''
    violations: list[Violation] = []
    resources = doc.get('resources') if isinstance(doc.get('resources'), Mapping) else {}
    max_holders_seen: dict[str, int] = {}
    leases_checked = 0
    zombie_count = 0

    # 1. Event trace evaluation
    events = doc.get('events')
    if isinstance(events, Sequence) and not isinstance(events, (str, bytes)):
        active: dict[str, dict[str, dict[str, Any]]] = {}
        saw_boundary = bool(doc.get('terminal', False))
        status_str = str(doc.get('status', '')).strip().lower()
        if status_str in {'completed', 'failed', 'crashed', 'timed_out', 'terminated', 'done'}:
            saw_boundary = True
        crashed_holders: set[str] = set()

        for idx, raw_ev in enumerate(events):
            if not isinstance(raw_ev, Mapping):
                continue
            kind = _event_kind(raw_ev)
            resource = str(raw_ev.get('resource') or '').strip()
            holder = str(raw_ev.get('holder') or raw_ev.get('owner') or raw_ev.get('pid') or '').strip()
            ts = raw_ev.get('ts')
            ts_val = float(ts) if isinstance(ts, (int, float)) else None

            if raw_ev.get('terminal') is True or kind in _TERMINAL_EVENT_KINDS:
                saw_boundary = True

            if kind in _ACQUIRE_KINDS and resource:
                leases_checked += 1
                cap = _resource_capacity(resources, resource, raw_ev.get('capacity'))
                ttl_s = _resource_ttl(resources, resource, raw_ev.get('ttl_s'))
                holder_id = holder or f'anon@{idx}'
                holders_map = active.setdefault(resource, {})
                holders_map[holder_id] = {
                    'acquired_idx': idx,
                    'acquired_ts': ts_val,
                    'ttl_s': ttl_s,
                }
                count = len(holders_map)
                if count > max_holders_seen.get(resource, 0):
                    max_holders_seen[resource] = count
                if enforce_capacity and count > cap + capacity_slack:
                    violations.append(
                        Violation(
                            axiom='TA-1',
                            kind='capacity_exceeded',
                            detail=(
                                f'resource {resource!r} held by {count} holders '
                                f'{sorted(holders_map)} exceeding capacity {cap} at event {idx}'
                            ),
                            measured=float(count),
                            threshold=float(cap),
                            subject=resource,
                        )
                    )
            elif (kind in _RELEASE_KINDS or kind in _TTL_EXPIRE_KINDS) and resource:
                holders_map = active.get(resource)
                if holders_map:
                    if not holder or holder == '*':
                        holders_map.clear()
                    else:
                        holders_map.pop(holder, None)
            elif kind in _CRASH_KINDS:
                saw_boundary = True
                if holder:
                    crashed_holders.add(holder)

            # Check for leases visibly past their declared TTL without explicit expiry
            if enforce_zombie_leases and ts_val is not None:
                for res_name, holders_map in active.items():
                    for h_id, info in list(holders_map.items()):
                        acq_ts = info.get('acquired_ts')
                        ttl_s = info.get('ttl_s')
                        if acq_ts is not None and ttl_s is not None and ts_val > acq_ts + ttl_s:
                            if not info.get('ttl_flagged'):
                                info['ttl_flagged'] = True
                                zombie_count += 1
                                violations.append(
                                    Violation(
                                        axiom='TA-1',
                                        kind='zombie_lease_past_ttl',
                                        detail=(
                                            f'lease on {res_name!r} held by {h_id!r} exceeded '
                                            f'TTL {ttl_s}s at ts={ts_val} without explicit ttl_expire or release'
                                        ),
                                        measured=float(ts_val - acq_ts),
                                        threshold=float(ttl_s),
                                        subject=f'{res_name}:{h_id}',
                                    )
                                )

        if enforce_zombie_leases and saw_boundary:
            for res_name in sorted(active):
                for h_id in sorted(active[res_name]):
                    info = active[res_name][h_id]
                    if info.get('ttl_flagged'):
                        continue
                    zombie_count += 1
                    cause = 'crashed holder' if h_id in crashed_holders else 'terminal/crash boundary'
                    violations.append(
                        Violation(
                            axiom='TA-1',
                            kind='zombie_lease',
                            detail=(
                                f'lease on {res_name!r} held by {h_id!r} survived past '
                                f'{cause} without explicit release or ttl_expire'
                            ),
                            measured=1.0,
                            threshold=0.0,
                            subject=f'{res_name}:{h_id}',
                        )
                    )

    # 2. Finite state-machine model state-holder evaluation
    states = doc.get('states')
    terminal_states = set(doc.get('terminal_states') or ())
    crash_states = set(doc.get('crash_states') or ())
    if isinstance(states, Mapping):
        state_items = list(states.items())
    elif isinstance(states, Sequence) and not isinstance(states, (str, bytes)):
        state_items = [
            (str(s.get('id') or s.get('name') or f'state_{i}'), s)
            for i, s in enumerate(states)
            if isinstance(s, Mapping)
        ]
    else:
        state_items = []

    for state_name, state_meta in sorted(state_items, key=lambda pair: pair[0]):
        if not isinstance(state_meta, Mapping):
            continue
        holders_by_res = state_meta.get('holders')
        if not isinstance(holders_by_res, Mapping):
            continue
        is_boundary = (
            state_name in terminal_states
            or state_name in crash_states
            or bool(state_meta.get('terminal'))
            or bool(state_meta.get('crashed'))
        )
        ttl_expired = bool(state_meta.get('ttl_expired'))
        for res_name in sorted(holders_by_res):
            raw_holders = holders_by_res[res_name]
            if isinstance(raw_holders, (list, tuple, set)):
                holder_list = [str(h) for h in raw_holders]
            elif raw_holders is None:
                holder_list = []
            else:
                holder_list = [str(raw_holders)]
            leases_checked += len(holder_list)
            count = len(holder_list)
            if count > max_holders_seen.get(res_name, 0):
                max_holders_seen[res_name] = count
            cap = _resource_capacity(resources, res_name)
            if enforce_capacity and count > cap + capacity_slack:
                violations.append(
                    Violation(
                        axiom='TA-1',
                        kind='capacity_exceeded',
                        detail=(
                            f'state {state_name!r} has {count} holders for {res_name!r} '
                            f'exceeding capacity {cap}'
                        ),
                        measured=float(count),
                        threshold=float(cap),
                        subject=f'{state_name}:{res_name}',
                    )
                )
            if enforce_zombie_leases and is_boundary and count > 0 and not ttl_expired:
                zombie_count += count
                violations.append(
                    Violation(
                        axiom='TA-1',
                        kind='zombie_lease',
                        detail=(
                            f'terminal/crash state {state_name!r} retains {count} active lease(s) '
                            f'on {res_name!r} without explicit release or ttl_expired'
                        ),
                        measured=float(count),
                        threshold=0.0,
                        subject=f'{state_name}:{res_name}',
                    )
                )

    return AxiomResult(
        axiom='TA-1',
        passed=len(violations) == 0,
        violations=tuple(violations),
        metrics={
            'leases_checked': leases_checked,
            'max_holders_by_resource': max_holders_seen,
            'zombie_leases': zombie_count,
        },
    )


# ---------------------------------------------------------------------------
# TA-2: Crash-Resume Idempotence
# ---------------------------------------------------------------------------

def _extract_steps(doc: Mapping[str, Any]) -> list[dict[str, Any]]:
    raw_steps = doc.get('steps')
    if isinstance(raw_steps, Sequence) and not isinstance(raw_steps, (str, bytes)):
        return [dict(s) for s in raw_steps if isinstance(s, Mapping)]
    raw_events = doc.get('events')
    if isinstance(raw_events, Sequence) and not isinstance(raw_events, (str, bytes)):
        steps: list[dict[str, Any]] = []
        for idx, ev in enumerate(raw_events):
            if isinstance(ev, Mapping) and ('effect' in ev or 'guards' in ev or 'checkpoint' in ev):
                item = dict(ev)
                item.setdefault('id', str(ev.get('step') or ev.get('name') or f'event_{idx}'))
                steps.append(item)
        return steps
    return []


def _step_has_inline_guard(step: Mapping[str, Any]) -> bool:
    if step.get('check_before_act') is True:
        return True
    guard = step.get('guard')
    if isinstance(guard, str) and guard.strip().lower() in {
        'check_before_act',
        'check-before-act',
        'exists_check',
        'list_then_create',
    }:
        return True
    if isinstance(guard, Mapping) and str(guard.get('type', '')).strip().lower() in {
        'check_before_act',
        'check-before-act',
    }:
        return True
    return False


def _step_guarded_in_window(
    step_id: str,
    window_steps: Sequence[Mapping[str, Any]],
) -> bool:
    for prior in window_steps:
        prior_effect = str(prior.get('effect', '')).strip().lower()
        prior_role = str(prior.get('role', '')).strip().lower()
        is_check = prior_effect in {'read_only', 'check_before_act'} or prior_role == 'check'
        if not is_check:
            continue
        guards = prior.get('guards') or prior.get('checks')
        if isinstance(guards, str) and guards.strip() == step_id:
            return True
        if isinstance(guards, Sequence) and not isinstance(guards, (str, bytes)):
            if step_id in [str(g) for g in guards]:
                return True
    return False


def evaluate_ta2(
    doc: Mapping[str, Any],
    *,
    enforce_crash_replay: bool = True,
    require_guard_in_replay_window: bool = True,
) -> AxiomResult:
    '''Simulate crash + replay from every step k and flag unguarded non-idempotent effects.'''
    steps = _extract_steps(doc)
    violations: list[Violation] = []
    if not steps:
        return AxiomResult(
            axiom='TA-2',
            passed=True,
            violations=(),
            metrics={
                'steps_analyzed': 0,
                'crash_points_simulated': 0,
                'unsafe_replay_steps': 0,
            },
        )

    flagged_pairs: set[tuple[int, str]] = set()
    crash_points_simulated = 0

    for k in range(len(steps)):
        crash_points_simulated += 1
        step_k = steps[k]
        # Determine resume boundary: explicit resume_from, else latest checkpoint strictly before k, else 0.
        if isinstance(step_k.get('resume_from'), int):
            resume_idx = max(0, min(k, int(step_k['resume_from'])))
        else:
            resume_idx = 0
            for j in range(k - 1, -1, -1):
                if steps[j].get('checkpoint') is True:
                    resume_idx = j + 1
                    break

        replay_slice = steps[resume_idx : k + 1]
        for offset, step in enumerate(replay_slice):
            step_idx = resume_idx + offset
            step_id = str(step.get('id') or step.get('name') or f'step_{step_idx}')
            effect = str(step.get('effect') or '').strip().lower()
            if not effect:
                continue

            if effect not in TA2_VALID_EFFECTS:
                key = (step_idx, 'unknown_step_effect')
                if key not in flagged_pairs:
                    flagged_pairs.add(key)
                    violations.append(
                        Violation(
                            axiom='TA-2',
                            kind='unknown_step_effect',
                            detail=f'step {step_id!r} declares unknown effect {effect!r}',
                            measured=1.0,
                            threshold=0.0,
                            subject=step_id,
                        )
                    )
                continue

            if effect != 'non_idempotent' or not enforce_crash_replay:
                continue

            inline_ok = _step_has_inline_guard(step)
            window_prior = replay_slice[:offset]
            all_prior = steps[:step_idx]
            window_guard_ok = _step_guarded_in_window(step_id, window_prior)
            any_prior_guard_ok = _step_guarded_in_window(step_id, all_prior)

            if inline_ok:
                continue
            if require_guard_in_replay_window:
                if window_guard_ok:
                    continue
                if any_prior_guard_ok:
                    key = (step_idx, 'guard_skipped_on_resume')
                    if key not in flagged_pairs:
                        flagged_pairs.add(key)
                        violations.append(
                            Violation(
                                axiom='TA-2',
                                kind='guard_skipped_on_resume',
                                detail=(
                                    f'crash at step {k} resumes at step {resume_idx}, replaying '
                                    f'non_idempotent step {step_id!r} after bypassing its prior check guard'
                                ),
                                measured=float(k - resume_idx + 1),
                                threshold=0.0,
                                subject=step_id,
                            )
                        )
                    continue
            else:
                if any_prior_guard_ok:
                    continue

            key = (step_idx, 'unguarded_non_idempotent')
            if key not in flagged_pairs:
                flagged_pairs.add(key)
                violations.append(
                    Violation(
                        axiom='TA-2',
                        kind='unguarded_non_idempotent',
                        detail=(
                            f'crash at step {k} (resume={resume_idx}) replays non_idempotent '
                            f'step {step_id!r} without a check-before-act guard'
                        ),
                        measured=1.0,
                        threshold=0.0,
                        subject=step_id,
                    )
                )

    return AxiomResult(
        axiom='TA-2',
        passed=len(violations) == 0,
        violations=tuple(violations),
        metrics={
            'steps_analyzed': len(steps),
            'crash_points_simulated': crash_points_simulated,
            'unsafe_replay_steps': len(violations),
        },
    )


# ---------------------------------------------------------------------------
# TA-3: Bounded Liveness and Deadlock/SCC Trap Freedom
# ---------------------------------------------------------------------------

def _tarjan_scc(nodes: Sequence[str], adj: Mapping[str, Sequence[str]]) -> list[list[str]]:
    '''Deterministic Tarjan strongly-connected-component decomposition.'''
    index_counter = 0
    indices: dict[str, int] = {}
    lowlink: dict[str, int] = {}
    stack: list[str] = []
    on_stack: set[str] = set()
    sccs: list[list[str]] = []

    def strongconnect(start: str) -> None:
        nonlocal index_counter
        # Iterative Tarjan to avoid recursion-limit issues on large state graphs
        call_stack: list[tuple[str, int]] = [(start, 0)]
        indices[start] = index_counter
        lowlink[start] = index_counter
        index_counter += 1
        stack.append(start)
        on_stack.add(start)

        while call_stack:
            v, nb_idx = call_stack[-1]
            neighbors = adj.get(v, ())
            if nb_idx < len(neighbors):
                call_stack[-1] = (v, nb_idx + 1)
                w = neighbors[nb_idx]
                if w not in indices:
                    indices[w] = index_counter
                    lowlink[w] = index_counter
                    index_counter += 1
                    stack.append(w)
                    on_stack.add(w)
                    call_stack.append((w, 0))
                elif w in on_stack:
                    if indices[w] < lowlink[v]:
                        lowlink[v] = indices[w]
            else:
                call_stack.pop()
                if lowlink[v] == indices[v]:
                    comp: list[str] = []
                    while True:
                        w = stack.pop()
                        on_stack.remove(w)
                        comp.append(w)
                        if w == v:
                            break
                    sccs.append(sorted(comp))
                if call_stack:
                    parent = call_stack[-1][0]
                    if lowlink[v] < lowlink[parent]:
                        lowlink[parent] = lowlink[v]

    for node in sorted(nodes):
        if node not in indices:
            strongconnect(node)

    sccs.sort(key=lambda c: c[0])
    return sccs


def _bfs_reachable(starts: Sequence[str], adj: Mapping[str, Sequence[str]]) -> set[str]:
    visited: set[str] = set()
    q: deque[str] = deque()
    for s in sorted(starts):
        if s not in visited:
            visited.add(s)
            q.append(s)
    while q:
        u = q.popleft()
        for v in adj.get(u, ()):
            if v not in visited:
                visited.add(v)
                q.append(v)
    return visited


def _extract_graph(doc: Mapping[str, Any]) -> tuple[list[str], dict[str, list[str]], set[str], list[str]] | None:
    raw_transitions = doc.get('transitions')
    if raw_transitions is None:
        return None

    nodes: set[str] = set()
    adj_sets: dict[str, set[str]] = {}

    raw_states = doc.get('states')
    if isinstance(raw_states, Mapping):
        for s in raw_states:
            nodes.add(str(s))
    elif isinstance(raw_states, Sequence) and not isinstance(raw_states, (str, bytes)):
        for s in raw_states:
            if isinstance(s, Mapping):
                name = str(s.get('id') or s.get('name') or '')
                if name:
                    nodes.add(name)
            elif isinstance(s, str):
                nodes.add(s)

    if isinstance(raw_transitions, Mapping):
        for src, dsts in raw_transitions.items():
            src_s = str(src)
            nodes.add(src_s)
            targets = adj_sets.setdefault(src_s, set())
            if isinstance(dsts, str):
                nodes.add(dsts)
                targets.add(dsts)
            elif isinstance(dsts, Sequence):
                for dst in dsts:
                    dst_s = str(dst.get('to')) if isinstance(dst, Mapping) else str(dst)
                    nodes.add(dst_s)
                    targets.add(dst_s)
    elif isinstance(raw_transitions, Sequence) and not isinstance(raw_transitions, (str, bytes)):
        for edge in raw_transitions:
            if isinstance(edge, Mapping):
                src_s = str(edge.get('from') or edge.get('src') or '')
                dst_s = str(edge.get('to') or edge.get('dst') or '')
                if src_s:
                    nodes.add(src_s)
                    adj_sets.setdefault(src_s, set())
                if dst_s:
                    nodes.add(dst_s)
                    if src_s:
                        adj_sets[src_s].add(dst_s)

    terminal_states = {str(t) for t in (doc.get('terminal_states') or ())}
    nodes.update(terminal_states)

    initial_raw = doc.get('initial') or doc.get('initial_state')
    if isinstance(initial_raw, str) and initial_raw.strip():
        initials = [initial_raw.strip()]
        nodes.add(initial_raw.strip())
    elif isinstance(initial_raw, Sequence) and not isinstance(initial_raw, (str, bytes)):
        initials = [str(s) for s in initial_raw if str(s).strip()]
        nodes.update(initials)
    else:
        initials = sorted(nodes)

    adj: dict[str, list[str]] = {n: sorted(adj_sets.get(n, set())) for n in sorted(nodes)}
    return sorted(nodes), adj, terminal_states, initials


def evaluate_ta3(
    doc: Mapping[str, Any],
    *,
    enforce_deadlock: bool = True,
    enforce_trap_scc: bool = True,
    max_steps_override: int | None = None,
) -> AxiomResult:
    '''Check FSM deadlock/trap-SCC freedom (Tarjan + BFS) and trace bounded liveness.'''
    violations: list[Violation] = []
    metrics: dict[str, Any] = {}

    # 1. FSM transition graph analysis
    graph = _extract_graph(doc)
    if graph is not None:
        all_nodes, adj, terminal_states, initials = graph
        reachable = _bfs_reachable(initials, adj)
        reachable_adj = {
            u: [v for v in adj.get(u, ()) if v in reachable]
            for u in sorted(reachable)
        }
        rev_adj: dict[str, list[str]] = {u: [] for u in reachable}
        for u, dsts in reachable_adj.items():
            for v in dsts:
                rev_adj[v].append(u)
        for u in rev_adj:
            rev_adj[u].sort()

        reachable_terminals = sorted(terminal_states & reachable)
        can_reach_terminal = _bfs_reachable(reachable_terminals, rev_adj)
        sccs = _tarjan_scc(sorted(reachable), reachable_adj)

        deadlocks: list[str] = []
        trap_sccs: list[list[str]] = []

        for u in sorted(reachable):
            if u in terminal_states:
                continue
            if len(reachable_adj.get(u, ())) == 0:
                deadlocks.append(u)
                if enforce_deadlock:
                    violations.append(
                        Violation(
                            axiom='TA-3',
                            kind='deadlock_state',
                            detail=f'reachable non-terminal state {u!r} has no outgoing transitions',
                            measured=0.0,
                            threshold=1.0,
                            subject=u,
                        )
                    )

        for comp in sccs:
            if any(node in terminal_states for node in comp):
                continue
            if any(node in can_reach_terminal for node in comp):
                continue
            has_cycle = len(comp) > 1 or (comp[0] in reachable_adj.get(comp[0], ()))
            if has_cycle:
                trap_sccs.append(comp)
                if enforce_trap_scc:
                    label = ','.join(comp)
                    violations.append(
                        Violation(
                            axiom='TA-3',
                            kind='trap_scc',
                            detail=(
                                f'non-terminal trap SCC {{{label}}} has no path to any '
                                f'terminal state {sorted(terminal_states)}'
                            ),
                            measured=float(len(comp)),
                            threshold=0.0,
                            subject=label,
                        )
                    )

        metrics.update(
            {
                'states_total': len(all_nodes),
                'states_reachable': len(reachable),
                'sccs_count': len(sccs),
                'deadlock_states': deadlocks,
                'trap_sccs': trap_sccs,
                'states_can_reach_terminal': len(can_reach_terminal),
            }
        )

    # 2. Trace bounded-liveness analysis
    events = doc.get('events')
    if isinstance(events, Sequence) and not isinstance(events, (str, bytes)):
        max_steps = (
            int(max_steps_override)
            if max_steps_override is not None
            else int(doc.get('max_steps', TA3_DEFAULT_MAX_STEPS))
        )
        terminal_states = {str(t) for t in (doc.get('terminal_states') or ())}
        first_terminal_step: int | None = None
        for idx, ev in enumerate(events, start=1):
            if not isinstance(ev, Mapping):
                continue
            kind = _event_kind(ev)
            state = str(ev.get('state') or '').strip()
            if (
                ev.get('terminal') is True
                or kind in _TERMINAL_EVENT_KINDS
                or (state and state in terminal_states)
            ):
                first_terminal_step = idx
                break

        reached_terminal = first_terminal_step is not None or (doc.get('reached_terminal') is True)
        step_count = int(doc.get('step_count', len(events)))
        effective_steps = first_terminal_step if first_terminal_step is not None else step_count

        if (not reached_terminal and step_count > max_steps) or (
            first_terminal_step is not None and first_terminal_step > max_steps
        ):
            violations.append(
                Violation(
                    axiom='TA-3',
                    kind='max_steps_exceeded',
                    detail=(
                        f'trace executed {effective_steps} steps without reaching a terminal '
                        f'state within max_steps={max_steps}'
                    ),
                    measured=float(effective_steps),
                    threshold=float(max_steps),
                    subject=str(doc.get('id') or doc.get('name') or 'trace'),
                )
            )

        metrics.update(
            {
                'trace_steps': step_count,
                'max_steps': max_steps,
                'reached_terminal': reached_terminal,
                'first_terminal_step': first_terminal_step,
            }
        )

    return AxiomResult(
        axiom='TA-3',
        passed=len(violations) == 0,
        violations=tuple(violations),
        metrics=metrics,
    )


# ---------------------------------------------------------------------------
# TA-4: Causal Precedence and Exact-Token Serialization
# ---------------------------------------------------------------------------

def _resolve_gates(doc: Mapping[str, Any]) -> dict[str, tuple[str, ...]]:
    gates: dict[str, tuple[str, ...]] = dict(TA4_DEFAULT_GATES)
    custom = doc.get('gates')
    if isinstance(custom, Mapping):
        for action, req in custom.items():
            if isinstance(req, str):
                gates[str(action)] = (req,)
            elif isinstance(req, Sequence):
                gates[str(action)] = tuple(str(r) for r in req)
    return gates


def evaluate_ta4(
    doc: Mapping[str, Any],
    *,
    require_exact_token: bool = True,
    enforce_order: bool = True,
) -> AxiomResult:
    '''Verify causal precedence and exact head/token matching for gated actions.'''
    violations: list[Violation] = []
    gates = _resolve_gates(doc)
    events = doc.get('events')
    if not isinstance(events, Sequence) or isinstance(events, (str, bytes)):
        return AxiomResult(
            axiom='TA-4',
            passed=True,
            violations=(),
            metrics={'gated_actions_checked': 0, 'token_mismatches': 0},
        )

    parsed: list[tuple[int, str, str | None, str | None, Mapping[str, Any]]] = []
    for idx, ev in enumerate(events):
        if isinstance(ev, Mapping):
            parsed.append((idx, _event_kind(ev), _extract_token(ev), _extract_target(ev), ev))

    checked = 0
    token_mismatches = 0

    for idx, kind, token, target, ev in parsed:
        explicit_req = ev.get('requires')
        if isinstance(explicit_req, str):
            required_kinds: tuple[str, ...] = (explicit_req,)
        elif isinstance(explicit_req, Sequence) and not isinstance(explicit_req, (str, bytes)):
            required_kinds = tuple(str(r) for r in explicit_req)
        elif kind in gates:
            required_kinds = gates[kind]
        else:
            continue

        checked += 1

        # Direct inline mismatch check if event carries both action token and referenced upstream token
        ref_token = None
        for ref_key in ('attestation_sha', 'approval_token', 'upstream_token', 'reviewed_sha'):
            val = ev.get(ref_key)
            if val is not None and str(val).strip():
                ref_token = str(val).strip()
                break
        if require_exact_token and token and ref_token and token != ref_token:
            token_mismatches += 1
            violations.append(
                Violation(
                    axiom='TA-4',
                    kind='stale_token_mismatch',
                    detail=(
                        f'gated action {kind!r} at event {idx} has token {token!r} '
                        f'which does not match referenced upstream token {ref_token!r}'
                    ),
                    measured=1.0,
                    threshold=0.0,
                    subject=f'{kind}@{idx}',
                )
            )

        if require_exact_token and not token:
            violations.append(
                Violation(
                    axiom='TA-4',
                    kind='missing_action_token',
                    detail=f'gated action {kind!r} at event {idx} is missing a head/token identifier',
                    measured=0.0,
                    threshold=1.0,
                    subject=f'{kind}@{idx}',
                )
            )
            continue

        for req_kind in required_kinds:
            matching_prior = [
                (p_idx, p_tok)
                for p_idx, p_kind, p_tok, p_tgt, _ in parsed
                if p_idx < idx
                and p_kind == req_kind
                and (target is None or p_tgt is None or p_tgt == target)
            ]
            matching_later = [
                (l_idx, l_tok)
                for l_idx, l_kind, l_tok, l_tgt, _ in parsed
                if l_idx > idx
                and l_kind == req_kind
                and (target is None or l_tgt is None or l_tgt == target)
            ]

            if not matching_prior:
                if enforce_order:
                    if matching_later:
                        later_idx = matching_later[0][0]
                        violations.append(
                            Violation(
                                axiom='TA-4',
                                kind='wrong_order_precedence',
                                detail=(
                                    f'gated action {kind!r} at event {idx} occurred before '
                                    f'required upstream {req_kind!r} at event {later_idx}'
                                ),
                                measured=float(idx),
                                threshold=float(later_idx),
                                subject=f'{kind}@{idx}',
                            )
                        )
                    else:
                        violations.append(
                            Violation(
                                axiom='TA-4',
                                kind='missing_upstream_event',
                                detail=(
                                    f'gated action {kind!r} at event {idx} (token={token!r}) '
                                    f'lacks required preceding {req_kind!r}'
                                ),
                                measured=0.0,
                                threshold=1.0,
                                subject=f'{kind}@{idx}',
                            )
                        )
                continue

            if require_exact_token:
                if not any(p_tok == token for _, p_tok in matching_prior):
                    seen_tokens = [p_tok for _, p_tok in matching_prior]
                    token_mismatches += 1
                    violations.append(
                        Violation(
                            axiom='TA-4',
                            kind='stale_token_mismatch',
                            detail=(
                                f'gated action {kind!r} at event {idx} requires {req_kind!r} '
                                f'for exact token {token!r}, but prior tokens were {seen_tokens}'
                            ),
                            measured=1.0,
                            threshold=0.0,
                            subject=f'{kind}@{idx}',
                        )
                    )

    return AxiomResult(
        axiom='TA-4',
        passed=len(violations) == 0,
        violations=tuple(violations),
        metrics={
            'gated_actions_checked': checked,
            'token_mismatches': token_mismatches,
        },
    )


# ---------------------------------------------------------------------------
# TA-5: Retry-Storm and Zero-Progress Wakeup Bound
# ---------------------------------------------------------------------------

def _extract_delay(ev: Mapping[str, Any]) -> float | None:
    for key in ('backoff_s', 'delay_s', 'retry_delay_s', 'backoff_ms'):
        val = ev.get(key)
        if isinstance(val, (int, float)):
            return float(val) / 1000.0 if key == 'backoff_ms' else float(val)
    return None


def evaluate_ta5(
    doc: Mapping[str, Any],
    *,
    max_noop_wakes_override: int | None = None,
    enforce_backoff_monotonicity: bool = True,
) -> AxiomResult:
    '''Flag excessive consecutive noop wakeups and non-monotone retry backoff delays.'''
    violations: list[Violation] = []
    max_noop_wakes = (
        int(max_noop_wakes_override)
        if max_noop_wakes_override is not None
        else int(doc.get('max_noop_wakes', TA5_DEFAULT_MAX_NOOP_WAKES))
    )

    max_consecutive_noop = 0
    current_noop = 0
    backoff_checks = 0
    non_monotone_count = 0

    # Support compact top-level summary fields as well as full event traces
    if isinstance(doc.get('consecutive_noop_wakes'), int):
        summary_noop = int(doc['consecutive_noop_wakes'])
        max_consecutive_noop = max(max_consecutive_noop, summary_noop)

    top_delays = doc.get('retry_delays_s') or doc.get('backoff_delays_s')
    if isinstance(top_delays, Sequence) and not isinstance(top_delays, (str, bytes)):
        prev_d: float | None = None
        for idx, raw_d in enumerate(top_delays):
            if not isinstance(raw_d, (int, float)):
                continue
            d = float(raw_d)
            backoff_checks += 1
            if enforce_backoff_monotonicity and d < 0.0:
                non_monotone_count += 1
                violations.append(
                    Violation(
                        axiom='TA-5',
                        kind='negative_backoff_delay',
                        detail=f'retry backoff delay at index {idx} is negative ({d}s)',
                        measured=d,
                        threshold=0.0,
                        subject=f'retry[{idx}]',
                    )
                )
            elif enforce_backoff_monotonicity and prev_d is not None and d < prev_d - 1e-9:
                non_monotone_count += 1
                violations.append(
                    Violation(
                        axiom='TA-5',
                        kind='non_monotone_backoff',
                        detail=(
                            f'retry backoff decreased from {prev_d}s to {d}s at index {idx}'
                        ),
                        measured=d,
                        threshold=prev_d,
                        subject=f'retry[{idx}]',
                    )
                )
            prev_d = d

    events = doc.get('events')
    if isinstance(events, Sequence) and not isinstance(events, (str, bytes)):
        prev_delay_by_subj: dict[str, float] = {}
        for idx, ev in enumerate(events):
            if not isinstance(ev, Mapping):
                continue
            kind = _event_kind(ev)
            subj = str(ev.get('subject') or ev.get('worker') or ev.get('resource') or 'default')
            explicit_progress = ev.get('progress')
            explicit_noop = ev.get('noop')

            is_noop_wake = (
                (kind in _NOOP_WAKE_KINDS and explicit_progress is not True)
                or (
                    kind in _WAKE_OR_POLL_KINDS
                    and (explicit_progress is False or explicit_noop is True)
                )
                or (explicit_noop is True and explicit_progress is not True)
            )
            is_progress = (
                explicit_progress is True
                or (kind in _PROGRESS_KINDS and explicit_noop is not True and explicit_progress is not False)
            )

            if is_noop_wake:
                current_noop += 1
                if current_noop > max_consecutive_noop:
                    max_consecutive_noop = current_noop
            elif is_progress:
                current_noop = 0
                prev_delay_by_subj.pop(subj, None)

            delay = _extract_delay(ev)
            if delay is not None and (kind in _RETRY_KINDS or 'backoff_s' in ev or 'retry_delay_s' in ev):
                backoff_checks += 1
                if enforce_backoff_monotonicity and delay < 0.0:
                    non_monotone_count += 1
                    violations.append(
                        Violation(
                            axiom='TA-5',
                            kind='negative_backoff_delay',
                            detail=f'event {idx} ({kind}) has negative backoff delay {delay}s',
                            measured=delay,
                            threshold=0.0,
                            subject=f'{subj}@{idx}',
                        )
                    )
                elif (
                    enforce_backoff_monotonicity
                    and subj in prev_delay_by_subj
                    and delay < prev_delay_by_subj[subj] - 1e-9
                ):
                    prev_d = prev_delay_by_subj[subj]
                    non_monotone_count += 1
                    violations.append(
                        Violation(
                            axiom='TA-5',
                            kind='non_monotone_backoff',
                            detail=(
                                f'event {idx} ({kind}) backoff delay {delay}s decreased '
                                f'below prior {prev_d}s for {subj!r}'
                            ),
                            measured=delay,
                            threshold=prev_d,
                            subject=f'{subj}@{idx}',
                        )
                    )
                prev_delay_by_subj[subj] = delay

    if max_consecutive_noop > max_noop_wakes:
        violations.append(
            Violation(
                axiom='TA-5',
                kind='excessive_noop_wakes',
                detail=(
                    f'observed {max_consecutive_noop} consecutive zero-progress wakeups, '
                    f'exceeding max_noop_wakes={max_noop_wakes}'
                ),
                measured=float(max_consecutive_noop),
                threshold=float(max_noop_wakes),
                subject=str(doc.get('id') or doc.get('name') or 'trace'),
            )
        )

    return AxiomResult(
        axiom='TA-5',
        passed=len(violations) == 0,
        violations=tuple(violations),
        metrics={
            'max_consecutive_noop_wakes': max_consecutive_noop,
            'max_noop_wakes': max_noop_wakes,
            'backoff_checks': backoff_checks,
            'non_monotone_backoffs': non_monotone_count,
        },
    )


# ---------------------------------------------------------------------------
# Aggregate evaluators
# ---------------------------------------------------------------------------

def evaluate_trace(trace: Mapping[str, Any]) -> list[AxiomResult]:
    '''Evaluate all five temporal axioms (TA-1..TA-5) on an execution trace.'''
    return [
        evaluate_ta1(trace),
        evaluate_ta2(trace),
        evaluate_ta3(trace),
        evaluate_ta4(trace),
        evaluate_ta5(trace),
    ]


def evaluate_model(model: Mapping[str, Any]) -> list[AxiomResult]:
    '''Evaluate all five temporal axioms (TA-1..TA-5) on a finite state-machine model.'''
    return [
        evaluate_ta1(model),
        evaluate_ta2(model),
        evaluate_ta3(model),
        evaluate_ta4(model),
        evaluate_ta5(model),
    ]


# ---------------------------------------------------------------------------
# Deterministic 30-scenario benchmark (6 clean controls + 24 planted violations)
# ---------------------------------------------------------------------------

def _benchmark_scenarios() -> list[dict[str, Any]]:
    scenarios: list[dict[str, Any]] = []

    # ---- 6 clean controls ----
    scenarios.append(
        {
            'name': 'ctrl_01_clean_mutex_and_release',
            'expected_pass': True,
            'expected_axiom': None,
            'trace': {
                'resources': {'slot-0': 1},
                'max_steps': 10,
                'events': [
                    {'kind': 'acquire', 'resource': 'slot-0', 'holder': 'w1', 'ts': 0},
                    {'kind': 'step', 'effect': 'read_only', 'id': 'lint', 'ts': 2},
                    {'kind': 'release', 'resource': 'slot-0', 'holder': 'w1', 'ts': 4},
                    {'kind': 'acquire', 'resource': 'slot-0', 'holder': 'w2', 'ts': 5},
                    {'kind': 'release', 'resource': 'slot-0', 'holder': 'w2', 'ts': 7},
                    {'kind': 'complete', 'ts': 8},
                ],
            },
        }
    )
    scenarios.append(
        {
            'name': 'ctrl_02_clean_crash_with_ttl_expiry',
            'expected_pass': True,
            'expected_axiom': None,
            'trace': {
                'resources': {'ci-pool': {'capacity': 2, 'ttl_s': 60}},
                'max_steps': 10,
                'events': [
                    {'kind': 'acquire', 'resource': 'ci-pool', 'holder': 'w1', 'ts': 0},
                    {'kind': 'acquire', 'resource': 'ci-pool', 'holder': 'w2', 'ts': 5},
                    {'kind': 'timeout_kill', 'holder': 'w1', 'ts': 30},
                    {'kind': 'ttl_expire', 'resource': 'ci-pool', 'holder': 'w1', 'ts': 60},
                    {'kind': 'release', 'resource': 'ci-pool', 'holder': 'w2', 'ts': 62},
                    {'kind': 'terminate', 'ts': 63},
                ],
            },
        }
    )
    scenarios.append(
        {
            'name': 'ctrl_03_clean_crash_resume_workflow',
            'expected_pass': True,
            'expected_axiom': None,
            'model': {
                'steps': [
                    {'id': 'fetch_state', 'effect': 'read_only'},
                    {'id': 'upsert_record', 'effect': 'idempotent'},
                    {'id': 'check_pr_exists', 'effect': 'read_only', 'guards': ['open_pr']},
                    {'id': 'open_pr', 'effect': 'non_idempotent'},
                    {'id': 'post_status', 'effect': 'check_before_act'},
                ],
                'initial': 'init',
                'terminal_states': ['done'],
                'transitions': {'init': ['run'], 'run': ['done'], 'done': []},
            },
        }
    )
    scenarios.append(
        {
            'name': 'ctrl_04_clean_fsm_with_retry_loop',
            'expected_pass': True,
            'expected_axiom': None,
            'model': {
                'initial': 'queued',
                'terminal_states': ['succeeded', 'aborted'],
                'transitions': {
                    'queued': ['running'],
                    'running': ['retrying', 'succeeded', 'aborted'],
                    'retrying': ['running', 'aborted'],
                    'succeeded': [],
                    'aborted': [],
                },
            },
        }
    )
    scenarios.append(
        {
            'name': 'ctrl_05_clean_causal_pipeline',
            'expected_pass': True,
            'expected_axiom': None,
            'trace': {
                'max_steps': 12,
                'events': [
                    {'kind': 'review_go', 'head_sha': 'abc1234', 'ts': 1},
                    {'kind': 'merge', 'head_sha': 'abc1234', 'ts': 2},
                    {'kind': 'attestation_pass', 'head_sha': 'abc1234', 'ts': 3},
                    {'kind': 'deploy', 'head_sha': 'abc1234', 'ts': 4},
                    {'kind': 'spec_merged', 'head_sha': 'abc1234', 'ts': 5},
                    {'kind': 'promote', 'head_sha': 'abc1234', 'ts': 6},
                    {'kind': 'complete', 'ts': 7},
                ],
            },
        }
    )
    scenarios.append(
        {
            'name': 'ctrl_06_clean_backoff_and_bounded_wakes',
            'expected_pass': True,
            'expected_axiom': None,
            'trace': {
                'max_noop_wakes': 3,
                'max_steps': 15,
                'events': [
                    {'kind': 'noop_wake', 'backoff_s': 1.0},
                    {'kind': 'noop_wake', 'backoff_s': 2.0},
                    {'kind': 'noop_wake', 'backoff_s': 4.0},
                    {'kind': 'progress', 'progress': True},
                    {'kind': 'retry', 'noop': True, 'backoff_s': 2.0},
                    {'kind': 'retry', 'noop': True, 'backoff_s': 4.0},
                    {'kind': 'retry', 'noop': True, 'backoff_s': 4.0},
                    {'kind': 'complete'},
                ],
            },
        }
    )

    # ---- TA-1 planted violations (5) ----
    scenarios.append(
        {
            'name': 'viol_01_ta1_mutex_overlap',
            'expected_pass': False,
            'expected_axiom': 'TA-1',
            'trace': {
                'resources': {'deploy-lock': 1},
                'events': [
                    {'kind': 'acquire', 'resource': 'deploy-lock', 'holder': 'w1', 'ts': 0},
                    {'kind': 'acquire', 'resource': 'deploy-lock', 'holder': 'w2', 'ts': 1},
                    {'kind': 'release', 'resource': 'deploy-lock', 'holder': 'w1', 'ts': 2},
                    {'kind': 'release', 'resource': 'deploy-lock', 'holder': 'w2', 'ts': 3},
                    {'kind': 'complete', 'ts': 4},
                ],
            },
        }
    )
    scenarios.append(
        {
            'name': 'viol_02_ta1_pool_capacity_exceeded',
            'expected_pass': False,
            'expected_axiom': 'TA-1',
            'trace': {
                'resources': {'ci-slot': 2},
                'events': [
                    {'kind': 'acquire', 'resource': 'ci-slot', 'holder': 'w1'},
                    {'kind': 'acquire', 'resource': 'ci-slot', 'holder': 'w2'},
                    {'kind': 'acquire', 'resource': 'ci-slot', 'holder': 'w3'},
                    {'kind': 'release', 'resource': 'ci-slot', 'holder': '*'},
                    {'kind': 'complete'},
                ],
            },
        }
    )
    scenarios.append(
        {
            'name': 'viol_03_ta1_zombie_lease_after_crash',
            'expected_pass': False,
            'expected_axiom': 'TA-1',
            'trace': {
                'resources': {'slot-1': 1},
                'events': [
                    {'kind': 'acquire', 'resource': 'slot-1', 'holder': 'pid-4102', 'ts': 0},
                    {'kind': 'crash', 'holder': 'pid-4102', 'ts': 12},
                ],
            },
        }
    )
    scenarios.append(
        {
            'name': 'viol_04_ta1_zombie_lease_after_timeout_kill',
            'expected_pass': False,
            'expected_axiom': 'TA-1',
            'trace': {
                'resources': {'slot-1': 1},
                'events': [
                    {'kind': 'acquire', 'resource': 'slot-1', 'holder': 'parent-900', 'ts': 0},
                    {'kind': 'timeout_kill', 'holder': 'parent-900', 'ts': 900},
                    {'kind': 'terminate', 'ts': 901},
                ],
            },
        }
    )
    scenarios.append(
        {
            'name': 'viol_05_ta1_model_terminal_state_held_lease',
            'expected_pass': False,
            'expected_axiom': 'TA-1',
            'model': {
                'resources': {'slot-1': 1},
                'initial': 'running',
                'terminal_states': ['crashed'],
                'transitions': {'running': ['crashed'], 'crashed': []},
                'states': {
                    'running': {'holders': {'slot-1': ['w1']}},
                    'crashed': {'terminal': True, 'holders': {'slot-1': ['w1']}},
                },
            },
        }
    )

    # ---- TA-2 planted violations (5) ----
    scenarios.append(
        {
            'name': 'viol_06_ta2_unguarded_non_idempotent_step',
            'expected_pass': False,
            'expected_axiom': 'TA-2',
            'model': {
                'steps': [
                    {'id': 'read_diff', 'effect': 'read_only'},
                    {'id': 'create_pr', 'effect': 'non_idempotent'},
                ]
            },
        }
    )
    scenarios.append(
        {
            'name': 'viol_07_ta2_mid_pipeline_unguarded_mutation',
            'expected_pass': False,
            'expected_axiom': 'TA-2',
            'model': {
                'steps': [
                    {'id': 'plan', 'effect': 'read_only'},
                    {'id': 'write_artifact', 'effect': 'idempotent'},
                    {'id': 'trigger_deploy_webhook', 'effect': 'non_idempotent'},
                    {'id': 'verify_health', 'effect': 'read_only'},
                ]
            },
        }
    )
    scenarios.append(
        {
            'name': 'viol_08_ta2_checkpoint_skips_check_guard',
            'expected_pass': False,
            'expected_axiom': 'TA-2',
            'model': {
                'steps': [
                    {'id': 'check_pr', 'effect': 'read_only', 'guards': ['create_pr']},
                    {'id': 'save_cursor', 'effect': 'idempotent', 'checkpoint': True},
                    {'id': 'create_pr', 'effect': 'non_idempotent'},
                ]
            },
        }
    )
    scenarios.append(
        {
            'name': 'viol_09_ta2_multiple_unguarded_side_effects',
            'expected_pass': False,
            'expected_axiom': 'TA-2',
            'model': {
                'steps': [
                    {'id': 'emit_invoice', 'effect': 'non_idempotent'},
                    {'id': 'send_email', 'effect': 'non_idempotent'},
                ]
            },
        }
    )
    scenarios.append(
        {
            'name': 'viol_10_ta2_trace_events_non_idempotent_replay',
            'expected_pass': False,
            'expected_axiom': 'TA-2',
            'trace': {
                'events': [
                    {'kind': 'step', 'id': 'check_branch', 'effect': 'read_only'},
                    {'kind': 'step', 'id': 'open_pr_raw', 'effect': 'non_idempotent'},
                    {'kind': 'complete'},
                ]
            },
        }
    )

    # ---- TA-3 planted violations (5) ----
    scenarios.append(
        {
            'name': 'viol_11_ta3_fsm_deadlock_state',
            'expected_pass': False,
            'expected_axiom': 'TA-3',
            'model': {
                'initial': 'start',
                'terminal_states': ['done'],
                'transitions': {
                    'start': ['working', 'stuck'],
                    'working': ['done'],
                    'stuck': [],
                    'done': [],
                },
            },
        }
    )
    scenarios.append(
        {
            'name': 'viol_12_ta3_fsm_two_node_trap_scc',
            'expected_pass': False,
            'expected_axiom': 'TA-3',
            'model': {
                'initial': 'start',
                'terminal_states': ['done'],
                'transitions': {
                    'start': ['poll_a', 'done'],
                    'poll_a': ['poll_b'],
                    'poll_b': ['poll_a'],
                    'done': [],
                },
            },
        }
    )
    scenarios.append(
        {
            'name': 'viol_13_ta3_fsm_self_loop_trap_scc',
            'expected_pass': False,
            'expected_axiom': 'TA-3',
            'model': {
                'initial': 'init',
                'terminal_states': ['done'],
                'transitions': {
                    'init': ['wait_forever', 'done'],
                    'wait_forever': ['wait_forever'],
                    'done': [],
                },
            },
        }
    )
    scenarios.append(
        {
            'name': 'viol_14_ta3_fsm_three_node_trap_scc',
            'expected_pass': False,
            'expected_axiom': 'TA-3',
            'model': {
                'initial': 's0',
                'terminal_states': ['ok'],
                'transitions': {
                    's0': ['s1', 'ok'],
                    's1': ['s2'],
                    's2': ['s3'],
                    's3': ['s1'],
                    'ok': [],
                },
            },
        }
    )
    scenarios.append(
        {
            'name': 'viol_15_ta3_trace_exceeds_max_steps',
            'expected_pass': False,
            'expected_axiom': 'TA-3',
            'trace': {
                'max_steps': 5,
                'events': [{'kind': 'step', 'id': f's{i}'} for i in range(8)],
            },
        }
    )

    # ---- TA-4 planted violations (5) ----
    scenarios.append(
        {
            'name': 'viol_16_ta4_merge_without_review_go',
            'expected_pass': False,
            'expected_axiom': 'TA-4',
            'trace': {
                'events': [
                    {'kind': 'merge', 'head_sha': '111aaaa'},
                    {'kind': 'complete'},
                ]
            },
        }
    )
    scenarios.append(
        {
            'name': 'viol_17_ta4_deploy_stale_head_attestation',
            'expected_pass': False,
            'expected_axiom': 'TA-4',
            'trace': {
                'events': [
                    {'kind': 'attestation_pass', 'head_sha': 'old_sha_111'},
                    {'kind': 'deploy', 'head_sha': 'new_sha_222'},
                    {'kind': 'complete'},
                ]
            },
        }
    )
    scenarios.append(
        {
            'name': 'viol_18_ta4_wrong_order_deploy_before_attest',
            'expected_pass': False,
            'expected_axiom': 'TA-4',
            'trace': {
                'events': [
                    {'kind': 'deploy', 'head_sha': 'sha_999'},
                    {'kind': 'attestation_pass', 'head_sha': 'sha_999'},
                    {'kind': 'complete'},
                ]
            },
        }
    )
    scenarios.append(
        {
            'name': 'viol_19_ta4_promote_missing_spec_merged',
            'expected_pass': False,
            'expected_axiom': 'TA-4',
            'trace': {
                'events': [
                    {'kind': 'attestation_pass', 'head_sha': 'sha_777'},
                    {'kind': 'deploy', 'head_sha': 'sha_777'},
                    {'kind': 'promote', 'head_sha': 'sha_777'},
                    {'kind': 'complete'},
                ]
            },
        }
    )
    scenarios.append(
        {
            'name': 'viol_20_ta4_merge_stale_review_token',
            'expected_pass': False,
            'expected_axiom': 'TA-4',
            'trace': {
                'events': [
                    {'kind': 'review_go', 'head_sha': 'rev_v1'},
                    {'kind': 'merge', 'head_sha': 'rev_v2'},
                    {'kind': 'complete'},
                ]
            },
        }
    )

    # ---- TA-5 planted violations (4) ----
    scenarios.append(
        {
            'name': 'viol_21_ta5_excessive_consecutive_noop_wakes',
            'expected_pass': False,
            'expected_axiom': 'TA-5',
            'trace': {
                'max_noop_wakes': 3,
                'events': [
                    {'kind': 'noop_wake', 'backoff_s': 1.0},
                    {'kind': 'noop_wake', 'backoff_s': 2.0},
                    {'kind': 'noop_wake', 'backoff_s': 4.0},
                    {'kind': 'noop_wake', 'backoff_s': 8.0},
                    {'kind': 'noop_wake', 'backoff_s': 16.0},
                    {'kind': 'complete'},
                ],
            },
        }
    )
    scenarios.append(
        {
            'name': 'viol_22_ta5_non_monotone_backoff_drop',
            'expected_pass': False,
            'expected_axiom': 'TA-5',
            'trace': {
                'max_noop_wakes': 10,
                'events': [
                    {'kind': 'retry', 'backoff_s': 1.0},
                    {'kind': 'retry', 'backoff_s': 2.0},
                    {'kind': 'retry', 'backoff_s': 4.0},
                    {'kind': 'retry', 'backoff_s': 1.5},
                    {'kind': 'complete'},
                ],
            },
        }
    )
    scenarios.append(
        {
            'name': 'viol_23_ta5_decreasing_backoff_storm',
            'expected_pass': False,
            'expected_axiom': 'TA-5',
            'trace': {
                'retry_delays_s': [8.0, 4.0, 2.0, 1.0],
                'events': [{'kind': 'complete'}],
            },
        }
    )
    scenarios.append(
        {
            'name': 'viol_24_ta5_deadline_poll_loop_noop_and_backoff',
            'expected_pass': False,
            'expected_axiom': 'TA-5',
            'trace': {
                'max_noop_wakes': 3,
                'max_steps': 20,
                'events': [
                    {'kind': 'deadline_wake', 'backoff_s': 4.0},
                    {'kind': 'deadline_wake', 'backoff_s': 2.0},
                    {'kind': 'deadline_wake', 'backoff_s': 2.0},
                    {'kind': 'deadline_wake', 'backoff_s': 2.0},
                    {'kind': 'deadline_wake', 'backoff_s': 2.0},
                    {'kind': 'complete'},
                ],
            },
        }
    )

    return scenarios


def run_benchmark() -> dict[str, Any]:
    '''Execute the 30-scenario deterministic benchmark (6 clean controls + 24 planted violations).'''
    t0 = time.perf_counter()
    scenarios = _benchmark_scenarios()
    records: list[dict[str, Any]] = []

    controls_total = 0
    false_positives = 0
    violations_total = 0
    true_positives = 0

    for sc in scenarios:
        results: list[AxiomResult] = []
        if 'trace' in sc:
            results.extend(evaluate_trace(sc['trace']))
        if 'model' in sc:
            results.extend(evaluate_model(sc['model']))

        failed_axioms = sorted({r.axiom for r in results if not r.passed})
        actual_pass = len(failed_axioms) == 0
        expected_pass = bool(sc['expected_pass'])
        expected_axiom = sc['expected_axiom']

        if expected_pass:
            controls_total += 1
            if not actual_pass:
                false_positives += 1
            matched = actual_pass
        else:
            violations_total += 1
            matched = (not actual_pass) and (expected_axiom in failed_axioms)
            if matched:
                true_positives += 1

        records.append(
            {
                'name': sc['name'],
                'expected_pass': expected_pass,
                'expected_axiom': expected_axiom,
                'actual_pass': actual_pass,
                'failed_axioms': failed_axioms,
                'matched': matched,
            }
        )

    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    recall = (true_positives / violations_total) if violations_total else 0.0
    fpr = (false_positives / controls_total) if controls_total else 0.0

    return {
        'schema_version': SCHEMA_VERSION,
        'scenarios_total': len(scenarios),
        'controls_total': controls_total,
        'violations_total': violations_total,
        'true_positives': true_positives,
        'false_positives': false_positives,
        'recall': round(recall, 6),
        'false_positive_rate': round(fpr, 6),
        'elapsed_ms': round(elapsed_ms, 2),
        'records': records,
    }


def _format_results_text(results: Sequence[AxiomResult]) -> str:
    lines: list[str] = []
    for res in results:
        status = 'PASS' if res.passed else 'FAIL'
        lines.append(f'[{status}] {res.axiom} (violations={len(res.violations)})')
        for v in res.violations:
            lines.append(f'  - {v.kind}: {v.detail}')
    return '\n'.join(lines)


def build_benchmark_text(report: dict[str, Any]) -> str:
    scenarios_total = report['scenarios_total']
    true_positives = report['true_positives']
    violations_total = report['violations_total']
    false_positives = report['false_positives']
    controls_total = report['controls_total']
    elapsed_ms = report['elapsed_ms']
    recall_pct = report['recall'] * 100.0
    fpr_pct = report['false_positive_rate'] * 100.0
    lines = [
        f'Temporal Axioms Benchmark ({scenarios_total} scenarios)',
        f'  Recall: {true_positives}/{violations_total} ({recall_pct:.1f}%)',
        f'  False positives: {false_positives}/{controls_total} ({fpr_pct:.1f}%)',
        f'  Elapsed: {elapsed_ms:.2f} ms',
    ]
    return '\n'.join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description='Pure-stdlib workflow protocol and crash-resume axiom verifier (TA-1..TA-5).'
    )
    parser.add_argument(
        '--trace',
        type=str,
        default=None,
        help='Path to a workflow execution trace JSON file.',
    )
    parser.add_argument(
        '--model',
        type=str,
        default=None,
        help='Path to a finite state-machine or step-effect workflow model JSON file.',
    )
    parser.add_argument(
        '--benchmark',
        action='store_true',
        help='Run the 30-scenario deterministic benchmark (6 controls + 24 planted violations).',
    )
    parser.add_argument(
        '--json',
        action='store_true',
        dest='as_json',
        help='Emit machine-readable JSON output.',
    )
    parser.add_argument(
        '--strict',
        action='store_true',
        help='Exit with code 1 if any evaluated axiom fails.',
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if not args.benchmark and not args.trace and not args.model:
        parser.error('specify at least one of --trace, --model, or --benchmark')

    if args.benchmark:
        report = run_benchmark()
        if args.as_json:
            print(json.dumps(report, indent=2))
        else:
            print(build_benchmark_text(report))
        ok = (
            report['true_positives'] == report['violations_total']
            and report['false_positives'] == 0
        )
        return 0 if (ok or not args.strict) else 1

    results: list[AxiomResult] = []
    if args.trace:
        trace_doc = json.loads(Path(args.trace).read_text(encoding='utf-8'))
        results.extend(evaluate_trace(trace_doc))

    if args.model:
        model_doc = json.loads(Path(args.model).read_text(encoding='utf-8'))
        results.extend(evaluate_model(model_doc))

    passed = all(r.passed for r in results)
    payload = {
        'schema_version': SCHEMA_VERSION,
        'passed': passed,
        'results': [asdict(r) for r in results],
    }

    if args.as_json:
        print(json.dumps(payload, indent=2))
    else:
        print(_format_results_text(results))

    if args.strict and not passed:
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
