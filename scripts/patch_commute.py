#!/usr/bin/env python3
"""patch_commute.py - stdlib-only Read-Write Effect Cone & Commutativity Diamond Analyzer.

Detects cross-file semantic collisions between textually disjoint patches
(touched_files(A) & touched_files(B) == set()) using Python AST analysis,
bounded lexical/regex TypeScript/JavaScript structural extraction, and JSON
schema/config key-path diffing.

Includes a 36-pair deterministic synthetic benchmark (24 semantic collisions
across 4 hazard families + 12 safe commuting controls) and a strictly read-only
git history replay scanner.

Stdlib-only. Zero external runtime dependencies.
"""
from __future__ import annotations

import argparse
import ast
import hashlib
import json
import re
import subprocess
import sys
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

SCHEMA_VERSION = "patch-commute.v1"

PYTHON_EXTS = frozenset({".py", ".pyi"})
JS_TS_EXTS = frozenset({".ts", ".tsx", ".js", ".jsx", ".mts", ".cts", ".mjs", ".cjs"})
JSON_EXTS = frozenset({".json"})
SUPPORTED_EXTS = PYTHON_EXTS | JS_TS_EXTS | JSON_EXTS

_GENERIC_KEYS = frozenset({
    "id",
    "name",
    "type",
    "key",
    "value",
    "data",
    "item",
    "items",
    "error",
    "ok",
    "code",
    "msg",
    "message",
    "text",
    "url",
    "path",
    "status",
    "result",
    "meta",
    "info",
    "title",
    "label",
    "index",
    "count",
    "total",
    "list",
})

_SCREAMING_CONST_RE = re.compile(r"^[A-Z][A-Z0-9_]{3,}$")
_TS_IMPORT_RE = re.compile(
    r"""import\s+(?:type\s+)?\{([^}]+)\}\s+from\s+["']([^"']+)["']""",
    re.MULTILINE,
)
_TS_EXPORT_FN_RE = re.compile(
    r"""export\s+(?:default\s+)?(?:async\s+)?function\s+([A-Za-z_$][A-Za-z0-9_$]*)\s*(?:<[^>]*>)?\s*\(([^)]*)\)""",
    re.MULTILINE,
)
_TS_EXPORT_CONST_RE = re.compile(
    r"""export\s+const\s+([A-Za-z_$][A-Za-z0-9_$]*)(?:\s*:\s*[^=]+?)?\s*=\s*([^;\n]+(?:\n(?![ \t]*export\b)[^;\n]+)*?)\s*;""",
    re.MULTILINE,
)
_TS_EXPORT_IFACE_RE = re.compile(
    r"""export\s+(?:interface\s+([A-Za-z_$][A-Za-z0-9_$]*)(?:\s+extends\s+[^{]+)?|type\s+([A-Za-z_$][A-Za-z0-9_$]*)\s*=)\s*\{([^}]*)\}""",
    re.MULTILINE,
)
_TS_EXPORT_UNION_RE = re.compile(
    r"""export\s+type\s+([A-Za-z_$][A-Za-z0-9_$]*)\s*=\s*((?:\|?\s*["'][^"']+["']\s*)+);?""",
    re.MULTILINE,
)
_TS_IFACE_FIELD_RE = re.compile(
    r"""(?:^|[;,\n])\s*(?:readonly\s+)?([A-Za-z_$][A-Za-z0-9_$]*)(\?)?\s*:\s*([^;,\n]+)""",
    re.MULTILINE,
)
_TS_STRING_LIT_RE = re.compile(r"""["']([A-Za-z0-9_.:/-]+)["']""")
_TS_PROP_ACCESS_RE = re.compile(r"""\b([A-Za-z_$][A-Za-z0-9_$]*)\.([A-Za-z_$][A-Za-z0-9_$]*)\b""")
_TS_DESTRUCT_RE = re.compile(r"""(?:const|let|var|\()\s*\{([^}]+)\}""")
_TS_TYPE_ANNOT_RE = re.compile(r"""\b([A-Za-z_$][A-Za-z0-9_$]*)\s*:\s*([A-Z][A-Za-z0-9_$]*)""")
_TS_CALL_HEAD_RE = re.compile(r"""(?<!function\s)(?<!\.)\b([A-Za-z_$][A-Za-z0-9_$]*)\s*\(""")
_TS_KEYWORDS = frozenset({
    "if",
    "for",
    "while",
    "switch",
    "catch",
    "return",
    "typeof",
    "new",
    "function",
    "class",
    "import",
    "export",
    "const",
    "let",
    "var",
    "throw",
    "await",
    "case",
})


def _short_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:10]


def _normalize_path(path: str) -> str:
    return path.replace("\\", "/").lstrip("./")


def _module_names_for_path(path: str) -> tuple[str, str]:
    norm = _normalize_path(path)
    p = Path(norm)
    stem = p.stem
    parts = list(p.with_suffix("").parts)
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    dotted = ".".join(parts) if parts else stem
    return stem, dotted


def _module_matches(writer_stem: str, writer_dotted: str, target_mod: str | None) -> bool:
    if not target_mod:
        return True
    cleaned = target_mod.lstrip(".").replace("/", ".")
    if cleaned.endswith((".ts", ".tsx", ".js", ".jsx", ".py")):
        cleaned = cleaned.rsplit(".", 1)[0]
    if not cleaned:
        return True
    target_stem = cleaned.split(".")[-1]
    if cleaned == writer_dotted or cleaned == writer_stem:
        return True
    if writer_dotted.endswith("." + cleaned) or cleaned.endswith("." + writer_dotted):
        return True
    if target_stem == writer_stem:
        return True
    return False


def _is_specific_key(key: str) -> bool:
    if key in _GENERIC_KEYS:
        return False
    if "_" in key or "-" in key or "." in key:
        return True
    if len(key) >= 6 and any(c.isupper() for c in key[1:]):
        return True
    return len(key) >= 8


def _strip_js_comments(source: str) -> str:
    """Remove // and /* */ comments while preserving string literals."""
    out: list[str] = []
    i = 0
    n = len(source)
    in_str: str | None = None
    while i < n:
        ch = source[i]
        if in_str is not None:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(source[i + 1])
                i += 2
                continue
            if ch == in_str:
                in_str = None
            i += 1
            continue
        if ch in ('"', "'", "`"):
            in_str = ch
            out.append(ch)
            i += 1
            continue
        if ch == "/" and i + 1 < n and source[i + 1] == "/":
            i += 2
            while i < n and source[i] != "\n":
                i += 1
            continue
        if ch == "/" and i + 1 < n and source[i + 1] == "*":
            i += 2
            while i + 1 < n and not (source[i] == "*" and source[i + 1] == "/"):
                if source[i] == "\n":
                    out.append("\n")
                i += 1
            i += 2
            continue
        out.append(ch)
        i += 1
    return "".join(out)


@dataclass(frozen=True)
class FilePatch:
    """Before/after full text of one modified, added, or deleted file."""

    path: str
    before: str | None = None
    after: str | None = None


@dataclass(frozen=True)
class Patch:
    """A candidate change set over one or more files."""

    patch_id: str
    files: tuple[FilePatch, ...]

    @property
    def touched_files(self) -> frozenset[str]:
        return frozenset(_normalize_path(f.path) for f in self.files)

    @classmethod
    def from_mapping(cls, patch_id: str, mapping: dict[str, tuple[str | None, str | None]]) -> Patch:
        items = tuple(
            FilePatch(path=_normalize_path(p), before=pair[0], after=pair[1])
            for p, pair in sorted(mapping.items())
        )
        return cls(patch_id=patch_id, files=items)


@dataclass(frozen=True)
class _SigChange:
    lang: str
    file: str
    module_stem: str
    module_dotted: str
    qualname: str
    name: str
    atom: str
    deleted: bool
    old_req: int
    new_req: int
    old_total: int
    new_total: int
    old_params: tuple[str, ...]
    new_params: tuple[str, ...]
    new_kwonly_req: tuple[str, ...]
    old_kwonly_req: tuple[str, ...]
    defaults_changed_params: tuple[str, ...]
    has_vararg: bool
    has_kwarg: bool
    is_breaking_or_semantic: bool


@dataclass(frozen=True)
class _CallSite:
    lang: str
    file: str
    name: str
    resolved_mod: str | None
    resolved_name: str
    pos_arity: int
    kw_names: frozenset[str]
    has_star: bool
    has_kwstar: bool
    atom: str


@dataclass(frozen=True)
class _ConstChange:
    lang: str
    file: str
    module_stem: str
    module_dotted: str
    name: str
    atom: str
    deleted: bool
    before_elements: frozenset[str]
    after_elements: frozenset[str]


@dataclass(frozen=True)
class _ConstRead:
    lang: str
    file: str
    name: str
    resolved_mod: str | None
    resolved_name: str
    atom: str


@dataclass(frozen=True)
class _KeyChange:
    lang: str
    file: str
    module_stem: str
    module_dotted: str
    owner: str
    key: str
    path: str
    atom: str
    change_kind: str


@dataclass(frozen=True)
class _KeyRead:
    lang: str
    file: str
    key: str
    owner_hint: str | None
    imported_mods: frozenset[str]
    atom: str


@dataclass(frozen=True)
class _AllowlistDelta:
    lang: str
    file: str
    symbol: str
    module_stem: str
    before_items: frozenset[str]
    after_items: frozenset[str]
    added_items: frozenset[str]
    removed_items: frozenset[str]
    atom: str


@dataclass(frozen=True)
class _ConsumerBlock:
    lang: str
    file: str
    symbol: str
    imported_symbols: frozenset[str]
    referenced_literals: frozenset[str]
    all_file_literals: frozenset[str]


@dataclass(frozen=True)
class _ImportRead:
    lang: str
    file: str
    target_mod: str
    symbol: str
    atom: str


@dataclass(frozen=True)
class EffectCone:
    """Read-Write Effect Cone extracted from a patch."""

    reads: frozenset[str]
    writes: frozenset[str]
    symbols_changed: frozenset[str]
    sig_changes: tuple[_SigChange, ...] = field(default_factory=tuple)
    call_sites: tuple[_CallSite, ...] = field(default_factory=tuple)
    const_changes: tuple[_ConstChange, ...] = field(default_factory=tuple)
    const_reads: tuple[_ConstRead, ...] = field(default_factory=tuple)
    key_changes: tuple[_KeyChange, ...] = field(default_factory=tuple)
    key_reads: tuple[_KeyRead, ...] = field(default_factory=tuple)
    allowlist_deltas: tuple[_AllowlistDelta, ...] = field(default_factory=tuple)
    consumer_blocks: tuple[_ConsumerBlock, ...] = field(default_factory=tuple)
    import_reads: tuple[_ImportRead, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class CollisionFinding:
    """One semantic collision finding between two patches."""

    hazard_class: str
    atoms: tuple[str, ...]
    files_a: tuple[str, ...]
    files_b: tuple[str, ...]
    direction: str
    detail: str


@dataclass(frozen=True)
class CommutativityVerdict:
    """Commutativity Diamond analysis verdict for a pair of patches."""

    patch_a: str
    patch_b: str
    disjoint_files: bool
    syntactic_overlap_files: tuple[str, ...]
    verdict: str
    findings: tuple[CollisionFinding, ...]
    cone_a_reads: int
    cone_a_writes: int
    cone_b_reads: int
    cone_b_writes: int


# ---------------------------------------------------------------------------
# Python AST extraction
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _PyFuncInfo:
    qualname: str
    name: str
    pos_params: tuple[str, ...]
    req_arity: int
    total_arity: int
    kwonly_req: tuple[str, ...]
    kwonly_all: tuple[str, ...]
    defaults_by_param: dict[str, str]
    defaults_hash: str
    has_vararg: bool
    has_kwarg: bool
    returned_keys: frozenset[str]


def _extract_string_elements(node: ast.AST) -> frozenset[str]:
    """Extract string elements from a literal collection or frozenset/set/tuple/list call."""
    target = node
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id in {"frozenset", "set", "tuple", "list"}
        and len(node.args) == 1
    ):
        target = node.args[0]
    if isinstance(target, (ast.Set, ast.List, ast.Tuple)):
        items: set[str] = set()
        for elt in target.elts:
            if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                items.add(elt.value)
        return frozenset(items)
    if isinstance(target, ast.Dict):
        keys: set[str] = set()
        for k in target.keys:
            if isinstance(k, ast.Constant) and isinstance(k.value, str):
                keys.add(k.value)
        return frozenset(keys)
    return frozenset()


def _is_literal_const_expr(node: ast.AST) -> bool:
    if isinstance(node, ast.Constant):
        return True
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
        return isinstance(node.operand, ast.Constant)
    if isinstance(node, (ast.Set, ast.List, ast.Tuple)):
        return all(_is_literal_const_expr(e) for e in node.elts)
    if isinstance(node, ast.Dict):
        return all(
            (k is None or _is_literal_const_expr(k))
            for k in node.keys
        )
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id in {"frozenset", "set", "tuple", "list"}
        and len(node.args) == 1
    ):
        return _is_literal_const_expr(node.args[0])
    return False


