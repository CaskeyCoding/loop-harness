#!/usr/bin/env python3
'''Stdlib-only unit, round-trip, mutant, and CLI tests for scripts/visual_axioms.py.'''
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
    path = ROOT / 'scripts' / 'visual_axioms.py'
    spec = importlib.util.spec_from_file_location('loop_harness_visual_axioms', path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


VA = _load_module()


class PNGRoundTripTests(unittest.TestCase):
    def test_round_trip_all_filters_and_color_types(self) -> None:
        width, height = 19, 13
        for color_type, channels in ((0, 1), (2, 3), (6, 4)):
            pixels = bytearray(width * height * channels)
            for y in range(height):
                for x in range(width):
                    base = (y * width + x) * channels
                    for c in range(channels):
                        pixels[base + c] = (x * 13 + y * 29 + c * 53 + (x ^ y) * 7) & 0xFF
            raw = bytes(pixels)

            for filter_type in (0, 1, 2, 3, 4):
                encoded = VA.encode_png(
                    width,
                    height,
                    raw,
                    color_type=color_type,
                    filter_type=filter_type,
                )
                decoded = VA.decode_png(encoded)
                self.assertEqual(decoded.width, width)
                self.assertEqual(decoded.height, height)
                self.assertEqual(decoded.color_type, color_type)
                self.assertEqual(decoded.pixels, raw)

    def test_malformed_png_rejected(self) -> None:
        with self.assertRaises(VA.PNGError):
            VA.decode_png(b'not a png')

        good = bytearray(VA.encode_png(4, 4, bytes(4 * 4 * 3), color_type=2, filter_type=0))
        good[-1] ^= 0xFF
        with self.assertRaises(VA.PNGError):
            VA.decode_png(bytes(good))


class VisualAxiomControlTests(unittest.TestCase):
    def test_va1_positive_and_negative_controls(self) -> None:
        clean_scene = {
            'text_boxes': [
                {'id': 'a', 'x': 10, 'y': 10, 'width': 100, 'height': 24},
                {'id': 'b', 'x': 109, 'y': 10, 'width': 100, 'height': 24},
            ]
        }
        clean = VA.evaluate_va1(clean_scene)
        self.assertTrue(clean.passed)
        self.assertEqual(len(clean.violations), 0)

        dirty_scene = {
            'text_boxes': [
                {'id': 'dom_title', 'x': 10, 'y': 10, 'width': 100, 'height': 24},
            ],
            'labels': [
                {'id': 'svg_label', 'x': 60, 'y': 14, 'width': 80, 'height': 20},
            ],
        }
        dirty = VA.evaluate_va1(dirty_scene)
        self.assertFalse(dirty.passed)
        self.assertEqual(dirty.violations[0].axiom, 'VA-1')
        self.assertGreater(dirty.metrics['max_iomin'], VA.VA1_IOMIN_THRESHOLD)

    def test_va2_positive_and_negative_controls(self) -> None:
        clean_scene = {
            'viewport': {'width': 1280, 'height': 800, 'scroll_width': 1281.5},
            'containers': [
                {
                    'id': 'box',
                    'x': 0,
                    'y': 0,
                    'width': 200,
                    'height': 100,
                    'overflow': 'hidden',
                    'children': [{'id': 'ok', 'x': 0, 'y': 0, 'width': 201.0, 'height': 100}],
                }
            ],
            'svg_viewboxes': [
                {
                    'id': 'svg1',
                    'viewbox': [0, 0, 300, 120],
                    'children': [{'id': 'tick', 'x': 0, 'y': 0, 'width': 301.0, 'height': 120}],
                }
            ],
        }
        self.assertTrue(VA.evaluate_va2(clean_scene).passed)

        dirty_scene = {
            'viewport': {'width': 390, 'height': 844, 'scroll_width': 398},
            'containers': [
                {
                    'id': 'clip_card',
                    'x': 0,
                    'y': 0,
                    'width': 200,
                    'height': 80,
                    'overflow': 'clip',
                    'children': [{'id': 'overflow_child', 'x': 150, 'y': 10, 'width': 60, 'height': 20}],
                }
            ],
            'svg_viewboxes': [
                {
                    'id': 'chart',
                    'viewbox': [0, 0, 200, 100],
                    'children': [{'id': 'clipped_lbl', 'x': -5, 'y': 20, 'width': 30, 'height': 14}],
                }
            ],
        }
        dirty = VA.evaluate_va2(dirty_scene)
        self.assertFalse(dirty.passed)
        self.assertEqual(len(dirty.violations), 3)

    def test_va3_positive_and_negative_controls(self) -> None:
        desktop_exempt = {
            'viewport': {'width': 1280, 'height': 800},
            'touch_targets': [
                {'id': 'tiny_a', 'x': 0, 'y': 0, 'width': 16, 'height': 16},
                {'id': 'tiny_b', 'x': 18, 'y': 0, 'width': 16, 'height': 16},
            ],
        }
        desktop_res = VA.evaluate_va3(desktop_exempt)
        self.assertTrue(desktop_res.passed)
        self.assertFalse(desktop_res.metrics['active'])

        mobile_clean = {
            'viewport': {'width': 390, 'height': 844},
            'touch_targets': [
                {'id': 'big', 'x': 10, 'y': 10, 'width': 44, 'height': 44},
                {'id': 'spaced', 'x': 90, 'y': 10, 'width': 26, 'height': 26},
            ],
        }
        self.assertTrue(VA.evaluate_va3(mobile_clean).passed)

        mobile_tight = {
            'viewport': {'width': 390, 'height': 844},
            'touch_targets': [
                {'id': 'a', 'x': 10, 'y': 10, 'width': 20, 'height': 20},
                {'id': 'b', 'x': 34, 'y': 10, 'width': 20, 'height': 20},
            ],
        }
        res_tight = VA.evaluate_va3(mobile_tight)
        self.assertFalse(res_tight.passed)
        self.assertEqual(res_tight.violations[0].kind, 'tight_gap_below_24px')

    def test_va4_explicit_composited_and_pixel_sampled(self) -> None:
        dark_img = VA.make_synthetic_frame(40, 40, bg_rgb=(16, 20, 26))
        light_img = VA.make_synthetic_frame(40, 40, bg_rgb=(220, 224, 228))

        clean_scene = {
            'contrast_checks': [
                {'id': 'normal_ok', 'fg': '#f8fafc', 'bg': '#0f172a', 'font_size': 16},
                {'id': 'large_ok', 'fg': '#767676', 'bg': '#ffffff', 'font_size': 24},
                {'id': 'sampled_ok', 'fg': '#f1f5f9', 'rect': {'x': 5, 'y': 5, 'width': 20, 'height': 12}},
            ]
        }
        self.assertTrue(VA.evaluate_va4(clean_scene, image=dark_img).passed)

        dirty_scene = {
            'contrast_checks': [
                {'id': 'normal_bad', 'fg': '#777777', 'bg': '#999999', 'font_size': 15},
                {'id': 'alpha_bad', 'fg': '#ffffff', 'fg_alpha': 0.3, 'bg': '#666666', 'font_size': 16},
                {'id': 'sampled_bad', 'fg': '#a0a8b0', 'rect': {'x': 5, 'y': 5, 'width': 20, 'height': 12}},
            ]
        }
        dirty = VA.evaluate_va4(dirty_scene, image=light_img)
        self.assertFalse(dirty.passed)
        self.assertEqual(len(dirty.violations), 3)

    def test_va5_backdrop_jump_and_stacked_vs_unstacked_dissolve(self) -> None:
        f1 = VA.make_synthetic_frame(48, 48, bg_rgb=(22, 22, 24), rect=(14, 14, 20, 20))
        f2 = VA.make_synthetic_frame(48, 48, bg_rgb=(24, 24, 26), rect=(14, 14, 20, 20))
        f_jump = VA.make_synthetic_frame(48, 48, bg_rgb=(64, 64, 64), rect=(14, 14, 20, 20))

        stacked_ok = VA.evaluate_va5(
            [f1, f2], mid_frames=[VA.blend_frames(f1, f2, 0.5, 0.5)], dissolve_mode='stacked'
        )
        self.assertTrue(stacked_ok.passed)
        self.assertEqual(stacked_ok.metrics['max_dissolve_dip_pct'], 0.0)
        self.assertEqual(stacked_ok.metrics['dip_status'], 'measured')

        unstacked_fail = VA.evaluate_va5(
            [f1, f2], mid_frames=[VA.blend_frames(f1, f2, 0.25, 0.5)], dissolve_mode='unstacked'
        )
        self.assertFalse(unstacked_fail.passed)
        self.assertEqual(unstacked_fail.violations[0].kind, 'mid_dissolve_brightness_dip')
        self.assertGreater(unstacked_fail.metrics['max_dissolve_dip_pct'], 20.0)

        jump_fail = VA.evaluate_va5([f1, f_jump], dissolve_mode='stacked')
        self.assertFalse(jump_fail.passed)
        self.assertEqual(jump_fail.violations[0].kind, 'backdrop_luminance_jump')
        self.assertGreater(jump_fail.metrics['max_backdrop_jump'], VA.VA5_BACKDROP_JUMP_THRESHOLD)

    def test_va6_registration_shift_and_aspect_jump(self) -> None:
        f_base = VA.make_synthetic_frame(
            64, 64, bg_rgb=(20, 22, 26), rect=(16, 16, 24, 24), inner_notch=(20, 20, 6, 6)
        )
        f_small = VA.make_synthetic_frame(
            64, 64, bg_rgb=(20, 22, 26), rect=(18, 17, 24, 24), inner_notch=(22, 21, 6, 6)
        )
        f_shift = VA.make_synthetic_frame(
            64, 64, bg_rgb=(20, 22, 26), rect=(24, 16, 24, 24), inner_notch=(28, 20, 6, 6)
        )
        f_wide = VA.make_synthetic_frame(
            64, 64, bg_rgb=(20, 22, 26), rect=(10, 20, 36, 16), inner_notch=(20, 24, 6, 6)
        )

        self.assertTrue(VA.evaluate_va6([f_base, f_small]).passed)

        shift_res = VA.evaluate_va6([f_base, f_shift])
        self.assertFalse(shift_res.passed)
        self.assertEqual(shift_res.violations[0].kind, 'registration_shift')
        self.assertEqual(shift_res.metrics['transitions'][0]['dx'], 8)
        self.assertEqual(shift_res.metrics['transitions'][0]['dy'], 0)

        aspect_res = VA.evaluate_va6([f_base, f_wide])
        self.assertFalse(aspect_res.passed)
        kinds = {v.kind for v in aspect_res.violations}
        self.assertIn('aspect_ratio_jump', kinds)

        # Also exercise coarse-to-fine pyramid on 128x128 frames
        big_a = VA.make_synthetic_frame(
            128, 128, bg_rgb=(20, 22, 26), rect=(32, 32, 48, 48), inner_notch=(40, 40, 12, 12)
        )
        big_b = VA.make_synthetic_frame(
            128, 128, bg_rgb=(20, 22, 26), rect=(42, 38, 48, 48), inner_notch=(50, 46, 12, 12)
        )
        big_res = VA.evaluate_va6([big_a, big_b])
        self.assertFalse(big_res.passed)
        self.assertEqual(big_res.metrics['transitions'][0]['dx'], 10)
        self.assertEqual(big_res.metrics['transitions'][0]['dy'], 6)

    def test_va7_positive_and_negative_controls(self) -> None:
        tokens = {
            '--space-1': '0.25rem',
            '--space-2': '0.5rem',
            '--space-3': '0.75rem',
            '--space-4': '1rem',
            '--space-6': '1.5rem',
            '--space-8': '2rem',
        }
        clean_css = '''
        /* --fake-comment-token: 1px; var(--commented-out) */
        .ok {
            padding: var(--space-6);
            margin: var(--space-5, 1.25rem);
            gap: var(--missing, var(--space-6));
            border-radius: var(--a, var(--b, 8px));
            width: calc(100% - var(--space-4));
            content: "var(--inside-string-ignored)";
            --local-pad: var(--space-3);
            padding-left: var(--local-pad);
        }
        .quoted-fallback::after {
            content: var(--missing-label, "fallback");
        }
        '''
        clean_res = VA.check_va7_undefined_css_tokens(
            {'defined_custom_properties': tokens, 'stylesheet': clean_css}
        )
        self.assertTrue(clean_res.passed)
        self.assertEqual(len(clean_res.violations), 0)
        self.assertGreaterEqual(clean_res.metrics['var_calls_checked'], 7)

        dirty_css = '''
        /* --space-5: 1.25rem; */
        .broken {
            padding: var(--space-5);
            gap: var(--missing-a, var(--missing-b));
            margin: var(--space-5, /* empty fallback */);
        }
        '''
        dirty_res = VA.check_va7_undefined_css_tokens(
            {
                'defined_custom_properties': tokens,
                'stylesheet': dirty_css,
                'inline_styles': [
                    {'selector': '#cta', 'style': 'margin-bottom: var(--space-7);'},
                ],
                'unresolved_css_vars': [
                    {
                        'token': '--surface-ghost',
                        'selector': '.panel',
                        'property': 'background-color',
                        'sourceHref': 'globals.css',
                    }
                ],
            }
        )
        self.assertFalse(dirty_res.passed)
        self.assertEqual(len(dirty_res.violations), 5)
        kinds = {v.kind for v in dirty_res.violations}
        self.assertIn('undefined_css_token', kinds)
        self.assertIn('undefined_nested_css_token', kinds)
        self.assertIn('undefined_css_token_empty_fallback', kinds)
        self.assertIn('probe_unresolved_css_var', kinds)


class MeasuredDissolveDipTests(unittest.TestCase):
    '''VA-5 dip must come from a captured mid-dissolve frame, never from the declared mode.'''

    RECT = (14, 14, 20, 20)

    def _endpoints(self):
        f1 = VA.make_synthetic_frame(48, 48, bg_rgb=(22, 22, 24), rect=self.RECT, fg_rgb=(200, 200, 200))
        f2 = VA.make_synthetic_frame(48, 48, bg_rgb=(24, 24, 26), rect=self.RECT, fg_rgb=(210, 210, 210))
        return f1, f2

    def _dark_mid(self):
        # Roughly half the brightness of either endpoint: a real black dip.
        return VA.make_synthetic_frame(48, 48, bg_rgb=(11, 11, 12), rect=self.RECT, fg_rgb=(100, 100, 100))

    def _clean_mid(self):
        # Between the two endpoints everywhere: no dip.
        return VA.make_synthetic_frame(48, 48, bg_rgb=(23, 23, 25), rect=self.RECT, fg_rgb=(205, 205, 205))

    def test_no_mid_frame_reports_dip_not_measured_in_both_modes(self) -> None:
        f1, f2 = self._endpoints()
        for mode in ('stacked', 'unstacked'):
            with self.subTest(mode=mode):
                res = VA.evaluate_va5([f1, f2], dissolve_mode=mode)
                self.assertIsNone(res.metrics['max_dissolve_dip_pct'])
                self.assertEqual(res.metrics['dip_status'], 'not_measured')
                self.assertEqual(res.not_measured, ('mid_dissolve_dip',))
                self.assertIsNone(res.metrics['transitions'][0]['dissolve_dip_pct'])
                self.assertEqual(res.metrics['transitions'][0]['dip_source'], 'not_measured')
                self.assertEqual([v.kind for v in res.violations], [])

    def test_stacked_declaration_cannot_hide_a_measured_dip(self) -> None:
        f1, f2 = self._endpoints()
        res = VA.evaluate_va5([f1, f2], mid_frames=[self._dark_mid()], dissolve_mode='stacked')
        self.assertFalse(res.passed)
        self.assertEqual([v.kind for v in res.violations], ['mid_dissolve_brightness_dip'])
        self.assertGreater(res.violations[0].measured, 40.0)
        self.assertEqual(res.metrics['dip_status'], 'measured')
        self.assertEqual(res.not_measured, ())
        self.assertEqual(res.metrics['transitions'][0]['dip_source'], 'measured')

    def test_unstacked_declaration_does_not_fail_a_clean_measured_frame(self) -> None:
        f1, f2 = self._endpoints()
        res = VA.evaluate_va5([f1, f2], mid_frames=[self._clean_mid()], dissolve_mode='unstacked')
        self.assertTrue(res.passed)
        self.assertEqual(res.metrics['max_dissolve_dip_pct'], 0.0)
        self.assertEqual(res.not_measured, ())

    def test_dip_threshold_decides_at_the_boundary(self) -> None:
        flat_a = VA.make_synthetic_frame(16, 16, bg_rgb=(100, 100, 100))
        within = VA.make_synthetic_frame(16, 16, bg_rgb=(93, 93, 93))
        beyond = VA.make_synthetic_frame(16, 16, bg_rgb=(91, 91, 91))
        ok = VA.evaluate_va5([flat_a, flat_a], mid_frames=[within])
        self.assertTrue(ok.passed)
        self.assertAlmostEqual(ok.metrics['max_dissolve_dip_pct'], 7.0, places=3)
        bad = VA.evaluate_va5([flat_a, flat_a], mid_frames=[beyond])
        self.assertFalse(bad.passed)
        self.assertAlmostEqual(bad.metrics['max_dissolve_dip_pct'], 9.0, places=3)

    def test_partial_mid_frames_and_bad_inputs(self) -> None:
        f1, f2 = self._endpoints()
        res = VA.evaluate_va5([f1, f2, f1], mid_frames=[self._clean_mid(), None])
        self.assertTrue(res.passed)
        self.assertEqual(res.metrics['dip_status'], 'partial')
        self.assertEqual(res.not_measured, ('mid_dissolve_dip',))
        self.assertEqual(
            [t['dip_source'] for t in res.metrics['transitions']],
            ['measured', 'not_measured'],
        )
        with self.assertRaises(ValueError):
            VA.evaluate_va5([f1, f2, f1], mid_frames=[self._clean_mid()])
        with self.assertRaises(ValueError):
            VA.evaluate_va5([f1, f2], mid_frames=[VA.make_synthetic_frame(32, 32)])

    def test_cli_mid_frames_drive_the_verdict_and_absence_is_stated(self) -> None:
        f1, f2 = self._endpoints()
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            paths = {}
            for name, img in (('a', f1), ('b', f2), ('dark', self._dark_mid()), ('clean', self._clean_mid())):
                paths[name] = str(VA.save_png(tmp / f'{name}.png', img.width, img.height, img.pixels, color_type=2))

            def run(*extra: str) -> tuple[int, str]:
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = VA.main(['--frames', paths['a'], paths['b'], '--strict', *extra])
                return rc, buf.getvalue()

            rc_dark, out_dark = run('--mid-frames', paths['dark'], '--dissolve-mode', 'stacked')
            self.assertEqual(rc_dark, 1)
            self.assertIn('[FAIL] VA-5', out_dark)
            self.assertIn('mid_dissolve_brightness_dip', out_dark)

            rc_clean, out_clean = run('--mid-frames', paths['clean'], '--dissolve-mode', 'unstacked')
            self.assertEqual(rc_clean, 0)
            self.assertIn('[PASS] VA-5', out_clean)

            for mode in ('stacked', 'unstacked'):
                rc_none, out_none = run('--dissolve-mode', mode)
                self.assertEqual(rc_none, 3)
                self.assertIn('strict: not measured', out_none)
                self.assertNotIn('[PASS] VA-5', out_none)
                self.assertIn('[PARTIAL] VA-5', out_none)
                self.assertIn('mid_dissolve_dip: not measured', out_none)

            rc_json, out_json = run('--json')
            payload = json.loads(out_json)
            self.assertEqual(rc_json, 3)
            self.assertFalse(payload['passed'])
            self.assertFalse(payload['fully_measured'])
            self.assertEqual(payload['not_measured'], ['VA-5:mid_dissolve_dip'])
            va5 = next(r for r in payload['results'] if r['axiom'] == 'VA-5')
            self.assertFalse(va5['passed'])
            self.assertEqual(va5['violations'], [])

            rc_skip, out_skip = run('--mid-frames', '-')
            self.assertEqual(rc_skip, 3)
            self.assertIn('[PARTIAL] VA-5', out_skip)

    def test_strict_exit_codes_for_an_unmeasured_dip(self) -> None:
        f1, f2 = self._endpoints()
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            a = str(VA.save_png(tmp / 'a.png', f1.width, f1.height, f1.pixels, color_type=2))
            b = str(VA.save_png(tmp / 'b.png', f2.width, f2.height, f2.pixels, color_type=2))
            dark_img = self._dark_mid()
            dark = str(VA.save_png(tmp / 'dark.png', dark_img.width, dark_img.height, dark_img.pixels, color_type=2))

            def run(*extra: str) -> tuple[int, dict]:
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = VA.main(['--frames', a, b, '--json', *extra])
                return rc, json.loads(buf.getvalue())

            # Strict, dip not measured: exit 3 and no passed=true anywhere it could be read.
            rc, payload = run('--strict')
            self.assertEqual(rc, 3)
            self.assertFalse(payload['passed'])

            # Strict, caller accepts the gap explicitly: exit 0, still flagged.
            rc, payload = run('--strict', '--allow-unmeasured')
            self.assertEqual(rc, 0)
            self.assertTrue(payload['passed'])
            self.assertFalse(payload['fully_measured'])
            self.assertEqual(payload['not_measured'], ['VA-5:mid_dissolve_dip'])

            # Not strict: advisory exit 0, as for violations.
            rc, payload = run()
            self.assertEqual(rc, 0)
            self.assertFalse(payload['fully_measured'])

            # A real violation outranks the unmeasured code, with or without the flag.
            rc, _ = run('--strict', '--mid-frames', dark)
            self.assertEqual(rc, 1)
            rc, _ = run('--strict', '--mid-frames', dark, '--allow-unmeasured')
            self.assertEqual(rc, 1)

    def test_benchmark_carries_the_measured_dip_cases(self) -> None:
        report = VA.run_benchmark()
        by_name = {r['name']: r for r in report['records']}
        planted = by_name['viol_29_va5_stacked_declared_measured_dip']
        self.assertFalse(planted['actual_pass'])
        self.assertEqual(planted['failed_axioms'], ['VA-5'])
        control = by_name['ctrl_12_va5_unstacked_declared_measured_clean']
        self.assertTrue(control['actual_pass'])


class PlantedMutantKillTests(unittest.TestCase):
    def test_seven_of_seven_axiom_weakening_mutants_caught(self) -> None:
        # Each mutant weakens one axiom threshold so it stops catching a planted
        # defect that the canonical evaluator catches.
        mutants = [
            (
                'mutant_va1_relaxed_iomin',
                lambda: VA.evaluate_va1(
                    {
                        'text_boxes': [
                            {'id': 'a', 'x': 0, 'y': 0, 'width': 102, 'height': 22},
                            {'id': 'b', 'x': 92, 'y': 0, 'width': 102, 'height': 22},
                        ]
                    }
                ).passed,
                lambda: VA.evaluate_va1(
                    {
                        'text_boxes': [
                            {'id': 'a', 'x': 0, 'y': 0, 'width': 102, 'height': 22},
                            {'id': 'b', 'x': 92, 'y': 0, 'width': 102, 'height': 22},
                        ]
                    },
                    iomin_threshold=0.50,
                ).passed,
            ),
            (
                'mutant_va2_relaxed_overflow',
                lambda: VA.evaluate_va2(
                    {'viewport': {'width': 390, 'height': 844, 'scroll_width': 398}}
                ).passed,
                lambda: VA.evaluate_va2(
                    {'viewport': {'width': 390, 'height': 844, 'scroll_width': 398}},
                    overflow_threshold_px=20.0,
                ).passed,
            ),
            (
                'mutant_va3_disabled_mobile_width',
                lambda: VA.evaluate_va3(
                    {
                        'viewport': {'width': 390, 'height': 844},
                        'touch_targets': [
                            {'id': 'a', 'x': 10, 'y': 10, 'width': 20, 'height': 20},
                            {'id': 'b', 'x': 34, 'y': 10, 'width': 20, 'height': 20},
                        ],
                    }
                ).passed,
                lambda: VA.evaluate_va3(
                    {
                        'viewport': {'width': 390, 'height': 844},
                        'touch_targets': [
                            {'id': 'a', 'x': 10, 'y': 10, 'width': 20, 'height': 20},
                            {'id': 'b', 'x': 34, 'y': 10, 'width': 20, 'height': 20},
                        ],
                    },
                    mobile_max_width=200.0,
                ).passed,
            ),
            (
                'mutant_va4_relaxed_contrast',
                lambda: VA.evaluate_va4(
                    {
                        'contrast_checks': [
                            {'id': 'muted', 'fg': '#767676', 'bg': '#bbbbbb', 'font_size': 16}
                        ]
                    }
                ).passed,
                lambda: VA.evaluate_va4(
                    {
                        'contrast_checks': [
                            {'id': 'muted', 'fg': '#767676', 'bg': '#bbbbbb', 'font_size': 16}
                        ]
                    },
                    normal_threshold=1.5,
                ).passed,
            ),
            (
                'mutant_va5_relaxed_backdrop_and_dip',
                lambda: VA.evaluate_va5(
                    [
                        VA.make_synthetic_frame(48, 48, bg_rgb=(50, 50, 50), rect=(14, 14, 20, 20)),
                        VA.make_synthetic_frame(48, 48, bg_rgb=(22, 22, 22), rect=(14, 14, 20, 20)),
                    ],
                    mid_frames=[
                        VA.blend_frames(
                            VA.make_synthetic_frame(48, 48, bg_rgb=(50, 50, 50), rect=(14, 14, 20, 20)),
                            VA.make_synthetic_frame(48, 48, bg_rgb=(22, 22, 22), rect=(14, 14, 20, 20)),
                            0.25,
                            0.5,
                        )
                    ],
                    dissolve_mode='unstacked',
                ).passed,
                lambda: VA.evaluate_va5(
                    [
                        VA.make_synthetic_frame(48, 48, bg_rgb=(50, 50, 50), rect=(14, 14, 20, 20)),
                        VA.make_synthetic_frame(48, 48, bg_rgb=(22, 22, 22), rect=(14, 14, 20, 20)),
                    ],
                    mid_frames=[
                        VA.blend_frames(
                            VA.make_synthetic_frame(48, 48, bg_rgb=(50, 50, 50), rect=(14, 14, 20, 20)),
                            VA.make_synthetic_frame(48, 48, bg_rgb=(22, 22, 22), rect=(14, 14, 20, 20)),
                            0.25,
                            0.5,
                        )
                    ],
                    dissolve_mode='unstacked',
                    backdrop_jump_threshold=100.0,
                    dissolve_dip_threshold_pct=50.0,
                ).passed,
            ),
            (
                'mutant_va6_relaxed_shift_and_aspect',
                lambda: VA.evaluate_va6(
                    [
                        VA.make_synthetic_frame(48, 48, bg_rgb=(20, 22, 26), rect=(10, 14, 18, 18), inner_notch=(13, 17, 5, 5)),
                        VA.make_synthetic_frame(48, 48, bg_rgb=(20, 22, 26), rect=(18, 14, 24, 14), inner_notch=(21, 17, 5, 5)),
                    ]
                ).passed,
                lambda: VA.evaluate_va6(
                    [
                        VA.make_synthetic_frame(48, 48, bg_rgb=(20, 22, 26), rect=(10, 14, 18, 18), inner_notch=(13, 17, 5, 5)),
                        VA.make_synthetic_frame(48, 48, bg_rgb=(20, 22, 26), rect=(18, 14, 24, 14), inner_notch=(21, 17, 5, 5)),
                    ],
                    shift_threshold_px=30.0,
                    aspect_threshold=0.90,
                ).passed,
            ),
            (
                'mutant_va7_ignored_nested_fallback',
                lambda: VA.check_va7_undefined_css_tokens(
                    {
                        'defined_custom_properties': ['--space-4', '--space-6'],
                        'stylesheet': '.card { gap: var(--missing-a, var(--missing-b)); }',
                    }
                ).passed,
                lambda: VA.check_va7_undefined_css_tokens(
                    {
                        'defined_custom_properties': ['--space-4', '--space-6'],
                        'stylesheet': '.card { gap: var(--missing-a, var(--missing-b)); }',
                    },
                    check_nested_fallbacks=False,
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

        self.assertEqual(killed, 7)


class BenchmarkAndCLITests(unittest.TestCase):
    def test_benchmark_100_percent_recall_and_zero_false_positives(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = VA.main(['--benchmark', '--json', '--strict'])
        self.assertEqual(rc, 0)
        report = json.loads(buf.getvalue())
        self.assertEqual(report['scenarios_total'], 41)
        self.assertEqual(report['controls_total'], 12)
        self.assertEqual(report['violations_total'], 29)
        self.assertEqual(report['true_positives'], 29)
        self.assertEqual(report['false_positives'], 0)
        self.assertEqual(report['recall'], 1.0)
        self.assertEqual(report['false_positive_rate'], 0.0)
        self.assertGreaterEqual(report['elapsed_ms'], 0.0)

        text_buf = io.StringIO()
        with redirect_stdout(text_buf):
            rc_text = VA.main(['--benchmark'])
        self.assertEqual(rc_text, 0)
        self.assertIn('29/29', text_buf.getvalue())
        self.assertIn('0/12', text_buf.getvalue())

    def test_cli_strict_exit_codes_for_scene_and_frames(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            clean_scene_path = tmp / 'clean.json'
            dirty_scene_path = tmp / 'dirty.json'
            shot_path = tmp / 'bg.png'

            bg_img = VA.make_synthetic_frame(40, 40, bg_rgb=(15, 20, 28))
            VA.save_png(shot_path, bg_img.width, bg_img.height, bg_img.pixels, color_type=2)

            clean_scene_path.write_text(
                json.dumps(
                    {
                        'viewport': {'width': 390, 'height': 844, 'scroll_width': 390},
                        'text_boxes': [
                            {'id': 'a', 'x': 10, 'y': 10, 'width': 100, 'height': 20},
                            {'id': 'b', 'x': 10, 'y': 40, 'width': 100, 'height': 20},
                        ],
                        'touch_targets': [
                            {'id': 'btn', 'x': 10, 'y': 70, 'width': 48, 'height': 48},
                        ],
                        'contrast_checks': [
                            {'id': 'c1', 'fg': '#f8fafc', 'rect': {'x': 4, 'y': 4, 'width': 20, 'height': 12}},
                        ],
                    }
                ),
                encoding='utf-8',
            )
            dirty_scene_path.write_text(
                json.dumps(
                    {
                        'viewport': {'width': 390, 'height': 844, 'scroll_width': 420},
                        'contrast_checks': [
                            {'id': 'bad', 'fg': '#222222', 'rect': {'x': 4, 'y': 4, 'width': 20, 'height': 12}},
                        ],
                    }
                ),
                encoding='utf-8',
            )

            out_ok = io.StringIO()
            with redirect_stdout(out_ok):
                rc_ok = VA.main(['--scene-json', str(clean_scene_path), '--screenshot', str(shot_path), '--strict', '--json'])
            self.assertEqual(rc_ok, 0)
            self.assertTrue(json.loads(out_ok.getvalue())['passed'])

            out_bad = io.StringIO()
            with redirect_stdout(out_bad):
                rc_bad = VA.main(['--scene-json', str(dirty_scene_path), '--screenshot', str(shot_path), '--strict', '--json'])
            self.assertEqual(rc_bad, 1)
            self.assertFalse(json.loads(out_bad.getvalue())['passed'])

            f1 = VA.make_synthetic_frame(48, 48, bg_rgb=(22, 22, 24), rect=(14, 14, 20, 20), inner_notch=(18, 18, 6, 6))
            f2 = VA.make_synthetic_frame(48, 48, bg_rgb=(23, 23, 25), rect=(15, 14, 20, 20), inner_notch=(19, 18, 6, 6))
            p1 = VA.save_png(tmp / 'f1.png', f1.width, f1.height, f1.pixels, color_type=2, filter_type=4)
            p2 = VA.save_png(tmp / 'f2.png', f2.width, f2.height, f2.pixels, color_type=2, filter_type=4)

            buf_stacked = io.StringIO()
            with redirect_stdout(buf_stacked):
                rc_stacked = VA.main(['--frames', str(p1), str(p2), '--dissolve-mode', 'stacked', '--strict'])
            # No mid frame: the dip is not measured, so strict does not exit 0.
            self.assertEqual(rc_stacked, 3)

            buf_allowed = io.StringIO()
            with redirect_stdout(buf_allowed):
                rc_allowed = VA.main(
                    ['--frames', str(p1), str(p2), '--dissolve-mode', 'stacked', '--strict', '--allow-unmeasured']
                )
            self.assertEqual(rc_allowed, 0)

            # A captured unstacked mid frame fails; the declared mode alone does not.
            mid = VA.blend_frames(f1, f2, 0.25, 0.5)
            pm = VA.save_png(tmp / 'mid.png', mid.width, mid.height, mid.pixels, color_type=2)
            buf_unstacked = io.StringIO()
            with redirect_stdout(buf_unstacked):
                rc_unstacked = VA.main(
                    ['--frames', str(p1), str(p2), '--mid-frames', str(pm), '--dissolve-mode', 'unstacked', '--strict']
                )
            self.assertEqual(rc_unstacked, 1)

    def test_cli_css_and_css_root_static_mode(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            tokens_dir = tmp / 'tokens'
            comp_dir = tmp / 'components'
            tokens_dir.mkdir()
            comp_dir.mkdir()

            root_css = tokens_dir / 'globals.css'
            root_css.write_text(
                ':root { --space-1: 0.25rem; --space-2: 0.5rem; --space-3: 0.75rem; '
                '--space-4: 1rem; --space-6: 1.5rem; --space-8: 2rem; }\n',
                encoding='utf-8',
            )
            clean_css = comp_dir / 'clean.css'
            clean_css.write_text(
                '/* var(--ignored-comment) */\n'
                '.card {\n'
                '  padding: var(--space-6);\n'
                '  margin: var(--space-5, 1.25rem);\n'
                '  gap: var(--missing, var(--space-6));\n'
                '  border-radius: var(--a, var(--b, 8px));\n'
                '  content: "var(--ignored-string)";\n'
                '}\n',
                encoding='utf-8',
            )
            broken_css = comp_dir / 'broken.css'
            broken_css.write_text(
                '.bad {\n'
                '  padding: var(--space-5);\n'
                '  gap: var(--missing-a, var(--missing-b));\n'
                '}\n',
                encoding='utf-8',
            )

            out_ok = io.StringIO()
            with redirect_stdout(out_ok):
                rc_ok = VA.main(['--css', str(clean_css), '--css-root', str(tokens_dir), '--strict', '--json'])
            self.assertEqual(rc_ok, 0)
            payload_ok = json.loads(out_ok.getvalue())
            self.assertTrue(payload_ok['passed'])
            self.assertEqual(payload_ok['results'][0]['axiom'], 'VA-7')

            out_no_root = io.StringIO()
            with redirect_stdout(out_no_root):
                rc_no_root = VA.main(['--css', str(clean_css), '--strict', '--json'])
            self.assertEqual(rc_no_root, 1)
            self.assertFalse(json.loads(out_no_root.getvalue())['passed'])

            out_bad = io.StringIO()
            with redirect_stdout(out_bad):
                rc_bad = VA.main(['--css', str(broken_css), '--css-root', str(root_css), '--strict', '--json'])
            self.assertEqual(rc_bad, 1)
            payload_bad = json.loads(out_bad.getvalue())
            self.assertFalse(payload_bad['passed'])
            self.assertEqual(len(payload_bad['results'][0]['violations']), 2)

            out_dir = io.StringIO()
            with redirect_stdout(out_dir):
                rc_dir = VA.main(['--css', str(comp_dir), '--css-root', str(tokens_dir), '--strict', '--json'])
            self.assertEqual(rc_dir, 1)
            self.assertFalse(json.loads(out_dir.getvalue())['passed'])


if __name__ == '__main__':
    unittest.main()
