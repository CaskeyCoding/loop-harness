#!/usr/bin/env python3
"""verdict_axioms.py - detect newly introduced escape hatches and net test-assertion drops in a git diff.

Surfaces unchecked assumptions (skips, linter/type suppressions, vacuous
assertions, allowlist additions, git/PR guard bypass flags, deleted test
assertions, and tests that no longer run) introduced by a change so reviewers and
loops can inspect them before opening or merging a PR.

Stdlib-only. Advisory by default (exit 0); pass ``--strict`` to fail (exit 1)
on unannotated escape hatches, lost tests, or unjustified net test-assertion drops.
"""
from __future__ import annotations

import argparse
import ast
import bisect
import difflib
import fnmatch
import json
import operator
import re
import subprocess
import sys
import warnings
from collections import Counter
from dataclasses import asdict, dataclass, field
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

_HUNK_HEADER_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")

_PY_RULES: tuple[tuple[str, str, re.Pattern[str]], ...] = (
    ("python", "pytest_skip", re.compile(r"\bpytest\.mark\.skip\b|\bpytest\.skip\s*\(")),
    ("python", "pytest_skipif", re.compile(r"\bpytest\.mark\.skipif\b")),
    ("python", "pytest_xfail", re.compile(r"\bpytest\.mark\.xfail\b")),
    ("python", "py_noqa", re.compile(r"#\s*no" r"qa\b", re.IGNORECASE)),
    ("python", "py_type_ignore", re.compile(r"#\s*type:\s*ig" r"nore\b", re.IGNORECASE)),
    ("python", "py_pragma_no_cover", re.compile(r"#\s*pragma:\s*no\s*co" r"ver\b", re.IGNORECASE)),
    ("python", "unittest_skip", re.compile(r"^\s*@(?:unittest\.)?(?:skip(?:If|Unless)?|expectedFailure)\b")),
    ("python", "mark_skip", re.compile(r"(?<!pytest\.)\bmark\.(?:skip|skipif|xfail)\b")),
    (
        "python",
        "skip_call",
        re.compile(
            r"\.skipTest\s*\(|\braise\s+(?:\w+\.)*SkipTest\b|\bpytest\.xfail\s*\(|\bimportorskip\s*\("
        ),
    ),
)

# The release 1.4.1 pattern. Used only when an added assertion does not parse or is too long to parse.
_PY_VACUOUS_RE = re.compile(
    r"^\s*assert\s+(?:True\b|not\s+False\b|1\s*==\s*1\b|0\s*==\s*0\b|\"\"\s*==\s*\"\"|''\s*==\s*'')"
)

_JS_TS_RULES: tuple[tuple[str, str, re.Pattern[str]], ...] = (
    ("js_ts", "ts_ignore", re.compile(r"@ts-ig" r"nore\b")),
    ("js_ts", "ts_expect_error", re.compile(r"@ts-expect-" r"error\b")),
    ("js_ts", "eslint_disable", re.compile(r"eslint-dis" r"able\b")),
    ("js_ts", "js_test_skip", re.compile(r"\b(?:test|it|describe)(?:\.concurrent)?\.skip(?:\.each)?\s*[(`]")),
    ("js_ts", "js_xit", re.compile(r"\bxit(?:\.each)?\s*[(`]")),
    ("js_ts", "js_xtest", re.compile(r"\bx(?:test|describe)(?:\.each)?\s*[(`]")),
    (
        "js_ts",
        "vacuous_assert",
        re.compile(
            r"\bexpect\(\s*true\s*\)\.(?:toBe|toEqual|toStrictEqual)\(\s*true\s*\)"
            r"|\bexpect\(\s*true\s*\)\.toBeTruthy\("
            r"|\bassert(?:\.ok)?\(\s*true\s*[,)]"
        ),
    ),
)

_REPO_GUARD_RULES: tuple[tuple[str, str, re.Pattern[str]], ...] = (
    ("repo_guard", "git_no_verify", re.compile(r"(?:^|[\s'\"])--no-" r"verify(?=$|[\s'\",;])")),
    ("repo_guard", "gh_admin_bypass", re.compile(r"(?:^|[\s'\"])--ad" r"min(?=$|[\s'\",;])")),
)

_PY_ASSERTION_RE = re.compile(
    r"^\s*(?:assert\b|(?:with\s+)?(?:self\.assert[A-Z]\w*|pytest\.(?:raises|warns))\s*\("
    r"|[^\s#=]+\.assert_\w+\s*\()"
)
_JS_ASSERTION_RE = re.compile(
    r"\bexpect\s*\(|\bassert(?:\.[A-Za-z_]\w*)?\s*\("
)