def _extract_py_returned_dict_keys(fn_node: ast.FunctionDef | ast.AsyncFunctionDef) -> frozenset[str]:
    """Collect string literal keys emitted in dicts returned by a function."""
    local_dict_keys: dict[str, set[str]] = {}
    returned: set[str] = set()

    def _keys_from_dict_expr(expr: ast.AST) -> set[str]:
        found: set[str] = set()
        if isinstance(expr, ast.Dict):
            for k in expr.keys:
                if isinstance(k, ast.Constant) and isinstance(k.value, str):
                    found.add(k.value)
        elif (
            isinstance(expr, ast.Call)
            and isinstance(expr.func, ast.Name)
            and expr.func.id == "dict"
        ):
            for kw in expr.keywords:
                if kw.arg:
                    found.add(kw.arg)
        return found

    for stmt in ast.walk(fn_node):
        if isinstance(stmt, ast.Assign):
            keys = _keys_from_dict_expr(stmt.value)
            for tgt in stmt.targets:
                if isinstance(tgt, ast.Name) and keys:
                    local_dict_keys.setdefault(tgt.id, set()).update(keys)
                elif (
                    isinstance(tgt, ast.Subscript)
                    and isinstance(tgt.value, ast.Name)
                    and isinstance(tgt.slice, ast.Constant)
                    and isinstance(tgt.slice.value, str)
                ):
                    local_dict_keys.setdefault(tgt.value.id, set()).add(tgt.slice.value)
        elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
            keys = _keys_from_dict_expr(stmt.value)
            if isinstance(stmt.target, ast.Name) and keys:
                local_dict_keys.setdefault(stmt.target.id, set()).update(keys)
        elif isinstance(stmt, ast.Return) and stmt.value is not None:
            returned.update(_keys_from_dict_expr(stmt.value))
            if isinstance(stmt.value, ast.Name) and stmt.value.id in local_dict_keys:
                returned.update(local_dict_keys[stmt.value.id])
    return frozenset(returned)


def _extract_py_func_info(
    fn_node: ast.FunctionDef | ast.AsyncFunctionDef,
    qualname: str,
    is_method: bool,
) -> _PyFuncInfo:
    args = fn_node.args
    pos_all = [a.arg for a in args.posonlyargs] + [a.arg for a in args.args]
    if is_method and pos_all and pos_all[0] in {"self", "cls"}:
        pos_all = pos_all[1:]

    num_defaults = len(args.defaults)
    req_arity = max(0, len(pos_all) - num_defaults)
    total_arity = len(pos_all)

    defaults_by_param: dict[str, str] = {}
    if num_defaults > 0:
        default_params = pos_all[-num_defaults:]
        for pname, dnode in zip(default_params, args.defaults):
            defaults_by_param[pname] = ast.dump(dnode, include_attributes=False)

    kwonly_req: list[str] = []
    kwonly_all: list[str] = []
    for kw_arg, kw_def in zip(args.kwonlyargs, args.kw_defaults):
        kwonly_all.append(kw_arg.arg)
        if kw_def is None:
            kwonly_req.append(kw_arg.arg)
        else:
            defaults_by_param[kw_arg.arg] = ast.dump(kw_def, include_attributes=False)

    kwonly_req_t = tuple(sorted(kwonly_req))
    defaults_repr = "|".join(f"{k}={v}" for k, v in sorted(defaults_by_param.items()))
    defaults_hash = _short_hash(defaults_repr) if defaults_repr else "0000000000"

    return _PyFuncInfo(
        qualname=qualname,
        name=fn_node.name,
        pos_params=tuple(pos_all),
        req_arity=req_arity,
        total_arity=total_arity,
        kwonly_req=kwonly_req_t,
        kwonly_all=tuple(sorted(kwonly_all)),
        defaults_by_param=defaults_by_param,
        defaults_hash=defaults_hash,
        has_vararg=args.vararg is not None,
        has_kwarg=args.kwarg is not None,
        returned_keys=_extract_py_returned_dict_keys(fn_node),
    )


def _is_structured_record_class(cls_node: ast.ClassDef) -> bool:
    for base in cls_node.bases:
        if isinstance(base, ast.Name) and base.id in {"TypedDict", "NamedTuple", "BaseModel"}:
            return True
        if isinstance(base, ast.Attribute) and base.attr in {"TypedDict", "NamedTuple", "BaseModel"}:
            return True
    for dec in cls_node.decorator_list:
        if isinstance(dec, ast.Name) and dec.id == "dataclass":
            return True
        if isinstance(dec, ast.Call) and isinstance(dec.func, ast.Name) and dec.func.id == "dataclass":
            return True
        if isinstance(dec, ast.Attribute) and dec.attr == "dataclass":
            return True
        if isinstance(dec, ast.Call) and isinstance(dec.func, ast.Attribute) and dec.func.attr == "dataclass":
            return True
    return False


@dataclass
class _PySnapshot:
    consts: dict[str, tuple[str, frozenset[str]]]
    funcs: dict[str, _PyFuncInfo]
    record_fields: dict[str, frozenset[str]]
    imports: dict[str, tuple[str, str]]
    mod_aliases: dict[str, str]
    top_dumps: dict[str, str]
    method_dumps: dict[str, str]
    local_defs: set[str]
    all_string_literals: frozenset[str]


def _parse_py_snapshot(source: str | None) -> _PySnapshot | None:
    if source is None:
        return None
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return None

    consts: dict[str, tuple[str, frozenset[str]]] = {}
    funcs: dict[str, _PyFuncInfo] = {}
    record_fields: dict[str, frozenset[str]] = {}
    imports: dict[str, tuple[str, str]] = {}
    mod_aliases: dict[str, str] = {}
    top_dumps: dict[str, str] = {}
    method_dumps: dict[str, str] = {}
    local_defs: set[str] = set()
    all_lits: set[str] = set()

    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            all_lits.add(node.value)

    for idx, stmt in enumerate(tree.body):
        if isinstance(stmt, ast.ImportFrom):
            mod = stmt.module or ""
            for alias in stmt.names:
                if alias.name == "*":
                    continue
                local_name = alias.asname or alias.name
                imports[local_name] = (mod, alias.name)
            top_dumps[f"importfrom:{idx}:{mod}"] = ast.dump(stmt, include_attributes=False)
        elif isinstance(stmt, ast.Import):
            for alias in stmt.names:
                local_name = alias.asname or alias.name.split(".")[0]
                mod_aliases[local_name] = alias.name
            top_dumps[f"import:{idx}"] = ast.dump(stmt, include_attributes=False)
        elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            local_defs.add(stmt.name)
            funcs[stmt.name] = _extract_py_func_info(stmt, stmt.name, is_method=False)
            top_dumps[f"fn:{stmt.name}"] = ast.dump(stmt, include_attributes=False)
        elif isinstance(stmt, ast.ClassDef):
            local_defs.add(stmt.name)
            top_dumps[f"cls:{stmt.name}"] = ast.dump(stmt, include_attributes=False)
            if _is_structured_record_class(stmt):
                fields: set[str] = set()
                for item in stmt.body:
                    if isinstance(item, ast.AnnAssign) and isinstance(item.target, ast.Name):
                        fields.add(item.target.id)
                record_fields[stmt.name] = frozenset(fields)
            for item in stmt.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    qname = f"{stmt.name}.{item.name}"
                    funcs[qname] = _extract_py_func_info(item, qname, is_method=True)
                    method_dumps[qname] = ast.dump(item, include_attributes=False)
        elif isinstance(stmt, ast.Assign):
            for tgt in stmt.targets:
                if isinstance(tgt, ast.Name):
                    local_defs.add(tgt.id)
                    top_dumps[f"assign:{tgt.id}"] = ast.dump(stmt, include_attributes=False)
                    if _is_literal_const_expr(stmt.value) or _SCREAMING_CONST_RE.match(tgt.id):
                        val_dump = ast.dump(stmt.value, include_attributes=False)
                        elems = _extract_string_elements(stmt.value)
                        consts[tgt.id] = (val_dump, elems)
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
            local_defs.add(stmt.target.id)
            top_dumps[f"assign:{stmt.target.id}"] = ast.dump(stmt, include_attributes=False)
            if stmt.value is not None and (
                _is_literal_const_expr(stmt.value) or _SCREAMING_CONST_RE.match(stmt.target.id)
            ):
                val_dump = ast.dump(stmt.value, include_attributes=False)
                elems = _extract_string_elements(stmt.value)
                consts[stmt.target.id] = (val_dump, elems)
        else:
            top_dumps[f"stmt:{idx}"] = ast.dump(stmt, include_attributes=False)

    return _PySnapshot(
        consts=consts,
        funcs=funcs,
        record_fields=record_fields,
        imports=imports,
        mod_aliases=mod_aliases,
        top_dumps=top_dumps,
        method_dumps=method_dumps,
        local_defs=local_defs,
        all_string_literals=frozenset(all_lits),
    )


def _collect_py_reads_from_node(
    node: ast.AST,
    *,
    file_path: str,
    snap: _PySnapshot,
    reads_out: set[str],
    call_sites_out: list[_CallSite],
    const_reads_out: list[_ConstRead],
    key_reads_out: list[_KeyRead],
) -> set[str]:
    """Collect calls, constant reads, subscript keys, and string literals in a modified AST node."""
    imported_mods = frozenset(
        [m for m, _ in snap.imports.values() if m] + list(snap.mod_aliases.values())
    )
    var_origin: dict[str, str] = {}
    var_type: dict[str, str] = {}
    referenced_lits: set[str] = set()

    # Pass 1: track local variable provenance (x = callee(...)) and type annotations (x: Rec)
    for sub in ast.walk(node):
        if isinstance(sub, ast.arg) and sub.annotation is not None:
            if isinstance(sub.annotation, ast.Name):
                var_type[sub.arg] = sub.annotation.id
        elif isinstance(sub, ast.Assign) and isinstance(sub.value, ast.Call):
            callee_name = None
            if isinstance(sub.value.func, ast.Name):
                _, orig = snap.imports.get(sub.value.func.id, ("", sub.value.func.id))
                callee_name = orig
            elif isinstance(sub.value.func, ast.Attribute):
                callee_name = sub.value.func.attr
            if callee_name:
                for tgt in sub.targets:
                    if isinstance(tgt, ast.Name):
                        var_origin[tgt.id] = callee_name
        elif isinstance(sub, ast.AnnAssign) and isinstance(sub.target, ast.Name):
            if isinstance(sub.annotation, ast.Name):
                var_type[sub.target.id] = sub.annotation.id
            if isinstance(sub.value, ast.Call):
                if isinstance(sub.value.func, ast.Name):
                    _, orig = snap.imports.get(sub.value.func.id, ("", sub.value.func.id))
                    var_origin[sub.target.id] = orig
                elif isinstance(sub.value.func, ast.Attribute):
                    var_origin[sub.target.id] = sub.value.func.attr

    # Pass 2: collect reads
    for sub in ast.walk(node):
        if isinstance(sub, ast.Constant) and isinstance(sub.value, str):
            referenced_lits.add(sub.value)

        if isinstance(sub, ast.Call):
            has_star = any(isinstance(a, ast.Starred) for a in sub.args)
            pos_arity = sum(1 for a in sub.args if not isinstance(a, ast.Starred))
            has_kwstar = any(kw.arg is None for kw in sub.keywords)
            kw_names = frozenset(kw.arg for kw in sub.keywords if kw.arg is not None)

            if isinstance(sub.func, ast.Name):
                local_name = sub.func.id
                if local_name in snap.imports:
                    rmod, rname = snap.imports[local_name]
                else:
                    rmod, rname = None, local_name
                atom = f"call:{rname}:{pos_arity}"
                reads_out.add(atom)
                call_sites_out.append(
                    _CallSite(
                        lang="python",
                        file=file_path,
                        name=local_name,
                        resolved_mod=rmod,
                        resolved_name=rname,
                        pos_arity=pos_arity,
                        kw_names=kw_names,
                        has_star=has_star,
                        has_kwstar=has_kwstar,
                        atom=atom,
                    )
                )
            elif isinstance(sub.func, ast.Attribute):
                attr = sub.func.attr
                if isinstance(sub.func.value, ast.Name):
                    base_id = sub.func.value.id
                    if base_id in snap.mod_aliases:
                        rmod = snap.mod_aliases[base_id]
                        atom = f"call:{attr}:{pos_arity}"
                        reads_out.add(atom)
                        call_sites_out.append(
                            _CallSite(
                                lang="python",
                                file=file_path,
                                name=f"{base_id}.{attr}",
                                resolved_mod=rmod,
                                resolved_name=attr,
                                pos_arity=pos_arity,
                                kw_names=kw_names,
                                has_star=has_star,
                                has_kwstar=has_kwstar,
                                atom=atom,
                            )
                        )
                    elif attr in {"get", "pop"} and sub.args:
                        first_arg = sub.args[0]
                        if isinstance(first_arg, ast.Constant) and isinstance(first_arg.value, str):
                            k = first_arg.value
                            owner_hint = var_origin.get(base_id) or var_type.get(base_id)
                            atom = f"sub_key:{k}"
                            reads_out.add(atom)
                            if owner_hint:
                                reads_out.add(f"dict_key:{owner_hint}:{k}")
                            key_reads_out.append(
                                _KeyRead(
                                    lang="python",
                                    file=file_path,
                                    key=k,
                                    owner_hint=owner_hint,
                                    imported_mods=imported_mods,
                                    atom=atom,
                                )
                            )
                    else:
                        atom = f"call:{attr}:{pos_arity}"
                        reads_out.add(atom)
                        call_sites_out.append(
                            _CallSite(
                                lang="python",
                                file=file_path,
                                name=attr,
                                resolved_mod=None,
                                resolved_name=attr,
                                pos_arity=pos_arity,
                                kw_names=kw_names,
                                has_star=has_star,
                                has_kwstar=has_kwstar,
                                atom=atom,
                            )
                        )

        elif isinstance(sub, ast.Subscript) and isinstance(sub.ctx, ast.Load):
            if isinstance(sub.slice, ast.Constant) and isinstance(sub.slice.value, str):
                k = sub.slice.value
                owner_hint = None
                if isinstance(sub.value, ast.Name):
                    owner_hint = var_origin.get(sub.value.id) or var_type.get(sub.value.id)
                atom = f"sub_key:{k}"
                reads_out.add(atom)
                if owner_hint:
                    reads_out.add(f"dict_key:{owner_hint}:{k}")
                key_reads_out.append(
                    _KeyRead(
                        lang="python",
                        file=file_path,
                        key=k,
                        owner_hint=owner_hint,
                        imported_mods=imported_mods,
                        atom=atom,
                    )
                )

        elif isinstance(sub, ast.Compare):
            if (
                isinstance(sub.left, ast.Constant)
                and isinstance(sub.left.value, str)
                and any(isinstance(op, (ast.In, ast.NotIn)) for op in sub.ops)
            ):
                k = sub.left.value
                owner_hint = None
                if sub.comparators and isinstance(sub.comparators[0], ast.Name):
                    comp_id = sub.comparators[0].id
                    owner_hint = var_origin.get(comp_id) or var_type.get(comp_id)
                atom = f"sub_key:{k}"
                reads_out.add(atom)
                key_reads_out.append(
                    _KeyRead(
                        lang="python",
                        file=file_path,
                        key=k,
                        owner_hint=owner_hint,
                        imported_mods=imported_mods,
                        atom=atom,
                    )
                )

        elif isinstance(sub, ast.Attribute) and isinstance(sub.ctx, ast.Load):
            if isinstance(sub.value, ast.Name):
                base_id = sub.value.id
                if base_id in snap.mod_aliases:
                    rmod = snap.mod_aliases[base_id]
                    atom = f"read_const:{sub.attr}"
                    reads_out.add(atom)
                    const_reads_out.append(
                        _ConstRead(
                            lang="python",
                            file=file_path,
                            name=f"{base_id}.{sub.attr}",
                            resolved_mod=rmod,
                            resolved_name=sub.attr,
                            atom=atom,
                        )
                    )
                elif base_id in var_type or base_id in var_origin:
                    owner_hint = var_type.get(base_id) or var_origin.get(base_id)
                    atom = f"sub_key:{sub.attr}"
                    reads_out.add(atom)
                    key_reads_out.append(
                        _KeyRead(
                            lang="python",
                            file=file_path,
                            key=sub.attr,
                            owner_hint=owner_hint,
                            imported_mods=imported_mods,
                            atom=atom,
                        )
                    )

        elif isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Load):
            nid = sub.id
            if nid in snap.imports:
                rmod, rname = snap.imports[nid]
                atom = f"read_const:{rname}"
                reads_out.add(atom)
                const_reads_out.append(
                    _ConstRead(
                        lang="python",
                        file=file_path,
                        name=nid,
                        resolved_mod=rmod,
                        resolved_name=rname,
                        atom=atom,
                    )
                )
            elif nid not in snap.local_defs and _SCREAMING_CONST_RE.match(nid):
                atom = f"read_const:{nid}"
                reads_out.add(atom)
                const_reads_out.append(
                    _ConstRead(
                        lang="python",
                        file=file_path,
                        name=nid,
                        resolved_mod=None,
                        resolved_name=nid,
                        atom=atom,
                    )
                )

    return referenced_lits


