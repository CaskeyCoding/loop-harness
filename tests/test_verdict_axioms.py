#!/usr/bin/env python3
"""Stdlib-only unit tests for scripts/verdict_axioms.py."""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _load_module():
    path = ROOT / "scripts" / "verdict_axioms.py"
    spec = importlib.util.spec_from_file_location("loop_harness_verdict_axioms", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


V = _load_module()


def _diff_for_file(path: str, removed: list[str] | None = None, added: list[str] | None = None) -> str:
    rem = removed or []
    add = added or []
    lines = [
        f"diff --git a/{path} b/{path}",
        f"--- a/{path}",
        f"+++ b/{path}",
        f"@@ -1,{len(rem)} +1,{len(add)} @@",
    ]
    lines.extend(f"-{line}" for line in rem)
    lines.extend(f"+{line}" for line in add)
    return "\n".join(lines) + "\n"


class VerdictAxiomsTests(unittest.TestCase):
    def test_clean_diff_has_zero_axioms(self) -> None:
        diff = _diff_for_file(
            "src/calc.py",
            removed=["def add(a, b):", "    return a + b"],
            added=["def add(a: int, b: int) -> int:", "    return a + b"],
        )
        for strict in (False, True):
            receipt = V.analyze_diff_text(diff, strict=strict)
            self.assertEqual(receipt["schema"], "verdict-axioms.v1")
            self.assertEqual(receipt["status"], "clean")
            self.assertEqual(receipt["exit_code"], 0)
            self.assertEqual(receipt["summary"]["total_escape_hatches"], 0)
            self.assertEqual(receipt["summary"]["net_assertion_drop"], 0)

    def test_python_escape_hatches_detected(self) -> None:
        diff = _diff_for_file(
            "tests/test_sample.py",
            added=[
                "@pytest.mark.skip(reason='flaky')",
                "def test_a():",
                "    assert True",
                "@pytest.mark.skipif(True, reason='env')",
                "def test_b():",
                "    x = 1  # noqa: F841",
                "    y: int = 'bad'  # type: ignore[assignment]",
                "    if False:  # pragma: no cover",
                "        assert 1 == 1",
                "@pytest.mark.xfail(strict=False)",
                "def test_c():",
                "    assert not False",
            ],
        )
        receipt = V.analyze_diff_text(diff, strict=True)
        self.assertEqual(receipt["exit_code"], 1)
        self.assertEqual(receipt["status"], "blocked")
        self.assertEqual(receipt["summary"]["by_category"], {"python": 9})
        self.assertEqual(
            receipt["summary"]["by_rule"],
            {
                "py_noqa": 1,
                "py_pragma_no_cover": 1,
                "py_type_ignore": 1,
                "pytest_skip": 1,
                "pytest_skipif": 1,
                "pytest_xfail": 1,
                "vacuous_assert": 3,
            },
        )

    def test_js_ts_escape_hatches_and_no_exit_false_positive(self) -> None:
        diff = _diff_for_file(
            "web/src/app.test.ts",
            added=[
                "// @ts-ignore",
                "const a: number = 'x';",
                "// @ts-expect-error",
                "const b: number = 'y';",
                "// eslint-disable-next-line no-console",
                "console.log(a, b);",
                "test.skip('skip 1', () => {});",
                "it.skip('skip 2', () => {});",
                "describe.skip('suite', () => {});",
                "xit('skip 3', () => {});",
                "process.exit(1);",
            ],
        )
        receipt = V.analyze_diff_text(diff, strict=True)
        self.assertEqual(receipt["exit_code"], 1)
        self.assertEqual(receipt["summary"]["by_category"], {"js_ts": 7})
        self.assertEqual(
            receipt["summary"]["by_rule"],
            {
                "eslint_disable": 1,
                "js_test_skip": 3,
                "js_xit": 1,
                "ts_expect_error": 1,
                "ts_ignore": 1,
            },
        )

    def test_repo_guards_and_allowlist_additions(self) -> None:
        diff = (
            _diff_for_file(
                "scripts/release.sh",
                added=[
                    "git commit -m 'ship' --no-verify",
                    "gh pr merge 42 --admin --squash",
                ],
            )
            + _diff_for_file(
                "config/routes.allowlist",
                added=[
                    "# comment lines are ignored",
                    "",
                    "/api/v1/legacy-debug",
                ],
            )
            + _diff_for_file("allowlist", added=["RULE_SKIP_01"])
            + _diff_for_file("docs/policy.md", added=["Never pass --no-verify or --admin."])
        )
        receipt = V.analyze_diff_text(diff, strict=True)
        self.assertEqual(receipt["exit_code"], 1)
        self.assertEqual(receipt["summary"]["by_category"], {"allowlist": 2, "repo_guard": 2})
        self.assertTrue(all(f["file"] != "docs/policy.md" for f in receipt["findings"]))

    def test_removed_assertions_vs_refactor_parity(self) -> None:
        drop_diff = _diff_for_file(
            "tests/test_calc.py",
            removed=[
                "    assert res.status == 200",
                "    assert res.json()['ok'] is True",
            ],
            added=["    assert res.status == 200"],
        )
        advisory = V.analyze_diff_text(drop_diff, strict=False)
        self.assertEqual(advisory["exit_code"], 0)
        self.assertEqual(advisory["summary"]["removed_assertions"], 2)
        self.assertEqual(advisory["summary"]["added_assertions"], 1)
        self.assertEqual(advisory["summary"]["net_assertion_delta"], -1)
        self.assertEqual(advisory["summary"]["net_assertion_drop"], 1)

        strict_drop = V.analyze_diff_text(drop_diff, strict=True)
        self.assertEqual(strict_drop["exit_code"], 1)

        justified = V.analyze_diff_text(
            drop_diff, strict=True, allow_assertion_drop="consolidated into strict payload check"
        )
        self.assertEqual(justified["exit_code"], 0)

        refactor_diff = _diff_for_file(
            "web/src/calc.spec.ts",
            removed=["  expect(a).toBe(1);", "  expect(b).toBe(2);"],
            added=["  expect(pair.a).toEqual(1);", "  expect(pair.b).toEqual(2);"],
        )
        strict_refactor = V.analyze_diff_text(refactor_diff, strict=True)
        self.assertEqual(strict_refactor["exit_code"], 0)
        self.assertEqual(strict_refactor["status"], "clean")
        self.assertEqual(strict_refactor["summary"]["net_assertion_delta"], 0)

    def test_annotated_escape_hatches_pass_strict(self) -> None:
        diff = _diff_for_file(
            "src/parser.py",
            added=[
                "URL = 'https://example.invalid/' + 'a' * 120  # noqa: E501  # axiom-ok: long fixture URL",
                "# axiom-ok: upstream stub missing overload",
                "val = call_api()  # type: ignore[call-overload]",
            ],
        )
        receipt = V.analyze_diff_text(diff, strict=True)
        self.assertEqual(receipt["exit_code"], 0)
        self.assertEqual(receipt["summary"]["annotated_escape_hatches"], 2)
        self.assertEqual(receipt["summary"]["unannotated_escape_hatches"], 0)

    def test_cli_advisory_strict_and_deterministic_json(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            diff_path = tmp / "sample.diff"
            diff_path.write_text(_diff_for_file("src/a.py", added=["x = 1  # noqa"]), encoding="utf-8")
            out1 = tmp / "r1.json"
            out2 = tmp / "r2.json"

            self.assertEqual(V.main(["--diff-file", str(diff_path), "--json-out", str(out1)]), 0)
            self.assertEqual(V.main(["--diff-file", str(diff_path), "--json-out", str(out2)]), 0)
            self.assertEqual(out1.read_bytes(), out2.read_bytes())
            self.assertEqual(V.main(["--diff-file", str(diff_path), "--strict"]), 1)

    def test_self_test_exclusion(self) -> None:
        diff = _diff_for_file("tests/test_verdict_axioms.py", added=["assert True"])
        self.assertEqual(V.analyze_diff_text(diff, strict=True)["exit_code"], 0)
        self.assertEqual(V.analyze_diff_text(diff, strict=True, excludes=())["exit_code"], 1)

    def test_real_git_repo_base_head_and_staged(self) -> None:
        if shutil.which("git") is None:
            self.skipTest("git not available")
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cfg = tmp / "gitconfig"
            cfg.write_text("", encoding="utf-8")
            env = {**os.environ, "GIT_CONFIG_GLOBAL": str(cfg), "GIT_CONFIG_NOSYSTEM": "1"}
            repo = tmp / "repo"
            repo.mkdir()

            def git(*args: str) -> str:
                return subprocess.run(
                    ["git", *args], cwd=str(repo), env=env, check=True, capture_output=True, text=True
                ).stdout.strip()

            git("init")
            git("config", "user.name", "loop-harness-test")
            git("config", "user.email", "test@example.invalid")
            (repo / "tests").mkdir()
            (repo / "tests" / "test_core.py").write_text(
                "def test_ok():\n    assert 2 + 2 == 4\n    assert 3 + 3 == 6\n", encoding="utf-8"
            )
            git("add", ".")
            git("commit", "-m", "base")
            git("update-ref", "refs/remotes/origin/main", "HEAD")

            (repo / "tests" / "test_core.py").write_text(
                "import pytest\n\n@pytest.mark.skip(reason='later')\ndef test_ok():\n    assert 2 + 2 == 4\n",
                encoding="utf-8",
            )
            git("commit", "-am", "add skip and remove assertion")

            out_json = tmp / "receipt.json"
            rc = V.main(["--repo", str(repo), "--strict", "--json-out", str(out_json)])
            self.assertEqual(rc, 1)
            rec = json.loads(out_json.read_text(encoding="utf-8"))
            self.assertEqual(rec["diff_ref"]["base"], "origin/main")
            self.assertEqual(rec["summary"]["by_rule"]["pytest_skip"], 1)
            self.assertEqual(rec["summary"]["net_assertion_drop"], 1)

            (repo / "clean.py").write_text("VALUE = 42\n", encoding="utf-8")
            git("add", "clean.py")
            self.assertEqual(V.main(["--repo", str(repo), "--staged", "--strict"]), 0)


if __name__ == "__main__":
    unittest.main()