_PY_TEST_DEF_RE = re.compile(r"^\s*(?:async\s+)?def\s+(test\w*)\s*\(")
_JS_TEST_DEF_RE = re.compile(
    r"^\s*x?(?:test|it)(?:\.\w+)*(?:\([^()]*\)|`[^`]*`)?\s*\(\s*(['\"`])(.+?)\1"
)
# Directories pytest does not enter by default (norecursedirs), besides dot-directories.
_UNCOLLECTED_DIRS = frozenset({"_darcs", "build", "cvs", "dist", "node_modules", "venv"})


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


@dataclass(frozen=True)
class LostTests:
    """Tests that ran before the change and do not run after it."""

    file: str
    change: str  # "deleted", "moved", "edited" or "hidden" (a binary diff)
    moved_to: str | None
    tests_lost: int | None  # None when the diff does not carry the file's content
    assertions_lost: int | None
    tests: list[str]


@dataclass
class _TestFileDelta:
    removed: Counter[str] = field(default_factory=Counter)
    added: Counter[str] = field(default_factory=Counter)
    deleted: bool = False


class DiffFormatError(RuntimeError):
    """The text is not a git diff this parser can read in full."""


@dataclass
class DiffFile:
    """One file section of a git diff."""

    old: str
    new: str
    renamed: bool = False
    deleted: bool = False
    binary: bool = False
    lines: list[tuple[str, int, str]] = field(default_factory=list)  # ("+" or "-", line number, text)


_C_ESCAPES = {"a": 7, "b": 8, "t": 9, "n": 10, "v": 11, "f": 12, "r": 13, '"': 34, "\\": 92}


def _unquote(path: str) -> str:
    """Undo git's C-style quoting of unusual file names."""
    if not (len(path) > 1 and path[0] == path[-1] == '"'):
        return path
    out = bytearray()
    for code, char in re.findall(r"\\([0-7]{3}|[abtnvfr\"\\])|(.)", path[1:-1], re.DOTALL):
        if char:
            out += char.encode("utf-8")
        else:  # an octal escape is one UTF-8 byte
            out.append(int(code, 8) & 255 if code[0].isdigit() else _C_ESCAPES[code])
    return out.decode("utf-8", errors="replace")


def _split_header(rest: str) -> tuple[str, str] | None:
    """Split "a/P b/P", "P P" or another one-letter prefix pair. None if the sides differ.

    Both sides name the same path unless the file was renamed, so the split is in
    the middle. That holds for paths that contain spaces or " b/".
    """
    half, odd = divmod(len(rest), 2)
    if not odd or rest[half] != " ":
        return None
    left, right = _unquote(rest[:half]), _unquote(rest[half + 1:])
    if left == right:
        return left, right
    if left[1:2] == right[1:2] == "/" and left[2:] == right[2:]:
        return left[2:], right[2:]
    return None