def _extract_py_file_effects(
    fp: FilePatch,
    *,
    reads: set[str],
    writes: set[str],
    symbols_changed: set[str],
    sig_changes: list[_SigChange],
    call_sites: list[_CallSite],
    const_changes: list[_ConstChange],
    const_reads: list[_ConstRead],
    key_changes: list[_KeyChange],
    key_reads: list[_KeyRead],
    allowlist_deltas: list[_AllowlistDelta],
    consumer_blocks: list[_ConsumerBlock],
    import_reads: list[_ImportRead],
) -> None:
    stem, dotted = _module_names_for_path(fp.path)
    before = _parse_py_snapshot(fp.before)
    after = _parse_py_snapshot(fp.after)

    b_consts = before.consts if before else {}
    a_consts = after.consts if after else {}
    for cname in sorted(set(b_consts) | set(a_consts)):
        b_pair = b_consts.get(cname)
        a_pair = a_consts.get(cname)
        if b_pair == a_pair:
            continue
        atom = f"const:{stem}:{cname}"
        writes.add(atom)
        symbols_changed.add(f"{stem}.{cname}")
        b_elems = b_pair[1] if b_pair else frozenset()
        a_elems = a_pair[1] if a_pair else frozenset()
        const_changes.append(
            _ConstChange(
                lang="python",
                file=fp.path,
                module_stem=stem,
                module_dotted=dotted,
                name=cname,
                atom=atom,
                deleted=a_pair is None,
                before_elements=b_elems,
                after_elements=a_elems,
            )
        )
        if b_elems and a_elems and b_elems != a_elems:
            allowlist_deltas.append(
                _AllowlistDelta(
                    lang="python",
                    file=fp.path,
                    symbol=cname,
                    module_stem=stem,
                    before_items=b_elems,
                    after_items=a_elems,
                    added_items=a_elems - b_elems,
                    removed_items=b_elems - a_elems,
                    atom=atom,
                )
            )

    b_funcs = before.funcs if before else {}
    a_funcs = after.funcs if after else {}
    for qname in sorted(set(b_funcs) | set(a_funcs)):
        bf = b_funcs.get(qname)
        af = a_funcs.get(qname)
        if bf is None and af is not None:
            # Brand new function added; does not break existing callers.
            continue
        if bf is not None and af is None:
            atom = (
                f"sig:{qname}:({bf.req_arity},{bf.total_arity},"
                f"{','.join(bf.kwonly_req)},{bf.defaults_hash})"
            )
            writes.add(atom)
            symbols_changed.add(f"{stem}.{qname}")
            sig_changes.append(
                _SigChange(
                    lang="python",
                    file=fp.path,
                    module_stem=stem,
                    module_dotted=dotted,
                    qualname=qname,
                    name=bf.name,
                    atom=atom,
                    deleted=True,
                    old_req=bf.req_arity,
                    new_req=0,
                    old_total=bf.total_arity,
                    new_total=0,
                    old_params=bf.pos_params,
                    new_params=(),
                    new_kwonly_req=(),
                    old_kwonly_req=bf.kwonly_req,
                    defaults_changed_params=(),
                    has_vararg=False,
                    has_kwarg=False,
                    is_breaking_or_semantic=True,
                )
            )
            continue

        assert bf is not None and af is not None
        sig_changed = (
            bf.pos_params != af.pos_params
            or bf.req_arity != af.req_arity
            or bf.total_arity != af.total_arity
            or bf.kwonly_req != af.kwonly_req
            or bf.kwonly_all != af.kwonly_all
            or bf.defaults_hash != af.defaults_hash
        )
        if sig_changed:
            defaults_changed = tuple(
                sorted(
                    p
                    for p in (set(bf.defaults_by_param) & set(af.defaults_by_param))
                    if bf.defaults_by_param[p] != af.defaults_by_param[p]
                )
            )
            shared_len = min(len(bf.pos_params), len(af.pos_params))
            renamed_existing = bf.pos_params[:shared_len] != af.pos_params[:shared_len]
            removed_param = af.total_arity < bf.total_arity or bool(
                set(bf.kwonly_all) - set(af.kwonly_all)
            )
            req_increased = af.req_arity > bf.req_arity
            new_kw_req = bool(set(af.kwonly_req) - set(bf.kwonly_req))
            is_breaking = (
                req_increased
                or removed_param
                or renamed_existing
                or new_kw_req
                or bool(defaults_changed)
            )
            atom = (
                f"sig:{qname}:({af.req_arity},{af.total_arity},"
                f"{','.join(af.kwonly_req)},{af.defaults_hash})"
            )
            writes.add(atom)
            symbols_changed.add(f"{stem}.{qname}")
            sig_changes.append(
                _SigChange(
                    lang="python",
                    file=fp.path,
                    module_stem=stem,
                    module_dotted=dotted,
                    qualname=qname,
                    name=af.name,
                    atom=atom,
                    deleted=False,
                    old_req=bf.req_arity,
                    new_req=af.req_arity,
                    old_total=bf.total_arity,
                    new_total=af.total_arity,
                    old_params=bf.pos_params,
                    new_params=af.pos_params,
                    new_kwonly_req=af.kwonly_req,
                    old_kwonly_req=bf.kwonly_req,
                    defaults_changed_params=defaults_changed,
                    has_vararg=af.has_vararg,
                    has_kwarg=af.has_kwarg,
                    is_breaking_or_semantic=is_breaking,
                )
            )

        removed_keys = bf.returned_keys - af.returned_keys
        for k in sorted(removed_keys):
            atom = f"dict_key:{qname}:{k}"
            writes.add(atom)
            symbols_changed.add(f"{stem}.{qname}.{k}")
            key_changes.append(
                _KeyChange(
                    lang="python",
                    file=fp.path,
                    module_stem=stem,
                    module_dotted=dotted,
                    owner=qname,
                    key=k,
                    path=k,
                    atom=atom,
                    change_kind="removed_or_renamed",
                )
            )

    b_recs = before.record_fields if before else {}
    a_recs = after.record_fields if after else {}
    for cls_name in sorted(set(b_recs) & set(a_recs)):
        removed_fields = b_recs[cls_name] - a_recs[cls_name]
        for fld in sorted(removed_fields):
            atom = f"dict_key:{cls_name}:{fld}"
            writes.add(atom)
            symbols_changed.add(f"{stem}.{cls_name}.{fld}")
            key_changes.append(
                _KeyChange(
                    lang="python",
                    file=fp.path,
                    module_stem=stem,
                    module_dotted=dotted,
                    owner=cls_name,
                    key=fld,
                    path=fld,
                    atom=atom,
                    change_kind="record_field_removed",
                )
            )

    # Extract reads from newly added or modified AST nodes in `after`
    if after is None or fp.after is None:
        return
    try:
        after_tree = ast.parse(fp.after)
    except SyntaxError:
        return

    b_top = before.top_dumps if before else {}
    b_meth = before.method_dumps if before else {}
    b_imports = before.imports if before else {}

    for local_name, (rmod, rname) in after.imports.items():
        if b_imports.get(local_name) != (rmod, rname):
            iatom = f"import:{rmod}:{rname}"
            reads.add(iatom)
            import_reads.append(
                _ImportRead(
                    lang="python",
                    file=fp.path,
                    target_mod=rmod,
                    symbol=rname,
                    atom=iatom,
                )
            )

    imported_sym_names = frozenset(rname for _, rname in after.imports.values())

    for idx, stmt in enumerate(after_tree.body):
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            key = f"fn:{stmt.name}"
            if b_top.get(key) != after.top_dumps.get(key):
                lits = _collect_py_reads_from_node(
                    stmt,
                    file_path=fp.path,
                    snap=after,
                    reads_out=reads,
                    call_sites_out=call_sites,
                    const_reads_out=const_reads,
                    key_reads_out=key_reads,
                )
                consumer_blocks.append(
                    _ConsumerBlock(
                        lang="python",
                        file=fp.path,
                        symbol=stmt.name,
                        imported_symbols=imported_sym_names,
                        referenced_literals=frozenset(lits),
                        all_file_literals=after.all_string_literals,
                    )
                )
        elif isinstance(stmt, ast.ClassDef):
            key = f"cls:{stmt.name}"
            if b_top.get(key) != after.top_dumps.get(key):
                for item in stmt.body:
                    if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        qname = f"{stmt.name}.{item.name}"
                        if b_meth.get(qname) != after.method_dumps.get(qname):
                            lits = _collect_py_reads_from_node(
                                item,
                                file_path=fp.path,
                                snap=after,
                                reads_out=reads,
                                call_sites_out=call_sites,
                                const_reads_out=const_reads,
                                key_reads_out=key_reads,
                            )
                            consumer_blocks.append(
                                _ConsumerBlock(
                                    lang="python",
                                    file=fp.path,
                                    symbol=qname,
                                    imported_symbols=imported_sym_names,
                                    referenced_literals=frozenset(lits),
                                    all_file_literals=after.all_string_literals,
                                )
                            )
        elif isinstance(stmt, ast.Assign):
            changed = any(
                isinstance(t, ast.Name) and b_top.get(f"assign:{t.id}") != after.top_dumps.get(f"assign:{t.id}")
                for t in stmt.targets
            )
            if changed:
                lits = _collect_py_reads_from_node(
                    stmt,
                    file_path=fp.path,
                    snap=after,
                    reads_out=reads,
                    call_sites_out=call_sites,
                    const_reads_out=const_reads,
                    key_reads_out=key_reads,
                )
                sym = stmt.targets[0].id if stmt.targets and isinstance(stmt.targets[0], ast.Name) else f"assign_{idx}"
                consumer_blocks.append(
                    _ConsumerBlock(
                        lang="python",
                        file=fp.path,
                        symbol=sym,
                        imported_symbols=imported_sym_names,
                        referenced_literals=frozenset(lits),
                        all_file_literals=after.all_string_literals,
                    )
                )
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
            key = f"assign:{stmt.target.id}"
            if b_top.get(key) != after.top_dumps.get(key):
                lits = _collect_py_reads_from_node(
                    stmt,
                    file_path=fp.path,
                    snap=after,
                    reads_out=reads,
                    call_sites_out=call_sites,
                    const_reads_out=const_reads,
                    key_reads_out=key_reads,
                )
                consumer_blocks.append(
                    _ConsumerBlock(
                        lang="python",
                        file=fp.path,
                        symbol=stmt.target.id,
                        imported_symbols=imported_sym_names,
                        referenced_literals=frozenset(lits),
                        all_file_literals=after.all_string_literals,
                    )
                )
        elif not isinstance(stmt, (ast.Import, ast.ImportFrom)):
            key = f"stmt:{idx}"
            if b_top.get(key) != after.top_dumps.get(key):
                lits = _collect_py_reads_from_node(
                    stmt,
                    file_path=fp.path,
                    snap=after,
                    reads_out=reads,
                    call_sites_out=call_sites,
                    const_reads_out=const_reads,
                    key_reads_out=key_reads,
                )
                consumer_blocks.append(
                    _ConsumerBlock(
                        lang="python",
                        file=fp.path,
                        symbol=key,
                        imported_symbols=imported_sym_names,
                        referenced_literals=frozenset(lits),
                        all_file_literals=after.all_string_literals,
                    )
                )


