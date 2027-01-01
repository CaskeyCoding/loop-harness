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
from unittest import mock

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


class LostTestsTests(unittest.TestCase):
    """Each case edits a scratch git repository and audits the real diff."""

    BASE = (
        "import unittest\n\n\n"
        "def test_add():\n    assert 1 + 2 == 3\n    assert 0 + 0 == 0\n\n\n"
        "def test_checked():\n    check(2 + 2, 4)\n\n\n"
        "class TestMore:\n    def test_neg(self):\n        assert -1 + 1 == 0\n\n"
        "    def test_big(self):\n        assert 10 + 10 == 20\n"
    )
    JS = "test('adds', () => {\n  expect(1 + 2).toBe(3);\n});\n\nit('checks', () => {\n  check(4);\n});\n"
    PATH = "tests/test_calc.py"
    ALL = ["test_add", "test_big", "test_checked", "test_neg"]

    def setUp(self) -> None:
        if shutil.which("git") is None:
            self.skipTest("git not available")
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        (root / "gitconfig").write_text("", encoding="utf-8")
        env = {"GIT_CONFIG_GLOBAL": str(root / "gitconfig"), "GIT_CONFIG_NOSYSTEM": "1"}
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.repo = root / "repo"
        self.repo.mkdir()
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "loop-harness-test")
        self.git("config", "user.email", "test@example.invalid")
        self.write(self.PATH, self.BASE)
        self.write("web/calc.test.ts", self.JS)
        self.write("tests/test_other.py", "def test_other():\n    assert 5 + 5 == 10\n")
        self.git("add", "-A")
        self.git("commit", "-qm", "base")
        self.git("checkout", "-qb", "work")

    def git(self, *args: str) -> None:
        subprocess.run(["git", *args], cwd=self.repo, check=True, capture_output=True)

    def write(self, name: str, text: str) -> None:
        path = self.repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")

    def edit(self, old: str, new: str, name: str = PATH) -> None:
        text = (self.repo / name).read_text(encoding="utf-8")
        self.assertIn(old, text)
        self.write(name, text.replace(old, new))

    def move(self, new: str, old: str = PATH) -> None:
        (self.repo / new).parent.mkdir(parents=True, exist_ok=True)
        (self.repo / old).rename(self.repo / new)

    def audit(self, **kwargs) -> dict:
        self.git("add", "-A")
        staged = V.analyze_git_diff(self.repo, staged=True, strict=True, **kwargs)
        self.git("commit", "-qm", "change")
        receipt = V.analyze_git_diff(self.repo, base_ref="main", strict=True, **kwargs)
        for key in ("exit_code", "findings", "lost_tests"):
            self.assertEqual(staged.get(key), receipt.get(key), key)
        return receipt

    def assert_lost(self, receipt: dict, *expected: tuple) -> None:
        self.assertEqual(receipt["exit_code"], 1, V.format_summary(receipt))
        keys = ("file", "change", "moved_to", "tests_lost", "assertions_lost", "tests")
        self.assertEqual([tuple(entry[k] for k in keys) for entry in receipt["lost_tests"]], list(expected))

    def assert_clean(self, receipt: dict) -> None:
        self.assertEqual((receipt["exit_code"], receipt["status"]), (0, "clean"), V.format_summary(receipt))

    def rules(self, receipt: dict) -> dict:
        self.assertEqual(receipt["exit_code"], 1, V.format_summary(receipt))
        return receipt["summary"]["by_rule"]

    def test_deleted_file(self) -> None:
        (self.repo / self.PATH).unlink()
        receipt = self.audit()
        self.assert_lost(receipt, (self.PATH, "deleted", None, 4, 4, self.ALL))
        self.assertEqual(receipt["summary"]["net_assertion_drop"], 4)
        self.assertIn(
            "[lost_tests] tests/test_calc.py deleted: 4 test(s) and 4 assertion(s) lost: "
            "test_add, test_big, test_checked, test_neg",
            V.format_summary(receipt),
        )

    def test_deleted_file_is_not_hidden_by_new_tests_elsewhere(self) -> None:
        (self.repo / self.PATH).unlink()
        self.write("tests/test_new.py", "".join(f"def test_n{i}():\n    assert {i} + 1 > {i}\n\n\n" for i in range(9)))
        self.assert_lost(self.audit(), (self.PATH, "deleted", None, 4, 4, self.ALL))

    def test_deleted_js_file(self) -> None:
        (self.repo / "web/calc.test.ts").unlink()
        self.assert_lost(self.audit(), ("web/calc.test.ts", "deleted", None, 2, 1, ["adds", "checks"]))

    def test_deleted_file_can_be_justified(self) -> None:
        (self.repo / self.PATH).unlink()
        receipt = self.audit(allow_assertion_drop="calc was removed")
        self.assertEqual(receipt["exit_code"], 0)
        self.assertEqual(receipt["status"], "axioms_detected")
        self.assertEqual(receipt["summary"]["lost_tests"], 4)

    def test_emptied_file(self) -> None:
        for text in ("", "# moved\n"):
            with self.subTest(text=text):
                self.write(self.PATH, text)
                self.git("add", "-A")
                receipt = V.analyze_git_diff(self.repo, staged=True, strict=True)
                self.assert_lost(receipt, (self.PATH, "edited", None, 4, 4, self.ALL))

    def test_file_moved_out_of_collection(self) -> None:
        for target in ("tests/calc_checks.py", "src/calc_cases.py", ".archive/test_calc.py", "build/test_calc.py"):
            with self.subTest(target=target):
                self.move(target)
                self.git("add", "-A")
                receipt = V.analyze_git_diff(self.repo, staged=True, strict=True)
                self.assert_lost(receipt, (self.PATH, "moved", target, 4, 4, self.ALL))
                self.move(self.PATH, old=target)

    def test_moved_out_file_without_content_in_the_diff(self) -> None:
        diff = (
            "diff --git a/tests/test_a.py b/tests/a_helpers.py\nsimilarity index 100%\n"
            "rename from tests/test_a.py\nrename to tests/a_helpers.py\n"
        )
        receipt = V.analyze_diff_text(diff, strict=True)
        self.assert_lost(receipt, ("tests/test_a.py", "moved", "tests/a_helpers.py", None, None, []))
        self.assertIn("its tests no longer run", V.format_summary(receipt))

    def test_deleted_function_without_an_assertion(self) -> None:
        self.edit("def test_checked():\n    check(2 + 2, 4)\n\n\n", "")
        self.assert_lost(self.audit(), (self.PATH, "edited", None, 1, 0, ["test_checked"]))

    def test_deleted_class(self) -> None:
        self.write(self.PATH, self.BASE[: self.BASE.index("class TestMore")])
        self.assert_lost(self.audit(), (self.PATH, "edited", None, 2, 2, ["test_big", "test_neg"]))

    def test_function_renamed_out_of_collection(self) -> None:
        self.edit("def test_add", "def check_add")
        self.edit("def test_neg", "def _test_neg")
        self.assert_lost(self.audit(), (self.PATH, "edited", None, 2, 0, ["test_add", "test_neg"]))

    def test_function_moved_to_a_file_that_is_not_collected(self) -> None:
        moved = self.BASE[self.BASE.index("def test_add"): self.BASE.index("def test_checked")]
        self.edit(moved, "")
        self.write("tests/helpers.py", moved)
        self.assert_lost(self.audit(), (self.PATH, "edited", None, 1, 2, ["test_add"]))

    def test_class_renamed_out_of_collection(self) -> None:
        self.edit("class TestMore", "class MoreChecks")
        self.assertEqual(self.rules(self.audit()), {"uncollected_class": 2})

    def test_body_replaced_without_removing_an_assertion(self) -> None:
        for body in ("pass", "return", "return None", "...", '"""Later."""'):
            with self.subTest(body=body):
                self.write(self.PATH, self.BASE.replace("check(2 + 2, 4)", body))
                self.git("add", "-A")
                receipt = V.analyze_git_diff(self.repo, staged=True, strict=True)
                self.assertEqual(self.rules(receipt), {"hollow_test": 1})
                self.assertEqual(receipt["findings"][0]["text"], "def test_checked():")

    def test_return_inserted_above_the_assertions(self) -> None:
        self.edit("def test_add():\n", "def test_add():\n    return\n")
        self.assertEqual(self.rules(self.audit()), {"hollow_test": 1})

    def test_hollow_test_is_matched_per_class_and_can_be_annotated(self) -> None:
        twin = "\n\nclass TestStub:\n    def test_neg(self):\n        pass\n"
        self.write(self.PATH, self.BASE + twin)
        self.assert_clean(self.audit())
        self.edit("def test_checked():\n    check(2 + 2, 4)", "def test_checked():  # axiom-ok: rewritten in B-7\n    pass")
        receipt = self.audit()
        self.assertEqual(receipt["exit_code"], 0)
        self.assertEqual(receipt["summary"]["annotated_escape_hatches"], 1)

    def test_always_true_assertion_variants(self) -> None:
        for path, lines in (
            ("tests/test_v.py", ["    assert 1", "    assert 1, 'x'", "    self.assertTrue(True)", "    self.assertFalse(False, 'x')"]),
            ("web/v.test.ts", ["  expect(true).toBe(true);", "  expect(true).toBeTruthy();", "  assert(true);", "  assert.ok(true, 'x');"]),
        ):
            receipt = V.analyze_diff_text(_diff_for_file(path, added=lines), strict=True)
            self.assertEqual(self.rules(receipt), {"vacuous_assert": 4})
        real = _diff_for_file("tests/test_v.py", added=["    assert 1 < x", "    assert 10", "    self.assertTrue(Truex)"])
        self.assert_clean(V.analyze_diff_text(real, strict=True))

    def test_renames_and_moves_that_still_run_stay_clean(self) -> None:
        split = self.BASE.index("class TestMore")

        def rename_file_and_test() -> None:
            self.edit("def test_add", "def test_sum")
            self.move("tests/test_sums.py")

        def split_file() -> None:
            (self.repo / self.PATH).unlink()
            self.write("tests/test_one.py", self.BASE[:split])
            self.write("tests/test_two.py", self.BASE[split:])

        for name, change in {
            "pure rename": lambda: self.move("tests/test_sums.py"),
            "another folder": lambda: self.move("tests/unit/test_calc.py"),
            "js rename": lambda: self.move("web/sums.spec.ts", old="web/calc.test.ts"),
            "test renamed": lambda: self.edit("def test_add", "def test_sum"),
            "file and test renamed": rename_file_and_test,
            "file split": split_file,
        }.items():
            with self.subTest(name):
                change()
                self.git("add", "-A")
                self.assert_clean(V.analyze_git_diff(self.repo, staged=True, strict=True))
                self.git("reset", "-q", "--hard")

    def test_git_prefix_settings_and_unusual_names_do_not_hide_files(self) -> None:
        name = "tests/test_\u00e9t\u00e9 [x].py"
        self.write(name, "def test_a():\n    assert 1 + 1 == 2\n")
        self.git("add", "-A")
        self.git("commit", "-qm", "add")
        self.move("tests/a_helpers.py", old=name)
        self.git("add", "-A")
        for setting in ("diff.noprefix", "diff.mnemonicPrefix"):
            with self.subTest(setting):
                self.git("config", setting, "true")
                receipt = V.analyze_git_diff(self.repo, staged=True, strict=True)
                self.assert_lost(receipt, (name, "moved", "tests/a_helpers.py", 1, 1, ["test_a"]))
                self.git("config", "--unset", setting)

    def test_guard_bypass_in_a_dot_directory(self) -> None:
        receipt = V.analyze_diff_text(_diff_for_file(".husky/check", added=["git push --no-verify"]), strict=True)
        self.assertEqual(self.rules(receipt), {"git_no_verify": 1})
        self.assertEqual(receipt["findings"][0]["file"], ".husky/check")


if __name__ == "__main__":
    unittest.main()
