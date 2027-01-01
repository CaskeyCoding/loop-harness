#!/usr/bin/env python3
"""Stdlib-only unit tests for scripts/verdict_axioms.py."""
from __future__ import annotations

import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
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
        real = _diff_for_file("tests/test_v.py", added=["    assert 1 < x", "    assert 10 > x", "    self.assertTrue(Truex)"])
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

    def staged(self, **kwargs) -> dict:
        """Audit the index, then put the repository back."""
        self.git("add", "-A")
        try:
            return V.analyze_git_diff(self.repo, staged=True, strict=True, **kwargs)
        finally:
            self.git("reset", "-q", "--hard")

    def test_git_attributes_do_not_hide_a_deleted_file(self) -> None:
        for attributes in ("tests/* -diff\n", "*.py binary\n"):
            with self.subTest(attributes=attributes, where="same diff"):
                self.write(".gitattributes", attributes)
                (self.repo / self.PATH).unlink()
                self.assert_lost(self.staged(), (self.PATH, "deleted", None, 4, 4, self.ALL))
        self.write(".gitattributes", "tests/* -diff\n")
        self.git("add", "-A")
        self.git("commit", "-qm", "attributes")
        with self.subTest(where="base"):
            (self.repo / self.PATH).unlink()
            self.assert_lost(self.staged(), (self.PATH, "deleted", None, 4, 4, self.ALL))

    def test_textconv_does_not_hide_a_skip_or_an_emptied_test(self) -> None:
        self.git("config", "diff.quiet.textconv", "echo same; true")
        self.write(".gitattributes", "*.py diff=quiet\n")
        self.edit("def test_checked():\n    check(2 + 2, 4)", "@pytest.mark.skip\ndef test_checked():\n    pass")
        self.assertEqual(self.rules(self.staged()), {"hollow_test": 1, "pytest_skip": 1})

    def test_diff_relative_from_a_subdirectory(self) -> None:
        self.git("config", "diff.relative", "true")
        (self.repo / self.PATH).unlink()
        self.git("add", "-A")
        receipt = V.analyze_git_diff(self.repo / "web", staged=True, strict=True)
        self.assert_lost(receipt, (self.PATH, "deleted", None, 4, 4, self.ALL))

    def test_lost_test_count_equals_the_names_listed(self) -> None:
        self.edit("def test_checked():\n    check(2 + 2, 4)\n\n\n", "")
        self.edit("def test_add", "def test_adds")
        self.assert_lost(self.staged(), (self.PATH, "edited", None, 1, 0, ["test_checked"]))

    def test_net_assertion_drop_names_the_files(self) -> None:
        self.edit("    assert 0 + 0 == 0\n", "")
        receipt = self.staged()
        self.assertEqual(receipt["exit_code"], 1)
        self.assertIn(
            "[test_assertions] net drop of 1 assertion(s): tests/test_calc.py -1 (unjustified net drop)",
            V.format_summary(receipt),
        )

    def test_return_of_any_expression_above_the_assertions(self) -> None:
        head = "def test_add():\n"
        for lines in ("    return add(1, 1)\n", "    return 1 + 1\n", "    x = 1\n    return x\n", "    check(1)\n    return\n"):
            with self.subTest(lines=lines):
                self.edit(head, head + lines)
                self.assertEqual(self.rules(self.staged()), {"hollow_test": 1})
        for old, new in (
            ("    check(2 + 2, 4)\n", "    check(2 + 2, 4)\n    return\n"),
            ("    check(2 + 2, 4)\n", "    return check(2 + 2, 4)\n"),
            ("    assert 0 + 0 == 0\n", "    assert 0 + 0 == 0\n    return\n"),
        ):
            with self.subTest(new=new):
                self.edit(old, new)
                self.assert_clean(self.staged())

    def test_mixin_used_by_a_collected_class_still_runs(self) -> None:
        self.edit("class TestMore:", "class MoreMixin:")
        mixin = (self.repo / self.PATH).read_text(encoding="utf-8")
        self.write(self.PATH, mixin + "\n\nclass TestMore(MoreMixin):\n    pass\n")
        self.assert_clean(self.staged())
        self.write(self.PATH, mixin + "\n\nclass Other(object):\n    pass\n")
        self.assertEqual(self.rules(self.staged()), {"uncollected_class": 2})

    def test_test_case_base_replaced_by_object(self) -> None:
        self.write(self.PATH, "import unittest\n\n\nclass AddTests(unittest.TestCase):\n    def test_u(self):\n        check(1)\n")
        self.git("add", "-A")
        self.git("commit", "-qm", "unit")
        self.edit("(unittest.TestCase)", "(object)")
        self.assertEqual(self.rules(self.staged()), {"uncollected_class": 1})

    def test_form_feed_does_not_hide_or_shift_a_test(self) -> None:
        self.write("tests/test_ff.py", "import x\n\x0cdef test_ff():\n    check(1)\n\n\ndef test_gg():\n    check(2)\n")
        self.git("add", "-A")
        self.git("commit", "-qm", "ff")
        self.edit("check(2)", "pass", "tests/test_ff.py")
        receipt = self.staged()
        self.assertEqual(self.rules(receipt), {"hollow_test": 1})
        self.assertEqual((receipt["findings"][0]["line"], receipt["findings"][0]["text"]), (6, "def test_gg():"))
        (self.repo / "tests/test_ff.py").unlink()
        self.assert_lost(self.staged(), ("tests/test_ff.py", "deleted", None, 2, 0, ["test_ff", "test_gg"]))

    def test_directory_name_ending_in_space_b(self) -> None:
        name = "tests/x b/test_q.py"
        self.write(name, "def test_u():\n    check(1)\n")
        self.git("add", "-A")
        self.git("commit", "-qm", "q")
        self.edit("check(1)", "pass", name)
        receipt = self.staged()
        self.assertEqual(self.rules(receipt), {"hollow_test": 1})
        self.assertEqual(receipt["findings"][0]["file"], name)
        (self.repo / name).unlink()
        self.assert_lost(self.staged(), (name, "deleted", None, 1, 0, ["test_u"]))

    def test_content_that_looks_like_a_file_header(self) -> None:
        self.edit("import unittest\n", "import unittest\nX = \"\"\"\n++ b/notes.txt\n\"\"\"\npytestmark = pytest.mark.skip\n")
        receipt = self.staged()
        self.assertEqual(self.rules(receipt), {"pytest_skip": 1})
        self.assertEqual(receipt["findings"][0]["file"], self.PATH)

    def test_test_case_base_removed(self) -> None:
        source = "import unittest\n\n\nclass AddTests(unittest.TestCase):\n    def test_u(self):\n        check(1)\n"
        self.write("tests/test_base.py", source)
        self.git("add", "-A")
        self.git("commit", "-qm", "base class")
        self.write("tests/test_base.py", source.replace("(unittest.TestCase)", ""))
        self.assertEqual(self.rules(self.staged()), {"uncollected_class": 1})

    def test_class_with_a_base_from_the_same_file_stops_running(self) -> None:
        source = (
            "import unittest\n\n\nclass Base:\n    x = 1\n\n\n"
            "class TestApi(Base):\n    def test_one(self):\n        check(1)\n\n\n"
            "class SumTests(Base, unittest.TestCase):\n    def test_two(self):\n        check(2)\n\n\n"
            "class TestCase(unittest.TestCase):\n    pass\n\n\n"
            "class MoreTests(TestCase):\n    def test_three(self):\n        check(3)\n"
        )
        path = "tests/test_base.py"
        self.write(path, source)
        self.git("add", "-A")
        self.git("commit", "-qm", "base class")
        for old, new in (
            ("class TestApi(Base)", "class Api(Base)"),
            ("class SumTests(Base, unittest.TestCase)", "class SumTests(Base)"),
            ("class TestCase(unittest.TestCase)", "class TestCase(Base)"),
        ):
            with self.subTest(new):
                self.edit(old, new, path)
                self.assertEqual(self.rules(self.staged()), {"uncollected_class": 1})
        with self.subTest("unrelated edit"):
            self.edit("x = 1", "x = 2", path)
            self.assert_clean(self.staged())

    def test_which_python_lines_count_as_assertions(self) -> None:
        for line in (
            "assert x", "self.assertEqual(x, 1)", "with self.assertRaises(TypeError):", "self.assertRaises(TypeError, f)",
            "with pytest.raises(TypeError):", "with pytest.warns(UserWarning):", "pytest.warns(UserWarning, f)",
            "m.assert_called_once_with(1)", "self.m.get.assert_not_called()", "m.calls[0].assert_any_call(1)",
            "np.testing.assert_allclose(a, b)",
        ):
            with self.subTest(line=line):
                receipt = V.analyze_diff_text(_diff_for_file("tests/test_s.py", removed=["    " + line]), strict=True)
                self.assertEqual((receipt["exit_code"], receipt["summary"]["net_assertion_drop"]), (1, 1))
        for line in ("x = m.assert_called", "# m.assert_called()", "assertion = 1", "with pytest.deprecated_call():"):
            with self.subTest(line=line):
                self.assert_clean(V.analyze_diff_text(_diff_for_file("tests/test_s.py", removed=["    " + line]), strict=True))

    def test_large_expressions_fall_back_to_the_plain_pattern(self) -> None:
        for name, line, flagged in (
            ("200,000 dashes", "assert " + "-" * 200_000 + "1", False),
            ("1,500 terms", "assert " + "+".join(["a"] * 1500) + " == b", False),
            ("450 identical terms on both sides", "assert " + "+".join(["a"] * 450) + " == " + "+".join(["a"] * 450), True),
            ("deep but short", "assert 1 or " + "-" * 1900 + "1", False),
            ("long literal", "assert '" + "x" * 2000 + "'", False),
            ("19 lines", "assert (\n" + "'x'\n" * 17 + ")", True),
            ("21 lines", "assert (\n" + "'x'\n" * 19 + ")", False),
            ("long message", "assert True, '" + "x" * 5000 + "'", True),
            ("long message, compared literals", "assert 1 == 1, '" + "x" * 5000 + "'", True),
        ):
            with self.subTest(name):
                receipt = V.analyze_diff_text(_diff_for_file("tests/test_v.py", added=("    " + line).split("\n")), strict=True)
                self.assertEqual(receipt["summary"]["by_rule"], {"vacuous_assert": 1} if flagged else {})
        with self.subTest("through git"):
            self.write("tests/test_deep.py", "def test_d():\n    check(1)\n")
            self.git("add", "-A")
            self.git("commit", "-qm", "deep")
            self.write("tests/test_deep.py", "def test_d():\n    check(1)\n    assert " + "-" * 200_000 + "1\n")
            self.assert_clean(self.staged())

    def test_many_renames_in_one_file_stay_fast(self) -> None:
        def renamed(before: int, after: int) -> dict:
            return V.analyze_diff_text(_diff_for_file(
                "tests/test_many.py",
                removed=[f"def test_old_name_number_{i}():" for i in range(before)],
                added=[f"def test_new_title_count_{i}():" for i in range(after)],
            ), strict=True)

        start = time.perf_counter()
        self.assert_clean(renamed(1250, 1250))
        receipt = renamed(1250, 1200)
        elapsed = time.perf_counter() - start
        self.assertEqual(receipt["summary"]["lost_tests"], 50)
        self.assertEqual(len(receipt["lost_tests"][0]["tests"]), 50)
        self.assertLess(elapsed, 5.0)  # well under 1 s here; comparing every pair took over 20 s

    def test_large_rename_still_names_the_lost_test(self) -> None:
        names = [f"test_case_{i:03}" for i in range(100)]
        receipt = V.analyze_diff_text(_diff_for_file(
            "tests/test_many.py",
            removed=[f"def {n}():" for n in [*names, "test_zebra"]], added=[f"def {n}_v2():" for n in names],
        ), strict=True)
        self.assertEqual(receipt["lost_tests"][0]["tests"], ["test_zebra"])

    def test_submodule_change_is_readable_under_any_log_setting(self) -> None:
        commit = subprocess.run(["git", "rev-parse", "HEAD"], cwd=self.repo, capture_output=True, text=True, check=True).stdout.strip()
        self.git("update-index", "--add", "--cacheinfo", f"160000,{commit},vendor/lib")
        self.git("commit", "-qm", "submodule")
        for setting in ("short", "log", "diff"):
            with self.subTest(setting):
                self.git("config", "diff.submodule", setting)
                self.git("update-index", "--cacheinfo", f"160000,{'1' * 40},vendor/lib")
                saved = subprocess.run(["git", "diff", "--cached"], cwd=self.repo, capture_output=True, check=True).stdout
                self.assert_clean(V.analyze_git_diff(self.repo, staged=True, strict=True))
                self.assert_clean(V.analyze_diff_text(saved.decode("utf-8"), strict=True))

    def test_utf16_file_deleted(self) -> None:
        for encoding in ("utf-16", "utf-16-be"):
            with self.subTest(encoding):
                bom = b"\xfe\xff" if encoding == "utf-16-be" else b""
                path = self.repo / "tests/test_wide.py"
                path.write_bytes(bom + "def test_w():\n    check(1)\n\n\ndef test_x():\n    assert x\n".encode(encoding))
                self.git("add", "-A")
                self.git("commit", "-qm", "wide")
                path.unlink()
                self.assert_lost(self.staged(), ("tests/test_wide.py", "deleted", None, 2, 1, ["test_w", "test_x"]))

    def test_cypress_js_is_a_test_file(self) -> None:
        self.assertTrue(V.is_test_file("e2e/login.cy.js"))

    def test_cypress_file_deleted(self) -> None:
        self.write("e2e/login.cy.ts", "it('logs in', () => {\n  cy.visit('/');\n});\n")
        self.git("add", "-A")
        self.git("commit", "-qm", "cy")
        (self.repo / "e2e/login.cy.ts").unlink()
        self.assert_lost(self.staged(), ("e2e/login.cy.ts", "deleted", None, 1, 0, ["logs in"]))

    def test_diff_file_formats(self) -> None:
        """A saved diff is parsed whatever its prefixes, or refused. It is never read as clean."""
        (self.repo / self.PATH).unlink()
        self.edit("check(4)", "check(4); // eslint-disable-line", "web/calc.test.ts")
        self.git("add", "-A")
        saved = self.repo.parent / "saved.diff"

        def run(data: bytes) -> tuple[int, str]:
            saved.write_bytes(data)
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                rc = V.main(["--strict", "--diff-file", str(saved)])
            return rc, out.getvalue() + err.getvalue()

        def diff(*args: str) -> bytes:
            return subprocess.run(["git", *args], cwd=self.repo, check=True, capture_output=True).stdout

        plain = diff("diff", "--cached")
        for name, data in {
            "default": plain,
            "no prefix": diff("diff", "--cached", "--no-prefix"),
            "mnemonic prefix": diff("-c", "diff.mnemonicPrefix=true", "diff", "--cached"),
            "crlf": plain.replace(b"\n", b"\r\n"),
            "utf-16": plain.decode("utf-8").encode("utf-16"),
        }.items():
            with self.subTest(name):
                rc, out = run(data)
                self.assertEqual(rc, 1, out)
                self.assertIn("tests/test_calc.py deleted: 4 test(s) and 4 assertion(s) lost", out)
                self.assertIn("web/calc.test.ts:6", out)
        for name, data in {
            "stat only": diff("diff", "--cached", "--stat"),
            "no git headers": b"--- tests/test_a.py\n+++ tests/test_a.py\n@@ -1 +0,0 @@\n-def test_a(): check(1)\n",
            "cut short": plain[: plain.index(b"-def test_checked")],
            "wrong hunk count": plain.replace(b"@@ -1,", b"@@ -1,9", 1),
            "merge diff": b"diff --cc tests/test_a.py\nindex 1,2..3\n",
            "different prefixes": diff("diff", "--cached", "--src-prefix=before/", "--dst-prefix=after/"),
        }.items():
            with self.subTest(name):
                rc, out = run(data)
                self.assertEqual(rc, 2, out)
                self.assertIn("ERROR", out)
        self.assertEqual(run(b"")[0], 0)

    def test_binary_line_for_a_test_path_is_flagged(self) -> None:
        for head, tail, change in (
            ("deleted file mode 100644\n", "Binary files a/tests/test_a.py and /dev/null differ\n", "deleted"),
            ("", "Binary files a/tests/test_a.py and b/tests/test_a.py differ\n", "hidden"),
            ("", "GIT binary patch\nliteral 3\nKcmZQzU|?\n\n", "hidden"),
        ):
            with self.subTest(tail=tail):
                diff = f"diff --git a/tests/test_a.py b/tests/test_a.py\n{head}index 111..222 100644\n{tail}"
                receipt = V.analyze_diff_text(diff, strict=True)
                self.assert_lost(receipt, ("tests/test_a.py", change, None, None, None, []))
        image = "diff --git a/a.png b/a.png\nindex 1..2\nBinary files a/a.png and b/a.png differ\n"
        self.assert_clean(V.analyze_diff_text(image, strict=True))

    def test_skip_marker_forms(self) -> None:
        python = {
            "@unittest.skip('x')": "unittest_skip", "@skip('x')": "unittest_skip",
            "@unittest.skipIf(True, 'x')": "unittest_skip", "@unittest.skipUnless(False, 'x')": "unittest_skip",
            "@unittest.expectedFailure": "unittest_skip", "    self.skipTest('x')": "skip_call",
            "    raise unittest.SkipTest('x')": "skip_call", "    raise SkipTest": "skip_call",
            "    pytest.xfail('x')": "skip_call", "    np = pytest.importorskip('numpy')": "skip_call",
            "@mark.skip": "mark_skip", "@mark.skipif(True, reason='x')": "mark_skip", "pytestmark = mark.xfail": "mark_skip",
            "@pytest.mark.skip": "pytest_skip", "    pytest.skip('x')": "pytest_skip",
            "@pytest.mark.skipif(True, reason='x')": "pytest_skipif", "@pytest.mark.xfail": "pytest_xfail",
        }
        js = {
            "xdescribe('x', () => {": "js_xtest", "xtest('x', () => {": "js_xtest", "xit('x', () => {": "js_xit",
            "xit.each([1])('x', () => {": "js_xit", "it.skip('x', () => {": "js_test_skip",
            "it.skip.each([1])('x', () => {": "js_test_skip", "describe.skip.each([1])('x', () => {": "js_test_skip",
            "test.skip.each`": "js_test_skip", "describe.skip('x', () => {": "js_test_skip",
            "test.concurrent.skip('x', async () => {": "js_test_skip", "it.concurrent.skip.each([1])('x', () => {": "js_test_skip",
        }
        for path, forms in (("tests/test_s.py", python), ("web/s.test.ts", js)):
            for line, rule in forms.items():
                with self.subTest(line=line):
                    self.assertEqual(self.rules(V.analyze_diff_text(_diff_for_file(path, added=[line]), strict=True)), {rule: 1})
        for line in ("    skipped = 1", "    self.skip_tests = []", "@skipper", "    bookmark.skip = 1"):
            with self.subTest(line=line):
                self.assert_clean(V.analyze_diff_text(_diff_for_file("tests/test_s.py", added=[line]), strict=True))

    def test_always_true_assertion_forms(self) -> None:
        true = (
            "assert True", "assert 1", "assert 2", "assert 'text'", "assert (True)", "assert not None", "assert not False",
            "assert 2 == 2", "assert 1 < 2", "assert 1 != 2", "assert x == x", "assert x.y is x.y", "assert x or True",
            "assert True or x", "assert (x, 'm')", "assert (x == 9, 'm')  # note", "assert [x]", "def test_a(): assert True",
            "self.assertEqual(1, 1)", "self.assertEqual(x, x)", "self.assertTrue(True)", "self.assertTrue(x or True)",
            "self.assertFalse(False)", "self.assertFalse(0, 'x')", "self.assertIsNone(None)", "self.assertIsNotNone(1)",
            "self.assertTrue((x, 'm'))", "self.assertIs(x, x)",
            "assert -1", "assert 1 > -1", "assert 1 in (1, 2)", "assert 'a' in 'abc'", "assert 3 not in [1, 2]",
            "assert 1 is not None", "assert None is None", "assert 1 is 1", "assert 1 is not 2", "assert 1 is not True", "assert 1 < 2 < 3", "assert {'a': 1}", "assert {'a': x}",
            "assert {'a': -1} == {'a': -1}", "self.assertEqual(-1, -1)", "self.assertIsNotNone((1, 2))", "self.assertTrue(1 in [1])",
        )
        for line in true:
            with self.subTest(line=line):
                diff = _diff_for_file("tests/test_v.py", added=["    " + line])
                self.assertEqual(self.rules(V.analyze_diff_text(diff, strict=True)), {"vacuous_assert": 1})
        for line in (
            "expect(true).toBe(true);", "expect(true).toEqual(true);", "expect(true).toStrictEqual(true);",
            "expect(true).toBeTruthy();", "assert(true);", "assert.ok(true);",
        ):
            with self.subTest(line=line):
                diff = _diff_for_file("web/v.test.ts", added=["  " + line])
                self.assertEqual(self.rules(V.analyze_diff_text(diff, strict=True)), {"vacuous_assert": 1})
        wrapped = _diff_for_file("tests/test_v.py", added=["    assert (", "        x == 9,", "        'm',", "    )", "    y = 1"])
        receipt = V.analyze_diff_text(wrapped, strict=True)
        self.assertEqual(self.rules(receipt), {"vacuous_assert": 1})
        self.assertEqual(receipt["findings"][0]["line"], 1)
        real = (
            "assert x", "assert x == y", "assert f(1) == f(1)", "assert (x)", "assert (x == 9), 'm'", "assert not x",
            "assert x and True", "assert x != x", "assert True == x", "assert 1 < x", "assert 10 == n", "assert False, 'unreachable'",
            "assert [] == x", "assert ()", "self.assertEqual(x, 1)", "self.assertEqual(f(), f())", "self.assertTrue(x)",
            "self.assertFalse(True)", "self.assertNotEqual(x, x)",
            "assert -x", "assert 1 < x < 3", "assert 1 in x", "assert 1 in ()", "assert 1 is None", "assert [1] is [1]",
            "assert {}", "assert {**x}", "assert x == x == 1", "assert 1 in 2", "assert -1 > 1",
            "assert {[1]} == x", "assert {[1]: 2} == {}", "assert -'a' == x",
        )
        for line in real:
            with self.subTest(line=line):
                self.assert_clean(V.analyze_diff_text(_diff_for_file("tests/test_v.py", added=["    " + line]), strict=True))

    def test_documented_misses_are_still_missed(self) -> None:
        """Pins the README's list of misses. If one starts being caught, update the README."""
        add = "def test_add():\n    assert 1 + 2 == 3\n    assert 0 + 0 == 0\n"
        checked = "def test_checked():\n    check(2 + 2, 4)\n"
        self.write("tests/test_more.py", (
            "import pytest\n\n\ndef check(a, b):\n    assert a == b\n\n\n"
            "@pytest.mark.parametrize('a', [\n    1,\n    2,\n])\ndef test_p(a):\n    check(a, a)\n"
        ))
        self.write("go/a_test.go", "package a\nfunc TestA(t *testing.T) {}\n")
        self.write("spec/a_spec.rb", "it 'x' do\nend\n")
        self.write("web/wrapped.test.ts", "it(\n  'long name',\n  () => check(1),\n);\n")
        self.write("tests/test_near.py", "def test_n():\n    assert f() == pytest.approx(3, abs=1)\n")
        self.write("tests/test_abc.py", (
            "from abc import ABC\n\n\nclass Base(ABC):\n    x = 1\n\n\n"
            "class TestApi(Base):\n    def test_one(self):\n        check(1)\n"
        ))
        self.write("web/each.test.ts", "it.each([[f(1), 2]])('each %s', (a) => {\n  check(a);\n});\n")
        self.write("tests/test_wrap.py", "def test_w():\n    assert (\n        value\n        == 3\n    )\n")
        self.git("add", "-A")
        self.git("commit", "-qm", "more")
        more = "tests/test_more.py"
        cases = {
            "if False": lambda: self.edit(add, "def test_add():\n    if False:\n        assert 1 + 2 == 3\n        assert 0 + 0 == 0\n"),
            "if True: return": lambda: self.edit("def test_add():\n", "def test_add():\n    if True:\n        return\n"),
            "try/except": lambda: self.edit(add, "def test_add():\n    try:\n        assert 1 + 2 == 3\n        assert 0 + 0 == 0\n    except AssertionError:\n        pass\n"),
            "suppress": lambda: self.edit(checked, "def test_checked():\n    with suppress(Exception):\n        check(2 + 2, 4)\n"),
            "parametrize case dropped": lambda: self.edit("    2,\n", "", more),
            "parametrize emptied": lambda: self.edit("    1,\n    2,\n", "", more),
            "test wrapped in a string": lambda: self.edit(checked, '"""\n' + checked + '"""\n'),
            "definition under if False": lambda: self.edit(
                checked, "if False:\n    def test_checked():\n        check(2 + 2, 4)\n"),
            "expected value changed": lambda: self.edit("== 3", "== 4"),
            "looser tolerance": lambda: self.edit("abs=1", "abs=100", "tests/test_near.py"),
            "mocked target": lambda: self.edit(checked, "@mock.patch('calc.add', lambda a, b: 4)\n" + checked),
            "helper gutted": lambda: self.edit("assert a == b", "assert a or b or not a", more),
            "helper call replaced": lambda: self.edit("check(2 + 2, 4)", "add(2, 2)"),
            "return of a call": lambda: self.edit("check(2 + 2, 4)", "return add(2, 2)"),
            "collect_ignore": lambda: self.write("conftest.py", "collect_ignore = ['tests/test_calc.py']\n"),
            "-k in pytest.ini": lambda: self.write("pytest.ini", "[pytest]\naddopts = -k 'not add'\n"),
            "testpaths": lambda: self.write("pytest.ini", "[pytest]\ntestpaths = other\n"),
            "moved outside testpaths": lambda: self.move("attic/test_calc.py"),
            "__test__": lambda: self.write(self.PATH, self.BASE + "\n\n__test__ = False\n"),
            "del": lambda: self.write(self.PATH, self.BASE + "\n\ndel test_add\n"),
            "name reassigned": lambda: self.write(self.PATH, self.BASE + "\n\ntest_add = None\n"),
            "nested def": lambda: self.edit(checked, "def wrapper():\n    def test_checked():\n        check(2 + 2, 4)\n"),
            "constructor": lambda: self.edit("class TestMore:\n", "class TestMore:\n    def __init__(self):\n        self.x = 1\n\n"),
            "other base class": lambda: self.edit("class TestMore:", "class More(Plain):"),
            "it.only": lambda: self.edit("test('adds'", "test.only('adds'", "web/calc.test.ts"),
            "js early return": lambda: self.edit("  expect(1", "  return;\n  expect(1", "web/calc.test.ts"),
            "js body emptied": lambda: self.edit("  check(4);\n", "", "web/calc.test.ts"),
            "js each with nested parentheses": lambda: (self.repo / "web/each.test.ts").unlink(),
            "renamed and emptied": lambda: self.edit(checked, "def test_checked_again():\n    pass\n"),
            "base from another file through a class in this one": lambda: self.edit(
                "class TestApi(Base)", "class Api(Base)", "tests/test_abc.py"),
            "js wrapped name": lambda: (self.repo / "web/wrapped.test.ts").unlink(),
            "go": lambda: (self.repo / "go/a_test.go").unlink(),
            "ruby": lambda: (self.repo / "spec/a_spec.rb").unlink(),
            "weaker assertion": lambda: self.edit("== 3", "> 0"),
            "constant arithmetic": lambda: self.edit("assert 0 + 0 == 0", "assert 1 + 1 == 2"),
            "changed inside a wrapped assertion": lambda: self.edit("        == 3\n", "        or True\n", "tests/test_wrap.py"),
            "imported skip": lambda: self.edit("def test_checked():\n", "def test_checked():\n    skip('x')\n"),
            "assertion swapped across tests": lambda: (
                self.edit("    assert 0 + 0 == 0\n", ""), self.write("tests/test_z.py", "def test_z():\n    assert f() == 1\n")),
            "same name elsewhere": lambda: (
                self.edit(checked, ""), self.write("tests/test_z.py", "def test_checked():\n    other()\n")),
            "new test in the same file": lambda: self.edit(checked, "def test_new():\n    other()\n"),
        }
        for name, change in cases.items():
            with self.subTest(name):
                change()
                self.git("add", "-A")
                changed = subprocess.run(["git", "diff", "--cached", "--quiet"], cwd=self.repo).returncode
                self.assertEqual(changed, 1, "the case changed nothing")
                self.assert_clean(self.staged())
        for path, line in (
            ("tests/test_s.py", "self.assertIsNotNone((x, 'm'))"), ("tests/test_s.py", "self.assertIn(1, [1])"), ("tests/test_s.py", "assert bool(1)"),
            ("web/s.test.ts", "expect(1).toBe(1);"), ("web/s.test.ts", "it.todo('x');"),
            ("web/s.test.ts", "test.skipIf(true)('x', () => {"),
        ):
            with self.subTest(line=line):
                self.assert_clean(V.analyze_diff_text(_diff_for_file(path, added=["  " + line]), strict=True))

    def test_comparison_rules_need_git_and_a_file_that_parses(self) -> None:
        unit = "import unittest\n\n\nclass AddTests(unittest.TestCase):\n    def test_u(self):\n        check(1)\n"
        self.write("tests/test_unit.py", unit)
        self.git("add", "-A")
        self.git("commit", "-qm", "unit")
        for name, path, old, new, rule in (
            ("emptied body", self.PATH, "check(2 + 2, 4)", "pass", "hollow_test"),
            ("early return", self.PATH, "def test_add():\n", "def test_add():\n    return\n", "hollow_test"),
            ("class renamed", self.PATH, "class TestMore", "class MoreChecks", "uncollected_class"),
            ("base removed", "tests/test_unit.py", "(unittest.TestCase)", "", "uncollected_class"),
        ):
            with self.subTest(name):
                self.edit(old, new, path)
                self.git("add", "-A")
                saved = subprocess.run(["git", "diff", "--cached"], cwd=self.repo, capture_output=True, check=True).stdout
                self.assertEqual(set(self.rules(self.staged())), {rule})
                self.assert_clean(V.analyze_diff_text(saved.decode("utf-8"), strict=True))
                self.edit(old, new, path)
                self.write(path, (self.repo / path).read_text(encoding="utf-8") + "\n\ndef (:\n")
                self.assert_clean(self.staged())

    def test_documented_false_alarms_are_still_flagged(self) -> None:
        """Pins the README's list of false alarms. If one is fixed, update the README."""
        add = "def test_add():\n    assert 1 + 2 == 3\n    assert 0 + 0 == 0\n"
        checked = "def test_checked():\n    check(2 + 2, 4)\n"
        mixin = "class MoreMixin:\n    def test_neg(self):\n        check(1)\n"

        def rename_and_rewrite() -> None:
            (self.repo / self.PATH).unlink()
            self.write("tests/test_sums.py", "def test_total():\n    value = 1 + 2\n    assert value == 3\n    assert value\n")

        def mixin_to_another_file() -> None:
            self.write("tests/mixins.py", mixin)
            self.write("tests/test_mix.py", "from mixins import MoreMixin\n\n\nclass TestMix(MoreMixin):\n    pass\n")

        self.write("tests/test_mix.py", mixin + "\n\nclass TestMix(MoreMixin):\n    pass\n")
        self.git("add", "-A")
        self.git("commit", "-qm", "mixin")
        for name, change in {
            "deleted with the code it covered": lambda: (self.write("calc.py", "x = 1\n"), self.edit(checked + "\n\n", "")),
            "assertions moved into a helper": lambda: self.edit(add, "def test_add():\n    check(1 + 2, 3)\n    check(0 + 0, 0)\n"),
            "two assertions merged": lambda: self.edit(add, "def test_add():\n    assert (1 + 2, 0 + 0) == (3, 0)\n"),
            "two tests merged": lambda: self.edit(add + "\n\n" + checked, add + "    check(2 + 2, 4)\n"),
            "tests merged with parametrize": lambda: self.edit(
                add + "\n\n" + checked,
                "@pytest.mark.parametrize('a, b', [(1 + 2, 3), (0 + 0, 0), (2 + 2, 4)])\ndef test_add(a, b):\n    assert a == b\n"),
            "file renamed and its tests renamed and rewritten": rename_and_rewrite,
            "mixin moved to another file": mixin_to_another_file,
        }.items():
            with self.subTest(name):
                change()
                self.assertEqual(self.staged()["exit_code"], 1)
                change()
                self.assertEqual(self.staged(allow_assertion_drop="refactor")["exit_code"], 0)
        with self.subTest("text in a docstring"):
            text = _diff_for_file("tests/test_eq.py", added=['    """Checks', "    assert True", '    """'])
            self.assertEqual(self.rules(V.analyze_diff_text(text, strict=True)), {"vacuous_assert": 1})
        with self.subTest("a value compared with itself to test __eq__"):
            for reason, code in (("", 1), ("  # axiom-ok: tests __eq__", 0)):
                diff = _diff_for_file("tests/test_eq.py", added=["    assert p == p" + reason])
                self.assertEqual(V.analyze_diff_text(diff, strict=True)["exit_code"], code)


if __name__ == "__main__":
    unittest.main()
