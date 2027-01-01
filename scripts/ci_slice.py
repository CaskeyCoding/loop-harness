#!/usr/bin/env python3
"""ci_slice.py - pure-stdlib static dependency-cone CI slicer (CS-1..CS-3).

Computes a reverse-transitive test slice over Python and TypeScript/JS/Next.js
repositories using only the Python standard library (3.10+).

The slice can miss a test. The source is read without running it, so a module
name built at run time is invisible. Run the full suite before you merge.

Axioms enforced:
- CS-1 Global Root Escalation: changes to global build/test/layout/workflow roots
  or unknown/unmapped executable/source extensions escalate to mode="full" with
  explicit escalation_reasons. Pure markdown/docs outside content/blog or tested
  doc globs return mode="docs_only". Otherwise mode="sliced".
- CS-2 Fixed-Point Reverse Closure: computes Rev*(changed) over static import,
  re-export, dynamic import, require, Python CLI/subprocess/path references, and
  Next.js App Router to Playwright E2E route mappings, emitting per-test witness
  paths explaining why each test was selected.
- CS-3 Join-Semilattice Homomorphism: merge_slices(a, b) defines a lattice join
  (docs_only < sliced < full) such that Cone(A | B) == merge_slices(Cone(A), Cone(B)).

Stdlib-only (Python 3.10+). Zero third-party runtime dependencies.
"""
from __future__ import annotations

import argparse
import ast
import fnmatch
import json
import os
import re
import statistics
import subprocess
import sys
import tempfile
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Sequence

SCHEMA_VERSION = "ci-slice.v1"
REPLAY_SCHEMA_VERSION = "ci-slice-replay.v1"
BENCHMARK_SCHEMA_VERSION = "ci-slice-benchmark.v1"

MODE_ORDER: dict[str, int] = {"docs_only": 0, "sliced": 1, "full": 2}
ORDER_TO_MODE: dict[int, str] = {0: "docs_only", 1: "sliced", 2: "full"}

SKIP_DIRS: frozenset[str] = frozenset({
    ".git",
    ".hg",
    ".svn",
    "node_modules",
    ".next",
    "out",
    "dist",
    "build",
    ".venv",
    "venv",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    "coverage",
    "playwright-report",
    "test-results",
    "cdk.out",
    ".wt",
    ".worktrees",
    ".trash",
    ".cache",
})

PYTHON_EXTS: frozenset[str] = frozenset({".py", ".pyi"})
TS_JS_EXTS: frozenset[str] = frozenset({
    ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".mts", ".cts",
})
STYLE_EXTS: frozenset[str] = frozenset({".css", ".scss", ".sass", ".less"})
DATA_EXTS: frozenset[str] = frozenset({".json"})
DOC_EXTS: frozenset[str] = frozenset({".md", ".mdx", ".txt", ".rst"})
STATIC_ASSET_EXTS: frozenset[str] = frozenset({
    ".png", ".jpg", ".jpeg", ".webp", ".gif", ".ico", ".svg", ".avif",
    ".woff", ".woff2", ".ttf", ".eot", ".mp4", ".webm", ".pdf",
})
KNOWN_ANALYZED_EXTS: frozenset[str] = PYTHON_EXTS | TS_JS_EXTS | STYLE_EXTS | DATA_EXTS
KNOWN_SAFE_EXTS: frozenset[str] = KNOWN_ANALYZED_EXTS | DOC_EXTS | STATIC_ASSET_EXTS

PURE_DOC_BASENAMES: frozenset[str] = frozenset({"license", "license.md", "license.txt", "notice"})

# CS-1 exact relative paths (normalized POSIX, lowercase comparison for safety)
GLOBAL_ROOT_EXACT_PATHS: frozenset[str] = frozenset({
    "package.json",
    "package-lock.json",
    "yarn.lock",
    "pnpm-lock.yaml",
    "tsconfig.json",
    "src/app/layout.tsx",
    "src/app/layout.ts",
    "src/app/layout.jsx",
    "src/app/layout.js",
    "app/layout.tsx",
    "app/layout.ts",
    "app/layout.jsx",
    "app/layout.js",
    "src/app/globals.css",
    "app/globals.css",
    "pyproject.toml",
    "setup.cfg",
    "setup.py",
    "pytest.ini",
    "tox.ini",
    "ruff.toml",
    ".ruff.toml",
    "settings.json",
    ".claude/settings.json",
    "tooling/local_ci.py",
    "scripts/local_ci.py",
})

# CS-1 basename patterns matched anywhere in the repository
GLOBAL_ROOT_BASENAME_GLOBS: tuple[str, ...] = (
    "package.json",
    "package-lock.json",
    "yarn.lock",
    "pnpm-lock.yaml",
    "tsconfig.json",
    "tsconfig.*.json",
    "next.config.*",
    "playwright.config.*",
    "playwright.*.config.*",
    "vitest.config.*",
    "vitest.setup.*",
    "vitest.dom-matchers.*",
    "jest.config.*",
    "jest.setup.*",
    "eslint.config.*",
    ".eslintrc*",
    "tailwind.config.*",
    "postcss.config.*",
    "pyproject.toml",
    "setup.cfg",
    "setup.py",
    "requirements*.txt",
    "conftest.py",
    "justfile",
    "makefile",
    "dockerfile",
)

# CS-1 CI workflow path globs
CI_WORKFLOW_GLOBS: tuple[str, ...] = (
    ".github/workflows/*.yml",
    ".github/workflows/*.yaml",
    ".github/actions/*",
    ".github/actions/**",
    ".gitlab-ci.yml",
    ".circleci/*",
    ".circleci/**",
)

# Doc directories whose markdown files are tested content rather than pure docs
TESTED_DOC_PREFIXES: tuple[str, ...] = (
    "content/blog/",
    "content/posts/",
)

# TS/JS/CSS import & route extraction regexes
_TS_IMPORT_FROM_RE = re.compile(
    r"""\bimport\s+(?:type\s+)?(?:[\s\S]*?\s+from\s+)?['"]([^'"\r\n]+)['"]""",
    re.MULTILINE,
)
_TS_EXPORT_FROM_RE = re.compile(
    r"""\bexport\s+(?:type\s+)?(?:\*(?:\s+as\s+[A-Za-z_$][\w$]*)?|\{[\s\S]*?\})\s+from\s+['"]([^'"\r\n]+)['"]""",
    re.MULTILINE,
)
_TS_DYNAMIC_IMPORT_RE = re.compile(
    r"""\bimport\s*\(\s*['"]([^'"\r\n]+)['"]\s*\)""",
)
_TS_REQUIRE_RE = re.compile(
    r"""\brequire\s*\(\s*['"]([^'"\r\n]+)['"]\s*\)""",
)
_TS_MOCK_RE = re.compile(
    r"""\b(?:vi|jest)\.mock\s*\(\s*['"]([^'"\r\n]+)['"]""",
)
_CSS_IMPORT_RE = re.compile(
    r"""@import\s+(?:url\(\s*)?['"]([^'"\r\n]+)['"]""",
)

# Path / script reference regex inside strings
_REL_FILE_REF_RE = re.compile(
    r"""(?:^|[\s"'`(=:])((?:scripts|tooling|hooks|src|tests|content|public)/[A-Za-z0-9_./-]+\.[A-Za-z0-9]+)""",
)
_BARE_SCRIPT_FILE_RE = re.compile(
    r"""^([A-Za-z0-9_.-]+\.(?:py|mjs|js|ts|tsx|json))$""",
)

# Route literal extraction in E2E files
_E2E_ROUTE_CALL_RE = re.compile(
    r"""(?:goto|get|visit|open|navigate)\s*\(\s*[`'"]([^`'"\r\n]+)[`'"]""",
)
_E2E_ROUTE_PROP_RE = re.compile(
    r"""\b(?:path|route|url|href)\s*[:=]\s*[`'"](/[^`'"\r\n]*)[`'"]""",
)
_E2E_ROUTE_STR_RE = re.compile(
    r"""[`'"](/[A-Za-z0-9_./-]*)[`'"]""",
)

_NEXT_APP_PAGE_RE = re.compile(
    r"""^(?:src/)?app/(?:(.+)/)?(page|route|loading|error|not-found|template)\.(tsx|ts|jsx|js)$""",
)
_NEXT_APP_LAYOUT_RE = re.compile(
    r"""^(?:src/)?app/(.+)/layout\.(tsx|ts|jsx|js)$""",
)

