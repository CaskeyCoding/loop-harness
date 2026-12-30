# AGENTS.md

Single-source routing table for agents working in `loop-harness`. Read only the
file(s) mapped to your task.

## File & task router

| Extension / path | Task | Read first |
|---|---|---|
| `SCHEMA.md`, `templates/BACKLOG.template.md` | Edit item schema, loop protocol, or backlog template | `SCHEMA.md`, `CHANGELOG.md` |
| `SKILL.md` | Edit the `backlog` init/rescan skill | `SKILL.md`, `SCHEMA.md` |
| `drain/SKILL.md` | Edit the one-item `drain` skill | `drain/SKILL.md`, `SCHEMA.md` |
| `scripts/*.py` | Edit stdlib-only repo utilities (`verdict_axioms.py`, `hypercheck.py`, `patch_commute.py`, `causal_bisect.py`, `visual_axioms.py` VA-1..VA-7, `temporal_axioms.py` TA-1..TA-5, `ci_slice.py` CS-1..CS-3, `cache_axioms.py` CA-1..CA-4, `pareto_evolve.py` PE-1..PE-4) | `scripts/verdict_axioms.py`, `scripts/hypercheck.py`, `scripts/patch_commute.py`, `scripts/causal_bisect.py`, `scripts/visual_axioms.py`, `scripts/temporal_axioms.py`, `scripts/ci_slice.py`, `scripts/cache_axioms.py`, `scripts/pareto_evolve.py` |
| `tests/test_*.py` | Add or run unit tests (`python -m pytest -q tests` or `python -m unittest discover -s tests`) | `tests/test_verdict_axioms.py`, `tests/test_visual_axioms.py`, `tests/test_temporal_axioms.py`, `tests/test_ci_slice.py`, `tests/test_cache_axioms.py`, `tests/test_pareto_evolve.py` |
| `README.md`, `CHANGELOG.md` | Update docs, interactive lab links (including `https://caskeycoding.com/lab/visual-axioms`), or release notes | `README.md`, `CHANGELOG.md` |

## Hard rules

- **Anti-shortcut contract:** Never pass a gate by weakening a test/contract,
  adding skip/ignore markers, or adding allowlist entries without explicit
  approval; inspect `verdict_axioms` output before PR.
- **No external runtime dependencies:** Scripts under `scripts/` must remain
  Python standard library only.
- **House style:** No em dashes anywhere in the repository. Keep public docs
  free of private repository names, secrets, or local machine paths.

## Token budget

- Load only the files listed in the router for the task in front of you.
- Prefer targeted reads and diff-scoped checks (`python scripts/verdict_axioms.py`)
  over dumping entire trees or raw command logs into context.
- Keep commits, PR descriptions, and closing messages concise and evidence-backed.
