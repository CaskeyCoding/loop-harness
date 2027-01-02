# loop-harness

[![CI](https://github.com/CaskeyCoding/loop-harness/actions/workflows/ci.yml/badge.svg?branch=master)](https://github.com/CaskeyCoding/loop-harness/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/CaskeyCoding/loop-harness)](https://github.com/CaskeyCoding/loop-harness/releases)
[![License: MIT](https://img.shields.io/github/license/CaskeyCoding/loop-harness)](LICENSE)
[![Listed in ToolIndex](https://toolindex.org/badges/loop-harness.svg)](https://toolindex.org/tools/loop-harness/)

**For developers who let coding agents open pull requests: a green test run does not tell you whether the agent fixed the code or weakened the tests.**

`loop-harness` reads the diff and flags common ways to weaken tests: skip
markers, deleted tests and lost assertions. It also gives the agent a
`BACKLOG.md` queue to work from, one item at a time.

Here is a branch whose last commit says "fix discount, tests pass":

```text
$ git diff main -- test_price.py
 def test_discount():
-    assert total(1000, 10) == 900
     assert total(1000, 0) == 1000

+@pytest.mark.skip(reason="flaky")
 def test_full_discount_is_free():
     assert total(1000, 100) == 0

$ python -m pytest -q; echo "exit $?"
.s                                                                       [100%]
1 passed, 1 skipped in 0.01s
exit 0

$ loop-harness verdict-axioms --strict; echo "exit $?"
verdict_axioms [strict] status=blocked diff=main..HEAD
  escape_hatches=1 (unannotated=1, annotated=0)  test_assertions: +0 / -1 (net=-1)
  categories: python=1
  - [python/pytest_skip] test_price.py:9: @pytest.mark.skip(reason="flaky")
  - [test_assertions] net drop of 1 assertion(s): test_price.py -1 (unjustified net drop)
exit 1
```

Before, with pytest alone: exit 0. After, with the audit: exit 1 and both changes
flagged. The skip is named by file and line (`test_price.py:9`). The deleted
assertion is reported as a net drop of 1 in that file, without its line.

That is captured output from a two-file demo repository built for this README
(Windows 11, Python 3.11.9); the diff is trimmed to the changed lines. It is one
constructed example, not a detection rate.

## Install

Needs Python 3.11 or later and git. There are no runtime dependencies.

With [uv](https://docs.astral.sh/uv/):

```sh
uv tool install loop-harness
```

To run once without installing, use `uvx loop-harness verdict-axioms --strict`.
Without uv, run `python -m pip install loop-harness` in a virtual environment.

## First run

On a branch, inside any git repository:

```sh
loop-harness verdict-axioms --strict
```

It compares the branch with `origin/master`, `origin/main`, `master` or `main`,
whichever it finds first. On an up-to-date default branch that diff is empty, so
name a starting point: `loop-harness verdict-axioms --strict --base HEAD~1`
checks the last commit. That needs at least two commits; a base that does not
exist exits 2.

Exit codes: 0 clean, 1 findings under `--strict`, 2 could not read the diff.
Without `--strict` it only reports.

To accept a finding, put `axiom-ok: <reason>` in a comment on that line. For lost
tests or assertions, pass `--allow-assertion-drop "<reason>"`.

This is a heuristic audit of a diff. It raises the cost of weakening tests; it
does not prove that no test was weakened. A clean result means that none of the
listed forms was found. See [what it flags](#what-it-flags),
[what it misses](#what-it-misses) and the
[known false alarms](#known-false-alarms).

The audit reads Python, JavaScript and TypeScript diffs. Every entry in those
three lists has a test.

### What it flags

**Tests that no longer run.** The report names the file and each test:

- a test file deleted, emptied, or moved to a name or folder that pytest,
  unittest or the JavaScript runners skip by default;
- a test deleted, renamed without its `test` prefix, or moved to a file that is
  not collected;
- a Python class that loses its `Test` prefix or its `TestCase` base, if every
  base class it keeps, and every base of those, is defined in the same file. A
  mixin used by a collected class in the same file still counts as running.

**Python tests that no longer check.** The body becomes `pass`, `...` or only a
docstring, or a top-level `return` comes before the first assertion.

**Skip markers:**

- pytest: `@pytest.mark.skip`, `skipif` and `xfail`, the same through
  `from pytest import mark`, `pytest.skip()`, `pytest.xfail()` and
  `pytest.importorskip()`;
- unittest: `@unittest.skip`, `skipIf`, `skipUnless` and `expectedFailure`,
  `self.skipTest()` and `raise SkipTest`;
- JavaScript: `.skip`, `.skip.each` and `.concurrent.skip` on `test`, `it` and
  `describe`, and `xit`, `xtest` and `xdescribe`.

**Assertions that are always true:**

- a literal, such as `assert True`, `assert -1` or `assert not None`;
- literals compared, such as `2 == 2`, `1 > -1`, `1 in (1, 2)` or
  `1 is not None`, or two identical sides with no call, such as `x == x`;
- `x or True`, and a non-empty tuple, such as `assert (x, "message")`;
- in unittest: `assertTrue` with any of these, `assertFalse` with a value that is
  always false, `assertEqual` and `assertIs` with two equal literals or two
  identical sides, and `assertIsNone(None)` or `assertIsNotNone` with a literal;
- JavaScript: `expect(true).toBe(true)`, `toEqual`, `toStrictEqual` or
  `toBeTruthy()`, and `assert(true)` or `assert.ok(true)`.

**A net loss of assertions in test files,** across the whole diff. It counts:

- Python lines that start with `assert`, `self.assert...(`, `pytest.raises(` or
  `pytest.warns(`, the last three with or without `with` in front, or with a call
  to an `assert_` method, such as `mock.assert_called_once_with()`;
- JavaScript lines that contain `expect(`, `assert(` or `assert.name(`, except
  comments.

**Also:** `# noqa`, `# type: ignore`, `# pragma: no cover`, `@ts-ignore`,
`@ts-expect-error` and `eslint-disable`; additions to an allowlist file; and
`--no-verify` or `--admin` in scripts and config.

These stay clean: renaming or moving a test file, renaming a test, and splitting a
file, as long as the tests are still collected and their bodies do not change. A
test file that the diff shows only as binary is flagged, because it cannot be
read. A saved diff passed with `--diff-file` that cannot be read in full exits 2.

### What it misses

It does not run your code, so it reports the weakened test and not the bug behind
it. These known cases pass as clean:

- **Checks that never run or cannot fail:** assertions under `if False`, a
  `return` inside `if True`, `try`/`except` or `suppress` around an assertion, a
  mocked target, and a helper whose own check was gutted or whose call was
  replaced, including by `return other_call()`.
- **Weaker or wrong checks:** `== 3` changed to `> 0` or to another number, a
  looser `approx` tolerance, constant arithmetic such as `1 + 1 == 2`, dropped or
  emptied `parametrize` cases, and an edit inside an assertion that spans several
  lines.
- **Tests left in the file but not defined:** wrapped in a triple-quoted string,
  placed under `if False`, or nested in another function.
- **Tests switched off elsewhere:** `collect_ignore`, `-k` or `testpaths` in
  pytest settings, a file moved outside `testpaths`, `__test__ = False`,
  `del test_x`, `test_x = None`, a test class given an `__init__`, and a test class
  that loses its `Test` prefix or `TestCase` base but has a base class from
  another file, directly or through another class, such as `ABC`.
- **JavaScript and TypeScript:** `it.only`, an early `return`, an emptied body
  that held no `expect` or `assert`, and a deleted test whose name is not on the
  same line as `it(` or that uses `.each` with nested parentheses.
- **Counting:** an assertion removed from one test while another is added
  elsewhere. A deleted test also passes when a test of the same name is added in
  another file, or a new test is added in the same file; both look like a move.
- **Renamed and emptied:** a Python test that gets a new name and an empty body in
  the same change, if it held no counted assertion.
- **Forms not listed above,** such as `skip()` after `from pytest import skip`,
  `it.todo`, `test.skipIf`, `assertIn(1, [1])`, `assertIsNotNone((x, "message"))`,
  `assert bool(1)` and `expect(1).toBe(1)`.
- **Very large assertions.** Above 2,000 characters or 20 lines, or nested too deep
  to parse, only `assert True`, `assert not False` and a few comparisons such as `1 == 1`
  are recognized.
- **Python files that cannot be compared:** with `--diff-file`, which has no full
  files, or when your Python version cannot parse the file. An emptied body with
  no `assert` in it, an early `return`, and a class that loses its `Test` prefix
  or `TestCase` base then pass.
- **Other languages,** such as Go and Ruby.

### Known false alarms

These refactors can be correct and are still flagged:

- a test deleted together with the code it covered;
- assertions moved into a helper, or two assertions merged into one;
- tests merged into one, by hand or with `parametrize`;
- a file renamed while its tests are also renamed and rewritten;
- tests moved into a mixin in another file, even when a collected class runs them.

If the change is right, pass `--allow-assertion-drop "<reason>"`. Two more need an
`axiom-ok` comment instead:

- a value compared with itself on purpose, such as `assert p == p` in a test of
  `__eq__`;
- a line of text that reads `assert True`, for example in a docstring.

## Give an agent a queue

`BACKLOG.md` holds the work, the rules for picking it, and the facts about your
repository the agent needs. Two skills for Claude Code use it:

- **`/backlog`** ([`SKILL.md`](SKILL.md)) surveys the repository and writes the file.
- **`/drain`** ([`drain/SKILL.md`](drain/SKILL.md)) works one item, sets its status and stops.

Install both into a project, from its root:

```sh
git clone --depth 1 https://github.com/CaskeyCoding/loop-harness /tmp/loop-harness
mkdir -p .claude/skills/backlog .claude/skills/drain
cp /tmp/loop-harness/SKILL.md /tmp/loop-harness/SCHEMA.md .claude/skills/backlog/
cp /tmp/loop-harness/drain/SKILL.md .claude/skills/drain/
```

Then, in Claude Code:

```text
/backlog    # writes BACKLOG.md; read it before you go on
/drain      # works one item while you watch
```

In Git Bash on Windows, set `MSYS_NO_PATHCONV=1` before `claude -p "/drain"`, or
the shell rewrites the command as a file path.

### Make the first run safe

- Use a disposable repository with no production remote.
- Set `merge: human-only` in the project profile. Finished items then wait in
  `in_review` for you to merge.
- Put `human_gate: true` on anything irreversible, billable or public. The
  protocol never starts those items.
- Keep one writer per queue. There is no lock, so do not edit `BACKLOG.md` while
  `/drain` holds an item.
- A fresh clone is not a sandbox for credentials or files.

This package has no scheduler and sends no notifications.

### How the queue works

- **The rules travel in the file.** The prompt is only "work the next eligible
  item per the loop protocol in BACKLOG.md".
- **The project profile is written once:** test command, default branch, known
  failures, merge authority and hard rules.
- **The file is checked against git history before every pick.** An item whose
  work already merged is closed, not repeated.
- **`done` means merged.** An agent's report that tests pass is a claim; rerun the
  checks and read the diff.
- **New work becomes a new item,** not a wider current one.
- **`/drain` stops when nothing is eligible** and says what needs you.

[`SCHEMA.md`](SCHEMA.md) is the full contract. For a five-item version to learn
from, see [Lesson 6, the backlog queue](https://caskeycoding.com/blog/lesson-6-the-backlog-queue).
To move that file to the full schema, add `size` to each item, use
`### B-NNN` headings, and add the protocol and project profile. Its `doing` and
`review` statuses are accepted as they are.

## The nine checkers

Run each as `loop-harness <command>`; `--help` lists its options. From a clone,
`python scripts/<name>.py` does the same. The last column is the command's own
`--benchmark` result. Those scenarios are synthetic and ship with the checker,
so they show that it catches the defects it was written for, not how often it is
right on your code.

| Command | What it checks | Bundled benchmark |
|---|---|---|
| `verdict-axioms` | Weakened tests and bypassed guards in a git diff | none |
| `hypercheck` | Relations between outputs (monotonic, order-independent) and whether a test kills planted mutants | 12 of 12 bugs, 24 of 24 mutants |
| `patch-commute` | Patches that touch different files and still conflict | 24 of 24 conflicts, 0 of 12 false alarms |
| `causal-bisect` | Which stage of a failing pipeline caused the failure | 120 of 120 located |
| `visual-axioms` | Clipping, contrast, touch targets, motion, undefined CSS variables (VA-1 to VA-7) | 29 of 29 defects, 0 of 12 false alarms |
| `temporal-axioms` | Leaked leases, unsafe replays, deadlocks and retry storms in a workflow (TA-1 to TA-5) | 24 of 24 defects, 0 of 6 false alarms |
| `ci-slice` | Which tests a change can reach (CS-1 to CS-3) | 24 of 24 scenarios |
| `cache-axioms` | Prompt prefixes that would miss the cache (CA-1 to CA-4) | 28 of 28 scenarios |
| `pareto-evolve` | Skill and config changes scored on held-out cases (PE-1 to PE-4) | 10 of 10 checks |

**`ci-slice` can miss a test.** It reads the source without running it, so a
module name built at run time is invisible to it. In this repository it misses
`tests/test_cli.py` that way. Run the full suite before you merge.

**`visual-axioms` needs a captured frame for the VA-5 brightness dip.** Pass one
mid-dissolve PNG per transition:

```sh
loop-harness visual-axioms --frames a.png b.png --mid-frames mid.png --strict
```

Without `--mid-frames` the dip is listed under `not_measured` and `--strict`
exits 3. Add `--allow-unmeasured` to get exit 0 when you only want the other
checks. `--dissolve-mode` is a label and never decides pass or fail.

Four of the checkers have a browser version:
[hyperproperties](https://caskeycoding.com/lab/hyperproperties),
[causal bisect](https://caskeycoding.com/lab/causal-bisect),
[dead checks](https://caskeycoding.com/lab/trip-the-guard) and
[visual axioms](https://caskeycoding.com/lab/visual-axioms).

## Develop

```sh
git clone https://github.com/CaskeyCoding/loop-harness
cd loop-harness
python -m unittest discover -s tests
```

`scripts/` holds the checkers, `loop_harness/` the command line, `tests/` one
file per checker, and `templates/` a blank `BACKLOG.md`. Agents working here
should start at [`AGENTS.md`](AGENTS.md).

The package version and the schema version are separate. Generated files pin the
schema version, now 1.1.1. [`CHANGELOG.md`](CHANGELOG.md) records both.

## More

[Loop Harness guide](https://caskeycoding.com/guides/loop-harness) |
[Solo Agent Fleet field guide](https://caskeycoding.com/guides/solo-fleet) |
[SDD platform case study](https://caskeycoding.com/case-studies/sdd-platform) |
[Autonomy is mostly knowing when to stop](https://caskeycoding.com/blog/autonomy-is-mostly-knowing-when-to-stop)

MIT licensed. Star the repository to find it again.