# ---------------------------------------------------------------------------
# TypeScript / JavaScript structural extraction
# ---------------------------------------------------------------------------


def _split_top_level_args(arg_str: str) -> list[str]:
    parts: list[str] = []
    cur: list[str] = []
    depth = 0
    in_str: str | None = None
    i = 0
    while i < len(arg_str):
        ch = arg_str[i]
        if in_str is not None:
            cur.append(ch)
            if ch == "\\" and i + 1 < len(arg_str):
                cur.append(arg_str[i + 1])
                i += 2
                continue
            if ch == in_str:
                in_str = None
            i += 1
            continue
        if ch in ('"', "'", "`"):
            in_str = ch
            cur.append(ch)
        elif ch in "([{<":
            depth += 1
            cur.append(ch)
        elif ch in ")]}>":
            depth = max(0, depth - 1)
            cur.append(ch)
        elif ch == "," and depth == 0:
            part = "".join(cur).strip()
            if part:
                parts.append(part)
            cur = []
        else:
            cur.append(ch)
        i += 1
    tail = "".join(cur).strip()
    if tail:
        parts.append(tail)
    return parts


def _parse_ts_params(param_str: str) -> tuple[int, int, tuple[str, ...], bool]:
    raw_params = _split_top_level_args(param_str)
    req = 0
    names: list[str] = []
    has_rest = False
    for raw in raw_params:
        p = raw.strip()
        if not p:
            continue
        if p.startswith("..."):
            has_rest = True
            p = p[3:].strip()
        has_default = "=" in p
        head = p.split("=", 1)[0].split(":", 1)[0].strip()
        is_opt = head.endswith("?") or has_default or has_rest
        clean_name = head.rstrip("?").strip()
        names.append(clean_name)
        if not is_opt:
            req += 1
    return req, len(names), tuple(names), has_rest


def _extract_balanced_call_args(text: str, open_paren_idx: int) -> str | None:
    depth = 0
    in_str: str | None = None
    i = open_paren_idx
    n = len(text)
    while i < n:
        ch = text[i]
        if in_str is not None:
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == in_str:
                in_str = None
            i += 1
            continue
        if ch in ('"', "'", "`"):
            in_str = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return text[open_paren_idx + 1 : i]
        i += 1
    return None


@dataclass
class _TsSnapshot:
    funcs: dict[str, tuple[int, int, tuple[str, ...], bool, str]]
    consts: dict[str, tuple[str, frozenset[str]]]
    interfaces: dict[str, dict[str, bool]]
    unions: dict[str, frozenset[str]]
    imports: dict[str, tuple[str, str]]
    lines: list[str]
    all_lits: frozenset[str]


def _parse_ts_snapshot(source: str | None) -> _TsSnapshot | None:
    if source is None:
        return None
    clean = _strip_js_comments(source)

    funcs: dict[str, tuple[int, int, tuple[str, ...], bool, str]] = {}
    for m in _TS_EXPORT_FN_RE.finditer(clean):
        name = m.group(1)
        req, total, names, has_rest = _parse_ts_params(m.group(2))
        p_hash = _short_hash(",".join(names) + f"|{req}|{total}")
        funcs[name] = (req, total, names, has_rest, p_hash)

    consts: dict[str, tuple[str, frozenset[str]]] = {}
    for m in _TS_EXPORT_CONST_RE.finditer(clean):
        name = m.group(1)
        rhs = re.sub(r"\s+", " ", m.group(2).strip())
        elems = frozenset(_TS_STRING_LIT_RE.findall(rhs)) if any(c in rhs for c in "[{") else frozenset()
        consts[name] = (_short_hash(rhs), elems)

    interfaces: dict[str, dict[str, bool]] = {}
    for m in _TS_EXPORT_IFACE_RE.finditer(clean):
        tname = m.group(1) or m.group(2)
        body = m.group(3)
        fields: dict[str, bool] = {}
        for fm in _TS_IFACE_FIELD_RE.finditer(body):
            fields[fm.group(1)] = fm.group(2) == "?"
        if tname:
            interfaces[tname] = fields

    unions: dict[str, frozenset[str]] = {}
    for m in _TS_EXPORT_UNION_RE.finditer(clean):
        tname = m.group(1)
        members = frozenset(_TS_STRING_LIT_RE.findall(m.group(2)))
        if len(members) >= 2:
            unions[tname] = members

    imports: dict[str, tuple[str, str]] = {}
    for m in _TS_IMPORT_RE.finditer(clean):
        raw_syms = m.group(1)
        mod_path = m.group(2)
        for item in raw_syms.split(","):
            tok = item.strip()
            if not tok:
                continue
            if tok.startswith("type "):
                tok = tok[5:].strip()
            if " as " in tok:
                orig, alias = [t.strip() for t in tok.split(" as ", 1)]
            else:
                orig = alias = tok
            if alias:
                imports[alias] = (mod_path, orig)

    all_lits = frozenset(_TS_STRING_LIT_RE.findall(clean))
    return _TsSnapshot(
        funcs=funcs,
        consts=consts,
        interfaces=interfaces,
        unions=unions,
        imports=imports,
        lines=clean.splitlines(),
        all_lits=all_lits,
    )


def _extract_ts_file_effects(
    fp: FilePatch,
    *,
    reads: set[str],
    writes: set[str],
    symbols_changed: set[str],
    sig_changes: list[_SigChange],
    call_sites: list[_CallSite],
    const_changes: list[_ConstChange],
    const_reads: list[_ConstRead],
    key_changes: list[_KeyChange],
    key_reads: list[_KeyRead],
    allowlist_deltas: list[_AllowlistDelta],
    consumer_blocks: list[_ConsumerBlock],
    import_reads: list[_ImportRead],
) -> None:
    stem, dotted = _module_names_for_path(fp.path)
    before = _parse_ts_snapshot(fp.before)
    after = _parse_ts_snapshot(fp.after)

    b_funcs = before.funcs if before else {}
    a_funcs = after.funcs if after else {}
    for fname in sorted(set(b_funcs) | set(a_funcs)):
        bf = b_funcs.get(fname)
        af = a_funcs.get(fname)
        if bf is None and af is not None:
            continue
        if bf is not None and af is None:
            atom = f"ts_sig:{fname}:({bf[0]},{bf[1]},{bf[4]})"
            writes.add(atom)
            symbols_changed.add(f"{stem}.{fname}")
            sig_changes.append(
                _SigChange(
                    lang="ts",
                    file=fp.path,
                    module_stem=stem,
                    module_dotted=dotted,
                    qualname=fname,
                    name=fname,
                    atom=atom,
                    deleted=True,
                    old_req=bf[0],
                    new_req=0,
                    old_total=bf[1],
                    new_total=0,
                    old_params=bf[2],
                    new_params=(),
                    new_kwonly_req=(),
                    old_kwonly_req=(),
                    defaults_changed_params=(),
                    has_vararg=False,
                    has_kwarg=False,
                    is_breaking_or_semantic=True,
                )
            )
            continue
        assert bf is not None and af is not None
        if bf != af:
            is_breaking = af[0] > bf[0] or af[1] < bf[1] or bf[2][: min(len(bf[2]), len(af[2]))] != af[2][: min(len(bf[2]), len(af[2]))]
            atom = f"ts_sig:{fname}:({af[0]},{af[1]},{af[4]})"
            writes.add(atom)
            symbols_changed.add(f"{stem}.{fname}")
            sig_changes.append(
                _SigChange(
                    lang="ts",
                    file=fp.path,
                    module_stem=stem,
                    module_dotted=dotted,
                    qualname=fname,
                    name=fname,
                    atom=atom,
                    deleted=False,
                    old_req=bf[0],
                    new_req=af[0],
                    old_total=bf[1],
                    new_total=af[1],
                    old_params=bf[2],
                    new_params=af[2],
                    new_kwonly_req=(),
                    old_kwonly_req=(),
                    defaults_changed_params=(),
                    has_vararg=af[3],
                    has_kwarg=False,
                    is_breaking_or_semantic=is_breaking,
                )
            )

    b_consts = before.consts if before else {}
    a_consts = after.consts if after else {}
    for cname in sorted(set(b_consts) | set(a_consts)):
        bc = b_consts.get(cname)
        ac = a_consts.get(cname)
        if bc == ac:
            continue
        atom = f"ts_const:{stem}:{cname}"
        writes.add(atom)
        symbols_changed.add(f"{stem}.{cname}")
        b_elems = bc[1] if bc else frozenset()
        a_elems = ac[1] if ac else frozenset()
        const_changes.append(
            _ConstChange(
                lang="ts",
                file=fp.path,
                module_stem=stem,
                module_dotted=dotted,
                name=cname,
                atom=atom,
                deleted=ac is None,
                before_elements=b_elems,
                after_elements=a_elems,
            )
        )
        if b_elems and a_elems and b_elems != a_elems:
            allowlist_deltas.append(
                _AllowlistDelta(
                    lang="ts",
                    file=fp.path,
                    symbol=cname,
                    module_stem=stem,
                    before_items=b_elems,
                    after_items=a_elems,
                    added_items=a_elems - b_elems,
                    removed_items=b_elems - a_elems,
                    atom=atom,
                )
            )

    b_ifaces = before.interfaces if before else {}
    a_ifaces = after.interfaces if after else {}
    for tname in sorted(set(b_ifaces) & set(a_ifaces)):
        b_fields = b_ifaces[tname]
        a_fields = a_ifaces[tname]
        for fld in sorted(set(b_fields) - set(a_fields)):
            atom = f"ts_field:{tname}:{fld}"
            writes.add(atom)
            symbols_changed.add(f"{stem}.{tname}.{fld}")
            key_changes.append(
                _KeyChange(
                    lang="ts",
                    file=fp.path,
                    module_stem=stem,
                    module_dotted=dotted,
                    owner=tname,
                    key=fld,
                    path=fld,
                    atom=atom,
                    change_kind="ts_interface_field_removed",
                )
            )

    b_unions = before.unions if before else {}
    a_unions = after.unions if after else {}
    for uname in sorted(set(b_unions) & set(a_unions)):
        bu = b_unions[uname]
        au = a_unions[uname]
        if bu != au:
            atom = f"ts_union:{stem}:{uname}"
            writes.add(atom)
            symbols_changed.add(f"{stem}.{uname}")
            allowlist_deltas.append(
                _AllowlistDelta(
                    lang="ts",
                    file=fp.path,
                    symbol=uname,
                    module_stem=stem,
                    before_items=bu,
                    after_items=au,
                    added_items=au - bu,
                    removed_items=bu - au,
                    atom=atom,
                )
            )

    if after is None:
        return

    b_imports = before.imports if before else {}
    for alias, (mod_path, orig) in after.imports.items():
        if b_imports.get(alias) != (mod_path, orig):
            iatom = f"import:{mod_path}:{orig}"
            reads.add(iatom)
            import_reads.append(
                _ImportRead(
                    lang="ts",
                    file=fp.path,
                    target_mod=mod_path,
                    symbol=orig,
                    atom=iatom,
                )
            )

    # Identify added/changed lines in `after`
    b_line_set = set(before.lines) if before else set()
    changed_lines = [ln for ln in after.lines if ln not in b_line_set]
    changed_text = "\n".join(changed_lines)
    full_clean = "\n".join(after.lines)

    imported_mods = frozenset(mod for mod, _ in after.imports.values())
    imported_syms = frozenset(orig for _, orig in after.imports.values())

    var_types: dict[str, str] = {}
    for m in _TS_TYPE_ANNOT_RE.finditer(full_clean):
        var_types[m.group(1)] = m.group(2)

    # Calls in changed lines
    for m in _TS_CALL_HEAD_RE.finditer(changed_text):
        callee = m.group(1)
        if callee in _TS_KEYWORDS:
            continue
        open_idx = m.end() - 1
        args_str = _extract_balanced_call_args(changed_text, open_idx)
        if args_str is None:
            continue
        parsed_args = _split_top_level_args(args_str)
        has_spread = any(a.startswith("...") for a in parsed_args)
        pos_arity = sum(1 for a in parsed_args if not a.startswith("..."))
        if callee in after.imports:
            rmod, rname = after.imports[callee]
        else:
            rmod, rname = None, callee
        atom = f"ts_call:{rname}:{pos_arity}"
        reads.add(atom)
        call_sites.append(
            _CallSite(
                lang="ts",
                file=fp.path,
                name=callee,
                resolved_mod=rmod,
                resolved_name=rname,
                pos_arity=pos_arity,
                kw_names=frozenset(),
                has_star=has_spread,
                has_kwstar=False,
                atom=atom,
            )
        )

    # Property accesses and destructuring in changed lines
    for m in _TS_PROP_ACCESS_RE.finditer(changed_text):
        obj_name, prop = m.group(1), m.group(2)
        if obj_name in {"console", "Math", "Object", "Array", "JSON", "Promise", "Number", "String"}:
            continue
        owner_hint = var_types.get(obj_name)
        atom = f"ts_prop:{prop}"
        reads.add(atom)
        if owner_hint:
            reads.add(f"ts_field:{owner_hint}:{prop}")
        key_reads.append(
            _KeyRead(
                lang="ts",
                file=fp.path,
                key=prop,
                owner_hint=owner_hint,
                imported_mods=imported_mods,
                atom=atom,
            )
        )

    for m in _TS_DESTRUCT_RE.finditer(changed_text):
        body = m.group(1)
        for tok in body.split(","):
            field_part = tok.strip().split(":", 1)[0].split("=", 1)[0].strip()
            if field_part and re.match(r"^[A-Za-z_$][A-Za-z0-9_$]*$", field_part):
                atom = f"ts_prop:{field_part}"
                reads.add(atom)
                key_reads.append(
                    _KeyRead(
                        lang="ts",
                        file=fp.path,
                        key=field_part,
                        owner_hint=None,
                        imported_mods=imported_mods,
                        atom=atom,
                    )
                )

    # Imported constant/identifier reads in changed lines
    for alias, (rmod, rname) in after.imports.items():
        if re.search(rf"\b{re.escape(alias)}\b", changed_text):
            atom = f"ts_read_const:{rname}"
            reads.add(atom)
            const_reads.append(
                _ConstRead(
                    lang="ts",
                    file=fp.path,
                    name=alias,
                    resolved_mod=rmod,
                    resolved_name=rname,
                    atom=atom,
                )
            )

    if changed_lines:
        changed_lits = frozenset(_TS_STRING_LIT_RE.findall(changed_text))
        consumer_blocks.append(
            _ConsumerBlock(
                lang="ts",
                file=fp.path,
                symbol=stem,
                imported_symbols=imported_syms,
                referenced_literals=changed_lits | after.all_lits,
                all_file_literals=after.all_lits,
            )
        )