def parse_diff(diff_text: str) -> list[DiffFile]:
    """Parse a git diff by its hunk line counts. Raise DiffFormatError rather than skip text."""
    files: list[DiffFile] = []
    current: DiffFile | None = None
    named = True  # the current section's paths are known
    header = ""
    old_left = new_left = old_line = new_line = 0
    after_hunk = False

    def check_named() -> None:
        if not named:
            raise DiffFormatError(f"cannot read the file names in {header!r}; use git's default a/ and b/ prefixes")

    # Split on line feeds only: a form feed or similar inside a line is content.
    for raw in diff_text.replace("\r\n", "\n").split("\n"):
        if current is not None and (old_left or new_left):
            # Without its NUL bytes and byte order mark, a line of a UTF-16 file is readable.
            sign, text = raw[:1], raw[1:].replace("\0", "").removeprefix("\ufffd\ufffd")
            if sign == "+" and new_left:
                current.lines.append(("+", new_line, text))
                new_line += 1
                new_left -= 1
            elif sign == "-" and old_left:
                current.lines.append(("-", old_line, text))
                old_line += 1
                old_left -= 1
            elif sign in (" ", "") and old_left and new_left:
                old_line += 1
                new_line += 1
                old_left -= 1
                new_left -= 1
            elif sign != "\\":  # "\\ No newline at end of file"
                raise DiffFormatError(f"a hunk in {current.new} is cut short or has the wrong line count")
            after_hunk = True
            continue

        if raw.startswith("diff --git "):
            check_named()
            header, after_hunk = raw, False
            paths = _split_header(raw[len("diff --git "):])
            named = paths is not None
            current = DiffFile(*(paths or ("", "")))
            files.append(current)
        elif raw.startswith(("diff --cc ", "diff --combined ")):
            raise DiffFormatError("this is a merge diff; compare the merge with one parent instead")
        elif current is None:
            continue  # text before the first file, such as a commit message
        elif match := _HUNK_HEADER_RE.match(raw):
            check_named()
            old_line, new_line = int(match.group(1)), int(match.group(3))
            old_left = int(match.group(2) or 1)
            new_left = int(match.group(4) or 1)
            after_hunk = True
        elif after_hunk:
            if raw.startswith(("+", "-")) and raw.rstrip() != "--":
                raise DiffFormatError(f"a hunk in {current.new} has more lines than it declares")
            after_hunk = raw.startswith("\\")
        elif raw.startswith(("rename from ", "copy from ")):
            current.old = _unquote(raw.split(" from ", 1)[1])
        elif raw.startswith(("rename to ", "copy to ")):
            current.new = _unquote(raw.split(" to ", 1)[1])
            current.renamed = raw.startswith("rename")
            named = True
        elif raw.startswith("deleted file mode "):
            current.deleted = True
        elif raw.startswith("--- a/") and not named:
            current.old = raw[len("--- a/"):].rstrip("\t")
        elif raw.startswith("+++ b/") and not named and current.old:
            current.new = raw[len("+++ b/"):].rstrip("\t")
            named = True
        elif raw == "+++ /dev/null":
            current.deleted = True
        elif (raw.startswith("Binary files ") and raw.endswith(" differ")) or raw == "GIT binary patch":
            current.binary = True
    if old_left or new_left:
        raise DiffFormatError(f"the diff ends inside a hunk of {files[-1].new}")
    check_named()
    if not files and diff_text.strip() and not diff_text.startswith("Submodule "):
        raise DiffFormatError("no 'diff --git' header found; save the output of git diff")
    for item in files:
        item.old, item.new = _normalize_path(item.old), _normalize_path(item.new)
    return files


_COMPARE = {
    ast.Eq: operator.eq, ast.NotEq: operator.ne, ast.Lt: operator.lt, ast.LtE: operator.le,
    ast.Gt: operator.gt, ast.GtE: operator.ge,
    ast.In: lambda a, b: a in b, ast.NotIn: lambda a, b: a not in b,
}
# Longer assertions are not parsed: a deep expression can exhaust the parser or the stack.
_MAX_PARSED_CHARS = 2000


def _literal(node: ast.expr) -> tuple[object] | None:
    """Return (value,) for an expression made only of literals, else None."""
    if isinstance(node, ast.Constant):
        return (node.value,)
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)):
        inner = _literal(node.operand)
        if inner is None or not isinstance(inner[0], (int, float, complex)):
            return None
        return (-inner[0] if isinstance(node.op, ast.USub) else +inner[0],)
    if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
        items = [_literal(e) for e in node.elts]
        if None in items or (isinstance(node, ast.Set) and not all(isinstance(e, ast.Constant) for e in node.elts)):
            return None  # a set of anything but constants may not be hashable
        kind = {ast.Tuple: tuple, ast.List: list, ast.Set: set}[type(node)]
        return (kind(i[0] for i in items),)
    if isinstance(node, ast.Dict):
        pairs = [(_literal(k) if isinstance(k, ast.Constant) else None, _literal(v)) for k, v in zip(node.keys, node.values)]
        return None if any(None in p for p in pairs) else ({k[0]: v[0] for k, v in pairs},)
    return None


def _constant_truth(node: ast.expr) -> bool | None:
    """Return the truth value an expression always has, or None when it can vary."""
    if isinstance(node, (ast.Constant, ast.UnaryOp)) and (literal := _literal(node)):
        return bool(literal[0])
    if isinstance(node, ast.Dict):  # a None key is a ** expansion, which may be empty
        return True if any(node.keys) else None if node.keys else False
    if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
        if not node.elts:
            return False
        return True if any(not isinstance(e, ast.Starred) for e in node.elts) else None
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
        inner = _constant_truth(node.operand)
        return None if inner is None else not inner
    if isinstance(node, ast.BoolOp):
        values = [_constant_truth(v) for v in node.values]
        decisive = isinstance(node.op, ast.Or)  # one True settles "or", one False settles "and"
        if decisive in values:
            return decisive
        return None if None in values else not decisive
    if isinstance(node, ast.Compare):
        sides = [node.left, *node.comparators]
        links = [_compare_truth(a, op, b) for a, op, b in zip(sides, node.ops, sides[1:])]
        return False if False in links else None if None in links else True
    return None


