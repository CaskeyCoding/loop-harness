#!/usr/bin/env python3
"""verdict_axioms.py - detect newly introduced escape hatches and net test-assertion drops in a git diff.

Surfaces unchecked assumptions (skips, linter/type suppressions, vacuous
assertions, allowlist additions, git/PR guard bypass flags, and deleted test
assertions) introduced by a change so reviewers and loops can inspect them
before opening or merging a PR.

Stdlib-only. Advisory by default (exit 0); pass ``--strict`` to fail (exit 1)
on unannotated escape hatches or unjustified net test-assertion drops.
"""
from __future__ import annotations

import argparse
import fnmatch
import json
import re
import subprocess
import sys
from dataclasses import asdict, dataclass
from pathlib import Path

SCHEMA_VERSION = "verdict-axioms.v1"

DEFAULT_EXCLUDES: tuple[str, ...] = (
    "test_verdict_axioms.py",
    "*/test_verdict_axioms.py",
    "**/test_verdict_axioms.py",
)

PYTHON_EXTS = frozenset({".py", ".pyi"})
JS_TS_EXTS = frozenset({".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".mts", ".cts"})
TEST_CODE_EXTS = PYTHON_EXTS | JS_TS_EXTS
GUARD_BYPASS_EXTS = (
    PYTHON_EXTS
    | JS_TS_EXTS
    | frozenset({
        ".sh", ".bash", ".zsh", ".ps1", ".psm1", ".bat", ".cmd",
        ".yml", ".yaml", ".json", ".toml", ".ini", ".cfg",
    })
)
GUARD_BYPASS_BASENAMES = frozenset({
    "makefile", "justfile", "dockerfile",
    "pre-commit", "pre-push", "commit-msg", "post-merge",
})

# Inline opt-out requiring an explicit non-empty reason:
#   # axiom-ok: <reason>
#   // axiom-ok: <reason>
_JUSTIFICATION_RE = re.compile(r"\baxiom-ok:\s*(.+?)\s*$", re.IGNORECASE)

_DIFF_HEADER_RE = re.compile(r"^diff --git a/(.*) b/(.*)$")
_HUNK_HEADER_RE = re.compile(r"^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@")

_PY_RULES: tuple[tuple[str, str, re.Pattern[str]], ...] = (
    ("python", "pytest_skip", re.compile(r"\bpytest\.mark\.skip\b|\bpytest\.skip\s*\(")),
    ("python", "pytest_skipif", re.compile(r"\bpytest\.mark\.skipif\b")),
    ("python", "pytest_xfail", re.compile(r"\bpytest\.mark\.xfail\b")),
    ("python", "py_noqa", re.compile(r"#\s*no" r"qa\b", re.IGNORECASE)),
    ("python", "py_type_ignore", re.compile(r"#\s*type:\s*ig" r"nore\b", re.IGNORECASE)),
    ("python", "py_pragma_no_cover", re.compile(r"#\s*pragma:\s*no\s*co" r"ver\b", re.IGNORECASE)),
    (
        "python",
        "vacuous_assert",
        re.compile(
            r"^\s*assert\s+(?:"
            r"True\b"
            r"|not\s+False\b"
            r"|1\s*==\s*1\b"
            r"|0\s*==\s*0\b"
            r"|True\s*==\s*True\b"
            r"|\"\"\s*==\s*\"\""
            r"|''\s*==\s*''"
            r")"
        ),
    ),
)

_JS_TS_RULES: tuple[tuple[str, str, re.Pattern[str]], ...] = (
    ("js_ts", "ts_ignore", re.compile(r"@ts-ig" r"nore\b")),
    ("js_ts", "ts_expect_error", re.compile(r"@ts-expect-" r"error\b")),
    ("js_ts", "eslint_disable", re.compile(r"eslint-dis" r"able\b")),
    ("js_ts", "js_test_skip", re.compile(r"\b(?:test|it|describe)\.skip\s*\(")),
    ("js_ts", "js_xit", re.compile(r"\bxit\s*\(")),
)

_REPO_GUARD_RULES: tuple[tuple[str, str, re.Pattern[str]], ...] = (
    ("repo_guard", "git_no_verify", re.compile(r"(?:^|[\s'\"])--no-" r"verify(?=$|[\s'\",;])")),
    ("repo_guard", "gh_admin_bypass", re.compile(r"(?:^|[\s'\"])--ad" r"min(?=$|[\s'\",;])")),
)

_PY_ASSERTION_RE = re.compile(
    r"^\s*(?:assert\b|self\.assert[A-Z]\w*\s*\(|(?:with\s+)?pytest\.raises\s*\()"
)
_JS_ASSERTION_RE = re.compile(
    r"\bexpect\s*\(|\bassert(?:\.[A-Za-z_]\w*)?\s*\("
)


@dataclass(frozen=True)
class Finding:
    category: str
    rule: str
    file: str
    line: int
    text: str
    annotated: bool
    justification: str | None = None


@dataclass(frozen=True)
class AssertionFileDelta:
    file: str
    removed: int
    added: int
    net_delta: int


def _normalize_path(path: str) -> str:
    return path.replace("\\", "/").lstrip("./")


def is_excluded(path: str, excludes: tuple[str, ...]) -> bool:
    norm = _normalize_path(path)
    base = Path(norm).name
    for pat in excludes:
        p = pat.replace("\\", "/")
        if fnmatch.fnmatch(norm, p) or fnmatch.fnmatch(base, p):
            return True
    return False


def is_test_file(path: str) -> bool:
    norm = _normalize_path(path)
    p = Path(norm)
    ext = p.suffix.lower()
    if ext not in TEST_CODE_EXTS:
        return False
    name = p.name.lower()
    parts = [part.lower() for part in p.parts[:-1]]
    if any(part in {"tests", "test", "__tests__"} for part in parts):
        return True
    if name.startswith("test_") or name.startswith("test."):
        return True
    if name.endswith(("_test.py", "_tests.py")):
        return True
    if re.search(r"\.(?:test|spec)\.[cm]?[jt]sx?$", name):
        return True
    return False


def is_allowlist_file(path: str) -> bool:
    norm = _normalize_path(path)
    p = Path(norm)
    name = p.name.lower()
    if is_test_file(norm):
        return False
    if name == "allowlist" or name.endswith(".allowlist"):
        return True
    if re.match(r"^allowlist\.[a-z0-9]+$", name):
        return True
    if re.search(r"(?:^|[._-])allowlist(?:\.[a-z0-9]+)?$", name) and p.suffix.lower() not in TEST_CODE_EXTS:
        return True
    return False


def is_guard_bypass_surface(path: str) -> bool:
    norm = _normalize_path(path)
    p = Path(norm)
    if p.suffix.lower() in GUARD_BYPASS_EXTS:
        return True
    if p.name.lower() in GUARD_BYPASS_BASENAMES:
        return True
    parts = {part.lower() for part in p.parts[:-1]}
    if parts & {".githooks", ".husky", "hooks"}:
        return True
    return False


def _extract_justification(line: str, prev_added_line: str | None) -> str | None:
    match = _JUSTIFICATION_RE.search(line)
    if match:
        reason = match.group(1).strip()
        if reason:
            return reason
    if prev_added_line is not None:
        stripped = prev_added_line.strip()
        if stripped.startswith(("#", "//", "/*")):
            prev_match = _JUSTIFICATION_RE.search(stripped)
            if prev_match:
                reason = prev_match.group(1).strip()
                if reason:
                    return reason
    return None


def _is_assertion_line(path: str, line: str) -> bool:
    ext = Path(path).suffix.lower()
    if ext in PYTHON_EXTS:
        return bool(_PY_ASSERTION_RE.search(line))
    if ext in JS_TS_EXTS:
        stripped = line.lstrip()
        if stripped.startswith(("//", "/*", "*")):
            return False
        return bool(_JS_ASSERTION_RE.search(line))
    return False


def _is_meaningful_allowlist_entry(line: str) -> bool:
    stripped = line.strip()
    if not stripped:
        return False
    if stripped.startswith(("#", "//", ";")):
        return False
    if stripped in {"{", "}", "[", "]", "],", "},"}:
        return False
    return True


def analyze_diff_text(
    diff_text: str,
    *,
    strict: bool = False,
    excludes: tuple[str, ...] = DEFAULT_EXCLUDES,
    allow_assertion_drop: str | None = None,
    base_ref: str | None = None,
    head_ref: str | None = None,
    staged: bool = False,
) -> dict:
    """Parse a unified git diff and return a deterministic verdict-axioms receipt."""
    findings: list[Finding] = []
    assertion_counts: dict[str, list[int]] = {}
    removed_assertion_details: list[dict] = []
    excluded_files: set[str] = set()

    current_file: str | None = None
    current_excluded = False
    old_line = 0
    new_line = 0
    prev_added_line: str | None = None
    prev_added_num: int | None = None

    for raw in diff_text.splitlines():
        header_match = _DIFF_HEADER_RE.match(raw)
        if header_match:
            current_file = _normalize_path(header_match.group(2))
            current_excluded = is_excluded(current_file, excludes)
            if current_excluded:
                excluded_files.add(current_file)
            old_line = 0
            new_line = 0
            prev_added_line = None
            prev_added_num = None
            continue

        if raw.startswith("+++ "):
            target = raw[4:].strip()
            if target == "/dev/null":
                current_file = None
                current_excluded = True
            elif target.startswith("b/"):
                current_file = _normalize_path(target[2:])
                current_excluded = is_excluded(current_file, excludes)
                if current_excluded:
                    excluded_files.add(current_file)
            continue

        if raw.startswith("--- "):
            continue

        hunk_match = _HUNK_HEADER_RE.match(raw)
        if hunk_match:
            old_line = int(hunk_match.group(1))
            new_line = int(hunk_match.group(2))
            prev_added_line = None
            prev_added_num = None
            continue

        if current_file is None or current_excluded:
            if raw.startswith("+"):
                new_line += 1
            elif raw.startswith("-"):
                old_line += 1
            elif raw.startswith(" "):
                old_line += 1
                new_line += 1
            continue

        if raw.startswith("+"):
            line_text = raw[1:]
            line_no = new_line
            new_line += 1

            prev_for_just = prev_added_line if prev_added_num == line_no - 1 else None
            justification = _extract_justification(line_text, prev_for_just)
            annotated = justification is not None

            ext = Path(current_file).suffix.lower()
            if ext in PYTHON_EXTS:
                for category, rule, pattern in _PY_RULES:
                    if pattern.search(line_text):
                        findings.append(
                            Finding(
                                category=category,
                                rule=rule,
                                file=current_file,
                                line=line_no,
                                text=line_text.strip(),
                                annotated=annotated,
                                justification=justification,
                            )
                        )
            elif ext in JS_TS_EXTS:
                for category, rule, pattern in _JS_TS_RULES:
                    if pattern.search(line_text):
                        findings.append(
                            Finding(
                                category=category,
                                rule=rule,
                                file=current_file,
                                line=line_no,
                                text=line_text.strip(),
                                annotated=annotated,
                                justification=justification,
                            )
                        )

            if is_guard_bypass_surface(current_file):
                for category, rule, pattern in _REPO_GUARD_RULES:
                    if pattern.search(line_text):
                        findings.append(
                            Finding(
                                category=category,
                                rule=rule,
                                file=current_file,
                                line=line_no,
                                text=line_text.strip(),
                                annotated=annotated,
                                justification=justification,
                            )
                        )

            if is_allowlist_file(current_file) and _is_meaningful_allowlist_entry(line_text):
                findings.append(
                    Finding(
                        category="allowlist",
                        rule="allowlist_addition",
                        file=current_file,
                        line=line_no,
                        text=line_text.strip(),
                        annotated=annotated,
                        justification=justification,
                    )
                )

            if is_test_file(current_file) and _is_assertion_line(current_file, line_text):
                pair = assertion_counts.setdefault(current_file, [0, 0])
                pair[1] += 1

            prev_added_line = line_text
            prev_added_num = line_no

        elif raw.startswith("-"):
            line_text = raw[1:]
            line_no = old_line
            old_line += 1
            prev_added_line = None
            prev_added_num = None

            if is_test_file(current_file) and _is_assertion_line(current_file, line_text):
                pair = assertion_counts.setdefault(current_file, [0, 0])
                pair[0] += 1
                removed_assertion_details.append({
                    "file": current_file,
                    "line": line_no,
                    "text": line_text.strip(),
                })

        elif raw.startswith(" "):
            old_line += 1
            new_line += 1
            prev_added_line = None
            prev_added_num = None

    findings.sort(key=lambda f: (f.file, f.line, f.category, f.rule, f.text))
    removed_assertion_details.sort(key=lambda d: (d["file"], d["line"], d["text"]))

    assertion_files = [
        AssertionFileDelta(
            file=fname,
            removed=counts[0],
            added=counts[1],
            net_delta=counts[1] - counts[0],
        )
        for fname, counts in sorted(assertion_counts.items())
    ]

    total_escape_hatches = len(findings)
    annotated_count = sum(1 for f in findings if f.annotated)
    unannotated_count = total_escape_hatches - annotated_count
    removed_assertions = sum(a.removed for a in assertion_files)
    added_assertions = sum(a.added for a in assertion_files)
    net_assertion_delta = added_assertions - removed_assertions
    net_assertion_drop = max(0, removed_assertions - added_assertions)
    drop_justified = bool(allow_assertion_drop and allow_assertion_drop.strip())

    by_category: dict[str, int] = {}
    by_rule: dict[str, int] = {}
    for f in findings:
        by_category[f.category] = by_category.get(f.category, 0) + 1
        by_rule[f.rule] = by_rule.get(f.rule, 0) + 1

    strict_violation = (unannotated_count > 0) or (net_assertion_drop > 0 and not drop_justified)
    exit_code = 1 if (strict and strict_violation) else 0

    if strict and strict_violation:
        status = "blocked"
    elif total_escape_hatches > 0 or net_assertion_drop > 0:
        status = "axioms_detected"
    else:
        status = "clean"

    return {
        "schema": SCHEMA_VERSION,
        "mode": "strict" if strict else "advisory",
        "status": status,
        "exit_code": exit_code,
        "diff_ref": {
            "base": base_ref,
            "head": head_ref,
            "staged": bool(staged),
        },
        "summary": {
            "total_escape_hatches": total_escape_hatches,
            "unannotated_escape_hatches": unannotated_count,
            "annotated_escape_hatches": annotated_count,
            "removed_assertions": removed_assertions,
            "added_assertions": added_assertions,
            "net_assertion_delta": net_assertion_delta,
            "net_assertion_drop": net_assertion_drop,
            "assertion_drop_justified": drop_justified,
            "assertion_drop_justification": allow_assertion_drop.strip() if drop_justified else None,
            "by_category": dict(sorted(by_category.items())),
            "by_rule": dict(sorted(by_rule.items())),
        },
        "findings": [asdict(f) for f in findings],
        "assertion_files": [asdict(a) for a in assertion_files],
        "removed_assertion_details": removed_assertion_details,
        "excluded_files": sorted(excluded_files),
    }


def _git(args: list[str], cwd: Path) -> tuple[int, str, str]:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    return proc.returncode, proc.stdout or "", proc.stderr or ""


def resolve_default_base(repo: Path) -> str | None:
    for candidate in ("origin/master", "origin/main", "master", "main"):
        rc, _, _ = _git(["rev-parse", "--verify", "--quiet", candidate], repo)
        if rc == 0:
            return candidate
    return None


def read_git_diff(
    repo: Path,
    *,
    base_ref: str | None = None,
    head_ref: str | None = None,
    staged: bool = False,
) -> tuple[str, str | None, str | None]:
    """Read unified diff text from git and return (diff_text, resolved_base, resolved_head)."""
    if staged:
        rc, out, err = _git(["diff", "--cached", "--unified=0", "--no-color", "--no-ext-diff"], repo)
        if rc != 0:
            raise RuntimeError(f"git diff --cached failed (rc={rc}): {err.strip()}")
        return out, "HEAD", "INDEX"

    resolved_base = base_ref or resolve_default_base(repo)
    resolved_head = head_ref or "HEAD"
    if not resolved_base:
        raise RuntimeError("could not resolve default base ref (tried origin/master, origin/main, master, main)")

    rc, mb_out, _ = _git(["merge-base", resolved_base, resolved_head], repo)
    diff_spec = f"{mb_out.strip()}..{resolved_head}" if rc == 0 and mb_out.strip() else f"{resolved_base}..{resolved_head}"
    rc, out, err = _git(["diff", "--unified=0", "--no-color", "--no-ext-diff", diff_spec], repo)
    if rc != 0:
        raise RuntimeError(f"git diff {diff_spec} failed (rc={rc}): {err.strip()}")
    return out, resolved_base, resolved_head


def analyze_git_diff(
    repo: Path,
    *,
    base_ref: str | None = None,
    head_ref: str | None = None,
    staged: bool = False,
    strict: bool = False,
    excludes: tuple[str, ...] = DEFAULT_EXCLUDES,
    allow_assertion_drop: str | None = None,
) -> dict:
    diff_text, r_base, r_head = read_git_diff(repo, base_ref=base_ref, head_ref=head_ref, staged=staged)
    return analyze_diff_text(
        diff_text,
        strict=strict,
        excludes=excludes,
        allow_assertion_drop=allow_assertion_drop,
        base_ref=r_base,
        head_ref=r_head,
        staged=staged,
    )


def format_summary(receipt: dict) -> str:
    s = receipt["summary"]
    ref = receipt["diff_ref"]
    scope = "staged" if ref.get("staged") else f"{ref.get('base') or '?'}..{ref.get('head') or '?'}"
    lines = [
        f"verdict_axioms [{receipt['mode']}] status={receipt['status']} diff={scope}",
        (
            f"  escape_hatches={s['total_escape_hatches']} "
            f"(unannotated={s['unannotated_escape_hatches']}, annotated={s['annotated_escape_hatches']})  "
            f"test_assertions: +{s['added_assertions']} / -{s['removed_assertions']} "
            f"(net={s['net_assertion_delta']:+d})"
        ),
    ]
    if s["by_category"]:
        cats = ", ".join(f"{k}={v}" for k, v in s["by_category"].items())
        lines.append(f"  categories: {cats}")
    for finding in receipt["findings"][:25]:
        tag = f" [axiom-ok: {finding['justification']}]" if finding["annotated"] else ""
        lines.append(
            f"  - [{finding['category']}/{finding['rule']}] "
            f"{finding['file']}:{finding['line']}: {finding['text'][:120]}{tag}"
        )
    extra = len(receipt["findings"]) - 25
    if extra > 0:
        lines.append(f"  ... {extra} more finding(s)")
    if s["net_assertion_drop"] > 0:
        note = (
            f" (justified: {s['assertion_drop_justification']})"
            if s["assertion_drop_justified"]
            else " (unjustified net drop)"
        )
        lines.append(
            f"  - [test_assertions] net drop of {s['net_assertion_drop']} assertion(s){note}"
        )
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        description="Inspect a git diff for newly introduced escape hatches and net test-assertion drops."
    )
    ap.add_argument("--repo", type=Path, default=Path("."), help="git repository path (default: .)")
    ap.add_argument("--base", default=None, help="base git ref (default: origin/master or origin/main)")
    ap.add_argument("--head", default=None, help="head git ref (default: HEAD)")
    ap.add_argument("--staged", action="store_true", help="inspect staged index changes (git diff --cached)")
    ap.add_argument("--diff-file", type=Path, default=None, help="read unified diff from a file instead of git")
    ap.add_argument("--strict", action="store_true", help="exit 1 on unannotated escape hatches or unjustified net test-assertion drops")
    ap.add_argument("--allow-assertion-drop", default=None, metavar="REASON", help="explicit justification for a net test-assertion drop")
    ap.add_argument("--exclude", action="append", default=[], metavar="GLOB", help="exclude matching paths (repeatable)")
    ap.add_argument("--no-default-excludes", action="store_true", help="do not apply default self-test exclusions")
    ap.add_argument("--json-out", type=Path, default=None, help="write deterministic JSON receipt to this path")
    ap.add_argument("--json", action="store_true", dest="json_stdout", help="print JSON receipt to stdout instead of text summary")
    return ap


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    excludes = tuple(args.exclude) if args.no_default_excludes else (*DEFAULT_EXCLUDES, *args.exclude)

    try:
        if args.diff_file is not None:
            diff_text = args.diff_file.read_text(encoding="utf-8", errors="replace")
            receipt = analyze_diff_text(
                diff_text,
                strict=args.strict,
                excludes=excludes,
                allow_assertion_drop=args.allow_assertion_drop,
                base_ref=args.base,
                head_ref=args.head,
                staged=args.staged,
            )
        else:
            receipt = analyze_git_diff(
                args.repo,
                base_ref=args.base,
                head_ref=args.head,
                staged=args.staged,
                strict=args.strict,
                excludes=excludes,
                allow_assertion_drop=args.allow_assertion_drop,
            )
    except (OSError, RuntimeError) as exc:
        print(f"verdict_axioms ERROR: {exc}", file=sys.stderr)
        return 2

    payload = json.dumps(receipt, indent=2, sort_keys=True) + "\n"
    if args.json_out is not None:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(payload, encoding="utf-8")

    if args.json_stdout:
        sys.stdout.write(payload)
    else:
        print(format_summary(receipt))

    return int(receipt["exit_code"])


if __name__ == "__main__":
    raise SystemExit(main())