_TS_RESOLVE_EXTS: tuple[str, ...] = (
    ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".mts", ".cts", ".css", ".json",
)


@dataclass(frozen=True)
class SliceOptions:
    """Configuration flags for soundness axioms (all enabled by default)."""

    enable_cs1_global_root: bool = True
    enable_transitive_closure: bool = True
    enable_at_alias: bool = True
    enable_subprocess_cli_refs: bool = True
    enable_e2e_route_mapping: bool = True
    escalate_unknown_extensions: bool = True


@dataclass
class RepoGraph:
    """Static reverse-dependency graph for a repository."""

    repo_root: Path
    all_files: tuple[str, ...]
    unit_tests: tuple[str, ...]
    e2e_tests: tuple[str, ...]
    forward_deps: dict[str, set[str]] = field(default_factory=dict)
    reverse_deps: dict[str, set[str]] = field(default_factory=dict)
    tested_doc_files: set[str] = field(default_factory=set)
    app_routes: dict[str, list[str]] = field(default_factory=dict)
    unresolved_module_consumers: dict[str, set[str]] = field(default_factory=dict)


def normalize_path(path: str) -> str:
    """Normalize a repo-relative path to POSIX forward slashes without leading ./."""
    clean = path.replace("\\", "/").strip()
    while clean.startswith("./"):
        clean = clean[2:]
    return clean.strip("/")


def is_e2e_test(rel_path: str) -> bool:
    """Return True if rel_path is a Playwright / E2E test file."""
    norm = normalize_path(rel_path)
    p = Path(norm)
    ext = p.suffix.lower()
    if ext not in TS_JS_EXTS:
        return False
    name = p.name.lower()
    parts = [part.lower() for part in p.parts[:-1]]
    if any(part == "e2e" for part in parts):
        return bool(re.search(r"\.(?:spec|test)\.[cm]?[jt]sx?$", name))
    return bool(re.search(r"\.e2e\.[cm]?[jt]sx?$", name))


def is_unit_test(rel_path: str) -> bool:
    """Return True if rel_path is a Python or JS/TS unit test file."""
    norm = normalize_path(rel_path)
    if is_e2e_test(norm):
        return False
    p = Path(norm)
    ext = p.suffix.lower()
    name = p.name.lower()
    parts = [part.lower() for part in p.parts[:-1]]
    if ext in PYTHON_EXTS:
        if name == "conftest.py" or name == "__init__.py":
            return False
        if name.startswith("test_") or name.endswith(("_test.py", "_tests.py")):
            return True
        return False
    if ext in TS_JS_EXTS:
        if re.search(r"\.(?:test|spec)\.[cm]?[jt]sx?$", name):
            return True
        if "__tests__" in parts and not name.startswith(("fixture", "helper", "mock")):
            return True
    return False


def is_test_file(rel_path: str) -> bool:
    return is_unit_test(rel_path) or is_e2e_test(rel_path)


def check_global_root(
    rel_path: str,
    *,
    options: SliceOptions = SliceOptions(),
) -> str | None:
    """CS-1 check: return an escalation reason if rel_path forces mode='full'."""
    norm = normalize_path(rel_path)
    low = norm.lower()
    p = Path(low)
    base = p.name

    if options.enable_cs1_global_root:
        if low in GLOBAL_ROOT_EXACT_PATHS:
            return f"global_root:{norm}"
        for glob in CI_WORKFLOW_GLOBS:
            if fnmatch.fnmatch(low, glob):
                return f"ci_workflow:{norm}"
        for glob in GLOBAL_ROOT_BASENAME_GLOBS:
            if fnmatch.fnmatch(base, glob):
                return f"global_root:{norm}"

    if options.escalate_unknown_extensions:
        if base in PURE_DOC_BASENAMES:
            return None
        ext = p.suffix.lower()
        if not ext:
            return f"unknown_extension:{norm} (no extension)"
        if ext not in KNOWN_SAFE_EXTS:
            return f"unknown_extension:{norm} ({ext})"

    return None


def is_pure_doc_file(rel_path: str, tested_doc_files: set[str] | frozenset[str]) -> bool:
    """Return True if rel_path is pure documentation outside tested doc globs."""
    norm = normalize_path(rel_path)
    low = norm.lower()
    p = Path(low)
    if p.name in PURE_DOC_BASENAMES:
        return True
    if p.suffix.lower() not in DOC_EXTS:
        return False
    for prefix in TESTED_DOC_PREFIXES:
        if low.startswith(prefix):
            return False
    if norm in tested_doc_files:
        return False
    return True


def _strip_js_comments(text: str) -> str:
    """Remove JS/TS // and /* */ comments while preserving string/template literals."""
    out: list[str] = []
    n = len(text)
    i = 0
    quote: str | None = None
    while i < n:
        ch = text[i]
        nxt = text[i + 1] if i + 1 < n else ""
        if quote is not None:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(nxt)
                i += 2
                continue
            if ch == quote:
                quote = None
            i += 1
            continue
        if ch in ("'", '"', "`"):
            quote = ch
            out.append(ch)
            i += 1
            continue
        if ch == "/" and nxt == "/":
            i += 2
            while i < n and text[i] != "\n":
                i += 1
            continue
        if ch == "/" and nxt == "*":
            i += 2
            while i + 1 < n and not (text[i] == "*" and text[i + 1] == "/"):
                if text[i] == "\n":
                    out.append("\n")
                i += 1
            i = min(i + 2, n)
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _load_tsconfig_paths(repo_root: Path) -> dict[str, list[str]]:
    """Read compilerOptions.paths from tsconfig.json if present and parsable."""
    tsconfig = repo_root / "tsconfig.json"
    if not tsconfig.is_file():
        return {}
    try:
        raw = tsconfig.read_text(encoding="utf-8", errors="ignore")
        cleaned = _strip_js_comments(raw)
        cleaned = re.sub(r",\s*([}\]])", r"\1", cleaned)
        data = json.loads(cleaned)
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    compiler = data.get("compilerOptions")
    if not isinstance(compiler, dict):
        return {}
    paths = compiler.get("paths")
    if not isinstance(paths, dict):
        return {}
    out: dict[str, list[str]] = {}
    for k, v in paths.items():
        if isinstance(k, str) and isinstance(v, list):
            targets = [t for t in v if isinstance(t, str)]
            if targets:
                out[k] = targets
    return out


def _scan_repo_files(repo_root: Path) -> list[str]:
    """Walk repo_root skipping build/vcs/cache directories and return sorted POSIX paths."""
    found: list[str] = []
    root_str = str(repo_root)
    for dirpath, dirnames, filenames in os.walk(root_str):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
        rel_dir = os.path.relpath(dirpath, root_str)
        prefix = "" if rel_dir == "." else rel_dir.replace("\\", "/") + "/"
        for fname in sorted(filenames):
            found.append(prefix + fname)
    return found


def _build_python_module_index(all_files: Sequence[str]) -> tuple[dict[str, set[str]], dict[str, set[str]]]:
    """Map dotted Python module names and basenames to repo-relative file paths."""
    mod_index: dict[str, set[str]] = {}
    base_index: dict[str, set[str]] = {}
    src_roots = ("src/", "scripts/", "tooling/", "hooks/", "tests/", "tooling/tests/")

    def _add(mod_name: str, rel: str) -> None:
        if mod_name:
            mod_index.setdefault(mod_name, set()).add(rel)

    for rel in all_files:
        p = Path(rel)
        base_index.setdefault(p.name, set()).add(rel)
        if p.suffix.lower() not in PYTHON_EXTS:
            continue
        candidates = [rel]
        for sr in src_roots:
            if rel.startswith(sr):
                candidates.append(rel[len(sr):])
        for cand in candidates:
            cp = Path(cand)
            parts = list(cp.with_suffix("").parts)
            if not parts:
                continue
            if parts[-1] == "__init__":
                parts = parts[:-1]
            if parts:
                _add(".".join(parts), rel)
    return mod_index, base_index


def _extract_div_chain_strings(node: ast.AST) -> list[str]:
    """Extract consecutive string literal segments from Path `/` expressions."""
    segments: list[str] = []
    curr: ast.AST = node
    while isinstance(curr, ast.BinOp) and isinstance(curr.op, ast.Div):
        if isinstance(curr.right, ast.Constant) and isinstance(curr.right.value, str):
            segments.append(curr.right.value)
        else:
            break
        curr = curr.left
    if isinstance(curr, ast.Constant) and isinstance(curr.value, str):
        segments.append(curr.value)
    elif isinstance(curr, ast.Call):
        for arg in reversed(curr.args):
            if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                segments.append(arg.value)
    segments.reverse()
    return segments