# ---------------------------------------------------------------------------
# JSON schema/config extraction
# ---------------------------------------------------------------------------


def _flatten_json(
    obj: Any,
    prefix: str,
    paths_out: dict[str, Any],
    enums_out: dict[str, frozenset[str]],
) -> None:
    if isinstance(obj, dict):
        for k, v in obj.items():
            full = f"{prefix}.{k}" if prefix else str(k)
            paths_out[full] = v
            _flatten_json(v, full, paths_out, enums_out)
    elif isinstance(obj, list):
        if len(obj) >= 2 and all(isinstance(item, str) for item in obj):
            enums_out[prefix or "$"] = frozenset(obj)


def _extract_json_file_effects(
    fp: FilePatch,
    *,
    writes: set[str],
    symbols_changed: set[str],
    key_changes: list[_KeyChange],
    allowlist_deltas: list[_AllowlistDelta],
) -> None:
    stem, dotted = _module_names_for_path(fp.path)
    b_paths: dict[str, Any] = {}
    a_paths: dict[str, Any] = {}
    b_enums: dict[str, frozenset[str]] = {}
    a_enums: dict[str, frozenset[str]] = {}

    if fp.before is not None:
        try:
            _flatten_json(json.loads(fp.before), "", b_paths, b_enums)
        except json.JSONDecodeError:
            return
    if fp.after is not None:
        try:
            _flatten_json(json.loads(fp.after), "", a_paths, a_enums)
        except json.JSONDecodeError:
            return

    for path_key in sorted(set(b_paths) - set(a_paths)):
        leaf = path_key.split(".")[-1]
        atom = f"json_path:{path_key}"
        writes.add(atom)
        symbols_changed.add(f"{stem}.{path_key}")
        key_changes.append(
            _KeyChange(
                lang="json",
                file=fp.path,
                module_stem=stem,
                module_dotted=dotted,
                owner=stem,
                key=leaf,
                path=path_key,
                atom=atom,
                change_kind="json_key_removed",
            )
        )

    for path_key in sorted(set(b_paths) & set(a_paths)):
        bv, av = b_paths[path_key], a_paths[path_key]
        if type(bv) is not type(av) and not isinstance(bv, (dict, list)):
            atom = f"json_path:{path_key}"
            writes.add(atom)
            symbols_changed.add(f"{stem}.{path_key}")

    for enum_path in sorted(set(b_enums) & set(a_enums)):
        be = b_enums[enum_path]
        ae = a_enums[enum_path]
        if be != ae:
            atom = f"json_path:{enum_path}"
            writes.add(atom)
            symbols_changed.add(f"{stem}.{enum_path}")
            allowlist_deltas.append(
                _AllowlistDelta(
                    lang="json",
                    file=fp.path,
                    symbol=enum_path,
                    module_stem=stem,
                    before_items=be,
                    after_items=ae,
                    added_items=ae - be,
                    removed_items=be - ae,
                    atom=atom,
                )
            )


# ---------------------------------------------------------------------------
# Public Effect Cone & Commutativity Analyzer
# ---------------------------------------------------------------------------


def extract_effect_cone(patch: Patch) -> EffectCone:
    """Extract read/write effect cone and structural deltas from a Patch."""
    reads: set[str] = set()
    writes: set[str] = set()
    symbols_changed: set[str] = set()
    sig_changes: list[_SigChange] = []
    call_sites: list[_CallSite] = []
    const_changes: list[_ConstChange] = []
    const_reads: list[_ConstRead] = []
    key_changes: list[_KeyChange] = []
    key_reads: list[_KeyRead] = []
    allowlist_deltas: list[_AllowlistDelta] = []
    consumer_blocks: list[_ConsumerBlock] = []
    import_reads: list[_ImportRead] = []

    for fp in patch.files:
        ext = Path(fp.path).suffix.lower()
        if ext in PYTHON_EXTS:
            _extract_py_file_effects(
                fp,
                reads=reads,
                writes=writes,
                symbols_changed=symbols_changed,
                sig_changes=sig_changes,
                call_sites=call_sites,
                const_changes=const_changes,
                const_reads=const_reads,
                key_changes=key_changes,
                key_reads=key_reads,
                allowlist_deltas=allowlist_deltas,
                consumer_blocks=consumer_blocks,
                import_reads=import_reads,
            )
        elif ext in JS_TS_EXTS:
            _extract_ts_file_effects(
                fp,
                reads=reads,
                writes=writes,
                symbols_changed=symbols_changed,
                sig_changes=sig_changes,
                call_sites=call_sites,
                const_changes=const_changes,
                const_reads=const_reads,
                key_changes=key_changes,
                key_reads=key_reads,
                allowlist_deltas=allowlist_deltas,
                consumer_blocks=consumer_blocks,
                import_reads=import_reads,
            )
        elif ext in JSON_EXTS:
            _extract_json_file_effects(
                fp,
                writes=writes,
                symbols_changed=symbols_changed,
                key_changes=key_changes,
                allowlist_deltas=allowlist_deltas,
            )

    return EffectCone(
        reads=frozenset(reads),
        writes=frozenset(writes),
        symbols_changed=frozenset(symbols_changed),
        sig_changes=tuple(sig_changes),
        call_sites=tuple(call_sites),
        const_changes=tuple(const_changes),
        const_reads=tuple(const_reads),
        key_changes=tuple(key_changes),
        key_reads=tuple(key_reads),
        allowlist_deltas=tuple(allowlist_deltas),
        consumer_blocks=tuple(consumer_blocks),
        import_reads=tuple(import_reads),
    )


def _call_conflicts_with_sig(sig: _SigChange, call: _CallSite) -> str | None:
    if sig.lang != call.lang:
        return None
    if call.resolved_name != sig.name:
        return None
    if not _module_matches(sig.module_stem, sig.module_dotted, call.resolved_mod):
        return None

    if sig.deleted:
        return f"function '{sig.qualname}' deleted while caller invokes {call.name}()"

    if not sig.is_breaking_or_semantic:
        return None

    if call.has_star or call.has_kwstar:
        return None

    # Check added required positional params (considering kwargs supplied for them)
    if sig.new_req > sig.old_req:
        required_pos_names = set(sig.new_params[: sig.new_req])
        covered_by_pos = set(sig.new_params[: min(call.pos_arity, len(sig.new_params))])
        missing_req = required_pos_names - covered_by_pos - set(call.kw_names)
        if missing_req:
            return (
                f"required parameter(s) {sorted(missing_req)} added to '{sig.qualname}' "
                f"(req {sig.old_req}->{sig.new_req}) but caller passes {call.pos_arity} pos arg(s)"
            )

    # Check removed positional parameter
    if not sig.has_vararg and call.pos_arity > sig.new_total:
        return (
            f"parameter removed from '{sig.qualname}' (max {sig.old_total}->{sig.new_total}) "
            f"but caller passes {call.pos_arity} pos arg(s)"
        )

    # Check renamed or removed keyword arguments passed by caller
    valid_kw = set(sig.new_params) | set(sig.new_kwonly_req)
    old_kw = set(sig.old_params) | set(sig.old_kwonly_req)
    removed_or_renamed = old_kw - valid_kw
    bad_passed_kw = set(call.kw_names) & removed_or_renamed
    if bad_passed_kw and not sig.has_kwarg:
        return (
            f"parameter(s) {sorted(bad_passed_kw)} renamed/removed in '{sig.qualname}' "
            f"but caller passes them as keyword argument(s)"
        )

    # Check newly added required keyword-only parameters
    added_kw_req = set(sig.new_kwonly_req) - set(sig.old_kwonly_req)
    missing_kw_req = added_kw_req - set(call.kw_names)
    if missing_kw_req:
        return (
            f"required keyword-only parameter(s) {sorted(missing_kw_req)} added to '{sig.qualname}' "
            f"but omitted by caller"
        )

    # Check default value change on parameter omitted by caller
    for pname in sig.defaults_changed_params:
        if pname in call.kw_names:
            continue
        if pname in sig.new_params:
            idx = sig.new_params.index(pname)
            if call.pos_arity <= idx:
                return (
                    f"default value of '{sig.qualname}.{pname}' changed while caller omits it"
                )
        else:
            return f"default value of kw-only '{sig.qualname}.{pname}' changed while caller omits it"

    return None


def _check_directional_write_read(
    writer: EffectCone,
    reader: EffectCone,
    direction: str,
) -> list[CollisionFinding]:
    findings: list[CollisionFinding] = []
    seen_keys: set[tuple[str, tuple[str, ...], str, str]] = set()

    def _emit(hazard: str, atoms: tuple[str, ...], fa: str, fb: str, detail: str) -> None:
        files_a = (fa,) if direction == "A->B" else (fb,)
        files_b = (fb,) if direction == "A->B" else (fa,)
        dedup = (hazard, atoms, fa, fb)
        if dedup not in seen_keys:
            seen_keys.add(dedup)
            findings.append(
                CollisionFinding(
                    hazard_class=hazard,
                    atoms=atoms,
                    files_a=files_a,
                    files_b=files_b,
                    direction=direction,
                    detail=detail,
                )
            )

    # 1. Signature drift vs call sites & deleted imports
    for sig in writer.sig_changes:
        for call in reader.call_sites:
            reason = _call_conflicts_with_sig(sig, call)
            if reason:
                hazard = "ts_export_consumer_mismatch" if sig.lang == "ts" else "signature_drift"
                _emit(hazard, (sig.atom, call.atom), sig.file, call.file, reason)
        if sig.deleted:
            for imp in reader.import_reads:
                if imp.lang == sig.lang and imp.symbol == sig.name and _module_matches(
                    sig.module_stem, sig.module_dotted, imp.target_mod
                ):
                    hazard = "ts_export_consumer_mismatch" if sig.lang == "ts" else "signature_drift"
                    _emit(
                        hazard,
                        (sig.atom, imp.atom),
                        sig.file,
                        imp.file,
                        f"deleted symbol '{sig.name}' imported by {imp.file}",
                    )

    # 2. Constant drift vs constant reads / imports
    for cc in writer.const_changes:
        for cr in reader.const_reads:
            if cc.lang != cr.lang:
                continue
            if cr.resolved_name != cc.name:
                continue
            if not _module_matches(cc.module_stem, cc.module_dotted, cr.resolved_mod):
                continue
            hazard = "ts_export_consumer_mismatch" if cc.lang == "ts" else "constant_drift"
            action = "deleted" if cc.deleted else "modified"
            _emit(
                hazard,
                (cc.atom, cr.atom),
                cc.file,
                cr.file,
                f"constant '{cc.name}' {action} in {cc.file} while read in {cr.file}",
            )
        if cc.deleted:
            for imp in reader.import_reads:
                if imp.lang == cc.lang and imp.symbol == cc.name and _module_matches(
                    cc.module_stem, cc.module_dotted, imp.target_mod
                ):
                    hazard = "ts_export_consumer_mismatch" if cc.lang == "ts" else "constant_drift"
                    _emit(
                        hazard,
                        (cc.atom, imp.atom),
                        cc.file,
                        imp.file,
                        f"deleted constant '{cc.name}' imported by {imp.file}",
                    )

    # 3. Dict / Record / JSON / TS-interface key removal or rename vs reader access
    for kc in writer.key_changes:
        for kr in reader.key_reads:
            if kr.key != kc.key:
                continue
            # Require either an explicit owner/module link or a specific domain key
            owner_link = kr.owner_hint is not None and (
                kr.owner_hint == kc.owner or kc.owner.endswith("." + kr.owner_hint)
            )
            mod_link = any(
                _module_matches(kc.module_stem, kc.module_dotted, m) for m in kr.imported_mods
            )
            if not (owner_link or mod_link or _is_specific_key(kc.key)):
                continue
            if kc.lang == "ts" and kr.lang == "ts":
                hazard = "ts_export_consumer_mismatch"
            else:
                hazard = "dict_json_contract_drift"
            _emit(
                hazard,
                (kc.atom, kr.atom),
                kc.file,
                kr.file,
                f"{kc.change_kind} '{kc.path}' in {kc.file} while read via '{kr.key}' in {kr.file}",
            )

    # 4. Write-Write Lockstep Skew: allowlist/enum extended in writer vs modified consumer block in reader
    for ad in writer.allowlist_deltas:
        if not ad.added_items:
            continue
        for cb in reader.consumer_blocks:
            if cb.file == ad.file:
                continue
            sym_linked = ad.symbol in cb.imported_symbols
            shared_before = ad.before_items & cb.referenced_literals
            overlap_ratio = len(shared_before) / len(ad.before_items) if ad.before_items else 0.0
            coupled = sym_linked or (len(shared_before) >= 2 and overlap_ratio >= 0.5)
            if not coupled:
                continue
            missing_new = ad.added_items - cb.all_file_literals
            if missing_new:
                hazard = (
                    "ts_export_consumer_mismatch"
                    if ad.lang == "ts" and cb.lang == "ts"
                    else "write_write_lockstep"
                )
                _emit(
                    hazard,
                    (ad.atom, f"consumer:{cb.symbol}"),
                    ad.file,
                    cb.file,
                    (
                        f"allowlist/enum '{ad.symbol}' added {sorted(ad.added_items)} in {ad.file} "
                        f"but coupled consumer '{cb.symbol}' in {cb.file} misses {sorted(missing_new)}"
                    ),
                )

    return findings