def _compare_truth(left: ast.expr, op: ast.cmpop, right: ast.expr) -> bool | None:
    a, b = _literal(left), _literal(right)
    if a and b:
        if isinstance(op, (ast.Is, ast.IsNot)):
            same = type(a[0]) is type(b[0]) and a[0] == b[0]
            if same and not (isinstance(left, ast.Constant) and isinstance(right, ast.Constant)):
                return None  # [1] is [1] is false, and equal tuples may be one object or two
            return same == isinstance(op, ast.Is)
        try:
            return bool(_COMPARE[type(op)](a[0], b[0]))
        except TypeError:
            return None
    if isinstance(op, (ast.Eq, ast.Is, ast.LtE, ast.GtE)) and ast.dump(left) == ast.dump(right):
        # f() == f() can be a real check that f is stable.
        calls = (ast.Call, ast.Await, ast.NamedExpr, ast.Yield, ast.YieldFrom)
        return None if any(isinstance(n, calls) for n in ast.walk(left)) else True
    return None


def _is_always_true_assertion(node: ast.AST) -> bool:
    if isinstance(node, ast.Assert):
        return _constant_truth(node.test) is True
    if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.args):
        return False
    name, args = node.func.attr, node.args
    if name == "assertTrue":
        return _constant_truth(args[0]) is True
    if name == "assertFalse":
        return _constant_truth(args[0]) is False
    if name in ("assertIsNone", "assertIsNotNone"):
        literal = _literal(args[0])
        return literal is not None and (literal[0] is None) == (name == "assertIsNone")
    if name in ("assertEqual", "assertIs") and len(args) > 1:
        return _compare_truth(args[0], ast.Eq(), args[1]) is True
    return False


def _parse_quietly(source: str) -> ast.Module | None:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        try:
            return ast.parse(source)
        except (SyntaxError, ValueError, RecursionError, MemoryError):  # the last two: nested too deep
            return None


def _starts_always_true_assertion(lines: list[str]) -> bool:
    """True when an assertion that cannot fail starts on the first of these added lines."""
    source = ""
    for line in [lines[0].lstrip(), *lines[1:]]:
        source += line + "\n"
        if len(source) > _MAX_PARSED_CHARS:
            break
        tree = _parse_quietly(source)
        if tree is not None:
            try:
                return any(_is_always_true_assertion(n) for n in ast.walk(tree) if getattr(n, "lineno", 0) == 1)
            except RecursionError:
                break
    return bool(_PY_VACUOUS_RE.match(lines[0]))


def _normalize_path(path: str) -> str:
    return path.replace("\\", "/").removeprefix("./")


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
    if re.search(r"\.(?:test|spec|cy)\.[cm]?[jt]sx?$", name):
        return True
    return False


def is_collected_test_file(path: str) -> bool:
    """True when a runner finds tests in this file by its default naming rules.

    Narrower than is_test_file: a helper inside tests/ is test code, but pytest
    and unittest do not collect it. Project settings such as testpaths are not read.
    """
    if not is_test_file(path):
        return False
    p = Path(_normalize_path(path))
    name = p.name.lower()
    dirs = [part.lower() for part in p.parts[:-1]]
    if any(part.startswith(".") or part in _UNCOLLECTED_DIRS for part in dirs):
        return False
    if p.suffix.lower() in PYTHON_EXTS:
        return p.suffix.lower() == ".py" and (name.startswith("test") or name.endswith(("_test.py", "_tests.py")))
    return bool(re.search(r"\.(?:test|spec|cy)\.[cm]?[jt]sx?$", name)) or bool({"test", "__tests__"} & set(dirs))


def _test_name(path: str, line: str) -> str | None:
    if Path(path).suffix.lower() in PYTHON_EXTS:
        match = _PY_TEST_DEF_RE.match(line)
        return match.group(1) if match else None
    match = _JS_TEST_DEF_RE.match(line)
    return match.group(2) if match else None


def _moved_out(files: list[DiffFile]) -> dict[str, str]:
    """Return {old path: new path} for test files renamed to where no runner looks by default."""
    return {
        f.old: f.new for f in files
        if f.renamed and is_collected_test_file(f.old) and not is_collected_test_file(f.new)
    }