def _resolve_python_file_deps(
    rel: str,
    text: str,
    all_file_set: set[str],
    mod_index: dict[str, set[str]],
    base_index: dict[str, set[str]],
    dir_files_index: dict[str, list[str]],
    options: SliceOptions,
) -> tuple[set[str], set[str]]:
    """Return (resolved_deps, unresolved_stems) for one Python file."""
    deps: set[str] = set()
    unresolved: set[str] = set()
    try:
        tree = ast.parse(text, filename=rel)
    except SyntaxError:
        return deps, unresolved

    rel_dir = Path(rel).parent
    rel_parts = list(rel_dir.parts)
    in_test = is_test_file(rel)

    def _resolve_mod(dotted: str) -> bool:
        hit = False
        if dotted in mod_index:
            deps.update(mod_index[dotted])
            hit = True
        # Also try relative to the importing file's directory
        if rel_parts:
            local_mod = ".".join(rel_parts + dotted.split("."))
            if local_mod in mod_index:
                deps.update(mod_index[local_mod])
                hit = True
        return hit

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                name = alias.name
                hit = _resolve_mod(name)
                parts = name.split(".")
                for i in range(1, len(parts)):
                    _resolve_mod(".".join(parts[:i]))
                if not hit:
                    unresolved.add(name)
        elif isinstance(node, ast.ImportFrom):
            level = node.level or 0
            mod = node.module or ""
            if level > 0:
                up = level - 1
                if up <= len(rel_parts):
                    base_parts = rel_parts[: len(rel_parts) - up] if up > 0 else list(rel_parts)
                else:
                    base_parts = []
                mod_parts = base_parts + ([p for p in mod.split(".") if p] if mod else [])
                base_dotted = ".".join(mod_parts)
                hit = _resolve_mod(base_dotted) if base_dotted else False
                for alias in node.names:
                    if alias.name == "*":
                        continue
                    sub_dotted = ".".join(mod_parts + [alias.name])
                    if _resolve_mod(sub_dotted):
                        hit = True
                if not hit and base_dotted:
                    unresolved.add(base_dotted)
            else:
                hit = _resolve_mod(mod) if mod else False
                for alias in node.names:
                    if alias.name == "*":
                        continue
                    sub = f"{mod}.{alias.name}" if mod else alias.name
                    if _resolve_mod(sub):
                        hit = True
                if not hit and mod:
                    unresolved.add(mod)

    if options.enable_subprocess_cli_refs:
        # 1. Path / expressions like ROOT / "scripts" / "foo.py" or TOOLING / "bar.py"
        for node in ast.walk(tree):
            if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
                segs = _extract_div_chain_strings(node)
                if segs:
                    joined = normalize_path("/".join(segs))
                    if joined in all_file_set:
                        deps.add(joined)
                    elif joined in dir_files_index:
                        deps.update(dir_files_index[joined])
                    else:
                        suffix = "/" + joined
                        for f in all_file_set:
                            if f == joined or f.endswith(suffix):
                                deps.add(f)
            elif isinstance(node, ast.Call):
                # Path("scripts", "foo.py") or os.path.join("scripts", "foo.py")
                str_args = [
                    a.value for a in node.args
                    if isinstance(a, ast.Constant) and isinstance(a.value, str) and a.value
                ]
                if len(str_args) >= 2:
                    joined = normalize_path("/".join(str_args))
                    if joined in all_file_set:
                        deps.add(joined)
                    elif joined in dir_files_index:
                        deps.update(dir_files_index[joined])
                    else:
                        suffix = "/" + joined
                        for f in all_file_set:
                            if f.endswith(suffix):
                                deps.add(f)
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                s = node.value.strip()
                if not s or len(s) > 400:
                    continue
                norm_s = normalize_path(s)
                if norm_s in all_file_set:
                    deps.add(norm_s)
                    continue
                if norm_s in dir_files_index:
                    deps.update(dir_files_index[norm_s])
                    continue
                for m in _REL_FILE_REF_RE.finditer(s.replace("\\", "/")):
                    cand = normalize_path(m.group(1))
                    if cand in all_file_set:
                        deps.add(cand)
                if in_test:
                    bm = _BARE_SCRIPT_FILE_RE.match(norm_s)
                    if bm:
                        matches = base_index.get(bm.group(1), set())
                        # Match scripts/*.py, tooling/*.py, hooks/*, or unique file
                        for mfile in matches:
                            if (
                                mfile.startswith(("scripts/", "tooling/", "hooks/", "src/"))
                                or len(matches) == 1
                            ):
                                deps.add(mfile)

    deps.discard(rel)
    return deps, unresolved


def _resolve_ts_specifier(
    source_file: str,
    spec: str,
    all_file_set: set[str],
    tsconfig_paths: dict[str, list[str]],
    options: SliceOptions,
) -> str | None:
    """Resolve a relative or aliased TS/JS/CSS module specifier to a repo file."""
    spec = spec.split("?", 1)[0].split("#", 1)[0].strip()
    if not spec:
        return None

    candidate_bases: list[str] = []
    if spec.startswith(("./", "../")):
        joined = os.path.normpath(os.path.join(os.path.dirname(source_file), spec))
        candidate_bases.append(normalize_path(joined))
    elif spec.startswith("@/"):
        if not options.enable_at_alias:
            return None
        candidate_bases.append(normalize_path("src/" + spec[2:]))
        candidate_bases.append(normalize_path(spec[2:]))
    else:
        # Check tsconfig compilerOptions.paths
        for alias_pat, targets in tsconfig_paths.items():
            if alias_pat.startswith("@/") and not options.enable_at_alias:
                continue
            if "*" in alias_pat:
                pre, _, post = alias_pat.partition("*")
                if spec.startswith(pre) and spec.endswith(post):
                    mid = spec[len(pre) : len(spec) - len(post) if post else None]
                    for tgt in targets:
                        mapped = tgt.replace("*", mid)
                        candidate_bases.append(normalize_path(mapped))
            elif spec == alias_pat:
                for tgt in targets:
                    candidate_bases.append(normalize_path(tgt))
        if not candidate_bases:
            return None

    for base in candidate_bases:
        if base in all_file_set:
            return base
        # TypeScript ESM convention: import './foo.js' resolves to './foo.ts' or './foo.tsx'
        p = Path(base)
        if p.suffix.lower() in (".js", ".jsx", ".mjs", ".cjs"):
            stem = base[: -len(p.suffix)]
            for ts_ext in (".ts", ".tsx", ".mts", ".cts"):
                cand = stem + ts_ext
                if cand in all_file_set:
                    return cand
        for ext in _TS_RESOLVE_EXTS:
            cand = base + ext
            if cand in all_file_set:
                return cand
        for ext in _TS_RESOLVE_EXTS:
            cand = f"{base}/index{ext}"
            if cand in all_file_set:
                return cand
    return None


def _extract_ts_specifiers(text: str, is_css: bool) -> list[str]:
    stripped = _strip_js_comments(text)
    specs: list[str] = []
    if is_css:
        specs.extend(_CSS_IMPORT_RE.findall(stripped))
        return specs
    for rx in (
        _TS_IMPORT_FROM_RE,
        _TS_EXPORT_FROM_RE,
        _TS_DYNAMIC_IMPORT_RE,
        _TS_REQUIRE_RE,
        _TS_MOCK_RE,
    ):
        specs.extend(rx.findall(stripped))
    return specs


def _next_route_from_app_file(rel: str) -> str | None:
    """Convert a Next.js App Router page/route path to a normalized URL route pattern."""
    m = _NEXT_APP_PAGE_RE.match(rel)
    if not m:
        return None
    sub = m.group(1) or ""
    segments: list[str] = []
    for seg in sub.split("/"):
        if not seg:
            continue
        # Strip Next.js route groups like (viz) and parallel slots like @modal
        if (seg.startswith("(") and seg.endswith(")")) or seg.startswith("@"):
            continue
        segments.append(seg)
    return "/" + "/".join(segments) if segments else "/"


def _route_pattern_to_regex(route: str) -> re.Pattern[str]:
    """Compile a Next.js route pattern (with [slug], [...slug], [[...slug]]) to a regex."""
    if route == "/":
        return re.compile(r"^/$")
    parts: list[str] = []
    for seg in route.strip("/").split("/"):
        if seg.startswith("[[...") and seg.endswith("]]"):
            parts.append(r"(?:/.*)?")
        elif seg.startswith("[...") and seg.endswith("]"):
            parts.append(r"/.+")
        elif seg.startswith("[") and seg.endswith("]"):
            parts.append(r"/[^/]+")
        else:
            parts.append("/" + re.escape(seg))
    return re.compile("^" + "".join(parts) + "$")