def _check_paired_allowlist_lockstep(
    cone_a: EffectCone,
    cone_b: EffectCone,
) -> list[CollisionFinding]:
    """Detect Write-Write lockstep skew across paired allowlist/enum definitions."""
    findings: list[CollisionFinding] = []
    for da in cone_a.allowlist_deltas:
        for db in cone_b.allowlist_deltas:
            if da.file == db.file:
                continue
            shared_before = da.before_items & db.before_items
            union_before = da.before_items | db.before_items
            if len(shared_before) < 2 or not union_before:
                continue
            jaccard = len(shared_before) / len(union_before)
            if jaccard < 0.5:
                continue
            if da.added_items != db.added_items or da.removed_items != db.removed_items:
                findings.append(
                    CollisionFinding(
                        hazard_class="write_write_lockstep",
                        atoms=(da.atom, db.atom),
                        files_a=(da.file,),
                        files_b=(db.file,),
                        direction="A<->B",
                        detail=(
                            f"paired allowlist/enum skew between '{da.symbol}' "
                            f"(+{sorted(da.added_items)}/-{sorted(da.removed_items)}) and "
                            f"'{db.symbol}' (+{sorted(db.added_items)}/-{sorted(db.removed_items)})"
                        ),
                    )
                )
    return findings


def check_commutativity(patch_a: Patch, patch_b: Patch) -> CommutativityVerdict:
    """Analyze whether two patches commute semantically (W(A) & R(B), W(B) & R(A), lockstep W/W)."""
    overlap = tuple(sorted(patch_a.touched_files & patch_b.touched_files))
    disjoint = len(overlap) == 0

    cone_a = extract_effect_cone(patch_a)
    cone_b = extract_effect_cone(patch_b)

    findings: list[CollisionFinding] = []
    if not disjoint:
        findings.append(
            CollisionFinding(
                hazard_class="syntactic_file_overlap",
                atoms=tuple(f"file:{f}" for f in overlap),
                files_a=overlap,
                files_b=overlap,
                direction="A<->B",
                detail=f"patches touch overlapping file(s): {', '.join(overlap)}",
            )
        )

    findings.extend(_check_directional_write_read(cone_a, cone_b, "A->B"))
    findings.extend(_check_directional_write_read(cone_b, cone_a, "B->A"))
    findings.extend(_check_paired_allowlist_lockstep(cone_a, cone_b))

    verdict = "commutes" if not findings else "non_commuting"
    return CommutativityVerdict(
        patch_a=patch_a.patch_id,
        patch_b=patch_b.patch_id,
        disjoint_files=disjoint,
        syntactic_overlap_files=overlap,
        verdict=verdict,
        findings=tuple(findings),
        cone_a_reads=len(cone_a.reads),
        cone_a_writes=len(cone_a.writes),
        cone_b_reads=len(cone_b.reads),
        cone_b_writes=len(cone_b.writes),
    )


# ---------------------------------------------------------------------------
# Experiment 1: 36-Pair Synthetic Benchmark (24 collisions + 12 controls)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SyntheticPairCase:
    case_id: str
    family: str
    expected_collision: bool
    patch_a: Patch
    patch_b: Patch


@dataclass(frozen=True)
class SyntheticPairResult:
    case_id: str
    family: str
    expected_collision: bool
    disjoint_files: bool
    baseline_caught: bool
    analyzer_flagged: bool
    matched_hazards: tuple[str, ...]


@dataclass(frozen=True)
class SyntheticBenchmarkReport:
    schema: str
    total_pairs: int
    collision_pairs: int
    control_pairs: int
    disjoint_verified_pairs: int
    baseline_collisions_caught: int
    baseline_recall_pct: float
    analyzer_true_positives: int
    analyzer_false_negatives: int
    analyzer_false_positives: int
    analyzer_true_negatives: int
    analyzer_recall_pct: float
    analyzer_fp_rate_pct: float
    runtime_ms: float
    by_family: dict[str, dict[str, int]]
    cases: tuple[SyntheticPairResult, ...]


