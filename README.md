# loop-harness

[![Release](https://img.shields.io/github/v/release/CaskeyCoding/loop-harness)](https://github.com/CaskeyCoding/loop-harness/releases)
[![License: MIT](https://img.shields.io/github/license/CaskeyCoding/loop-harness)](LICENSE)
[![Listed in ToolIndex](https://toolindex.org/badges/loop-harness.svg)](https://toolindex.org/tools/loop-harness/)

**Guides and architecture:** [Loop Harness guide](https://caskeycoding.com/guides/loop-harness) | [SDD platform case study](https://caskeycoding.com/case-studies/sdd-platform) | [Solo Agent Fleet field guide](https://caskeycoding.com/guides/solo-fleet) | [Interactive verification labs](https://caskeycoding.com/lab)

Turn a repo into autonomous, dependency-ordered work an agent loop can drive
end-to-end. You write (or generate) a `BACKLOG.md`; an agent loop picks the next
unblocked item, does it, verifies, opens a PR, merges if authorized, updates
status, and repeats, until everything left needs a human.

It's three small things: a **versioned `BACKLOG.md` schema + loop protocol**
([`SCHEMA.md`](SCHEMA.md)), a **`backlog` skill** ([`SKILL.md`](SKILL.md))
that generates a fitted backlog by surveying your codebase, and a **`drain`
skill** ([`drain/SKILL.md`](drain/SKILL.md)) that works exactly one item and
stops, with a four-part closing message you can grade against the item.

## Why it works

The loop is reliable because of three design choices, all in `SCHEMA.md`:

1. **The protocol travels in the file.** `BACKLOG.md`'s header *is* the run
   rules, so the driving prompt is just *"work the next eligible item per the
   loop protocol in BACKLOG.md"*. The loop re-reads its own instructions every
   iteration.
2. **The project profile is discovered once.** Test command, default branch,
   pre-existing failures to ignore, merge authorization, repo-specific hard
   rules, all baked into the file so the loop doesn't rediscover them 18 times.
   This block is the difference between a loop that works and one that flails.
3. **The file is checked against the repository before every pick.** An item
   whose work already merged is closed, not worked again. The loop does
   exactly what the file says, so the file has to be true (schema 1.1.x).

## Versions

The current repository release is 1.4.0. The current BACKLOG schema version is
1.1.1. Releases through 1.4.0 add `drain/SKILL.md`, stdlib verification and
optimization scripts, and zero-dependency `uvx` console packaging; they do
not change item fields or the loop protocol. Generated files therefore continue
to pin schema 1.1.1. Read `CHANGELOG.md` for repository history and `SCHEMA.md`
for the schema.

## Start small

If you have never run a queue, start with the five-item version in
[Lesson 6 of the team-of-one series](https://caskeycoding.com/blog/lesson-6-the-backlog-queue):
one file, a pick rule, an acceptance line per item, a `tier` per item, and one
investigate item for the work you cannot write an acceptance line for yet. It
is a teaching subset of `SCHEMA.md`. To adopt the full schema, map `doing` to
`in_progress` and `review` to `in_review`, add the required `size` to each item,
and use `### B-NNN` item headings. Copy the loop protocol and add the project
profile block, or use the `backlog` skill to survey a codebase and write a
fitted file. In this versioned queue, an investigation's backlog changes go
through a PR; merging it closes the parent, while its children remain `draft`
until a human promotes them. The platform this loop helps build is public at
[caskeycoding.com/lab](https://caskeycoding.com/lab).

## Safe first run

Use a disposable repository with no production remote. Start with Lesson 6's
five-item teaching queue, inspect the generated project profile, and set
`merge: human-only`. Install the `backlog` and `drain` skills as below, run
`/backlog`, review the queue, then invoke `/drain` once while watching it.
Review the resulting local commit or PR before a human merges and marks the
item done. Do not start `/loop` for this first run; unattended operation needs
the independently configured gates in Lesson 7. Freshness checks use the local
default branch when the repository has no `origin` remote.

One queue has one writer at a time. The package provides no shared task lock.
Do not edit the queue while `drain` is claiming or closing an item. Items with
`human_gate: true` are never started. Fresh clones are not a credential or
filesystem sandbox.

## Quickstart

Run any verification CLI directly with `uvx` (zero runtime dependencies, Python 3.11+):

```text
uvx --from git+https://github.com/CaskeyCoding/loop-harness loop-harness --help
uvx --from git+https://github.com/CaskeyCoding/loop-harness pareto-evolve --help
uvx --from git+https://github.com/CaskeyCoding/loop-harness cache-axioms --help
```

Or drive a `BACKLOG.md` queue with the skills:

```text
# 1. Generate a fitted backlog (the "init")
/backlog            # surveys the repo(s), discovers the profile, writes BACKLOG.md

# 2. Work one item while you watch
/drain              # freshness check, pick, do, set status, stop; four-part closing message

# 3. Drive it, self-paced, once you trust the gates
/loop /drain

#    ...or on a fixed cadence
/loop 30m /drain
```

Step 2 is the Lesson 6 exercise: one item, watched, closed without a
mid-flight question. Step 3 is the same skill on a timer; do not run it
unattended before the gates in Lesson 7 are in place.

After reconciling merged PRs, the loop stops when no eligible item remains:
no `ready` item has all dependencies `done` and `human_gate` other than `true`.
This includes queues waiting on `draft` items or unmet dependencies. It tells
you what's left for you.

Star [CaskeyCoding/loop-harness](https://github.com/CaskeyCoding/loop-harness) on GitHub to bookmark the `BACKLOG.md` schema and stdlib verifiers for your next repository.

## The agent-orchestration pattern

This is the run discipline that makes it safe to leave running:

- **One item per iteration, never batch.** Smaller blast radius, clean status.
- **Delegate the build, verify yourself.** Each item's implementation can run as
  a sub-agent; the orchestrator re-runs the checks and reads the diff before
  merging. A sub-agent reporting "tests pass" is a claim, not a result.
- **Verify before merge; ignore only known failures.** The profile lists
  pre-existing failures; anything else blocks the merge.
- **Human-gate the irreversible.** Archiving, billable resources, outward-facing
  publishing, business calls. The loop surfaces these and moves on, never acts.
- **Newly-discovered work becomes new items**, not silent scope creep on the
  current one.

## Proof and limits

### Historical narrative, not a current benchmark

The 17-item, 19-PR, five-repository account describes the June 2026 run that
seeded schema 1.0.0; no public PR index reproduces it here. Read the dated
public account in [Autonomy is mostly knowing when to stop](https://caskeycoding.com/blog/autonomy-is-mostly-knowing-when-to-stop).
The 1.2.0 changelog separately records a four-repository scratch test of
`drain`; it is not evidence for another repository's gates.

The public package contains the schema, generator, and one-item skill. The
scheduled internal runner, notification integrations, and owner queue in
Lessons 7 and 8 are a separate implementation, not files in this package.
Their local stand-ins for `claude`, `gh`, and `curl` did not verify GitHub or
ntfy, and the cron path was untested. Those results are not claimed for this
public package.

## Layout

```
loop-harness/
  AGENTS.md                  # single-source file/task router and hard rules
  CLAUDE.md                  # @AGENTS.md single-source pointer
  SCHEMA.md                  # the versioned contract (item fields + protocol + project profile)
  SKILL.md                   # the `backlog` skill: survey, then generate BACKLOG.md
  drain/SKILL.md             # the `drain` skill: work one item, set its status, stop
  scripts/verdict_axioms.py  # stdlib-only diff audit for escape hatches and assertion drops
  scripts/hypercheck.py      # stdlib-only relational hyperproperty and mutant-adequacy engine
  scripts/patch_commute.py   # stdlib-only read-write effect cone and commutativity analyzer
  scripts/causal_bisect.py   # stdlib-only counterfactual DAG bisector and Shapley fault attributor
  scripts/visual_axioms.py   # stdlib-only perceptual, layout, motion, and CSS token verifier (VA-1..VA-7)
  scripts/temporal_axioms.py # stdlib-only workflow protocol and crash-resume verifier (TA-1..TA-5)
  scripts/ci_slice.py        # stdlib-only dependency-cone CI slicer (CS-1..CS-3)
  scripts/cache_axioms.py    # stdlib-only prompt-cache prefix stability verifier (CA-1..CA-4)
  scripts/pareto_evolve.py   # stdlib-only noise-aware Pareto + MAP-Elites evolution engine (PE-1..PE-4)
  tests/test_verdict_axioms.py
  tests/test_hypercheck.py
  tests/test_patch_commute.py
  tests/test_causal_bisect.py
  tests/test_visual_axioms.py
  tests/test_temporal_axioms.py
  tests/test_ci_slice.py
  tests/test_cache_axioms.py
  tests/test_pareto_evolve.py
  templates/BACKLOG.template.md
  CHANGELOG.md               # schema semver history
```

## Pre-PR escape-hatch audit

`scripts/verdict_axioms.py` inspects a git diff for newly added skip/ignore
markers, vacuous assertions, allowlist additions, guard bypass flags, and net
test-assertion drops (stdlib-only, advisory by default, `--strict` to exit 1):

```text
python scripts/verdict_axioms.py                # advisory summary against origin/master or origin/main
python scripts/verdict_axioms.py --strict       # fail on unannotated escape hatches or net assertion drops
python scripts/hypercheck.py --benchmark        # run the 12-kernel relational hyperproperty benchmark
python scripts/patch_commute.py --benchmark     # run the 36-pair semantic patch commutativity benchmark
python scripts/causal_bisect.py --benchmark     # run the 120-DAG counterfactual bisection + Shapley benchmark
python scripts/visual_axioms.py --benchmark     # run the 41-scenario perceptual, layout, motion, and CSS token benchmark
python scripts/temporal_axioms.py --benchmark   # run the 30-scenario workflow protocol and crash-resume benchmark
python scripts/ci_slice.py --benchmark          # run the 24-scenario dependency-cone CI slicing benchmark
python scripts/cache_axioms.py --benchmark      # run the 28-scenario prompt-cache prefix stability benchmark (CA-1..CA-4)
python scripts/pareto_evolve.py --benchmark     # run the Pareto + MAP-Elites evolution and mutant benchmark (PE-1..PE-4)
python -m unittest discover -s tests            # run unit tests
```

`visual_axioms.py` measures the VA-5 brightness dip from a captured frame, not
from a declared compositing mode. Pass one mid-dissolve PNG per transition:

```text
python scripts/visual_axioms.py --frames a.png b.png --mid-frames mid.png --strict
```

Without `--mid-frames` the dip is not checked: the text output marks VA-5 as
`[PARTIAL]` with `mid_dissolve_dip: not measured`, and the JSON output sets
`fully_measured` to false and lists it under `not_measured`. Under `--strict`
that is not a pass: the exit code is 3 and `passed` is false. Exit codes are 0
clean, 1 violation, 2 usage error, 3 a check was not measured. A caller that only
wants VA-6 from `--frames` can add `--allow-unmeasured` to get exit 0; the check
stays listed under `not_measured`. `--dissolve-mode` is kept as a reference label
(`modelled_dip_pct` in the metrics) and never decides pass or fail.

## Interactive workbenches

Four live browser companions on [caskeycoding.com/lab](https://caskeycoding.com/lab)
explore the failure modes behind these scripts with no local setup:

- [Point Pins vs. Hyperproperties](https://caskeycoding.com/lab/hyperproperties):
  relational contracts, monotonicity cliffs, and mutant kill rate (`scripts/hypercheck.py`)
- [Symptom vs. Actual Cause](https://caskeycoding.com/lab/causal-bisect):
  counterfactual DAG bisection and exact Shapley fault attribution (`scripts/causal_bisect.py`)
- [Trip the Guard](https://caskeycoding.com/lab/trip-the-guard):
  planted defects against green checks that stop catching regressions (`scripts/verdict_axioms.py`)
- [Perceptual & Motion Gates](https://caskeycoding.com/lab/visual-axioms):
  deterministic layout, contrast, dissolve, registration, and dead-CSS-token axioms (`scripts/visual_axioms.py`, `VA-1..VA-7`)

## Install the skills

Copy or symlink `SKILL.md` into a skills dir Claude Code reads (e.g.
`~/.claude/skills/backlog/SKILL.md` for user-level, or
`.claude/skills/backlog/SKILL.md` in a project), keeping `SCHEMA.md` alongside
it. Copy `drain/SKILL.md` to `.claude/skills/drain/SKILL.md` the same way.
Then `/backlog` and `/drain` are available in that scope. In a Git Bash
shell on Windows, run `/drain` through `claude -p` with `MSYS_NO_PATHCONV=1`
set, or the shell rewrites the slash command as a path.