def _normalize_url_path(raw: str) -> str | None:
    """Normalize a URL path from an E2E test string, returning None if not a route."""
    s = raw.strip()
    if s.startswith(("http://", "https://")):
        # Extract path component after host
        idx = s.find("/", s.find("://") + 3)
        if idx == -1:
            return "/"
        s = s[idx:]
    if not s.startswith("/"):
        return None
    # Strip template interpolation suffixes like /blog/${slug} -> /blog/__param__
    s = re.sub(r"\$\{[^}]+\}", "__param__", s)
    s = s.split("?", 1)[0].split("#", 1)[0]
    if len(s) > 1 and s.endswith("/"):
        s = s.rstrip("/")
    if not s:
        return "/"
    return s


def _extract_e2e_routes(text: str) -> set[str]:
    """Extract normalized route strings referenced by a Playwright E2E file."""
    stripped = _strip_js_comments(text)
    routes: set[str] = set()
    for rx in (_E2E_ROUTE_CALL_RE, _E2E_ROUTE_PROP_RE, _E2E_ROUTE_STR_RE):
        for raw in rx.findall(stripped):
            norm = _normalize_url_path(raw)
            if norm is not None:
                routes.add(norm)
    return routes


def build_dependency_graph(
    repo_root: str | Path,
    *,
    options: SliceOptions = SliceOptions(),
) -> RepoGraph:
    """Build the static forward and reverse dependency graph for repo_root."""
    root = Path(repo_root).resolve()
    all_files = _scan_repo_files(root)
    all_file_set = set(all_files)
    unit_tests = tuple(f for f in all_files if is_unit_test(f))
    e2e_tests = tuple(f for f in all_files if is_e2e_test(f))

    forward_deps: dict[str, set[str]] = {f: set() for f in all_files}
    reverse_deps: dict[str, set[str]] = {f: set() for f in all_files}
    unresolved_module_consumers: dict[str, set[str]] = {}

    def _add_edge(consumer: str, dependency: str) -> None:
        if consumer == dependency:
            return
        if consumer not in forward_deps:
            forward_deps[consumer] = set()
        if dependency not in reverse_deps:
            reverse_deps[dependency] = set()
        forward_deps[consumer].add(dependency)
        reverse_deps[dependency].add(consumer)

    # Index directory prefixes for directory-level references (e.g. content/blog, public/og)
    dir_files_index: dict[str, list[str]] = {}
    for f in all_files:
        parts = f.split("/")
        for i in range(1, len(parts)):
            d = "/".join(parts[:i])
            if d in ("content/blog", "content/posts", "public/og", "public/posts"):
                dir_files_index.setdefault(d, []).append(f)

    mod_index, base_index = _build_python_module_index(all_files)
    tsconfig_paths = _load_tsconfig_paths(root)

    # Discover Next.js App Router pages and nested section layouts
    app_routes: dict[str, list[str]] = {}
    section_layouts: list[tuple[str, str]] = []  # (dir_prefix, layout_file)
    for f in all_files:
        route = _next_route_from_app_file(f)
        if route is not None:
            app_routes.setdefault(route, []).append(f)
        lm = _NEXT_APP_LAYOUT_RE.match(f)
        if lm:
            layout_dir = str(Path(f).parent).replace("\\", "/") + "/"
            section_layouts.append((layout_dir, f))

    # Connect nested section layouts (non-root) to every page under them
    for layout_dir, layout_file in section_layouts:
        for route_files in app_routes.values():
            for pf in route_files:
                if pf.startswith(layout_dir):
                    _add_edge(pf, layout_file)

    compiled_routes: list[tuple[str, re.Pattern[str], list[str]]] = [
        (route, _route_pattern_to_regex(route), files)
        for route, files in sorted(app_routes.items())
    ]

    # Parse every Python, TS/JS, and CSS file
    for rel in all_files:
        ext = Path(rel).suffix.lower()
        if ext not in (PYTHON_EXTS | TS_JS_EXTS | STYLE_EXTS):
            continue
        full_path = root / rel
        try:
            text = full_path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue

        if ext in PYTHON_EXTS:
            deps, unresolved = _resolve_python_file_deps(
                rel, text, all_file_set, mod_index, base_index, dir_files_index, options
            )
            for dep in deps:
                _add_edge(rel, dep)
            for mod in unresolved:
                unresolved_module_consumers.setdefault(mod, set()).add(rel)

        elif ext in (TS_JS_EXTS | STYLE_EXTS):
            is_css = ext in STYLE_EXTS
            for spec in _extract_ts_specifiers(text, is_css=is_css):
                resolved = _resolve_ts_specifier(
                    rel, spec, all_file_set, tsconfig_paths, options
                )
                if resolved is not None:
                    _add_edge(rel, resolved)
                elif spec.startswith(("./", "../", "@/")):
                    unresolved_module_consumers.setdefault(spec, set()).add(rel)

            if not is_css:
                # Connect explicit file/dir refs like content/blog, public/og, scripts/*.py
                norm_text = text.replace("\\", "/")
                for m in _REL_FILE_REF_RE.finditer(norm_text):
                    cand = normalize_path(m.group(1))
                    if cand in all_file_set:
                        _add_edge(rel, cand)
                if "content/blog" in norm_text or (
                    "'content'" in norm_text and "'blog'" in norm_text
                ) or ('"content"' in norm_text and '"blog"' in norm_text):
                    for bf in dir_files_index.get("content/blog", ()):
                        _add_edge(rel, bf)
                if "public/og" in norm_text or (
                    "'public'" in norm_text and "'og'" in norm_text
                ) or ('"public"' in norm_text and '"og"' in norm_text):
                    for ogf in dir_files_index.get("public/og", ()):
                        _add_edge(rel, ogf)

                # Connect E2E specs (and E2E helper modules) to Next.js App Router pages
                if options.enable_e2e_route_mapping and (
                    is_e2e_test(rel) or rel.startswith(("tests/e2e/", "e2e/"))
                ):
                    e2e_routes = _extract_e2e_routes(text)
                    for url_path in e2e_routes:
                        if url_path in app_routes:
                            for pf in app_routes[url_path]:
                                _add_edge(rel, pf)
                            continue
                        for route_pat, rx, pfiles in compiled_routes:
                            if "[" in route_pat and rx.match(url_path):
                                for pf in pfiles:
                                    _add_edge(rel, pf)

    # Mark docs that have any consumer in the reverse graph (tested doc globs)
    tested_doc_files: set[str] = set()
    for f in all_files:
        if Path(f).suffix.lower() in DOC_EXTS:
            if reverse_deps.get(f):
                tested_doc_files.add(f)

    return RepoGraph(
        repo_root=root,
        all_files=tuple(all_files),
        unit_tests=unit_tests,
        e2e_tests=e2e_tests,
        forward_deps=forward_deps,
        reverse_deps=reverse_deps,
        tested_doc_files=tested_doc_files,
        app_routes=app_routes,
        unresolved_module_consumers=unresolved_module_consumers,
    )


def _prune_pct(selected_count: int, total_count: int) -> float:
    if total_count <= 0:
        return 0.0
    return round(100.0 * (total_count - selected_count) / total_count, 2)


