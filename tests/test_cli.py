#!/usr/bin/env python3
"""Unit tests for the loop-harness console-script dispatcher and entrypoints."""

from __future__ import annotations

import io
import unittest
from contextlib import redirect_stderr, redirect_stdout

from loop_harness import __version__
from loop_harness.cli import COMMANDS, cache_axioms_main, main, pareto_evolve_main

EXPECTED_SUBCOMMANDS = (
    "pareto-evolve",
    "cache-axioms",
    "verdict-axioms",
    "hypercheck",
    "patch-commute",
    "causal-bisect",
    "visual-axioms",
    "temporal-axioms",
    "ci-slice",
)


class LoopHarnessCliTests(unittest.TestCase):
    def test_top_level_help_lists_all_expected_subcommands(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = main(["--help"])
        self.assertEqual(rc, 0)
        out = buf.getvalue()
        for cmd in EXPECTED_SUBCOMMANDS:
            self.assertIn(cmd, COMMANDS)
            self.assertIn(cmd, out)

    def test_version_flag_prints_package_version(self) -> None:
        self.assertEqual(__version__, "1.4.3")
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = main(["--version"])
        self.assertEqual(rc, 0)
        self.assertEqual(buf.getvalue().strip(), f"loop-harness {__version__}")

    def test_unknown_command_exits_two(self) -> None:
        err = io.StringIO()
        with redirect_stderr(err):
            rc = main(["does-not-exist"])
        self.assertEqual(rc, 2)
        self.assertIn("unknown command", err.getvalue())

    def test_every_subcommand_dispatches_help_cleanly(self) -> None:
        for cmd in EXPECTED_SUBCOMMANDS:
            with self.subTest(command=cmd):
                buf = io.StringIO()
                with redirect_stdout(buf):
                    with self.assertRaises(SystemExit) as cm:
                        main([cmd, "--help"])
                self.assertEqual(cm.exception.code, 0)
                self.assertIn("usage:", buf.getvalue().lower())

    def test_direct_console_script_entrypoints(self) -> None:
        for fn in (pareto_evolve_main, cache_axioms_main):
            buf = io.StringIO()
            with redirect_stdout(buf):
                with self.assertRaises(SystemExit) as cm:
                    fn(["--help"])
            self.assertEqual(cm.exception.code, 0)
            self.assertIn("usage:", buf.getvalue().lower())

        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cache_axioms_main(["--benchmark", "--strict"])
        self.assertEqual(rc, 0)
        self.assertIn("cache_axioms benchmark:", buf.getvalue())


if __name__ == "__main__":
    unittest.main()
