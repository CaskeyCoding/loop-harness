#!/usr/bin/env python3
'''Stdlib-only unit, mutant, benchmark, and CLI tests for scripts/temporal_axioms.py.'''
from __future__ import annotations

import importlib.util
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _load_module():
    path = ROOT / 'scripts' / 'temporal_axioms.py'
    spec = importlib.util.spec_from_file_location('loop_harness_temporal_axioms', path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


TA = _load_module()


class TemporalAxiomControlTests(unittest.TestCase):
    def test_ta1_positive_and_negative_controls(self) -> None:
        clean_trace = {
            'resources': {'slot-1': {'capacity': 1, 'ttl_s': 60}},
            'events': [
                {'kind': 'acquire', 'resource': 'slot-1', 'holder': 'w1', 'ts': 0},
                {'kind': 'timeout_kill', 'holder': 'w1', 'ts': 30},
                {'kind': 'ttl_expire', 'resource': 'slot-1', 'holder': 'w1', 'ts': 60},
                {'kind': 'acquire', 'resource': 'slot-1', 'holder': 'w2', 'ts': 61},
                {'kind': 'release', 'resource': 'slot-1', 'holder': 'w2', 'ts': 70},
                {'kind': 'complete', 'ts': 71},
            ],
        }
        clean = TA.evaluate_ta1(clean_trace)
        self.assertTrue(clean.passed)
        self.assertEqual(len(clean.violations), 0)
        self.assertEqual(clean.metrics['zombie_leases'], 0)

        overlap_trace = {
            'resources': {'slot-1': 1},
            'events': [
                {'kind': 'acquire', 'resource': 'slot-1', 'holder': 'w1', 'ts': 0},
                {'kind': 'acquire', 'resource': 'slot-1', 'holder': 'w2', 'ts': 1},
                {'kind': 'release', 'resource': 'slot-1', 'holder': 'w1', 'ts': 2},
                {'kind': 'release', 'resource': 'slot-1', 'holder': 'w2', 'ts': 3},
                {'kind': 'complete', 'ts': 4},
            ],
        }
        overlap = TA.evaluate_ta1(overlap_trace)
        self.assertFalse(overlap.passed)
        self.assertEqual(overlap.violations[0].axiom, 'TA-1')
        self.assertEqual(overlap.violations[0].kind, 'capacity_exceeded')

        zombie_trace = {
            'resources': {'slot-1': 1},
            'events': [
                {'kind': 'acquire', 'resource': 'slot-1', 'holder': 'pid-31236', 'ts': 0},
                {'kind': 'timeout_kill', 'holder': 'pid-31236', 'ts': 900},
                {'kind': 'terminate', 'ts': 901},
            ],
        }
        zombie = TA.evaluate_ta1(zombie_trace)
        self.assertFalse(zombie.passed)
        self.assertEqual(zombie.violations[0].kind, 'zombie_lease')
        self.assertEqual(zombie.metrics['zombie_leases'], 1)

    def test_ta2_positive_and_negative_controls(self) -> None:
        clean_model = {
            'steps': [
                {'id': 'read_branch', 'effect': 'read_only'},
                {'id': 'write_cache', 'effect': 'idempotent'},
                {'id': 'list_prs', 'effect': 'read_only', 'guards': ['open_pr']},
                {'id': 'open_pr', 'effect': 'non_idempotent'},
                {'id': 'comment_once', 'effect': 'check_before_act'},
            ]
        }
        clean = TA.evaluate_ta2(clean_model)
        self.assertTrue(clean.passed)
        self.assertEqual(clean.metrics['crash_points_simulated'], 5)

        unguarded_model = {
            'steps': [
                {'id': 'read_branch', 'effect': 'read_only'},
                {'id': 'open_pr_raw', 'effect': 'non_idempotent'},
            ]
        }
        unguarded = TA.evaluate_ta2(unguarded_model)
        self.assertFalse(unguarded.passed)
        self.assertEqual(unguarded.violations[0].axiom, 'TA-2')
        self.assertEqual(unguarded.violations[0].kind, 'unguarded_non_idempotent')

        bypassed_guard_model = {
            'steps': [
                {'id': 'list_prs', 'effect': 'read_only', 'guards': ['open_pr']},
                {'id': 'commit_cursor', 'effect': 'idempotent', 'checkpoint': True},
                {'id': 'open_pr', 'effect': 'non_idempotent'},
            ]
        }
        bypassed = TA.evaluate_ta2(bypassed_guard_model)
        self.assertFalse(bypassed.passed)
        self.assertEqual(bypassed.violations[0].kind, 'guard_skipped_on_resume')

    def test_ta3_positive_and_negative_controls(self) -> None:
        clean_fsm = {
            'initial': 'queued',
            'terminal_states': ['done', 'cancelled'],
            'transitions': {
                'queued': ['running'],
                'running': ['retry', 'done', 'cancelled'],
                'retry': ['running', 'cancelled'],
                'done': [],
                'cancelled': [],
            },
        }
        clean = TA.evaluate_ta3(clean_fsm)
        self.assertTrue(clean.passed)
        self.assertEqual(clean.metrics['deadlock_states'], [])
        self.assertEqual(clean.metrics['trap_sccs'], [])

        deadlock_and_trap = {
            'initial': 'start',
            'terminal_states': ['done'],
            'transitions': {
                'start': ['done', 'dead_end', 'poll_a'],
                'dead_end': [],
                'poll_a': ['poll_b'],
                'poll_b': ['poll_a'],
                'done': [],
            },
        }
        bad_fsm = TA.evaluate_ta3(deadlock_and_trap)
        self.assertFalse(bad_fsm.passed)
        kinds = {v.kind for v in bad_fsm.violations}
        self.assertIn('deadlock_state', kinds)
        self.assertIn('trap_scc', kinds)

        runaway_trace = {
            'max_steps': 4,
            'events': [{'kind': 'step', 'id': f's{i}'} for i in range(6)],
        }
        bad_trace = TA.evaluate_ta3(runaway_trace)
        self.assertFalse(bad_trace.passed)
        self.assertEqual(bad_trace.violations[0].kind, 'max_steps_exceeded')

    def test_ta4_positive_and_negative_controls(self) -> None:
        clean_trace = {
            'events': [
                {'kind': 'review_go', 'head_sha': 'sha_a'},
                {'kind': 'merge', 'head_sha': 'sha_a'},
                {'kind': 'attestation_pass', 'head_sha': 'sha_a'},
                {'kind': 'deploy', 'head_sha': 'sha_a'},
                {'kind': 'spec_merged', 'head_sha': 'sha_a'},
                {'kind': 'promote', 'head_sha': 'sha_a'},
                {'kind': 'complete'},
            ]
        }
        clean = TA.evaluate_ta4(clean_trace)
        self.assertTrue(clean.passed)
        self.assertEqual(clean.metrics['gated_actions_checked'], 3)

        stale_trace = {
            'events': [
                {'kind': 'attestation_pass', 'head_sha': 'sha_old'},
                {'kind': 'deploy', 'head_sha': 'sha_new'},
                {'kind': 'complete'},
            ]
        }
        stale = TA.evaluate_ta4(stale_trace)
        self.assertFalse(stale.passed)
        self.assertEqual(stale.violations[0].kind, 'stale_token_mismatch')

        wrong_order = {
            'events': [
                {'kind': 'deploy', 'head_sha': 'sha_a'},
                {'kind': 'attestation_pass', 'head_sha': 'sha_a'},
                {'kind': 'complete'},
            ]
        }
        ordered = TA.evaluate_ta4(wrong_order)
        self.assertFalse(ordered.passed)
        self.assertEqual(ordered.violations[0].kind, 'wrong_order_precedence')

    def test_ta5_positive_and_negative_controls(self) -> None:
        clean_trace = {
            'max_noop_wakes': 3,
            'events': [
                {'kind': 'noop_wake', 'backoff_s': 1.0},
                {'kind': 'noop_wake', 'backoff_s': 2.0},
                {'kind': 'noop_wake', 'backoff_s': 4.0},
                {'kind': 'progress', 'progress': True},
                {'kind': 'noop_wake', 'backoff_s': 1.0},
                {'kind': 'complete'},
            ],
        }
        clean = TA.evaluate_ta5(clean_trace)
        self.assertTrue(clean.passed)
        self.assertEqual(clean.metrics['max_consecutive_noop_wakes'], 3)

        storm_trace = {
            'max_noop_wakes': 3,
            'events': [
                {'kind': 'noop_wake', 'backoff_s': 4.0},
                {'kind': 'noop_wake', 'backoff_s': 2.0},
                {'kind': 'noop_wake', 'backoff_s': 2.0},
                {'kind': 'noop_wake', 'backoff_s': 2.0},
                {'kind': 'complete'},
            ],
        }
        storm = TA.evaluate_ta5(storm_trace)
        self.assertFalse(storm.passed)
        kinds = {v.kind for v in storm.violations}
        self.assertIn('excessive_noop_wakes', kinds)
        self.assertIn('non_monotone_backoff', kinds)


class PlantedMutantKillTests(unittest.TestCase):
    def test_five_of_five_axiom_weakening_mutants_killed(self) -> None:
        mutants = [
            (
                'mutant_ta1_disable_zombie_lease_check',
                lambda: TA.evaluate_ta1(
                    {
                        'resources': {'slot-1': 1},
                        'events': [
                            {'kind': 'acquire', 'resource': 'slot-1', 'holder': 'pid-1'},
                            {'kind': 'timeout_kill', 'holder': 'pid-1'},
                        ],
                    }
                ).passed,
                lambda: TA.evaluate_ta1(
                    {
                        'resources': {'slot-1': 1},
                        'events': [
                            {'kind': 'acquire', 'resource': 'slot-1', 'holder': 'pid-1'},
                            {'kind': 'timeout_kill', 'holder': 'pid-1'},
                        ],
                    },
                    enforce_zombie_leases=False,
                ).passed,
            ),
            (
                'mutant_ta2_disable_crash_replay_check',
                lambda: TA.evaluate_ta2(
                    {
                        'steps': [
                            {'id': 'read_diff', 'effect': 'read_only'},
                            {'id': 'create_pr', 'effect': 'non_idempotent'},
                        ]
                    }
                ).passed,
                lambda: TA.evaluate_ta2(
                    {
                        'steps': [
                            {'id': 'read_diff', 'effect': 'read_only'},
                            {'id': 'create_pr', 'effect': 'non_idempotent'},
                        ]
                    },
                    enforce_crash_replay=False,
                ).passed,
            ),
            (
                'mutant_ta3_disable_trap_scc_check',
                lambda: TA.evaluate_ta3(
                    {
                        'initial': 'start',
                        'terminal_states': ['done'],
                        'transitions': {
                            'start': ['poll_a', 'done'],
                            'poll_a': ['poll_b'],
                            'poll_b': ['poll_a'],
                            'done': [],
                        },
                    }
                ).passed,
                lambda: TA.evaluate_ta3(
                    {
                        'initial': 'start',
                        'terminal_states': ['done'],
                        'transitions': {
                            'start': ['poll_a', 'done'],
                            'poll_a': ['poll_b'],
                            'poll_b': ['poll_a'],
                            'done': [],
                        },
                    },
                    enforce_trap_scc=False,
                ).passed,
            ),
            (
                'mutant_ta4_disable_exact_token_match',
                lambda: TA.evaluate_ta4(
                    {
                        'events': [
                            {'kind': 'attestation_pass', 'head_sha': 'sha_old'},
                            {'kind': 'deploy', 'head_sha': 'sha_new'},
                        ]
                    }
                ).passed,
                lambda: TA.evaluate_ta4(
                    {
                        'events': [
                            {'kind': 'attestation_pass', 'head_sha': 'sha_old'},
                            {'kind': 'deploy', 'head_sha': 'sha_new'},
                        ]
                    },
                    require_exact_token=False,
                ).passed,
            ),
            (
                'mutant_ta5_disable_backoff_monotonicity',
                lambda: TA.evaluate_ta5(
                    {
                        'max_noop_wakes': 10,
                        'events': [
                            {'kind': 'retry', 'backoff_s': 4.0},
                            {'kind': 'retry', 'backoff_s': 1.0},
                            {'kind': 'complete'},
                        ],
                    }
                ).passed,
                lambda: TA.evaluate_ta5(
                    {
                        'max_noop_wakes': 10,
                        'events': [
                            {'kind': 'retry', 'backoff_s': 4.0},
                            {'kind': 'retry', 'backoff_s': 1.0},
                            {'kind': 'complete'},
                        ],
                    },
                    enforce_backoff_monotonicity=False,
                ).passed,
            ),
        ]

        killed = 0
        for name, canonical_pass_fn, mutant_pass_fn in mutants:
            canonical_passed = canonical_pass_fn()
            mutant_passed = mutant_pass_fn()
            self.assertFalse(canonical_passed, f'canonical check failed to catch defect for {name}')
            self.assertTrue(mutant_passed, f'mutant {name} did not weaken the axiom as expected')
            if (not canonical_passed) and mutant_passed:
                killed += 1

        self.assertEqual(killed, 5)


class BenchmarkAndCLITests(unittest.TestCase):
    def test_benchmark_100_percent_recall_and_zero_false_positives(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = TA.main(['--benchmark', '--json', '--strict'])
        self.assertEqual(rc, 0)
        report = json.loads(buf.getvalue())
        self.assertEqual(report['schema_version'], 'temporal-axioms.v1')
        self.assertEqual(report['scenarios_total'], 30)
        self.assertEqual(report['controls_total'], 6)
        self.assertEqual(report['violations_total'], 24)
        self.assertEqual(report['true_positives'], 24)
        self.assertEqual(report['false_positives'], 0)
        self.assertEqual(report['recall'], 1.0)
        self.assertEqual(report['false_positive_rate'], 0.0)
        self.assertGreaterEqual(report['elapsed_ms'], 0.0)

        text_buf = io.StringIO()
        with redirect_stdout(text_buf):
            rc_text = TA.main(['--benchmark'])
        self.assertEqual(rc_text, 0)
        self.assertIn('24/24', text_buf.getvalue())
        self.assertIn('0/6', text_buf.getvalue())

    def test_cli_strict_exit_codes_for_trace_and_model(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            clean_trace = tmp / 'clean_trace.json'
            dirty_trace = tmp / 'dirty_trace.json'
            clean_model = tmp / 'clean_model.json'
            dirty_model = tmp / 'dirty_model.json'

            clean_trace.write_text(
                json.dumps(
                    {
                        'resources': {'slot-0': 1},
                        'max_steps': 10,
                        'events': [
                            {'kind': 'acquire', 'resource': 'slot-0', 'holder': 'w1'},
                            {'kind': 'attestation_pass', 'head_sha': 'abc123'},
                            {'kind': 'deploy', 'head_sha': 'abc123'},
                            {'kind': 'release', 'resource': 'slot-0', 'holder': 'w1'},
                            {'kind': 'complete'},
                        ],
                    }
                ),
                encoding='utf-8',
            )
            dirty_trace.write_text(
                json.dumps(
                    {
                        'events': [
                            {'kind': 'attestation_pass', 'head_sha': 'old_sha'},
                            {'kind': 'deploy', 'head_sha': 'new_sha'},
                            {'kind': 'complete'},
                        ]
                    }
                ),
                encoding='utf-8',
            )
            clean_model.write_text(
                json.dumps(
                    {
                        'initial': 'init',
                        'terminal_states': ['done'],
                        'transitions': {'init': ['done'], 'done': []},
                        'steps': [{'id': 'check', 'effect': 'read_only'}],
                    }
                ),
                encoding='utf-8',
            )
            dirty_model.write_text(
                json.dumps(
                    {
                        'initial': 'init',
                        'terminal_states': ['done'],
                        'transitions': {'init': ['trap', 'done'], 'trap': ['trap'], 'done': []},
                    }
                ),
                encoding='utf-8',
            )

            out_ok = io.StringIO()
            with redirect_stdout(out_ok):
                rc_ok = TA.main(
                    ['--trace', str(clean_trace), '--model', str(clean_model), '--strict', '--json']
                )
            self.assertEqual(rc_ok, 0)
            payload_ok = json.loads(out_ok.getvalue())
            self.assertTrue(payload_ok['passed'])
            self.assertEqual(payload_ok['schema_version'], 'temporal-axioms.v1')

            out_bad_trace = io.StringIO()
            with redirect_stdout(out_bad_trace):
                rc_bad_trace = TA.main(['--trace', str(dirty_trace), '--strict', '--json'])
            self.assertEqual(rc_bad_trace, 1)
            self.assertFalse(json.loads(out_bad_trace.getvalue())['passed'])

            out_bad_model = io.StringIO()
            with redirect_stdout(out_bad_model):
                rc_bad_model = TA.main(['--model', str(dirty_model), '--strict'])
            self.assertEqual(rc_bad_model, 1)
            self.assertIn('[FAIL] TA-3', out_bad_model.getvalue())


if __name__ == '__main__':
    unittest.main()