def compute_slice(
    graph: RepoGraph,
    changed_files: Iterable[str],
    *,
    options: SliceOptions = SliceOptions(),
) -> dict[str, Any]:
    """Compute CS-1/CS-2 slice result dictionary (schema ci-slice.v1)."""
    normalized = sorted({normalize_path(p) for p in changed_files if normalize_path(p)})
    total_unit = len(graph.unit_tests)
    total_e2e = len(graph.e2e_tests)
    unit_set = set(graph.unit_tests)
    e2e_set = set(graph.e2e_tests)

    # CS-1: check every changed file for global root or unknown extension escalation
    escalation_reasons: list[str] = []
    for f in normalized:
        reason = check_global_root(f, options=options)
        if reason is not None:
            escalation_reasons.append(reason)
    escalation_reasons = sorted(set(escalation_reasons))

    # CS-2: BFS reverse transitive closure Rev*(changed) with shortest witness paths
    dist: dict[str, int] = {}
    parent: dict[str, str | None] = {}
    queue: deque[str] = deque()

    for f in normalized:
        dist[f] = 0
        parent[f] = None
        queue.append(f)

    # Also seed any consumers with unresolved imports matching a deleted/missing file stem
    for f in normalized:
        if f not in graph.reverse_deps:
            stem = Path(f).with_suffix("").as_posix().replace("/", ".")
            for unresolved_key, consumers in graph.unresolved_module_consumers.items():
                if unresolved_key == stem or stem.endswith("." + unresolved_key):
                    for c in sorted(consumers):
                        if c not in dist:
                            dist[c] = 1
                            parent[c] = f
                            queue.append(c)

    while queue:
        curr = queue.popleft()
        curr_d = dist[curr]
        if (not options.enable_transitive_closure) and curr_d >= 1:
            continue
        for nxt in sorted(graph.reverse_deps.get(curr, ())):
            if nxt not in dist:
                dist[nxt] = curr_d + 1
                parent[nxt] = curr
                queue.append(nxt)

    def _witness(target: str) -> list[str]:
        path: list[str] = []
        cur: str | None = target
        while cur is not None:
            path.append(cur)
            cur = parent.get(cur)
        path.reverse()
        return path

    if escalation_reasons:
        mode = "full"
        selected_unit = list(graph.unit_tests)
        selected_e2e = list(graph.e2e_tests)
        impacted = sorted(set(graph.all_files) | set(normalized))
        witness_paths: dict[str, list[str]] = {}
        primary_reason = f"CS-1:{escalation_reasons[0]}"
        for t in selected_unit + selected_e2e:
            if t in dist:
                witness_paths[t] = _witness(t)
            else:
                witness_paths[t] = [primary_reason, t]
    elif not normalized or all(
        is_pure_doc_file(f, graph.tested_doc_files) for f in normalized
    ):
        mode = "docs_only"
        selected_unit = []
        selected_e2e = []
        impacted = list(normalized)
        witness_paths = {}
    else:
        mode = "sliced"
        impacted = sorted(dist.keys())
        selected_unit = sorted(n for n in impacted if n in unit_set)
        selected_e2e = sorted(n for n in impacted if n in e2e_set)
        witness_paths = {t: _witness(t) for t in selected_unit + selected_e2e}

    return {
        "schema": SCHEMA_VERSION,
        "mode": mode,
        "changed_files": normalized,
        "escalation_reasons": escalation_reasons,
        "impacted_modules": impacted,
        "selected_unit_tests": selected_unit,
        "selected_e2e_tests": selected_e2e,
        "total_unit_tests": total_unit,
        "total_e2e_tests": total_e2e,
        "pruned_unit_pct": _prune_pct(len(selected_unit), total_unit),
        "pruned_e2e_pct": _prune_pct(len(selected_e2e), total_e2e),
        "witness_paths": witness_paths,
    }


def merge_slices(a: dict[str, Any], b: dict[str, Any]) -> dict[str, Any]:
    """CS-3 Join-Semilattice Homomorphism: join(Cone(A), Cone(B)) == Cone(A | B)."""
    mode_a = MODE_ORDER[a["mode"]]
    mode_b = MODE_ORDER[b["mode"]]
    mode = ORDER_TO_MODE[max(mode_a, mode_b)]

    changed = sorted(set(a["changed_files"]) | set(b["changed_files"]))
    escalation_reasons = sorted(
        set(a["escalation_reasons"]) | set(b["escalation_reasons"])
    )
    impacted = sorted(set(a["impacted_modules"]) | set(b["impacted_modules"]))
    selected_unit = sorted(
        set(a["selected_unit_tests"]) | set(b["selected_unit_tests"])
    )
    selected_e2e = sorted(
        set(a["selected_e2e_tests"]) | set(b["selected_e2e_tests"])
    )
    total_unit = max(int(a["total_unit_tests"]), int(b["total_unit_tests"]))
    total_e2e = max(int(a["total_e2e_tests"]), int(b["total_e2e_tests"]))

    witness_paths: dict[str, list[str]] = {}
    wp_a = a.get("witness_paths", {})
    wp_b = b.get("witness_paths", {})
    for test_id in sorted(set(selected_unit) | set(selected_e2e)):
        cand_a = wp_a.get(test_id)
        cand_b = wp_b.get(test_id)
        if cand_a is not None and cand_b is not None:
            witness_paths[test_id] = min(
                (cand_a, cand_b), key=lambda p: (len(p), p)
            )
        elif cand_a is not None:
            witness_paths[test_id] = list(cand_a)
        elif cand_b is not None:
            witness_paths[test_id] = list(cand_b)

    return {
        "schema": SCHEMA_VERSION,
        "mode": mode,
        "changed_files": changed,
        "escalation_reasons": escalation_reasons,
        "impacted_modules": impacted,
        "selected_unit_tests": selected_unit,
        "selected_e2e_tests": selected_e2e,
        "total_unit_tests": total_unit,
        "total_e2e_tests": total_e2e,
        "pruned_unit_pct": _prune_pct(len(selected_unit), total_unit),
        "pruned_e2e_pct": _prune_pct(len(selected_e2e), total_e2e),
        "witness_paths": witness_paths,
    }


def _run_git(repo: Path, args: Sequence[str]) -> tuple[int, str, str]:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    return proc.returncode, proc.stdout, proc.stderr


def resolve_default_base(repo: Path) -> str:
    """Resolve origin/master, origin/main, master, or main for git diff."""
    for ref in ("origin/master", "origin/main", "master", "main"):
        rc, _, _ = _run_git(repo, ["rev-parse", "--verify", "--quiet", ref])
        if rc == 0:
            return ref
    return "HEAD~1"


def changed_files_from_git(
    repo: Path,
    *,
    base_ref: str | None = None,
    head_ref: str | None = None,
) -> tuple[list[str], str, str]:
    """Read changed repo-relative paths between base_ref and head_ref (or working tree)."""
    base = base_ref or resolve_default_base(repo)
    files: set[str] = set()
    if head_ref is not None:
        rc, out, err = _run_git(repo, ["diff", "--name-only", f"{base}...{head_ref}"])
        if rc != 0:
            rc, out, err = _run_git(repo, ["diff", "--name-only", base, head_ref])
            if rc != 0:
                raise RuntimeError(f"git diff {base}..{head_ref} failed: {err.strip()}")
        for line in out.splitlines():
            if line.strip():
                files.add(normalize_path(line))
        return sorted(files), base, head_ref

    # Working tree (committed + staged + unstaged relative to merge-base with base)
    rc_mb, mb_out, _ = _run_git(repo, ["merge-base", "HEAD", base])
    diff_anchor = mb_out.strip() if rc_mb == 0 and mb_out.strip() else base
    rc, out, err = _run_git(repo, ["diff", "--name-only", diff_anchor])
    if rc != 0:
        raise RuntimeError(f"git diff {diff_anchor} failed: {err.strip()}")
    for line in out.splitlines():
        if line.strip():
            files.add(normalize_path(line))
    rc_u, out_u, _ = _run_git(repo, ["ls-files", "--others", "--exclude-standard"])
    if rc_u == 0:
        for line in out_u.splitlines():
            if line.strip():
                files.add(normalize_path(line))
    return sorted(files), base, "WORKTREE"


def slice_repo(
    repo: str | Path,
    *,
    base_ref: str | None = None,
    head_ref: str | None = None,
    files: Sequence[str] | None = None,
    options: SliceOptions = SliceOptions(),
) -> dict[str, Any]:
    """Build dependency graph for repo and compute slice for files or git diff."""
    repo_path = Path(repo).resolve()
    graph = build_dependency_graph(repo_path, options=options)
    if files is not None:
        changed = list(files)
    else:
        changed, _, _ = changed_files_from_git(
            repo_path, base_ref=base_ref, head_ref=head_ref
        )
    return compute_slice(graph, changed, options=options)


