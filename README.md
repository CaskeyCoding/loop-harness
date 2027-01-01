# loop-harness

[![CI](https://github.com/CaskeyCoding/loop-harness/actions/workflows/ci.yml/badge.svg?branch=master)](https://github.com/CaskeyCoding/loop-harness/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/CaskeyCoding/loop-harness)](https://github.com/CaskeyCoding/loop-harness/releases)
[![License: MIT](https://img.shields.io/github/license/CaskeyCoding/loop-harness)](LICENSE)
[![Listed in ToolIndex](https://toolindex.org/badges/loop-harness.svg)](https://toolindex.org/tools/loop-harness/)

**For developers who let coding agents open pull requests: a green test run does not tell you whether the agent fixed the code or weakened the tests.**

`loop-harness` reads the diff and flags skipped and deleted tests, lost
assertions and bypassed checks. It also gives the agent a `BACKLOG.md` queue to work from, one
item at a time.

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
  - [test_assertions] net drop of 1 assertion(s) (unjustified net drop)
exit 1
```

Before, with pytest alone: exit 0. After, with the audit: exit 1 and both changes
flagged. The skip is named by file and line (`test_price.py:9`). The deleted
assertion is reported only as a net drop of 1, without its file or line.

That is captured output from a two-file demo repository built for this README
(Windows 11, Python 3.11.9); the diff is trimmed to the changed lines. It is one
constructed example, not a detection rate.

## Install

Needs Python 3.11 or later, git and [uv](https://docs.astral.sh/uv/). There are
no runtime dependencies.

```sh
uv tool install git+https://github.com/CaskeyCoding/loop-harness
```

Without uv, run `pip install git+https://github.com/CaskeyCoding/loop-harness`
in a virtual environment.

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

The audit reads Python, JavaScript and TypeScript diffs. It flags:

- skip and ignore markers, and assertions that are always true;
- tests that no longer run: a test file deleted, emptied or moved where a runner
  does not look by default, and a test deleted or renamed out of collection;
- Python tests whose body became `pass`, `...` or an immediate `return`;
- a net loss of test assertions, allowlist additions and guard bypass flags.

Renaming or moving a test that still runs is not flagged.

### What it misses

It does not run your code, so it reports the weakened test and not the bug behind
it. It also misses:

- a test file moved outside a folder your own settings name, such as pytest
  `testpaths`. It knows the default naming rules and does not read your settings;
- a JavaScript or TypeScript test whose body is emptied, when it held no
  `expect` or `assert` call or when other assertions are added;
- an assertion made weaker but not always true, such as `== 3` changed to `> 0`;
- an assertion removed from one test while another is added elsewhere. Assertions
  are counted across the whole diff;
- a deleted test, when a test of the same name is added in another file or a
  new test is added in the same file. Both count as a move or a rename;
- emptied Python tests with `--diff-file`, which has no full files to compare.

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