def build_synthetic_benchmark_cases() -> tuple[SyntheticPairCase, ...]:
    """Build 36 deterministic disjoint-file patch pairs (24 collisions + 12 safe controls)."""
    cases: list[SyntheticPairCase] = []

    def _add(
        case_id: str,
        family: str,
        expected: bool,
        files_a: dict[str, tuple[str | None, str | None]],
        files_b: dict[str, tuple[str | None, str | None]],
    ) -> None:
        cases.append(
            SyntheticPairCase(
                case_id=case_id,
                family=family,
                expected_collision=expected,
                patch_a=Patch.from_mapping(f"{case_id}_A", files_a),
                patch_b=Patch.from_mapping(f"{case_id}_B", files_b),
            )
        )

    # --- Family 1: Signature arity / param / default drift (6 collisions) ---
    _add(
        "sig_01_added_req_pos",
        "signature_drift",
        True,
        {
            "core/pricing.py": (
                "def quote_price(units, unit_cost):\n    return units * unit_cost\n",
                "def quote_price(units, unit_cost, currency):\n    return (units * unit_cost, currency)\n",
            )
        },
        {
            "app/checkout.py": (
                "from core.pricing import quote_price\n\ndef existing():\n    return 0\n",
                "from core.pricing import quote_price\n\ndef existing():\n    return 0\n\ndef bill_order(n):\n    return quote_price(n, 10)\n",
            )
        },
    )
    _add(
        "sig_02_added_req_kwonly",
        "signature_drift",
        True,
        {
            "core/auth.py": (
                "def issue_token(user_id, *, ttl=300):\n    return f'{user_id}:{ttl}'\n",
                "def issue_token(user_id, *, ttl=300, audience):\n    return f'{user_id}:{ttl}:{audience}'\n",
            )
        },
        {
            "api/login.py": (
                "from core.auth import issue_token\n",
                "from core.auth import issue_token\n\ndef login_user(uid):\n    return issue_token(uid, ttl=600)\n",
            )
        },
    )
    _add(
        "sig_03_removed_param",
        "signature_drift",
        True,
        {
            "core/mailer.py": (
                "def send_mail(to_addr, subject, body):\n    return (to_addr, subject, body)\n",
                "def send_mail(to_addr, payload):\n    return (to_addr, payload)\n",
            )
        },
        {
            "jobs/digest.py": (
                "from core.mailer import send_mail\n",
                "from core.mailer import send_mail\n\ndef run_digest(user):\n    return send_mail(user, 'Daily', 'Hello')\n",
            )
        },
    )
    _add(
        "sig_04_renamed_kwarg",
        "signature_drift",
        True,
        {
            "core/search.py": (
                "def query_index(term, max_hits=10):\n    return [term] * max_hits\n",
                "def query_index(term, limit=10):\n    return [term] * limit\n",
            )
        },
        {
            "api/search.py": (
                "from core.search import query_index\n",
                "from core.search import query_index\n\ndef search_route(q):\n    return query_index(q, max_hits=25)\n",
            )
        },
    )
    _add(
        "sig_05_default_changed",
        "signature_drift",
        True,
        {
            "core/retry.py": (
                "def fetch_with_retry(url, timeout=5):\n    return (url, timeout)\n",
                "def fetch_with_retry(url, timeout=30):\n    return (url, timeout)\n",
            )
        },
        {
            "workers/poller.py": (
                "from core.retry import fetch_with_retry\n",
                "from core.retry import fetch_with_retry\n\ndef poll_fast(u):\n    return fetch_with_retry(u)\n",
            )
        },
    )
    _add(
        "sig_06_deleted_helper",
        "signature_drift",
        True,
        {
            "core/formatters.py": (
                "def format_slug(raw):\n    return raw.strip().lower()\n\ndef keep_me():\n    return 1\n",
                "def keep_me():\n    return 1\n",
            )
        },
        {
            "api/articles.py": (
                "def noop():\n    return None\n",
                "from core.formatters import format_slug\n\ndef make_path(title):\n    return '/p/' + format_slug(title)\n",
            )
        },
    )

    # --- Family 2: Dict / Record / JSON contract key drift (6 collisions) ---
    _add(
        "dict_01_py_return_key_renamed",
        "dict_json_contract_drift",
        True,
        {
            "metrics/rollup.py": (
                "def build_summary(n):\n    return {'total_cost_usd': n * 2, 'ok': True}\n",
                "def build_summary(n):\n    return {'gross_cost_usd': n * 2, 'ok': True}\n",
            )
        },
        {
            "views/dashboard.py": (
                "from metrics.rollup import build_summary\n",
                "from metrics.rollup import build_summary\n\ndef render_cost(n):\n    row = build_summary(n)\n    return row['total_cost_usd']\n",
            )
        },
    )
    _add(
        "dict_02_py_return_key_removed_get",
        "dict_json_contract_drift",
        True,
        {
            "metrics/latency.py": (
                "def summarize_latency(xs):\n    out = {'p95_ms': max(xs), 'p50_ms': xs[0]}\n    return out\n",
                "def summarize_latency(xs):\n    out = {'p99_ms': max(xs), 'p50_ms': xs[0]}\n    return out\n",
            )
        },
        {
            "alerts/slo.py": (
                "from metrics.latency import summarize_latency\n",
                "from metrics.latency import summarize_latency\n\ndef check_slo(xs):\n    s = summarize_latency(xs)\n    return s.get('p95_ms', 0) < 200\n",
            )
        },
    )
    _add(
        "dict_03_dataclass_field_renamed",
        "dict_json_contract_drift",
        True,
        {
            "models/order.py": (
                "from dataclasses import dataclass\n\n@dataclass\nclass OrderReceipt:\n    order_id: str\n    subtotal_cents: int\n",
                "from dataclasses import dataclass\n\n@dataclass\nclass OrderReceipt:\n    order_id: str\n    net_total_cents: int\n",
            )
        },
        {
            "views/invoice.py": (
                "from models.order import OrderReceipt\n",
                "from models.order import OrderReceipt\n\ndef format_invoice(rec: OrderReceipt):\n    return rec.subtotal_cents / 100.0\n",
            )
        },
    )
    _add(
        "dict_04_json_config_key_renamed",
        "dict_json_contract_drift",
        True,
        {
            "config/runtime.json": (
                '{"max_retries": 3, "backoff_ms": 250}\n',
                '{"retry_limit": 3, "backoff_ms": 250}\n',
            )
        },
        {
            "workers/runner.py": (
                "def load_cfg(raw):\n    return raw\n",
                "def load_cfg(raw):\n    return raw['max_retries']\n",
            )
        },
    )
    _add(
        "dict_05_json_nested_path_removed",
        "dict_json_contract_drift",
        True,
        {
            "config/quotas.json": (
                '{"limits": {"daily_cap": 1000, "burst_cap": 50}}\n',
                '{"limits": {"monthly_cap": 30000, "burst_cap": 50}}\n',
            )
        },
        {
            "guards/quota.py": (
                "def allow_call(cfg, used):\n    return True\n",
                "def allow_call(cfg, used):\n    return used < cfg['limits']['daily_cap']\n",
            )
        },
    )
    _add(
        "dict_06_json_key_removed_ts_consumer",
        "dict_json_contract_drift",
        True,
        {
            "config/flags.json": (
                '{"enable_dark_mode": true, "beta_banner": false}\n',
                '{"theme_dark_enabled": true, "beta_banner": false}\n',
            )
        },
        {
            "web/theme.ts": (
                "export function getTheme(flags: any) { return 'light'; }\n",
                "export function getTheme(flags: any) { return flags.enable_dark_mode ? 'dark' : 'light'; }\n",
            )
        },
    )

    # --- Family 3: Module constant & allowlist lockstep skew (6 collisions) ---
    _add(
        "const_01_threshold_changed",
        "constant_allowlist_lockstep",
        True,
        {
            "core/limits.py": (
                "MAX_BATCH_SIZE = 50\n",
                "MAX_BATCH_SIZE = 200\n",
            )
        },
        {
            "workers/ingest.py": (
                "from core.limits import MAX_BATCH_SIZE\n",
                "from core.limits import MAX_BATCH_SIZE\n\ndef chunk_items(xs):\n    return xs[:MAX_BATCH_SIZE]\n",
            )
        },
    )
    _add(
        "const_02_frozenset_allowlist_validator_skew",
        "constant_allowlist_lockstep",
        True,
        {
            "core/roles.py": (
                "ALLOWED_ROLES = frozenset({'viewer', 'editor', 'admin'})\n",
                "ALLOWED_ROLES = frozenset({'viewer', 'editor', 'admin', 'auditor'})\n",
            )
        },
        {
            "auth/policy.py": (
                "from core.roles import ALLOWED_ROLES\n\ndef role_weight(role):\n    weights = {'viewer': 1, 'editor': 2, 'admin': 3}\n    return weights[role]\n",
                "from core.roles import ALLOWED_ROLES\n\ndef role_weight(role):\n    weights = {'viewer': 1, 'editor': 2, 'admin': 5}\n    return weights.get(role, 0)\n",
            )
        },
    )
    _add(
        "const_03_json_python_paired_allowlist_skew",
        "constant_allowlist_lockstep",
        True,
        {
            "schema/plans.json": (
                '{"tiers": ["free", "starter", "pro"]}\n',
                '{"tiers": ["free", "starter", "pro", "enterprise"]}\n',
            )
        },
        {
            "billing/plans.py": (
                "PLAN_PRICES = {'free': 0, 'starter': 10, 'pro': 40}\n",
                "PLAN_PRICES = {'free': 0, 'starter': 12, 'pro': 45}\n",
            )
        },
    )
    _add(
        "const_04_py_py_paired_allowlist_skew",
        "constant_allowlist_lockstep",
        True,
        {
            "core/modes.py": (
                "VALID_MODES = frozenset({'fast', 'balanced', 'strict'})\n",
                "VALID_MODES = frozenset({'fast', 'balanced', 'strict', 'audit'})\n",
            )
        },
        {
            "engine/dispatch.py": (
                "MODE_TIMEOUTS = {'fast': 5, 'balanced': 15, 'strict': 30}\n",
                "MODE_TIMEOUTS = {'fast': 3, 'balanced': 15, 'strict': 45, 'legacy': 60}\n",
            )
        },
    )
    _add(
        "const_05_deleted_constant",
        "constant_allowlist_lockstep",
        True,
        {
            "core/defaults.py": (
                "DEFAULT_REGION = 'us-east-1'\nAPP_NAME = 'demo'\n",
                "APP_NAME = 'demo'\n",
            )
        },
        {
            "infra/client.py": (
                "def build_client(region):\n    return region\n",
                "from core.defaults import DEFAULT_REGION\n\ndef build_client():\n    return DEFAULT_REGION\n",
            )
        },
    )
    _add(
        "const_06_json_enum_consumer_skew",
        "constant_allowlist_lockstep",
        True,
        {
            "schema/events.json": (
                '{"event_types": ["created", "updated", "deleted"]}\n',
                '{"event_types": ["created", "updated", "deleted", "archived"]}\n',
            )
        },
        {
            "workers/events.py": (
                "def route_event(kind):\n    if kind == 'created': return 1\n    if kind == 'updated': return 2\n    if kind == 'deleted': return 3\n    raise ValueError(kind)\n",
                "def route_event(kind):\n    if kind == 'created': return 10\n    if kind == 'updated': return 20\n    if kind == 'deleted': return 30\n    raise ValueError(kind)\n",
            )
        },
    )

    # --- Family 4: TS exported function / type / const consumer mismatch (6 collisions) ---
    _add(
        "ts_01_export_fn_added_req_param",
        "ts_export_consumer_mismatch",
        True,
        {
            "web/api.ts": (
                "export function fetchReport(id: string) {\n  return id;\n}\n",
                "export function fetchReport(id: string, tenantId: string) {\n  return id + tenantId;\n}\n",
            )
        },
        {
            "web/page.ts": (
                "import { fetchReport } from './api';\nexport function idle() { return 0; }\n",
                "import { fetchReport } from './api';\nexport function loadPage(id: string) {\n  return fetchReport(id);\n}\n",
            )
        },
    )
    _add(
        "ts_02_interface_field_renamed",
        "ts_export_consumer_mismatch",
        True,
        {
            "web/types.ts": (
                "export interface UserProfile {\n  userId: string;\n  displayName: string;\n}\n",
                "export interface UserProfile {\n  userId: string;\n  fullName: string;\n}\n",
            )
        },
        {
            "web/header.ts": (
                "import type { UserProfile } from './types';\nexport function empty() { return ''; }\n",
                "import type { UserProfile } from './types';\nexport function greet(user: UserProfile) {\n  return 'Hi ' + user.displayName;\n}\n",
            )
        },
    )
    _add(
        "ts_03_interface_field_removed_destruct",
        "ts_export_consumer_mismatch",
        True,
        {
            "web/contracts.ts": (
                "export interface MetricRow {\n  metricKey: string;\n  sampleCount: number;\n}\n",
                "export interface MetricRow {\n  metricKey: string;\n  observations: number;\n}\n",
            )
        },
        {
            "web/table.ts": (
                "import type { MetricRow } from './contracts';\n",
                "import type { MetricRow } from './contracts';\nexport function formatRow(row: MetricRow) {\n  const { metricKey, sampleCount } = row;\n  return `${metricKey}:${sampleCount}`;\n}\n",
            )
        },
    )
    _add(
        "ts_04_export_const_changed",
        "ts_export_consumer_mismatch",
        True,
        {
            "web/constants.ts": (
                "export const API_VERSION = 'v1';\n",
                "export const API_VERSION = 'v2';\n",
            )
        },
        {
            "web/client.ts": (
                "import { API_VERSION } from './constants';\n",
                "import { API_VERSION } from './constants';\nexport function buildUrl(p: string) {\n  return '/' + API_VERSION + p;\n}\n",
            )
        },
    )
    _add(
        "ts_05_union_extended_consumer_skew",
        "ts_export_consumer_mismatch",
        True,
        {
            "web/status.ts": (
                "export type JobState = 'queued' | 'running' | 'done';\n",
                "export type JobState = 'queued' | 'running' | 'done' | 'cancelled';\n",
            )
        },
        {
            "web/badge.ts": (
                "import type { JobState } from './status';\nexport function colorFor(s: JobState) {\n  if (s === 'queued') return 'gray';\n  if (s === 'running') return 'blue';\n  return 'green';\n}\n",
                "import type { JobState } from './status';\nexport function colorFor(s: JobState) {\n  if (s === 'queued') return 'slate';\n  if (s === 'running') return 'sky';\n  if (s === 'done') return 'emerald';\n  return 'gray';\n}\n",
            )
        },
    )
    _add(
        "ts_06_export_fn_deleted",
        "ts_export_consumer_mismatch",
        True,
        {
            "web/format.ts": (
                "export function formatBytes(n: number) { return String(n); }\nexport function keep() { return 1; }\n",
                "export function keep() { return 1; }\n",
            )
        },
        {
            "web/stats.ts": (
                "export function blank() { return ''; }\n",
                "import { formatBytes } from './format';\nexport function showSize(n: number) { return formatBytes(n); }\n",
            )
        },
    )

    # --- Safe Commuting Controls (12 pairs, 0 expected collisions) ---
    _add(
        "ctrl_01_disjoint_py_modules",
        "safe_control",
        False,
        {
            "core/math_utils.py": (
                "def clamp(x, lo, hi):\n    return max(lo, min(hi, x))\n",
                "def clamp(x, lo, hi):\n    return max(lo, min(hi, x))\n\ndef lerp(a, b, t):\n    return a + (b - a) * t\n",
            )
        },
        {
            "core/text_utils.py": (
                "def clean(s):\n    return s.strip()\n",
                "def clean(s):\n    return s.strip().lower()\n",
            )
        },
    )
    _add(
        "ctrl_02_optional_param_backward_compat",
        "safe_control",
        False,
        {
            "core/pricing.py": (
                "def quote_price(units, unit_cost):\n    return units * unit_cost\n",
                "def quote_price(units, unit_cost, discount=0):\n    return units * unit_cost - discount\n",
            )
        },
        {
            "app/checkout.py": (
                "from core.pricing import quote_price\n",
                "from core.pricing import quote_price\n\ndef bill_order(n):\n    return quote_price(n, 10)\n",
            )
        },
    )
    _add(
        "ctrl_03_same_const_name_different_modules",
        "safe_control",
        False,
        {
            "billing/config.py": (
                "TIMEOUT_SECS = 10\n",
                "TIMEOUT_SECS = 20\n",
            )
        },
        {
            "search/config.py": (
                "TIMEOUT_SECS = 5\n",
                "TIMEOUT_SECS = 8\n\ndef get_timeout():\n    return TIMEOUT_SECS\n",
            )
        },
    )
    _add(
        "ctrl_04_dict_additive_key_safe",
        "safe_control",
        False,
        {
            "metrics/rollup.py": (
                "def build_summary(n):\n    return {'total_cost_usd': n * 2}\n",
                "def build_summary(n):\n    return {'total_cost_usd': n * 2, 'currency': 'USD'}\n",
            )
        },
        {
            "views/dashboard.py": (
                "from metrics.rollup import build_summary\n",
                "from metrics.rollup import build_summary\n\ndef render_cost(n):\n    row = build_summary(n)\n    return row['total_cost_usd']\n",
            )
        },
    )
    _add(
        "ctrl_05_json_additive_key_safe",
        "safe_control",
        False,
        {
            "config/runtime.json": (
                '{"max_retries": 3}\n',
                '{"max_retries": 3, "jitter_ms": 50}\n',
            )
        },
        {
            "workers/runner.py": (
                "def get_retries(cfg):\n    return 1\n",
                "def get_retries(cfg):\n    return cfg['max_retries']\n",
            )
        },
    )
    _add(
        "ctrl_06_json_and_py_unrelated_keys",
        "safe_control",
        False,
        {
            "config/cache.json": (
                '{"cache_ttl_sec": 60, "old_debug_flag": false}\n',
                '{"cache_ttl_sec": 60}\n',
            )
        },
        {
            "workers/emailer.py": (
                "def format_subject(cfg):\n    return 'hi'\n",
                "def format_subject(cfg):\n    return cfg['email_subject_prefix']\n",
            )
        },
    )
    _add(
        "ctrl_07_ts_optional_param_compat",
        "safe_control",
        False,
        {
            "web/api.ts": (
                "export function fetchReport(id: string) {\n  return id;\n}\n",
                "export function fetchReport(id: string, includeMeta?: boolean) {\n  return id;\n}\n",
            )
        },
        {
            "web/page.ts": (
                "import { fetchReport } from './api';\n",
                "import { fetchReport } from './api';\nexport function loadPage(id: string) {\n  return fetchReport(id);\n}\n",
            )
        },
    )
    _add(
        "ctrl_08_ts_interface_additive_field",
        "safe_control",
        False,
        {
            "web/types.ts": (
                "export interface UserProfile {\n  userId: string;\n  displayName: string;\n}\n",
                "export interface UserProfile {\n  userId: string;\n  displayName: string;\n  avatarUrl?: string;\n}\n",
            )
        },
        {
            "web/header.ts": (
                "import type { UserProfile } from './types';\n",
                "import type { UserProfile } from './types';\nexport function greet(user: UserProfile) {\n  return user.displayName;\n}\n",
            )
        },
    )
    _add(
        "ctrl_09_ts_disjoint_modules",
        "safe_control",
        False,
        {
            "web/footer.ts": (
                "export function renderFooter() { return 'v1'; }\n",
                "export function renderFooter() { return 'v2'; }\n",
            )
        },
        {
            "web/sidebar.ts": (
                "export function renderSidebar() { return 'nav'; }\n",
                "export function renderSidebar() { return 'nav-compact'; }\n",
            )
        },
    )
    _add(
        "ctrl_10_symmetric_lockstep_update",
        "safe_control",
        False,
        {
            "core/modes.py": (
                "VALID_MODES = frozenset({'fast', 'balanced', 'strict'})\n",
                "VALID_MODES = frozenset({'fast', 'balanced', 'strict', 'audit'})\n",
            )
        },
        {
            "engine/dispatch.py": (
                "MODE_TIMEOUTS = {'fast': 5, 'balanced': 15, 'strict': 30}\n",
                "MODE_TIMEOUTS = {'fast': 5, 'balanced': 15, 'strict': 30, 'audit': 45}\n",
            )
        },
    )
    _add(
        "ctrl_11_unrelated_allowlists",
        "safe_control",
        False,
        {
            "core/regions.py": (
                "VALID_REGIONS = frozenset({'us-east', 'us-west', 'eu-central'})\n",
                "VALID_REGIONS = frozenset({'us-east', 'us-west', 'eu-central', 'ap-south'})\n",
            )
        },
        {
            "core/colors.py": (
                "THEME_COLORS = frozenset({'red', 'green', 'blue'})\n",
                "THEME_COLORS = frozenset({'red', 'green', 'blue', 'amber'})\n",
            )
        },
    )
    _add(
        "ctrl_12_py_default_changed_but_caller_passes_explicit",
        "safe_control",
        False,
        {
            "core/retry.py": (
                "def fetch_with_retry(url, timeout=5):\n    return (url, timeout)\n",
                "def fetch_with_retry(url, timeout=30):\n    return (url, timeout)\n",
            )
        },
        {
            "workers/poller.py": (
                "from core.retry import fetch_with_retry\n",
                "from core.retry import fetch_with_retry\n\ndef poll_explicit(u):\n    return fetch_with_retry(u, timeout=2)\n",
            )
        },
    )

    return tuple(cases)