def _without_renamed(removed: list[str], added: list[str]) -> list[str]:
    """Drop one removed name for each new name in the same file, closest spelling first."""
    if len(added) >= len(removed):
        return []
    left = sorted(removed)
    compare_all = len(left) * len(added) <= 2500  # beyond that, compare only neighbors in sorted order
    for name in sorted(added):
        at = bisect.bisect(left, name)
        near = left if compare_all else left[max(0, at - 1): at + 1]
        left.remove(max(near, key=lambda old: difflib.SequenceMatcher(None, old, name).ratio()))
    return left


def _find_lost_tests(
    deltas: dict[str, _TestFileDelta],
    assertion_counts: dict[str, list[int]],
    moved_out: dict[str, str],
    hidden: dict[str, str],
    net_assertion_drop: int,
) -> list[LostTests]:
    """Match removed tests against added ones and return what is left, per file.

    A removed test is not lost when a test of the same name is added in any
    collected file (a move), or when its own file gains a new name (a rename).
    """
    available: Counter[str] = Counter()
    for delta in deltas.values():
        available.update(delta.added)

    unmatched: dict[str, Counter[str]] = {}
    for fname, delta in sorted(deltas.items()):
        # Names removed and added in the same file are settled there first.
        same = delta.removed & delta.added
        available -= same
        unmatched[fname] = delta.removed - same

    lost: list[LostTests] = []
    for fname, names in sorted(unmatched.items()):
        moved = names & available
        available -= moved
        gained = (deltas[fname].added - deltas[fname].removed) & available
        tests = _without_renamed(list((names - moved).elements()), list(gained.elements()))
        removed, added = assertion_counts.get(fname, [0, 0])
        assertions = max(0, removed - added)
        deleted = deltas[fname].deleted
        if not tests and not (deleted and not deltas[fname].removed and assertions and net_assertion_drop):
            continue
        lost.append(
            LostTests(
                file=fname,
                change="moved" if fname in moved_out else "deleted" if deleted else "edited",
                moved_to=moved_out.get(fname),
                tests_lost=len(tests),
                assertions_lost=assertions,
                tests=tests,
            )
        )

    for old, new in sorted(moved_out.items()):
        if old not in deltas:
            lost.append(LostTests(old, "moved", new, None, None, []))
    lost.extend(LostTests(fname, change, None, None, None, []) for fname, change in sorted(hidden.items()))
    return lost


def _contains_assertion(node: ast.AST) -> bool:
    for child in ast.walk(node):
        if isinstance(child, ast.Assert):
            return True
        if isinstance(child, ast.Call):
            name = getattr(child.func, "attr", getattr(child.func, "id", ""))
            if name.startswith("assert") or name in ("raises", "warns", "fail"):
                return True
    return False


def _is_hollow(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    """True when the body is empty, or returns before its first assertion."""
    body = [
        stmt for stmt in fn.body
        if not isinstance(stmt, ast.Pass)
        and not (isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant))  # docstring or ...
    ]
    for index, stmt in enumerate(body):
        if isinstance(stmt, ast.Return):
            if index + 1 < len(body):
                return True  # the rest never runs
            # A last "return" is hollow only when nothing ran: "return check(4)" still checks.
            return index == 0 and not any(isinstance(n, (ast.Call, ast.Await)) for n in ast.walk(stmt))
        if _contains_assertion(stmt):
            return False
    return not body


def _collected_python_tests(source: str) -> tuple[dict[str, tuple[int, bool]], dict[str, int]]:
    """Return ({Class.test: (line, hollow)}, {test in an uncollected class: line})."""
    collected: dict[str, tuple[int, bool]] = {}
    uncollected: dict[str, int] = {}
    tree = _parse_quietly(source)
    if tree is None:
        return collected, uncollected

    classes = {n.name: n for n in ast.walk(tree) if isinstance(n, ast.ClassDef)}

    def bases(node: ast.ClassDef) -> list[str]:
        names = [getattr(b, "id", getattr(b, "attr", "?")) for b in node.bases]
        return [name for name in names if name != "object"]

    def outside(node: ast.ClassDef) -> bool:
        """True when a base comes from another file, where it may be a TestCase."""
        return any(
            not isinstance(b, ast.Name) or b.id == node.name or b.id not in {*classes, "object"} for b in node.bases
        )

    cases = {name for name, node in classes.items() if outside(node)}
    while more := {name for name, node in classes.items() if name not in cases and cases & set(bases(node))}:
        cases |= more

    # A class runs by its name or its base, and so do the classes in this file it inherits from.
    running = cases | {name for name in classes if name.startswith("Test")}
    queue = list(running)
    while queue:
        for name in bases(classes[queue.pop()]):
            if name in classes and name not in running:
                running.add(name)
                queue.append(name)

    def visit(body: list[ast.stmt], runs: bool, prefix: str = "") -> None:
        for node in body:
            if isinstance(node, ast.ClassDef):
                visit(node.body, node.name in running, f"{prefix}{node.name}.")
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test"):
                if runs:
                    collected[prefix + node.name] = (node.lineno, _is_hollow(node))
                else:
                    uncollected[node.name] = node.lineno

    visit(tree.body, True)
    return collected, uncollected


