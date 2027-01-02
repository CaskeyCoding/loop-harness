# Changelog

Repository releases and schema versions are separate. The schema has been 1.1.1
since 2026-10-10; releases after that do not change it. Generated `BACKLOG.md`
files pin the schema version, not the repository release. Schema changes follow
semver.

## 1.4.3, 2027-01-02

- Release workflow `.github/workflows/publish-pypi.yml` builds the source distribution and wheel on Python 3.12, checks that the Git tag matches `loop_harness.__version__`, runs the test suite, verifies built archives against forbidden file leaks, and publishes to PyPI through OIDC Trusted Publishing.
- `MANIFEST.in` keeps `tests/` and `.github/` out of the source distribution while retaining `LICENSE`, `README.md`, `pyproject.toml`, `loop_harness/` and `scripts/`.

## 1.4.2, 2027-01-01

`verdict-axioms --strict` reported clean when a whole test file was deleted. This release fixes that and related cases. A branch that passed 1.4.1 can fail 1.4.2. The audit is a heuristic: the README lists what is flagged, what is still missed and the known false alarms.

- Lost tests are flagged, with the file and the test names: a test file deleted, emptied, or moved to where a runner does not look by default; and a test deleted, renamed without its `test` prefix, or moved to a file that is not collected. Plain renames, moves and file splits stay clean while the tests are still collected. Some correct refactors are flagged, such as merging two tests; the README lists them.
- New Python findings: `hollow_test`, a test with an empty body or a top-level `return` before its first assertion; and `uncollected_class`, tests whose class is no longer collected. Both compare the two versions of the file, so they need git and do not run with `--diff-file`.
- More skip markers: the unittest decorators, `self.skipTest()`, `raise SkipTest`, `pytest.xfail()`, `pytest.importorskip()`, `mark.skip` without the `pytest.` prefix, `xtest`, `xdescribe`, `.skip.each` and `.concurrent.skip`.
- `vacuous_assert` reads the assertion as Python instead of matching text. It covers literals, compared literals, identical sides, `x or True`, non-empty tuples and the unittest methods, plus `expect(true).toBe(true)` and similar. `assert True == x` is no longer flagged. Assertions above 2,000 characters or 20 lines, or nested too deep to parse, are matched with the 1.4.1 pattern.
- Git settings and attributes no longer hide files: `diff.noprefix`, `diff.mnemonicPrefix`, `diff.relative`, `textconv`, and `-diff` or `binary` in `.gitattributes`. A test file shown only as binary is flagged.
- The diff parser counts hunk lines, so file content cannot be mistaken for a header. It reads diffs without prefixes, UTF-16 files, form feeds, and unusual file names. `--diff-file` exits 2 on input it cannot read in full; before, such input was reported clean.
- Paths that start with a dot keep it, so guard bypasses in `.husky/` are seen.
- The net assertion count includes `with self.assertRaises`, `pytest.warns` and `assert_` methods such as `mock.assert_called_once_with()`. A net drop names the files.
- Cypress `.cy.ts` and `.cy.js` files count as test files.
- `--allow-assertion-drop` also accepts lost tests. The JSON receipt gains `lost_tests`; no field was removed.

## 1.4.1, 2027-01-01

- `hypercheck --benchmark` works on Python 3.12 and later. One seeded mutant relied on `sum()` rounding floats in order; Python 3.12 made `sum()` compensate for that, so the mutant survived and the benchmark raised `AdequacyError`. The mutant now adds left to right itself. The test and its thresholds are unchanged.
- `loop-harness --version` and the package metadata report the release version. Release 1.4.0 reported 1.2.0. The version now has one source, `loop_harness/__init__.py`.
- CI runs the unit tests on Python 3.11 and 3.14 for every pull request and push to `master`.
- README opens with the problem, a captured run, one install command and one first run. Claims that could not be checked were removed, and the README states that `ci-slice` can miss a test whose import is built at run time.
- `SKILL.md` and `ci_slice.py` no longer call the slice sound. Slicing behavior is unchanged.
- `cache-axioms` CA-4 no longer recognizes one project-specific recall heading and its two block kinds. Use `# Live Recall`, `# Recall Digest`, `live_recall` or `recall_digest` instead.
- CI actions are pinned to full commit SHAs.
- Package description, keywords and links match the README.

## 1.4.0, 2026-12-30

- The package installs with `uvx`, `uv tool` or `pip` and has no runtime dependencies. New console commands: `loop-harness`, `pareto-evolve` and `cache-axioms`. `python scripts/<name>.py` still works.

## 1.3.0, 2026-12-30

- Nine standard-library scripts: `verdict_axioms`, `hypercheck`, `patch_commute`, `causal_bisect`, `visual_axioms` (VA-1 to VA-7), `temporal_axioms` (TA-1 to TA-5), `ci_slice` (CS-1 to CS-3), `cache_axioms` (CA-1 to CA-4) and `pareto_evolve` (PE-1 to PE-4).
- `visual_axioms` measures the VA-5 dissolve dip from a captured mid frame. Without one, `--strict` exits 3.
- `AGENTS.md` task router and the rules against passing a gate by weakening it.

## 1.2.0, 2026-10-10

- New `drain` skill (`drain/SKILL.md`): one iteration of the loop as a skill. Reads the file, runs the freshness check, picks by the protocol, works the item in its own repo, verifies, sets `in_review` (or `review`), and stops with a four-part closing message. Investigate items append draft children instead of code. Blocks with one question and two answers rather than guessing. Proven on a four-repo scratch project: a build item drained and set to review; a run with nothing eligible said so and stopped; the next item drained after the human merged the first.
- README Quickstart gains the watched one-item step (`/drain`) before the self-paced loop (`/loop /drain`).

## 1.1.1, 2026-10-10

Additive. Lines up the schema with the Lesson 6 template so a reader can grow from the five-item file into this repo without renaming anything.

- `doing` and `review` accepted as aliases of `in_progress` and `in_review`.
- Optional `spec` field: the path of the spec an item serves.
- Repo homepage now points at Lesson 6.

## 1.1.0, 2026-10-06

Additive; every 1.0.0 file is still valid.

- `tier` field on items: `judge` | `build` | `mechanical`, default `build`. The expensive model judges, the cheap one types, and the choice is written on the item once.
- Investigate items: an item whose acceptance is to produce child items with checkable acceptance, appended as `draft` for a human to promote. The queue decomposes itself.
- Freshness check in step 1 of the loop protocol: search the default branch history for the item id before starting it; close it if the work already merged. Added after a loop picked three already-shipped items in a row because the file said `ready`.
- `done` means merged, including the backlog PR for an investigate item; its children remain `draft` until human promotion. The loop changes status only on the item it holds, except confirmed-merge reconciliation.
- Reconcile merged PRs before selecting an item, and stop when no eligible item remains, including queues waiting on drafts or unmet dependencies.
- No em dashes anywhere in the repo (house style).
- README points newcomers at Lesson 6 of the team-of-one series and explains the status, size, and heading changes needed to adopt the full schema.

## 1.0.0, 2026-06-09

Initial extraction from the CaskeyCoding backlog run (17 items, 19 merged PRs
across 5 repos). Establishes:

- Item schema: `repo`, `status`, `depends_on`, `size`, `human_gate`, `acceptance`, `pr`, `notes`.
- Six-step loop protocol with verify-before-merge and human-gate skipping.
- The **project profile** block: discovered-once context (checks, default branch, known failures, merge authorization, hard rules, spec source).
- The `backlog` skill: `init` (survey → generate) and `rescan`/`update`.