def run_synthetic_benchmark() -> SyntheticBenchmarkReport:
    """Run the 36-pair synthetic benchmark and time pure analysis latency."""
    cases = build_synthetic_benchmark_cases()
    t0 = time.perf_counter()

    results: list[SyntheticPairResult] = []
    by_family: dict[str, dict[str, int]] = {}
    disjoint_verified = 0
    baseline_caught = 0
    tp = fn = fp = tn = 0

    for case in cases:
        verdict = check_commutativity(case.patch_a, case.patch_b)
        if verdict.disjoint_files:
            disjoint_verified += 1
        # Textual/file-disjoint baseline only flags overlapping touched files.
        base_flag = not verdict.disjoint_files
        if case.expected_collision and base_flag:
            baseline_caught += 1

        flagged = verdict.verdict == "non_commuting"
        if case.expected_collision:
            if flagged:
                tp += 1
            else:
                fn += 1
        else:
            if flagged:
                fp += 1
            else:
                tn += 1

        fam = by_family.setdefault(
            case.family,
            {"total": 0, "expected_collisions": 0, "flagged": 0, "correct": 0},
        )
        fam["total"] += 1
        if case.expected_collision:
            fam["expected_collisions"] += 1
        if flagged:
            fam["flagged"] += 1
        if flagged == case.expected_collision:
            fam["correct"] += 1

        results.append(
            SyntheticPairResult(
                case_id=case.case_id,
                family=case.family,
                expected_collision=case.expected_collision,
                disjoint_files=verdict.disjoint_files,
                baseline_caught=base_flag,
                analyzer_flagged=flagged,
                matched_hazards=tuple(sorted({f.hazard_class for f in verdict.findings})),
            )
        )

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    collision_total = tp + fn
    control_total = fp + tn
    recall_pct = round((tp / collision_total) * 100.0, 2) if collision_total else 0.0
    fp_rate_pct = round((fp / control_total) * 100.0, 2) if control_total else 0.0
    baseline_pct = round((baseline_caught / collision_total) * 100.0, 2) if collision_total else 0.0

    return SyntheticBenchmarkReport(
        schema=SCHEMA_VERSION,
        total_pairs=len(cases),
        collision_pairs=collision_total,
        control_pairs=control_total,
        disjoint_verified_pairs=disjoint_verified,
        baseline_collisions_caught=baseline_caught,
        baseline_recall_pct=baseline_pct,
        analyzer_true_positives=tp,
        analyzer_false_negatives=fn,
        analyzer_false_positives=fp,
        analyzer_true_negatives=tn,
        analyzer_recall_pct=recall_pct,
        analyzer_fp_rate_pct=fp_rate_pct,
        runtime_ms=elapsed_ms,
        by_family=by_family,
        cases=tuple(results),
    )


# ---------------------------------------------------------------------------
# Strictly Read-Only Git History Replay
# ---------------------------------------------------------------------------


def _git_ro(repo: Path, args: list[str]) -> tuple[int, str]:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    return proc.returncode, proc.stdout or ""


def _git_batch_blobs(
    repo: Path,
    specs: list[tuple[str, str]],
    *,
    max_file_bytes: int,
) -> dict[tuple[str, str], str | None]:
    """Fetch many (rev, path) blobs in a single read-only `git cat-file --batch` process."""
    if not specs:
        return {}
    query = "".join(f"{rev}:{path}\n" for rev, path in specs).encode("utf-8")
    proc = subprocess.run(
        ["git", "cat-file", "--batch"],
        cwd=str(repo),
        input=query,
        capture_output=True,
    )
    if proc.returncode != 0:
        return {spec: None for spec in specs}

    data = proc.stdout
    pos = 0
    n = len(data)
    out: dict[tuple[str, str], str | None] = {}
    for spec in specs:
        nl = data.find(b"\n", pos)
        if nl < 0:
            out[spec] = None
            continue
        header = data[pos:nl].decode("utf-8", errors="replace")
        pos = nl + 1
        parts = header.split()
        if len(parts) >= 2 and parts[-1] == "missing":
            out[spec] = None
            continue
        if len(parts) < 3:
            out[spec] = None
            continue
        obj_type = parts[1]
        try:
            size = int(parts[2])
        except ValueError:
            out[spec] = None
            continue
        content_bytes = data[pos : pos + size]
        pos = min(n, pos + size + 1)
        if obj_type != "blob" or size > max_file_bytes:
            out[spec] = None
        else:
            out[spec] = content_bytes.decode("utf-8", errors="replace")
    return out


def scan_git_history(
    repo_path: Path | str,
    *,
    max_commits: int = 80,
    window: int = 3,
    label: str = "repo",
    max_file_bytes: int = 120_000,
) -> dict[str, Any]:
    """Read-only git history replay over adjacent/concurrent disjoint-file commit pairs.

    Never writes to or modifies the target repository. Output contains only
    anonymized counts and hazard classifications (zero raw paths or commit text).
    """
    repo = Path(repo_path)
    t0 = time.perf_counter()
    if not repo.exists():
        return {
            "label": label,
            "status": "missing",
            "commits_inspected": 0,
            "disjoint_pairs_scanned": 0,
            "flagged_pairs": 0,
            "by_hazard_class": {},
            "anonymized_samples": [],
            "runtime_ms": 0.0,
        }

    rc, log_out = _git_ro(
        repo,
        ["log", f"-n{max_commits}", "--no-merges", "--name-only", "--format=__COMMIT__:%H"],
    )
    if rc != 0:
        return {
            "label": label,
            "status": "git_error",
            "commits_inspected": 0,
            "disjoint_pairs_scanned": 0,
            "flagged_pairs": 0,
            "by_hazard_class": {},
            "anonymized_samples": [],
            "runtime_ms": round((time.perf_counter() - t0) * 1000.0, 2),
        }

    commits: list[str] = []
    commit_files: dict[str, tuple[str, ...]] = {}
    cur_sha: str | None = None
    cur_files: list[str] = []

    for raw_line in log_out.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("__COMMIT__:"):
            if cur_sha is not None:
                commit_files[cur_sha] = tuple(cur_files)
            cur_sha = line.split(":", 1)[1].strip()
            commits.append(cur_sha)
            cur_files = []
        elif cur_sha is not None:
            if Path(line).suffix.lower() in SUPPORTED_EXTS:
                cur_files.append(_normalize_path(line))
    if cur_sha is not None:
        commit_files[cur_sha] = tuple(cur_files)

    # Identify disjoint-file commit pairs first, then batch-fetch only needed blobs
    pairs: list[tuple[str, str, int]] = []
    needed_shas: set[str] = set()
    for i, sha_a in enumerate(commits):
        files_a = set(commit_files.get(sha_a, ()))
        if not files_a:
            continue
        for step in range(1, window + 1):
            j = i + step
            if j >= len(commits):
                break
            sha_b = commits[j]
            files_b = set(commit_files.get(sha_b, ()))
            if not files_b or (files_a & files_b):
                continue
            pairs.append((sha_a, sha_b, step))
            needed_shas.add(sha_a)
            needed_shas.add(sha_b)

    blob_specs: list[tuple[str, str]] = []
    seen_specs: set[tuple[str, str]] = set()
    for sha in sorted(needed_shas):
        for p in commit_files.get(sha, ())[:25]:
            for rev in (f"{sha}^", sha):
                spec = (rev, p)
                if spec not in seen_specs:
                    seen_specs.add(spec)
                    blob_specs.append(spec)

    blob_cache = _git_batch_blobs(repo, blob_specs, max_file_bytes=max_file_bytes)
    cone_cache: dict[str, tuple[Patch, EffectCone]] = {}

    def _get_patch_and_cone(sha: str) -> tuple[Patch, EffectCone]:
        if sha not in cone_cache:
            fps: list[FilePatch] = []
            for p in commit_files.get(sha, ())[:25]:
                before = blob_cache.get((f"{sha}^", p))
                after = blob_cache.get((sha, p))
                if before is None and after is None:
                    continue
                fps.append(FilePatch(path=p, before=before, after=after))
            patch = Patch(patch_id=sha[:8], files=tuple(fps))
            cone_cache[sha] = (patch, extract_effect_cone(patch))
        return cone_cache[sha]

    disjoint_scanned = 0
    flagged_pairs = 0
    by_hazard: dict[str, int] = {}
    samples: list[dict[str, Any]] = []

    for sha_a, sha_b, step in pairs:
        disjoint_scanned += 1
        patch_a, cone_a = _get_patch_and_cone(sha_a)
        patch_b, cone_b = _get_patch_and_cone(sha_b)
        findings = (
            _check_directional_write_read(cone_a, cone_b, "A->B")
            + _check_directional_write_read(cone_b, cone_a, "B->A")
            + _check_paired_allowlist_lockstep(cone_a, cone_b)
        )
        if findings:
            flagged_pairs += 1
            hazards = sorted({f.hazard_class for f in findings})
            for h in hazards:
                by_hazard[h] = by_hazard.get(h, 0) + 1
            if len(samples) < 10:
                atom_kinds = sorted({a.split(":", 1)[0] for f in findings for a in f.atoms})
                samples.append(
                    {
                        "pair_index": disjoint_scanned,
                        "commit_distance": step,
                        "hazards": hazards,
                        "atom_kinds": atom_kinds,
                        "finding_count": len(findings),
                        "files_a_count": len(patch_a.files),
                        "files_b_count": len(patch_b.files),
                    }
                )

    return {
        "label": label,
        "status": "ok",
        "commits_inspected": len(commits),
        "window": window,
        "disjoint_pairs_scanned": disjoint_scanned,
        "flagged_pairs": flagged_pairs,
        "flagged_rate_pct": round((flagged_pairs / disjoint_scanned) * 100.0, 2)
        if disjoint_scanned
        else 0.0,
        "by_hazard_class": dict(sorted(by_hazard.items())),
        "anonymized_samples": samples,
        "runtime_ms": round((time.perf_counter() - t0) * 1000.0, 2),
    }


def format_benchmark_report(report: SyntheticBenchmarkReport) -> str:
    lines = [
        "patch_commute synthetic benchmark (36 disjoint-file patch pairs)",
        f"  disjoint_verified_pairs    : {report.disjoint_verified_pairs}/{report.total_pairs}",
        f"  baseline_collisions_caught : {report.baseline_collisions_caught}/{report.collision_pairs} ({report.baseline_recall_pct:.2f}%)",
        f"  analyzer_recall            : {report.analyzer_true_positives}/{report.collision_pairs} ({report.analyzer_recall_pct:.2f}%)",
        f"  analyzer_fp_rate           : {report.analyzer_false_positives}/{report.control_pairs} ({report.analyzer_fp_rate_pct:.2f}%)",
        f"  runtime_ms                 : {report.runtime_ms:.2f} ms",
        "",
        "  Family                      | Total | Expected | Flagged | Correct",
        "  ----------------------------+-------+----------+---------+--------",
    ]
    for fam, stats in sorted(report.by_family.items()):
        lines.append(
            f"  {fam:<27} | {stats['total']:>5} | {stats['expected_collisions']:>8} | "
            f"{stats['flagged']:>7} | {stats['correct']:>7}"
        )
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        description="Stdlib-only semantic patch commutativity analyzer and benchmark."
    )
    ap.add_argument(
        "--benchmark",
        action="store_true",
        help="Run the 36-pair synthetic semantic commutativity benchmark.",
    )
    ap.add_argument(
        "--scan-repo",
        action="append",
        default=[],
        metavar="PATH",
        help="Run strictly read-only git history replay on a local repo path (repeatable).",
    )
    ap.add_argument(
        "--max-commits",
        type=int,
        default=80,
        help="Maximum non-merge commits to inspect per repo during history replay (default: 80).",
    )
    ap.add_argument(
        "--window",
        type=int,
        default=3,
        help="Commit-distance window for adjacent/concurrent disjoint pairs (default: 3).",
    )
    ap.add_argument(
        "--json",
        action="store_true",
        dest="json_stdout",
        help="Emit deterministic JSON report to stdout.",
    )
    ap.add_argument(
        "--json-out",
        type=Path,
        default=None,
        help="Write JSON report to this path.",
    )
    return ap


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if not args.benchmark and not args.scan_repo:
        build_parser().print_help()
        return 0

    payload: dict[str, Any] = {"schema": SCHEMA_VERSION}
    exit_code = 0

    if args.benchmark:
        report = run_synthetic_benchmark()
        payload["synthetic_benchmark"] = asdict(report)
        if report.analyzer_recall_pct < 95.0 or report.analyzer_fp_rate_pct > 0.0:
            exit_code = 1
        if not args.json_stdout:
            print(format_benchmark_report(report))

    if args.scan_repo:
        history_results = []
        for idx, rpath in enumerate(args.scan_repo, start=1):
            res = scan_git_history(
                rpath,
                max_commits=args.max_commits,
                window=args.window,
                label=f"repo_{idx}",
            )
            history_results.append(res)
            if not args.json_stdout:
                print(
                    f"history_replay[{res['label']}]: status={res['status']} "
                    f"commits={res['commits_inspected']} "
                    f"disjoint_pairs={res['disjoint_pairs_scanned']} "
                    f"flagged={res['flagged_pairs']} ({res.get('flagged_rate_pct', 0.0):.2f}%) "
                    f"hazards={res['by_hazard_class']} runtime_ms={res['runtime_ms']:.1f}"
                )
        payload["historical_replay"] = history_results

    encoded = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    if args.json_out is not None:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(encoded, encoding="utf-8")
    if args.json_stdout:
        sys.stdout.write(encoded)

    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