def compare_python_tests(path: str, before: str, after: str) -> list[Finding]:
    """Find tests that kept their name but lost their body or their collected class."""
    old, _ = _collected_python_tests(before)
    new, new_uncollected = _collected_python_tests(after)
    lines = after.split("\n")
    old_count = Counter(key.rpartition(".")[2] for key in old)
    new_count = Counter(key.rpartition(".")[2] for key in new)
    hits = [
        ("hollow_test", line, name) for name, (line, hollow) in new.items()
        if hollow and name in old and not old[name][1]
    ] + [
        ("uncollected_class", line, name) for name, line in new_uncollected.items()
        if new_count[name] < old_count[name]
    ]
    findings = []
    for rule, line, _name in hits:
        text = lines[line - 1]
        reason = _extract_justification(text, lines[line - 2] if line > 1 else None)
        findings.append(Finding("python", rule, path, line, text.strip(), reason is not None, reason))
    return findings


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
    extra_findings: list[Finding] | None = None,
) -> dict:
    """Parse a unified git diff and return a deterministic verdict-axioms receipt."""
    findings: list[Finding] = list(extra_findings or [])
    files = parse_diff(diff_text)
    test_deltas: dict[str, _TestFileDelta] = {}
    moved_out = {old: new for old, new in _moved_out(files).items() if not is_excluded(old, excludes)}
    moved_targets = set(moved_out.values())
    hidden: dict[str, str] = {}
    assertion_counts: dict[str, list[int]] = {}
    removed_assertion_details: list[dict] = []
    excluded_files: set[str] = set()

    for item in files:
        path = item.new
        if is_excluded(path, excludes):
            excluded_files.add(path)
            continue
        if item.binary and is_test_file(item.old):
            hidden[item.old] = "deleted" if item.deleted else "hidden"
            continue
        if item.deleted and is_collected_test_file(path):
            test_deltas.setdefault(path, _TestFileDelta()).deleted = True

        ext = Path(path).suffix.lower()
        rules = _PY_RULES if ext in PYTHON_EXTS else _JS_TS_RULES if ext in JS_TS_EXTS else ()
        if is_guard_bypass_surface(path):
            rules = (*rules, *_REPO_GUARD_RULES)
        allowlist = is_allowlist_file(path)
        # A file moved out of collection is counted in full under its old path.
        counted = item.deleted or not (item.renamed and path in moved_targets)
        test_file = counted and is_test_file(path)
        collected = counted and is_collected_test_file(path)
        prev_added: tuple[int, str] | None = None

        for index, (sign, line_no, line_text) in enumerate(item.lines):
            is_assertion = test_file and _is_assertion_line(path, line_text)
            name = _test_name(path, line_text) if collected else None
            if sign == "-":
                prev_added = None
                if name:
                    test_deltas.setdefault(path, _TestFileDelta()).removed[name] += 1
                if is_assertion:
                    assertion_counts.setdefault(path, [0, 0])[0] += 1
                    removed_assertion_details.append({"file": path, "line": line_no, "text": line_text.strip()})
                continue

            hits = [(category, rule) for category, rule, pattern in rules if pattern.search(line_text)]
            if ext in PYTHON_EXTS and "assert" in line_text:
                block = [line_text]
                for next_sign, next_no, next_text in item.lines[index + 1: index + 20]:
                    if next_sign != "+" or next_no != line_no + len(block):
                        break
                    block.append(next_text)
                if _starts_always_true_assertion(block):
                    hits.append(("python", "vacuous_assert"))
            if allowlist and _is_meaningful_allowlist_entry(line_text):
                hits.append(("allowlist", "allowlist_addition"))
            if hits:
                reason = _extract_justification(
                    line_text, prev_added[1] if prev_added and prev_added[0] == line_no - 1 else None
                )
                findings.extend(
                    Finding(category, rule, path, line_no, line_text.strip(), reason is not None, reason)
                    for category, rule in hits
                )
            if is_assertion:
                assertion_counts.setdefault(path, [0, 0])[1] += 1
            if name:
                test_deltas.setdefault(path, _TestFileDelta()).added[name] += 1
            prev_added = (line_no, line_text)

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
    lost_tests = _find_lost_tests(test_deltas, assertion_counts, moved_out, hidden, net_assertion_drop)

    by_category: dict[str, int] = {}
    by_rule: dict[str, int] = {}
    for f in findings:
        by_category[f.category] = by_category.get(f.category, 0) + 1
        by_rule[f.rule] = by_rule.get(f.rule, 0) + 1

    strict_violation = (unannotated_count > 0) or (
        (net_assertion_drop > 0 or bool(lost_tests)) and not drop_justified
    )
    exit_code = 1 if (strict and strict_violation) else 0

    if strict and strict_violation:
        status = "blocked"
    elif total_escape_hatches > 0 or net_assertion_drop > 0 or lost_tests:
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
            "lost_tests": sum(t.tests_lost or 0 for t in lost_tests),
            "lost_test_files": len(lost_tests),
            "assertion_drop_justified": drop_justified,
            "assertion_drop_justification": allow_assertion_drop.strip() if drop_justified else None,
            "by_category": dict(sorted(by_category.items())),
            "by_rule": dict(sorted(by_rule.items())),
        },
        "findings": [asdict(f) for f in findings],
        "assertion_files": [asdict(a) for a in assertion_files],
        "removed_assertion_details": removed_assertion_details,
        "lost_tests": [asdict(t) for t in lost_tests],
        "excluded_files": sorted(excluded_files),
    }