def replay_commits(
    repo: str | Path,
    count: int,
    *,
    options: SliceOptions = SliceOptions(),
) -> dict[str, Any]:
    """Strictly read-only replay of the latest N first-parent commits in repo."""
    if count <= 0:
        raise ValueError("--replay-commits must be a positive integer")
    t0 = time.perf_counter()
    repo_path = Path(repo).resolve()
    graph = build_dependency_graph(repo_path, options=options)

    rc, out, err = _run_git(
        repo_path,
        ["log", "--first-parent", "-n", str(count), "--pretty=format:%H\x1f%s"],
    )
    if rc != 0:
        raise RuntimeError(f"git log failed in {repo_path}: {err.strip()}")

    commits_raw: list[tuple[str, str]] = []
    for line in out.splitlines():
        if not line.strip():
            continue
        sha, _, subj = line.partition("\x1f")
        commits_raw.append((sha.strip(), subj.strip()))

    mode_counts = {"full": 0, "sliced": 0, "docs_only": 0}
    escalation_reason_counts: dict[str, int] = {}
    unit_prunes_all: list[float] = []
    e2e_prunes_all: list[float] = []
    unit_prunes_non_full: list[float] = []
    e2e_prunes_non_full: list[float] = []
    commit_rows: list[dict[str, Any]] = []

    for sha, subject in commits_raw:
        rc_d, d_out, _ = _run_git(
            repo_path,
            ["diff-tree", "--no-commit-id", "--name-only", "-r", "-m", "--first-parent", sha],
        )
        changed = [normalize_path(x) for x in d_out.splitlines() if x.strip()] if rc_d == 0 else []
        res = compute_slice(graph, changed, options=options)
        mode = res["mode"]
        mode_counts[mode] += 1
        unit_prunes_all.append(res["pruned_unit_pct"])
        e2e_prunes_all.append(res["pruned_e2e_pct"])
        if mode != "full":
            unit_prunes_non_full.append(res["pruned_unit_pct"])
            e2e_prunes_non_full.append(res["pruned_e2e_pct"])
        for reason in res["escalation_reasons"]:
            bucket = reason.split(":", 1)[0]
            escalation_reason_counts[bucket] = escalation_reason_counts.get(bucket, 0) + 1
        commit_rows.append({
            "sha": sha[:12],
            "subject": subject,
            "mode": mode,
            "changed_count": len(res["changed_files"]),
            "selected_unit": len(res["selected_unit_tests"]),
            "selected_e2e": len(res["selected_e2e_tests"]),
            "pruned_unit_pct": res["pruned_unit_pct"],
            "pruned_e2e_pct": res["pruned_e2e_pct"],
            "escalation_reasons": res["escalation_reasons"],
        })

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)

    def _stats(vals: list[float]) -> tuple[float, float]:
        if not vals:
            return 0.0, 0.0
        return round(statistics.mean(vals), 2), round(statistics.median(vals), 2)

    u_mean, u_med = _stats(unit_prunes_all)
    u_nf_mean, u_nf_med = _stats(unit_prunes_non_full)
    e_mean, e_med = _stats(e2e_prunes_all)
    e_nf_mean, e_nf_med = _stats(e2e_prunes_non_full)

    return {
        "schema": REPLAY_SCHEMA_VERSION,
        "repo": str(repo_path).replace("\\", "/"),
        "commits_requested": count,
        "commits_analyzed": len(commit_rows),
        "total_unit_tests": len(graph.unit_tests),
        "total_e2e_tests": len(graph.e2e_tests),
        "mode_counts": mode_counts,
        "unit_pruning_pct": {
            "mean": u_mean,
            "median": u_med,
            "mean_non_full": u_nf_mean,
            "median_non_full": u_nf_med,
        },
        "e2e_pruning_pct": {
            "mean": e_mean,
            "median": e_med,
            "mean_non_full": e_nf_mean,
            "median_non_full": e_nf_med,
        },
        "escalation_reason_counts": escalation_reason_counts,
        "elapsed_ms": elapsed_ms,
        "commits": commit_rows,
    }


def _write_fixture_files(root: Path, files: dict[str, str]) -> None:
    for rel, content in files.items():
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")


def build_synthetic_python_repo(root: Path) -> None:
    """Create a synthetic Python repository fixture for benchmark and tests."""
    _write_fixture_files(
        root,
        {
            "pyproject.toml": "[project]\nname = 'demo'\n",
            "README.md": "# Demo Python Repo\n",
            "docs/guide.md": "# Guide\n",
            "src/pkg/__init__.py": "from .core import scale\n",
            "src/pkg/math_leaf.py": "def add(a, b):\n    return a + b\n",
            "src/pkg/core.py": "from .math_leaf import add\n\ndef scale(x, k):\n    return add(x, x) * k\n",
            "src/pkg/service.py": "from pkg.core import scale\n\ndef compute(v):\n    return scale(v, 3)\n",
            "src/pkg/isolated.py": "def ping():\n    return 'pong'\n",
            "scripts/cli_tool.py": "from pkg.isolated import ping\nprint(ping())\n",
            "tooling/helper_mod.py": "def check_ok():\n    return True\n",
            "tooling/local_ci.py": "# gate runner\n",
            "deploy/migrate.sql": "SELECT 1;\n",
            ".github/workflows/ci.yml": "name: ci\n",
            "tests/conftest.py": "# shared pytest config\n",
            "tests/test_math.py": "from pkg.math_leaf import add\n\ndef test_add():\n    assert add(1, 2) == 3\n",
            "tests/test_service.py": "from pkg.service import compute\n\ndef test_compute():\n    assert compute(2) == 12\n",
            "tests/test_pkg_reexport.py": "from pkg import scale\n\ndef test_scale():\n    assert scale(2, 2) == 8\n",
            "tests/test_isolated.py": "from pkg.isolated import ping\n\ndef test_ping():\n    assert ping() == 'pong'\n",
            "tests/test_cli_subprocess.py": (
                "import subprocess, sys\n"
                "from pathlib import Path\n"
                "ROOT = Path(__file__).resolve().parents[1]\n"
                "def test_cli():\n"
                "    subprocess.run([sys.executable, str(ROOT / 'scripts' / 'cli_tool.py')], check=True)\n"
            ),
            "tests/test_helper_importlib.py": (
                "import importlib.util\n"
                "from pathlib import Path\n"
                "ROOT = Path(__file__).resolve().parents[1]\n"
                "MOD = ROOT / 'tooling' / 'helper_mod.py'\n"
                "def test_mod():\n"
                "    assert MOD.name == 'helper_mod.py'\n"
            ),
        },
    )


def build_synthetic_nextjs_repo(root: Path) -> None:
    """Create a synthetic Next.js/TypeScript repository fixture for benchmark and tests."""
    _write_fixture_files(
        root,
        {
            "package.json": '{"name": "demo-web"}\n',
            "package-lock.json": '{"lockfileVersion": 3}\n',
            "tsconfig.json": '{"compilerOptions": {"paths": {"@/*": ["src/*"]}}}\n',
            "next.config.ts": "export default {};\n",
            "vitest.config.ts": "export default {};\n",
            "playwright.config.ts": "export default {};\n",
            "README.md": "# Demo Web\n",
            "docs/notes.md": "# Architecture Notes\n",
            "content/blog/hello.md": "# Hello Blog\n",
            "src/app/layout.tsx": "export default function Layout({ children }: any) { return children; }\n",
            "src/app/globals.css": "body { margin: 0; }\n",
            "src/lib/math.ts": "export function double(n: number) { return n * 2; }\n",
            "src/lib/format.ts": "export function fmt(n: number) { return String(n); }\n",
            "src/lib/blog.ts": "export const BLOG_DIR = 'content/blog';\nexport function listPosts() { return [BLOG_DIR]; }\n",
            "src/lib/atlasData.ts": "export const ATLAS = ['a', 'b'];\n",
            "src/components/MetricCard.tsx": (
                "import { fmt } from '@/lib/format';\n"
                "export function MetricCard({ n }: { n: number }) { return fmt(n); }\n"
            ),
            "src/components/AtlasPanel.tsx": (
                "import { ATLAS } from '@/lib/atlasData';\n"
                "export function AtlasPanel() { return ATLAS.join(','); }\n"
            ),
            "src/app/page.tsx": "export default function Home() { return 'home'; }\n",
            "src/app/lab/metrics/page.tsx": (
                "import { MetricCard } from '@/components/MetricCard';\n"
                "export default function MetricsPage() { return MetricCard({ n: 5 }); }\n"
            ),
            "src/app/lab/(viz)/atlas/page.tsx": (
                "import { AtlasPanel } from '@/components/AtlasPanel';\n"
                "export default function AtlasPage() { return AtlasPanel(); }\n"
            ),
            "src/app/blog/[slug]/page.tsx": (
                "import { listPosts } from '@/lib/blog';\n"
                "export default function BlogPost() { return listPosts().join(','); }\n"
            ),
            "tests/unit/math.test.ts": (
                "import { double } from '@/lib/math';\n"
                "export const ok = double(2) === 4;\n"
            ),
            "tests/unit/metricCard.test.tsx": (
                "import { MetricCard } from '@/components/MetricCard';\n"
                "export const ok = MetricCard({ n: 1 }) === '1';\n"
            ),
            "tests/unit/blogIndex.test.ts": (
                "import { listPosts } from '@/lib/blog';\n"
                "export const ok = listPosts().length > 0;\n"
            ),
            "tests/unit/atlasData.test.ts": (
                "import { ATLAS } from '@/lib/atlasData';\n"
                "export const ok = ATLAS.length === 2;\n"
            ),
            "tests/e2e/home.spec.ts": (
                "async function run(page: any) { await page.goto('/'); }\n"
            ),
            "tests/e2e/metrics.spec.ts": (
                "async function run(page: any) { await page.goto('/lab/metrics'); }\n"
            ),
            "tests/e2e/atlas.spec.ts": (
                "async function run(page: any) { await page.goto('/lab/atlas'); }\n"
            ),
            "tests/e2e/blog-post.spec.ts": (
                "async function run(page: any) { await page.goto('/blog/hello'); }\n"
            ),
        },
    )