def _git(args: list[str], cwd: Path) -> tuple[int, str, str]:
    proc = subprocess.run(
        ["git", "-c", "core.quotePath=false", *args],
        cwd=str(cwd),
        capture_output=True,
    )
    return proc.returncode, _decode(proc.stdout), _decode(proc.stderr)


def _decode(data: bytes) -> str:
    """Decode by hand: text mode would turn a lone carriage return into a line break."""
    encoding = "utf-16" if data[:2] in (b"\xff\xfe", b"\xfe\xff") else "utf-8-sig"
    return data.decode(encoding, errors="replace").replace("\r\n", "\n")


def resolve_default_base(repo: Path) -> str | None:
    for candidate in ("origin/master", "origin/main", "master", "main"):
        rc, _, _ = _git(["rev-parse", "--verify", "--quiet", candidate], repo)
        if rc == 0:
            return candidate
    return None


def _diff_start(repo: Path, base: str, head: str) -> str:
    rc, out, _ = _git(["merge-base", base, head], repo)
    return out.strip() if rc == 0 and out.strip() else base


# Settings and attributes must not change what the parser sees: prefixes, a limit to the
# current directory, "-diff" or "binary" attributes, and textconv filters.
_DIFF_ARGS = [
    "diff", "--unified=0", "--no-color", "--no-ext-diff", "--no-textconv", "--text", "--no-relative",
    "--submodule=short",
    "--src-prefix=a/", "--dst-prefix=b/",
]


def _with_moved_out_content(repo: Path, diff_text: str, spec: list[str]) -> str:
    """Append the full deletion of test files that git reports only as renames."""
    paths = [f":(top,literal){old}" for old in sorted(_moved_out(parse_diff(diff_text)))]
    if not paths:
        return diff_text
    rc, out, err = _git([*_DIFF_ARGS, "--no-renames", *spec, "--", *paths], repo)
    if rc != 0:
        raise RuntimeError(f"git diff for moved test files failed (rc={rc}): {err.strip()}")
    return diff_text.rstrip("\n") + "\n" + out


def _compare_changed_python_tests(
    repo: Path, diff_text: str, before_rev: str, after_rev: str, excludes: tuple[str, ...]
) -> list[Finding]:
    """Compare each changed Python test file before and after. after_rev "" is the index."""
    findings: list[Finding] = []
    for item in parse_diff(diff_text):
        path = item.new
        if item.deleted or not path.endswith(".py") or not is_collected_test_file(path) or is_excluded(path, excludes):
            continue
        rc_old, before, _ = _git(["cat-file", "blob", f"{before_rev}:{item.old}"], repo)
        rc_new, after, _ = _git(["cat-file", "blob", f"{after_rev}:{path}"], repo)
        if rc_old == 0 and rc_new == 0:  # otherwise the file was added
            findings.extend(compare_python_tests(path, before, after))
    return findings