def run_benchmark(*, options: SliceOptions = SliceOptions()) -> dict[str, Any]:
    """Run the deterministic 24-scenario benchmark verifying 100% recall and pruning."""
    t0 = time.perf_counter()
    with tempfile.TemporaryDirectory() as td:
        base = Path(td)
        py_root = base / "py_repo"
        ts_root = base / "ts_repo"
        build_synthetic_python_repo(py_root)
        build_synthetic_nextjs_repo(ts_root)

        py_graph = build_dependency_graph(py_root, options=options)
        ts_graph = build_dependency_graph(ts_root, options=options)

        scenarios: list[dict[str, Any]] = [
            # --- Python scenarios (12) ---
            {
                "id": "py_01_leaf_isolated",
                "graph": py_graph,
                "changed": ["src/pkg/isolated.py"],
                "expected_mode": "sliced",
                "required_unit": ["tests/test_isolated.py", "tests/test_cli_subprocess.py"],
                "required_e2e": [],
            },
            {
                "id": "py_02_transitive_2hop",
                "graph": py_graph,
                "changed": ["src/pkg/core.py"],
                "expected_mode": "sliced",
                "required_unit": ["tests/test_service.py", "tests/test_pkg_reexport.py"],
                "required_e2e": [],
            },
            {
                "id": "py_03_transitive_3hop_diamond",
                "graph": py_graph,
                "changed": ["src/pkg/math_leaf.py"],
                "expected_mode": "sliced",
                "required_unit": [
                    "tests/test_math.py",
                    "tests/test_service.py",
                    "tests/test_pkg_reexport.py",
                ],
                "required_e2e": [],
            },
            {
                "id": "py_04_pkg_init_reexport",
                "graph": py_graph,
                "changed": ["src/pkg/__init__.py"],
                "expected_mode": "sliced",
                "required_unit": ["tests/test_pkg_reexport.py"],
                "required_e2e": [],
            },
            {
                "id": "py_05_subprocess_cli_ref",
                "graph": py_graph,
                "changed": ["scripts/cli_tool.py"],
                "expected_mode": "sliced",
                "required_unit": ["tests/test_cli_subprocess.py"],
                "required_e2e": [],
            },
            {
                "id": "py_06_importlib_path_ref",
                "graph": py_graph,
                "changed": ["tooling/helper_mod.py"],
                "expected_mode": "sliced",
                "required_unit": ["tests/test_helper_importlib.py"],
                "required_e2e": [],
            },
            {
                "id": "py_07_direct_test_edit",
                "graph": py_graph,
                "changed": ["tests/test_math.py"],
                "expected_mode": "sliced",
                "required_unit": ["tests/test_math.py"],
                "required_e2e": [],
            },
            {
                "id": "py_08_cs1_conftest",
                "graph": py_graph,
                "changed": ["tests/conftest.py"],
                "expected_mode": "full",
                "required_unit": list(py_graph.unit_tests),
                "required_e2e": [],
            },
            {
                "id": "py_09_cs1_pyproject",
                "graph": py_graph,
                "changed": ["pyproject.toml"],
                "expected_mode": "full",
                "required_unit": list(py_graph.unit_tests),
                "required_e2e": [],
            },
            {
                "id": "py_10_cs1_local_ci",
                "graph": py_graph,
                "changed": ["tooling/local_ci.py"],
                "expected_mode": "full",
                "required_unit": list(py_graph.unit_tests),
                "required_e2e": [],
            },
            {
                "id": "py_11_cs1_unknown_sql_ext",
                "graph": py_graph,
                "changed": ["deploy/migrate.sql"],
                "expected_mode": "full",
                "required_unit": list(py_graph.unit_tests),
                "required_e2e": [],
            },
            {
                "id": "py_12_docs_only",
                "graph": py_graph,
                "changed": ["README.md", "docs/guide.md"],
                "expected_mode": "docs_only",
                "required_unit": [],
                "required_e2e": [],
            },
            # --- Next.js / TypeScript scenarios (12) ---
            {
                "id": "ts_13_leaf_unit_only",
                "graph": ts_graph,
                "changed": ["src/lib/math.ts"],
                "expected_mode": "sliced",
                "required_unit": ["tests/unit/math.test.ts"],
                "required_e2e": [],
            },
            {
                "id": "ts_14_at_alias_transitive_e2e",
                "graph": ts_graph,
                "changed": ["src/lib/format.ts"],
                "expected_mode": "sliced",
                "required_unit": ["tests/unit/metricCard.test.tsx"],
                "required_e2e": ["tests/e2e/metrics.spec.ts"],
            },
            {
                "id": "ts_15_component_to_e2e_route",
                "graph": ts_graph,
                "changed": ["src/components/MetricCard.tsx"],
                "expected_mode": "sliced",
                "required_unit": ["tests/unit/metricCard.test.tsx"],
                "required_e2e": ["tests/e2e/metrics.spec.ts"],
            },
            {
                "id": "ts_16_route_group_stripping",
                "graph": ts_graph,
                "changed": ["src/lib/atlasData.ts"],
                "expected_mode": "sliced",
                "required_unit": ["tests/unit/atlasData.test.ts"],
                "required_e2e": ["tests/e2e/atlas.spec.ts"],
            },
            {
                "id": "ts_17_dynamic_blog_route",
                "graph": ts_graph,
                "changed": ["src/app/blog/[slug]/page.tsx"],
                "expected_mode": "sliced",
                "required_unit": [],
                "required_e2e": ["tests/e2e/blog-post.spec.ts"],
            },
            {
                "id": "ts_18_content_blog_not_docs_only",
                "graph": ts_graph,
                "changed": ["content/blog/hello.md"],
                "expected_mode": "sliced",
                "required_unit": ["tests/unit/blogIndex.test.ts"],
                "required_e2e": ["tests/e2e/blog-post.spec.ts"],
            },
            {
                "id": "ts_19_cs1_root_layout",
                "graph": ts_graph,
                "changed": ["src/app/layout.tsx"],
                "expected_mode": "full",
                "required_unit": list(ts_graph.unit_tests),
                "required_e2e": list(ts_graph.e2e_tests),
            },
            {
                "id": "ts_20_cs1_globals_css",
                "graph": ts_graph,
                "changed": ["src/app/globals.css"],
                "expected_mode": "full",
                "required_unit": list(ts_graph.unit_tests),
                "required_e2e": list(ts_graph.e2e_tests),
            },
            {
                "id": "ts_21_cs1_package_json",
                "graph": ts_graph,
                "changed": ["package.json"],
                "expected_mode": "full",
                "required_unit": list(ts_graph.unit_tests),
                "required_e2e": list(ts_graph.e2e_tests),
            },
            {
                "id": "ts_22_cs1_next_config",
                "graph": ts_graph,
                "changed": ["next.config.ts"],
                "expected_mode": "full",
                "required_unit": list(ts_graph.unit_tests),
                "required_e2e": list(ts_graph.e2e_tests),
            },
            {
                "id": "ts_23_cs1_ci_workflow",
                "graph": py_graph,
                "changed": [".github/workflows/ci.yml"],
                "expected_mode": "full",
                "required_unit": list(py_graph.unit_tests),
                "required_e2e": [],
            },
            {
                "id": "ts_24_docs_only",
                "graph": ts_graph,
                "changed": ["docs/notes.md"],
                "expected_mode": "docs_only",
                "required_unit": [],
                "required_e2e": [],
            },
        ]

        results_rows: list[dict[str, Any]] = []
        total_required = 0
        total_detected = 0
        false_negatives = 0
        mode_matches = 0
        sliced_unit_prunes: list[float] = []
        sliced_e2e_prunes: list[float] = []

        for sc in scenarios:
            res = compute_slice(sc["graph"], sc["changed"], options=options)
            sel_u = set(res["selected_unit_tests"])
            sel_e = set(res["selected_e2e_tests"])
            req_u = set(sc["required_unit"])
            req_e = set(sc["required_e2e"])
            missed_u = sorted(req_u - sel_u)
            missed_e = sorted(req_e - sel_e)
            fn_count = len(missed_u) + len(missed_e)
            req_count = len(req_u) + len(req_e)
            total_required += req_count
            total_detected += req_count - fn_count
            false_negatives += fn_count
            mode_ok = res["mode"] == sc["expected_mode"]
            if mode_ok:
                mode_matches += 1
            if res["mode"] != "full":
                sliced_unit_prunes.append(res["pruned_unit_pct"])
                if res["total_e2e_tests"] > 0:
                    sliced_e2e_prunes.append(res["pruned_e2e_pct"])
            results_rows.append({
                "id": sc["id"],
                "expected_mode": sc["expected_mode"],
                "actual_mode": res["mode"],
                "mode_ok": mode_ok,
                "missed_unit": missed_u,
                "missed_e2e": missed_e,
                "pruned_unit_pct": res["pruned_unit_pct"],
                "pruned_e2e_pct": res["pruned_e2e_pct"],
                "passed": mode_ok and fn_count == 0,
            })

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    recall = round(total_detected / total_required, 4) if total_required > 0 else 1.0
    scenarios_passed = sum(1 for r in results_rows if r["passed"])
    return {
        "schema": BENCHMARK_SCHEMA_VERSION,
        "scenarios_total": len(results_rows),
        "scenarios_passed": scenarios_passed,
        "mode_matches": mode_matches,
        "required_tests_total": total_required,
        "detected_tests_total": total_detected,
        "false_negatives": false_negatives,
        "recall": recall,
        "mean_non_full_unit_pruned_pct": round(statistics.mean(sliced_unit_prunes), 2) if sliced_unit_prunes else 0.0,
        "median_non_full_unit_pruned_pct": round(statistics.median(sliced_unit_prunes), 2) if sliced_unit_prunes else 0.0,
        "mean_non_full_e2e_pruned_pct": round(statistics.mean(sliced_e2e_prunes), 2) if sliced_e2e_prunes else 0.0,
        "median_non_full_e2e_pruned_pct": round(statistics.median(sliced_e2e_prunes), 2) if sliced_e2e_prunes else 0.0,
        "elapsed_ms": elapsed_ms,
        "scenarios": results_rows,
    }


def format_slice_summary(res: dict[str, Any]) -> str:
    lines = [
        f"ci_slice mode={res['mode']} changed={len(res['changed_files'])} "
        f"unit={len(res['selected_unit_tests'])}/{res['total_unit_tests']} (pruned {res['pruned_unit_pct']:.1f}%) "
        f"e2e={len(res['selected_e2e_tests'])}/{res['total_e2e_tests']} (pruned {res['pruned_e2e_pct']:.1f}%)",
    ]
    if res["escalation_reasons"]:
        lines.append("  escalation_reasons: " + ", ".join(res["escalation_reasons"][:10]))
    if res["selected_unit_tests"] and res["mode"] == "sliced":
        lines.append("  selected_unit_tests:")
        for t in res["selected_unit_tests"][:25]:
            w = " -> ".join(res["witness_paths"].get(t, [t]))
            lines.append(f"    - {t}  [witness: {w}]")
        if len(res["selected_unit_tests"]) > 25:
            lines.append(f"    ... +{len(res['selected_unit_tests']) - 25} more")
    if res["selected_e2e_tests"] and res["mode"] == "sliced":
        lines.append("  selected_e2e_tests:")
        for t in res["selected_e2e_tests"][:25]:
            w = " -> ".join(res["witness_paths"].get(t, [t]))
            lines.append(f"    - {t}  [witness: {w}]")
        if len(res["selected_e2e_tests"]) > 25:
            lines.append(f"    ... +{len(res['selected_e2e_tests']) - 25} more")
    return "\n".join(lines)


def format_benchmark_summary(rep: dict[str, Any]) -> str:
    lines = [
        f"ci_slice benchmark: {rep['scenarios_passed']}/{rep['scenarios_total']} scenarios passed, "
        f"recall={rep['recall'] * 100:.2f}% ({rep['detected_tests_total']}/{rep['required_tests_total']}), "
        f"false_negatives={rep['false_negatives']}, elapsed={rep['elapsed_ms']:.1f}ms",
        f"  non-full pruning: unit mean={rep['mean_non_full_unit_pruned_pct']:.1f}% "
        f"(median={rep['median_non_full_unit_pruned_pct']:.1f}%), "
        f"e2e mean={rep['mean_non_full_e2e_pruned_pct']:.1f}% "
        f"(median={rep['median_non_full_e2e_pruned_pct']:.1f}%)",
    ]
    for sc in rep["scenarios"]:
        if not sc["passed"]:
            lines.append(
                f"  [FAIL] {sc['id']}: mode={sc['actual_mode']} (expected {sc['expected_mode']}) "
                f"missed_u={sc['missed_unit']} missed_e={sc['missed_e2e']}"
            )
    return "\n".join(lines)


def format_replay_summary(rep: dict[str, Any]) -> str:
    mc = rep["mode_counts"]
    u = rep["unit_pruning_pct"]
    e = rep["e2e_pruning_pct"]
    lines = [
        f"ci_slice replay: {rep['repo']} ({rep['commits_analyzed']} commits, elapsed={rep['elapsed_ms']:.1f}ms)",
        f"  modes: full={mc['full']}, sliced={mc['sliced']}, docs_only={mc['docs_only']}",
        f"  unit pruning ({rep['total_unit_tests']} total): mean={u['mean']:.1f}% median={u['median']:.1f}% "
        f"(non-full mean={u['mean_non_full']:.1f}% median={u['median_non_full']:.1f}%)",
        f"  e2e pruning ({rep['total_e2e_tests']} total): mean={e['mean']:.1f}% median={e['median']:.1f}% "
        f"(non-full mean={e['mean_non_full']:.1f}% median={e['median_non_full']:.1f}%)",
    ]
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        description="Pure-stdlib static dependency-cone CI slicer (CS-1..CS-3)."
    )
    ap.add_argument("--repo", type=Path, default=Path("."), help="repository root (default: .)")
    ap.add_argument("--base", default=None, help="base git ref (default: origin/master or origin/main)")
    ap.add_argument("--head", default=None, help="head git ref (default: working tree against base)")
    ap.add_argument("--files", nargs="+", default=None, help="explicit repo-relative changed files")
    ap.add_argument("--benchmark", action="store_true", help="run the deterministic 24-scenario benchmark")
    ap.add_argument("--replay-commits", type=int, default=None, metavar="N", help="read-only replay of latest N commits")
    ap.add_argument("--json", action="store_true", dest="json_stdout", help="emit JSON to stdout")
    ap.add_argument("--strict", action="store_true", help="exit 1 on benchmark failure or CS-1 full escalation")
    return ap


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    try:
        if args.benchmark:
            report = run_benchmark()
            if args.json_stdout:
                sys.stdout.write(json.dumps(report, indent=2, sort_keys=True) + "\n")
            else:
                print(format_benchmark_summary(report))
            if args.strict and (
                report["false_negatives"] > 0
                or report["scenarios_passed"] < report["scenarios_total"]
            ):
                return 1
            return 0

        if args.replay_commits is not None:
            report = replay_commits(args.repo, args.replay_commits)
            if args.json_stdout:
                sys.stdout.write(json.dumps(report, indent=2, sort_keys=True) + "\n")
            else:
                print(format_replay_summary(report))
            return 0

        result = slice_repo(
            args.repo,
            base_ref=args.base,
            head_ref=args.head,
            files=args.files,
        )
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"ci_slice ERROR: {exc}", file=sys.stderr)
        return 2

    if args.json_stdout:
        sys.stdout.write(json.dumps(result, indent=2, sort_keys=True) + "\n")
    else:
        print(format_slice_summary(result))

    if args.strict and result["mode"] == "full":
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