def read_git_diff(
    repo: Path,
    *,
    base_ref: str | None = None,
    head_ref: str | None = None,
    staged: bool = False,
) -> tuple[str, str | None, str | None]:
    """Read unified diff text from git and return (diff_text, resolved_base, resolved_head)."""
    if staged:
        rc, out, err = _git([*_DIFF_ARGS, "--cached"], repo)
        if rc != 0:
            raise RuntimeError(f"git diff --cached failed (rc={rc}): {err.strip()}")
        return _with_moved_out_content(repo, out, ["--cached"]), "HEAD", "INDEX"

    resolved_base = base_ref or resolve_default_base(repo)
    resolved_head = head_ref or "HEAD"
    if not resolved_base:
        raise RuntimeError("could not resolve default base ref (tried origin/master, origin/main, master, main)")

    diff_spec = f"{_diff_start(repo, resolved_base, resolved_head)}..{resolved_head}"
    rc, out, err = _git([*_DIFF_ARGS, diff_spec], repo)
    if rc != 0:
        raise RuntimeError(f"git diff {diff_spec} failed (rc={rc}): {err.strip()}")
    return _with_moved_out_content(repo, out, [diff_spec]), resolved_base, resolved_head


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
    before, after = ("HEAD", "") if staged else (_diff_start(repo, r_base, r_head), r_head)
    return analyze_diff_text(
        diff_text,
        strict=strict,
        excludes=excludes,
        allow_assertion_drop=allow_assertion_drop,
        base_ref=r_base,
        head_ref=r_head,
        staged=staged,
        extra_findings=_compare_changed_python_tests(repo, diff_text, before, after, excludes),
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
        drops = [f"{a['file']} {a['net_delta']}" for a in receipt["assertion_files"] if a["net_delta"] < 0]
        more = f" and {len(drops) - 10} more" if len(drops) > 10 else ""
        lines.append(
            f"  - [test_assertions] net drop of {s['net_assertion_drop']} assertion(s): "
            f"{', '.join(drops[:10])}{more}{note}"
        )
    for lost in receipt["lost_tests"]:
        where = f"{lost['file']} {lost['change']}" + (f" to {lost['moved_to']}" if lost["moved_to"] else "")
        if lost["change"] != "moved" and lost["tests_lost"] is None:
            count = "its content is hidden (binary diff), so its tests cannot be counted"
        elif lost["tests_lost"] is None:
            count = "its tests no longer run (the diff does not include its content)"
        else:
            count = f"{lost['tests_lost']} test(s) and {lost['assertions_lost']} assertion(s) lost"
        names = ", ".join(lost["tests"][:10])
        more = len(lost["tests"]) - 10
        names = f": {names}" + (f" and {more} more" if more > 0 else "") if names else ""
        note = f" (justified: {s['assertion_drop_justification']})" if s["assertion_drop_justified"] else ""
        lines.append(f"  - [lost_tests] {where}: {count}{names}{note}")
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        description="Inspect a git diff for newly introduced escape hatches, lost tests, and net test-assertion drops."
    )
    ap.add_argument("--repo", type=Path, default=Path("."), help="git repository path (default: .)")
    ap.add_argument("--base", default=None, help="base git ref (default: origin/master or origin/main)")
    ap.add_argument("--head", default=None, help="head git ref (default: HEAD)")
    ap.add_argument("--staged", action="store_true", help="inspect staged index changes (git diff --cached)")
    ap.add_argument("--diff-file", type=Path, default=None, help="read unified diff from a file instead of git")
    ap.add_argument("--strict", action="store_true", help="exit 1 on unannotated escape hatches, or unjustified lost tests or net test-assertion drops")
    ap.add_argument("--allow-assertion-drop", default=None, metavar="REASON", help="explicit justification for lost tests or a net test-assertion drop")
    ap.add_argument("--exclude", action="append", default=[], metavar="GLOB", help="exclude matching paths (repeatable)")
    ap.add_argument("--no-default-excludes", action="store_true", help="do not apply default self-test exclusions")
    ap.add_argument("--json-out", type=Path, default=None, help="write deterministic JSON receipt to this path")
    ap.add_argument("--json", action="store_true", dest="json_stdout", help="print JSON receipt to stdout instead of text summary")
    return ap


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):  # a test name may not fit the console encoding
        sys.stdout.reconfigure(errors="backslashreplace")
    excludes = tuple(args.exclude) if args.no_default_excludes else (*DEFAULT_EXCLUDES, *args.exclude)

    try:
        if args.diff_file is not None:
            diff_text = _decode(args.diff_file.read_bytes())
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
