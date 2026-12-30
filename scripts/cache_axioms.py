#!/usr/bin/env python3
"""cache_axioms.py - pure-stdlib prompt-cache prefix stability verifier (CA-1..CA-4).

Enforces four deterministic prompt-cache prefix invariants using only the Python
standard library (3.10+):

- CA-1 (volatile_prefix): detects wall-clock timestamps with time-of-day (HH:MM
  or ISO T\\d{2}:\\d{2}), relative ages (5m ago, 12s ago, 2h ago), PIDs or
  ephemeral ports, and explicit volatile markers inside static prefix sections
  ahead of stable instruction anchors. Allows day-bucketed YYYY-MM-DD dates.
- CA-2 (nondeterministic_serialization): compares two consecutive prefix
  renderings, detecting dict/set ordering jitter or byte drift and reporting
  shared_prefix_bytes, shared_prefix_ratio, and first_divergence_offset.
- CA-3 (tool_schema_drift): verifies tool and MCP schema lists keep canonical
  deterministic ordering and byte-identical serialized prefix blocks across runs.
- CA-4 (tail_isolation): verifies dynamic per-turn context blocks
  (additionalContext or live recall digests) appear strictly after the static
  prefix boundary rather than interleaved ahead of static rules or schemas.

Exit codes: 0 clean, 1 violation or benchmark failure under --strict, 2 usage/IO error.
Stdlib-only (Python 3.10+). Zero third-party runtime dependencies.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Sequence

SCHEMA_VERSION = "cache-axioms.v1"
BENCHMARK_SCHEMA_VERSION = "cache-axioms-benchmark.v1"

# Static/dynamic role classification for structured blocks (CA-4)
STATIC_KINDS: frozenset[str] = frozenset({
    "system",
    "system_prompt",
    "system_rules",
    "static",
    "static_prefix",
    "static_rule",
    "rules",
    "instructions",
    "tool_schema",
    "tool_schemas",
    "tools",
    "mcp_schemas",
    "anchor",
})

DYNAMIC_KINDS: frozenset[str] = frozenset({
    "additionalcontext",
    "additional_context",
    "recall_digest",
    "live_recall",
    "second_mind",
    "second_mind_recall",
    "turn_context",
    "dynamic",
    "dynamic_tail",
    "dynamic_context",
    "ephemeral",
    "user_turn",
    "session_state",
})

BOUNDARY_KINDS: frozenset[str] = frozenset({
    "boundary",
    "static_boundary",
    "prefix_boundary",
    "cache_breakpoint",
    "dynamic_tail_start",
})

# CA-1 detection patterns
_ISO_DATETIME_RE = re.compile(
    r"\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2})?(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?\b"
)
_CLOCK_TIME_24H_RE = re.compile(
    r"(?<![A-Za-z0-9_.:/-])\b(?:[01]\d|2[0-3]):[0-5]\d(?::[0-5]\d)?(?:\s*(?:UTC|GMT|EST|EDT|PST|PDT))?\b(?![.:]\d)"
)
_CLOCK_TIME_12H_RE = re.compile(
    r"(?<![A-Za-z0-9_.:/-])\b(?:1[0-2]|0?[1-9]):[0-5]\d(?::[0-5]\d)?\s*(?:AM|PM)\b",
    re.IGNORECASE,
)
_EPOCH_TS_RE = re.compile(
    r"\b(?:timestamp|epoch|unix_ts|generated_at_ms|now_ms|ts)\s*[:=]\s*\d{10,13}\b",
    re.IGNORECASE,
)
_RELATIVE_AGE_RE = re.compile(
    r"\b\d+\s*(?:ms|msec|msecs|s|sec|secs|second|seconds|m|min|mins|minute|minutes|h|hr|hrs|hour|hours|d|day|days|w|wk|wks|week|weeks)\s+ago\b",
    re.IGNORECASE,
)
_PID_RE = re.compile(
    r"\b(?:pid\s*[:=]\s*\d+|pid-\d+|\bpid\s+\d{2,7}\b)",
    re.IGNORECASE,
)
_HOST_PORT_RE = re.compile(
    r"\b(?:localhost|127\.0\.0\.1|0\.0\.0\.0|\[::1\]):(\d{4,5})\b",
    re.IGNORECASE,
)
_EXPLICIT_PORT_RE = re.compile(
    r"\b(?:ephemeral_port|listen_port|ipc_port|local_port|port)\s*[:=]\s*(\d{4,5})\b",
    re.IGNORECASE,
)
_VOLATILE_MARKER_RE = re.compile(
    r"(?:"
    r"\bVOLATILE\s*:"
    r"|<!--\s*volatile\b[^>]*-->"
    r"|\[VOLATILE\]"
    r"|\{\{\s*(?:timestamp|now|time|uuid|nonce|request_id|session_id|pid|port)\s*\}\}"
    r"|\b(?:request_id|session_id|run_id|trace_id|nonce|correlation_id)\s*[:=]\s*[A-Za-z0-9_-]{4,}\b"
    r"|\b[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}\b"
    r")",
    re.IGNORECASE,
)

# Boundary markers separating static prefix from dynamic tail in raw prompt text
_DYNAMIC_BOUNDARY_RE = re.compile(
    r"(?:<!--\s*(?:DYNAMIC_TAIL|STATIC_END|CACHE_BREAKPOINT)\s*-->"
    r"|^---\s*(?:DYNAMIC|DYNAMIC_TAIL|PER_TURN)\s*---$"
    r"|<cache_breakpoint\s*/?>)",
    re.IGNORECASE | re.MULTILINE,
)

# Raw text markers for CA-4 tail-isolation scanning
_TEXT_STATIC_MARKER_RE = re.compile(
    r"(?:<system_rules>|<rules>|<tool_schemas>|<instructions>"
    r"|^#{1,3}\s+(?:System Rules|Static Rules|Tool Schemas|MCP Schemas|Core Instructions)\b)",
    re.IGNORECASE | re.MULTILINE,
)
_TEXT_DYNAMIC_MARKER_RE = re.compile(
    r"(?:<additionalContext>|<additional_context>|<recall_digest>|<live_recall>|<dynamic_context>"
    r"|\badditionalContext\s*:"
    r"|^#{1,3}\s+(?:Second Mind recall|Live Recall|Recall Digest|Turn Context|Dynamic Context)\b)",
    re.IGNORECASE | re.MULTILINE,
)

EPHEMERAL_PORT_MIN = 32768
EPHEMERAL_PORT_MAX = 65535


@dataclass(frozen=True)
class Violation:
    axiom: str
    kind: str
    detail: str
    offset: int | None = None
    subject: str = ""
    snippet: str = ""


@dataclass(frozen=True)
class AxiomResult:
    axiom: str
    passed: bool
    violations: tuple[Violation, ...] = ()
    metrics: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class CacheAxiomOptions:
    """Feature flags for axiom checks (all enabled by default)."""

    enforce_time_of_day: bool = True
    enforce_relative_age: bool = True
    enforce_pid_port: bool = True
    enforce_volatile_markers: bool = True
    enforce_prefix_determinism: bool = True
    enforce_tool_order: bool = True
    enforce_tool_key_order: bool = True
    enforce_cross_run_tools: bool = True
    enforce_tail_isolation: bool = True


def _clip_snippet(text: str, start: int, end: int, pad: int = 24) -> str:
    lo = max(0, start - pad)
    hi = min(len(text), end + pad)
    return text[lo:hi].replace("\n", "\\n")


def _extract_static_region(
    payload: str | dict[str, Any],
    *,
    boundary_marker: str | None = None,
    stable_anchors: Sequence[str] | None = None,
) -> tuple[str, int, str]:
    """Return (static_text, anchor_end_offset, mode_label) for CA-1 scanning."""
    if isinstance(payload, dict):
        if "sections" in payload and isinstance(payload["sections"], list):
            parts: list[str] = []
            for sec in payload["sections"]:
                if not isinstance(sec, dict):
                    continue
                role = str(sec.get("role", "")).strip().lower()
                kind = str(sec.get("kind", "")).strip().lower()
                if role == "dynamic" or kind in DYNAMIC_KINDS:
                    continue
                if role == "boundary" or kind in BOUNDARY_KINDS:
                    break
                content = str(sec.get("content", ""))
                if content:
                    parts.append(content)
            joined = "\n".join(parts)
            return joined, len(joined), "sections"
        if "static_prefix" in payload:
            static_text = str(payload.get("static_prefix", ""))
            return static_text, len(static_text), "static_prefix"
        text = str(payload.get("text", payload.get("prompt", "")))
    else:
        text = str(payload)

    if boundary_marker and boundary_marker in text:
        idx = text.index(boundary_marker)
        static_text = text[:idx]
        return static_text, len(static_text), "explicit_boundary"

    m_bound = _DYNAMIC_BOUNDARY_RE.search(text)
    if m_bound:
        static_text = text[: m_bound.start()]
        return static_text, len(static_text), "boundary_marker"

    if stable_anchors:
        last_anchor_end = -1
        for anchor in stable_anchors:
            pos = text.rfind(anchor)
            if pos != -1:
                end_pos = pos + len(anchor)
                if end_pos > last_anchor_end:
                    last_anchor_end = end_pos
        if last_anchor_end > 0:
            return text[:last_anchor_end], last_anchor_end, "stable_anchors"

    return text, len(text), "full_prefix"


def evaluate_ca1(
    payload: str | dict[str, Any],
    *,
    boundary_marker: str | None = None,
    stable_anchors: Sequence[str] | None = None,
    options: CacheAxiomOptions = CacheAxiomOptions(),
) -> AxiomResult:
    """CA-1 (volatile_prefix): detect volatile tokens inside static prefix sections."""
    if isinstance(payload, dict):
        if boundary_marker is None and isinstance(payload.get("boundary_marker"), str):
            boundary_marker = payload["boundary_marker"]
        if stable_anchors is None and isinstance(payload.get("stable_anchors"), (list, tuple)):
            stable_anchors = [str(a) for a in payload["stable_anchors"]]

    static_text, region_len, region_mode = _extract_static_region(
        payload,
        boundary_marker=boundary_marker,
        stable_anchors=stable_anchors,
    )
    violations: list[Violation] = []
    covered_spans: list[tuple[int, int]] = []

    def _overlaps(start: int, end: int) -> bool:
        return any(not (end <= s or start >= e) for s, e in covered_spans)

    def _add(kind: str, detail: str, start: int, end: int, subject: str) -> None:
        covered_spans.append((start, end))
        violations.append(
            Violation(
                axiom="CA-1",
                kind=kind,
                detail=detail,
                offset=start,
                subject=subject,
                snippet=_clip_snippet(static_text, start, end),
            )
        )

    if options.enforce_time_of_day:
        for m in _ISO_DATETIME_RE.finditer(static_text):
            _add(
                "wall_clock_timestamp",
                f"ISO timestamp with time-of-day in static prefix: {m.group(0)}",
                m.start(),
                m.end(),
                m.group(0),
            )
        for rx in (_CLOCK_TIME_12H_RE, _CLOCK_TIME_24H_RE):
            for m in rx.finditer(static_text):
                if _overlaps(m.start(), m.end()):
                    continue
                _add(
                    "wall_clock_timestamp",
                    f"wall-clock time-of-day in static prefix: {m.group(0)}",
                    m.start(),
                    m.end(),
                    m.group(0),
                )
        for m in _EPOCH_TS_RE.finditer(static_text):
            if _overlaps(m.start(), m.end()):
                continue
            _add(
                "wall_clock_timestamp",
                f"epoch timestamp in static prefix: {m.group(0)}",
                m.start(),
                m.end(),
                m.group(0),
            )

    if options.enforce_relative_age:
        for m in _RELATIVE_AGE_RE.finditer(static_text):
            if _overlaps(m.start(), m.end()):
                continue
            _add(
                "relative_age",
                f"relative age string in static prefix: {m.group(0)}",
                m.start(),
                m.end(),
                m.group(0),
            )

    if options.enforce_pid_port:
        for m in _PID_RE.finditer(static_text):
            if _overlaps(m.start(), m.end()):
                continue
            _add(
                "volatile_pid",
                f"process ID in static prefix: {m.group(0)}",
                m.start(),
                m.end(),
                m.group(0),
            )
        for rx in (_HOST_PORT_RE, _EXPLICIT_PORT_RE):
            for m in rx.finditer(static_text):
                if _overlaps(m.start(), m.end()):
                    continue
                port = int(m.group(1))
                if EPHEMERAL_PORT_MIN <= port <= EPHEMERAL_PORT_MAX:
                    _add(
                        "ephemeral_port",
                        f"ephemeral port {port} in static prefix: {m.group(0)}",
                        m.start(),
                        m.end(),
                        m.group(0),
                    )

    if options.enforce_volatile_markers:
        for m in _VOLATILE_MARKER_RE.finditer(static_text):
            if _overlaps(m.start(), m.end()):
                continue
            _add(
                "volatile_marker",
                f"explicit volatile marker in static prefix: {m.group(0)}",
                m.start(),
                m.end(),
                m.group(0),
            )

    # Count allowed day-bucketed YYYY-MM-DD dates for observability
    iso_dates = re.findall(r"\b\d{4}-\d{2}-\d{2}\b", static_text)
    iso_datetimes = _ISO_DATETIME_RE.findall(static_text)
    day_bucketed_dates = max(0, len(iso_dates) - len(iso_datetimes))

    return AxiomResult(
        axiom="CA-1",
        passed=len(violations) == 0,
        violations=tuple(violations),
        metrics={
            "static_prefix_chars": region_len,
            "region_mode": region_mode,
            "day_bucketed_dates_allowed": day_bucketed_dates,
            "violation_count": len(violations),
        },
    )


def _to_bytes_and_text(value: str | bytes | dict[str, Any] | list[Any]) -> tuple[bytes, str]:
    if isinstance(value, bytes):
        return value, value.decode("utf-8", errors="replace")
    if isinstance(value, str):
        return value.encode("utf-8"), value
    serialized = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return serialized.encode("utf-8"), serialized


def _canonicalize_json_for_jitter(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {k: _canonicalize_json_for_jitter(obj[k]) for k in sorted(obj.keys())}
    if isinstance(obj, list):
        items = [_canonicalize_json_for_jitter(v) for v in obj]
        try:
            return sorted(items, key=lambda x: json.dumps(x, sort_keys=True, ensure_ascii=False))
        except TypeError:
            return items
    return obj


def _classify_drift_kind(text_a: str, text_b: str) -> str:
    """Distinguish dict/set ordering jitter from semantic content byte drift."""
    stripped_a = text_a.strip()
    stripped_b = text_b.strip()

    # 1. Whole-document JSON dict key or set/list ordering jitter
    if stripped_a and stripped_b and stripped_a[0] in "{[" and stripped_b[0] in "{[":
        try:
            obj_a = json.loads(stripped_a)
            obj_b = json.loads(stripped_b)
        except ValueError:
            obj_a = obj_b = None
        if obj_a is not None and obj_b is not None:
            if json.dumps(obj_a, sort_keys=True) == json.dumps(obj_b, sort_keys=True):
                return "dict_set_ordering_jitter"
            if json.dumps(_canonicalize_json_for_jitter(obj_a), sort_keys=True) == json.dumps(
                _canonicalize_json_for_jitter(obj_b), sort_keys=True
            ):
                return "dict_set_ordering_jitter"

    # 2. Line-level reordering (e.g. set iteration or unsorted map rendering)
    lines_a = text_a.splitlines()
    lines_b = text_b.splitlines()
    if len(lines_a) == len(lines_b) and len(lines_a) > 1 and sorted(lines_a) == sorted(lines_b):
        return "dict_set_ordering_jitter"

    # 3. Embedded JSON line-by-line key reordering
    if len(lines_a) == len(lines_b) and lines_a:
        all_equiv = True
        any_json = False
        for la, lb in zip(lines_a, lines_b):
            if la == lb:
                continue
            sa, sb = la.strip(), lb.strip()
            if sa and sb and sa[0] in "{[" and sb[0] in "{[":
                try:
                    ja, jb = json.loads(sa), json.loads(sb)
                except ValueError:
                    all_equiv = False
                    break
                any_json = True
                if json.dumps(_canonicalize_json_for_jitter(ja), sort_keys=True) != json.dumps(
                    _canonicalize_json_for_jitter(jb), sort_keys=True
                ):
                    all_equiv = False
                    break
            else:
                all_equiv = False
                break
        if all_equiv and any_json:
            return "dict_set_ordering_jitter"

    return "prefix_byte_drift"


def compute_prefix_overlap(bytes_a: bytes, bytes_b: bytes) -> tuple[int, float, int | None]:
    """Return (shared_prefix_bytes, shared_prefix_ratio, first_divergence_offset)."""
    min_len = min(len(bytes_a), len(bytes_b))
    max_len = max(len(bytes_a), len(bytes_b))
    shared = 0
    while shared < min_len and bytes_a[shared] == bytes_b[shared]:
        shared += 1
    if max_len == 0:
        return 0, 1.0, None
    ratio = round(shared / max_len, 6)
    divergence = None if (shared == len(bytes_a) == len(bytes_b)) else shared
    return shared, ratio, divergence


def evaluate_ca2(
    prefix_a: str | bytes | dict[str, Any] | list[Any],
    prefix_b: str | bytes | dict[str, Any] | list[Any],
    *,
    options: CacheAxiomOptions = CacheAxiomOptions(),
) -> AxiomResult:
    """CA-2 (nondeterministic_serialization): compare two consecutive prefix renderings."""
    bytes_a, text_a = _to_bytes_and_text(prefix_a)
    bytes_b, text_b = _to_bytes_and_text(prefix_b)
    shared, ratio, divergence = compute_prefix_overlap(bytes_a, bytes_b)

    violations: list[Violation] = []
    drift_kind = "none"
    if options.enforce_prefix_determinism and divergence is not None:
        drift_kind = _classify_drift_kind(text_a, text_b)
        violations.append(
            Violation(
                axiom="CA-2",
                kind=drift_kind,
                detail=(
                    f"prefix diverged at byte offset {divergence} "
                    f"(shared={shared}/{max(len(bytes_a), len(bytes_b))} bytes, ratio={ratio:.4f})"
                ),
                offset=divergence,
                subject="prefix_a_vs_prefix_b",
                snippet=(
                    f"a={text_a[max(0, divergence - 8):divergence + 24]!r} | "
                    f"b={text_b[max(0, divergence - 8):divergence + 24]!r}"
                ),
            )
        )

    return AxiomResult(
        axiom="CA-2",
        passed=len(violations) == 0,
        violations=tuple(violations),
        metrics={
            "len_a_bytes": len(bytes_a),
            "len_b_bytes": len(bytes_b),
            "shared_prefix_bytes": shared,
            "shared_prefix_ratio": ratio,
            "first_divergence_offset": divergence,
            "drift_kind": drift_kind,
        },
    )


def _check_dict_key_order(obj: Any, path: str = "") -> list[str]:
    """Return dotted paths where a dict's insertion key order is not sorted."""
    unsorted_paths: list[str] = []
    if isinstance(obj, dict):
        keys = list(obj.keys())
        if keys != sorted(keys):
            unsorted_paths.append(path or "<root>")
        for k, v in obj.items():
            child = f"{path}.{k}" if path else str(k)
            unsorted_paths.extend(_check_dict_key_order(v, child))
    elif isinstance(obj, list):
        for idx, item in enumerate(obj):
            unsorted_paths.extend(_check_dict_key_order(item, f"{path}[{idx}]"))
    return unsorted_paths


def _parse_tools_payload(raw: str | bytes | Sequence[dict[str, Any]]) -> tuple[list[dict[str, Any]], bytes]:
    if isinstance(raw, bytes):
        text = raw.decode("utf-8")
        parsed = json.loads(text)
        if not isinstance(parsed, list):
            raise ValueError("tool schema payload must be a JSON array")
        return parsed, raw
    if isinstance(raw, str):
        parsed = json.loads(raw)
        if not isinstance(parsed, list):
            raise ValueError("tool schema payload must be a JSON array")
        return parsed, raw.encode("utf-8")
    tools = list(raw)
    serialized = json.dumps(tools, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return tools, serialized


def evaluate_ca3(
    tools_a: str | bytes | Sequence[dict[str, Any]],
    tools_b: str | bytes | Sequence[dict[str, Any]] | None = None,
    *,
    options: CacheAxiomOptions = CacheAxiomOptions(),
) -> AxiomResult:
    """CA-3 (tool_schema_drift): verify canonical ordering and cross-run byte stability."""
    parsed_a, bytes_a = _parse_tools_payload(tools_a)
    names_a = [str(t.get("name", "")) for t in parsed_a if isinstance(t, dict)]
    violations: list[Violation] = []

    if options.enforce_tool_order:
        sorted_names_a = sorted(names_a)
        if names_a != sorted_names_a:
            violations.append(
                Violation(
                    axiom="CA-3",
                    kind="non_canonical_tool_order",
                    detail=f"tool schemas are not in canonical sorted order: {names_a} != {sorted_names_a}",
                    subject="tools_a",
                )
            )
        if len(set(names_a)) != len(names_a):
            seen: set[str] = set()
            dups = sorted({n for n in names_a if n in seen or seen.add(n)})
            violations.append(
                Violation(
                    axiom="CA-3",
                    kind="duplicate_tool_name",
                    detail=f"duplicate tool schema names found: {dups}",
                    subject=",".join(dups),
                )
            )

    unsorted_key_paths: list[str] = []
    if options.enforce_tool_key_order:
        for idx, tool in enumerate(parsed_a):
            tname = str(tool.get("name", f"tool_{idx}")) if isinstance(tool, dict) else f"tool_{idx}"
            unsorted_key_paths.extend(_check_dict_key_order(tool, tname))
        if unsorted_key_paths:
            violations.append(
                Violation(
                    axiom="CA-3",
                    kind="non_canonical_schema_keys",
                    detail=f"non-canonical dict key ordering in tool schemas at: {', '.join(unsorted_key_paths[:8])}",
                    subject=unsorted_key_paths[0],
                )
            )

    shared_bytes = len(bytes_a)
    shared_ratio = 1.0
    divergence: int | None = None
    names_b: list[str] | None = None

    if tools_b is not None:
        parsed_b, bytes_b = _parse_tools_payload(tools_b)
        names_b = [str(t.get("name", "")) for t in parsed_b if isinstance(t, dict)]
        shared_bytes, shared_ratio, divergence = compute_prefix_overlap(bytes_a, bytes_b)

        if options.enforce_cross_run_tools and divergence is not None:
            set_a, set_b = set(names_a), set(names_b)
            added = sorted(set_b - set_a)
            removed = sorted(set_a - set_b)
            if names_a != names_b and set_a == set_b:
                kind = "tool_order_drift_across_runs"
                detail = f"tool list order drifted across runs: {names_a} vs {names_b} (offset={divergence})"
            elif added or removed:
                kind = "tool_set_drift_across_runs"
                detail = f"tool set changed across runs: added={added}, removed={removed} (offset={divergence})"
            else:
                kind = "tool_schema_byte_drift"
                detail = (
                    f"tool schema bytes drifted across runs at offset {divergence} "
                    f"(shared_ratio={shared_ratio:.4f})"
                )
            violations.append(
                Violation(
                    axiom="CA-3",
                    kind=kind,
                    detail=detail,
                    offset=divergence,
                    subject="tools_a_vs_tools_b",
                )
            )

    return AxiomResult(
        axiom="CA-3",
        passed=len(violations) == 0,
        violations=tuple(violations),
        metrics={
            "tool_count_a": len(parsed_a),
            "tool_count_b": len(names_b) if names_b is not None else None,
            "canonical_order_a": names_a == sorted(names_a),
            "unsorted_key_paths": len(unsorted_key_paths),
            "shared_prefix_bytes": shared_bytes,
            "shared_prefix_ratio": shared_ratio,
            "first_divergence_offset": divergence,
        },
    )


def _classify_block_role(block: dict[str, Any]) -> str:
    role = str(block.get("role", "")).strip().lower()
    if role in ("static", "dynamic", "boundary"):
        return role
    kind = str(block.get("kind", block.get("type", ""))).strip().lower()
    if kind in BOUNDARY_KINDS:
        return "boundary"
    if kind in DYNAMIC_KINDS:
        return "dynamic"
    if kind in STATIC_KINDS:
        return "static"
    block_id = str(block.get("id", "")).strip().lower()
    if any(tok in block_id for tok in ("additionalcontext", "recall", "dynamic", "ephemeral", "turn")):
        return "dynamic"
    if any(tok in block_id for tok in ("boundary", "breakpoint")):
        return "boundary"
    return "static"


def _parse_text_blocks(text: str) -> list[dict[str, Any]]:
    events: list[tuple[int, str, str, str]] = []
    for m in _TEXT_STATIC_MARKER_RE.finditer(text):
        events.append((m.start(), "static", "static_anchor", m.group(0).strip()))
    for m in _DYNAMIC_BOUNDARY_RE.finditer(text):
        events.append((m.start(), "boundary", "boundary", m.group(0).strip()))
    for m in _TEXT_DYNAMIC_MARKER_RE.finditer(text):
        events.append((m.start(), "dynamic", "dynamic_block", m.group(0).strip()))
    events.sort(key=lambda item: item[0])
    return [
        {"id": f"marker_{idx}", "role": role, "kind": kind, "offset": pos, "label": label}
        for idx, (pos, role, kind, label) in enumerate(events)
    ]


def evaluate_ca4(
    payload: str | dict[str, Any] | Sequence[dict[str, Any]],
    *,
    options: CacheAxiomOptions = CacheAxiomOptions(),
) -> AxiomResult:
    """CA-4 (tail_isolation): verify dynamic context blocks appear strictly after static prefix."""
    if isinstance(payload, str):
        blocks = _parse_text_blocks(payload)
        source_mode = "text_markers"
    elif isinstance(payload, dict):
        if "blocks" in payload and isinstance(payload["blocks"], list):
            blocks = list(payload["blocks"])
            source_mode = "blocks"
        elif "sections" in payload and isinstance(payload["sections"], list):
            blocks = list(payload["sections"])
            source_mode = "sections"
        else:
            blocks = _parse_text_blocks(str(payload.get("text", payload.get("prompt", ""))))
            source_mode = "text_markers"
    else:
        blocks = list(payload)
        source_mode = "blocks"

    classified: list[tuple[int, str, str, int | None]] = []
    for idx, blk in enumerate(blocks):
        if not isinstance(blk, dict):
            continue
        role = _classify_block_role(blk)
        bid = str(blk.get("id", blk.get("label", blk.get("kind", f"block_{idx}"))))
        off = blk.get("offset")
        classified.append((idx, role, bid, int(off) if isinstance(off, int) else None))

    violations: list[Violation] = []
    boundary_indices = [idx for idx, role, _, _ in classified if role == "boundary"]
    static_indices = [idx for idx, role, _, _ in classified if role == "static"]
    dynamic_indices = [idx for idx, role, _, _ in classified if role == "dynamic"]

    first_boundary = boundary_indices[0] if boundary_indices else None
    last_static = static_indices[-1] if static_indices else None

    if options.enforce_tail_isolation:
        for idx, role, bid, off in classified:
            if role == "dynamic":
                if first_boundary is not None and idx < first_boundary:
                    violations.append(
                        Violation(
                            axiom="CA-4",
                            kind="dynamic_before_boundary",
                            detail=f"dynamic block '{bid}' (index {idx}) appears before static boundary (index {first_boundary})",
                            offset=off if off is not None else idx,
                            subject=bid,
                        )
                    )
                elif last_static is not None and idx < last_static:
                    violations.append(
                        Violation(
                            axiom="CA-4",
                            kind="dynamic_before_static_anchor",
                            detail=f"dynamic block '{bid}' (index {idx}) interleaved before static block at index {last_static}",
                            offset=off if off is not None else idx,
                            subject=bid,
                        )
                    )
            elif role == "static" and first_boundary is not None and idx > first_boundary:
                violations.append(
                    Violation(
                        axiom="CA-4",
                        kind="static_after_boundary",
                        detail=f"static block '{bid}' (index {idx}) appears after static boundary (index {first_boundary})",
                        offset=off if off is not None else idx,
                        subject=bid,
                    )
                )

    return AxiomResult(
        axiom="CA-4",
        passed=len(violations) == 0,
        violations=tuple(violations),
        metrics={
            "source_mode": source_mode,
            "blocks_inspected": len(classified),
            "static_blocks": len(static_indices),
            "dynamic_blocks": len(dynamic_indices),
            "boundary_count": len(boundary_indices),
        },
    )


def evaluate_bundle(
    bundle: dict[str, Any],
    *,
    options: CacheAxiomOptions = CacheAxiomOptions(),
) -> dict[str, Any]:
    """Evaluate all applicable CA-1..CA-4 axioms on a bundle dictionary."""
    results: dict[str, AxiomResult] = {}

    if any(k in bundle for k in ("static_prefix", "prefix_a", "prompt", "text", "sections")):
        ca1_input: Any = bundle
        if "prefix_a" in bundle and "static_prefix" not in bundle and "sections" not in bundle:
            ca1_input = bundle["prefix_a"]
        results["CA-1"] = evaluate_ca1(ca1_input, options=options)

    if "prefix_a" in bundle and "prefix_b" in bundle:
        results["CA-2"] = evaluate_ca2(bundle["prefix_a"], bundle["prefix_b"], options=options)

    if "tools_a" in bundle or "tools" in bundle:
        ta = bundle.get("tools_a", bundle.get("tools"))
        tb = bundle.get("tools_b")
        results["CA-3"] = evaluate_ca3(ta, tb, options=options)

    if any(k in bundle for k in ("blocks", "sections", "prompt", "text")):
        results["CA-4"] = evaluate_ca4(bundle, options=options)

    all_violations = [asdict(v) for r in results.values() for v in r.violations]
    passed = all(r.passed for r in results.values())
    return {
        "schema": SCHEMA_VERSION,
        "passed": passed,
        "axioms_evaluated": sorted(results.keys()),
        "violation_count": len(all_violations),
        "axioms": {
            k: {
                "passed": r.passed,
                "metrics": r.metrics,
                "violations": [asdict(v) for v in r.violations],
            }
            for k, r in sorted(results.items())
        },
        "violations": all_violations,
    }


def _build_benchmark_scenarios() -> list[dict[str, Any]]:
    """Return 28 deterministic benchmark scenarios (7 per axiom: violations + clean controls)."""
    canonical_tools = [
        {
            "description": "List workspace files.",
            "inputSchema": {
                "properties": {"path": {"type": "string"}},
                "required": ["path"],
                "type": "object",
            },
            "name": "list_files",
        },
        {
            "description": "Read a file by path.",
            "inputSchema": {
                "properties": {"encoding": {"type": "string"}, "path": {"type": "string"}},
                "required": ["path"],
                "type": "object",
            },
            "name": "read_file",
        },
        {
            "description": "Run a shell command.",
            "inputSchema": {
                "properties": {"cmd": {"type": "string"}, "timeout_s": {"type": "integer"}},
                "required": ["cmd"],
                "type": "object",
            },
            "name": "run_command",
        },
    ]

    return [
        # --- CA-1: volatile_prefix (7 scenarios: 4 violations, 3 clean controls) ---
        {
            "id": "ca1_01_iso_datetime_violation",
            "axiom": "CA-1",
            "expect_violation": True,
            "expected_kind": "wall_clock_timestamp",
            "bundle": {"static_prefix": "# System Rules\nGenerated: 2026-12-30T08:27:26-05:00\nFollow rules."},
        },
        {
            "id": "ca1_02_clock_hhmm_violation",
            "axiom": "CA-1",
            "expect_violation": True,
            "expected_kind": "wall_clock_timestamp",
            "bundle": {"static_prefix": "# System Rules\nRefreshed at 14:35 UTC\nFollow rules."},
        },
        {
            "id": "ca1_03_relative_age_violation",
            "axiom": "CA-1",
            "expect_violation": True,
            "expected_kind": "relative_age",
            "bundle": {"static_prefix": "# System Rules\nDigest updated 5m ago; cache checked 12s ago."},
        },
        {
            "id": "ca1_04_pid_and_ephemeral_port_violation",
            "axiom": "CA-1",
            "expect_violation": True,
            "expected_kind": "volatile_pid",
            "bundle": {"static_prefix": "# Runtime\npid=41298 listening on 127.0.0.1:54321\n# Rules\nBe concise."},
        },
        {
            "id": "ca1_05_volatile_marker_violation",
            "axiom": "CA-1",
            "expect_violation": True,
            "expected_kind": "volatile_marker",
            "bundle": {"static_prefix": "# Header\nrequest_id=req_9a8b7c6d\n# System Rules\nKeep deterministic."},
        },
        {
            "id": "ca1_06_clean_day_bucketed_date",
            "axiom": "CA-1",
            "expect_violation": False,
            "bundle": {"static_prefix": "# System Rules\nPolicy date: 2026-12-30\nVersion: v1.4.2\nHTTP port: localhost:3000"},
        },
        {
            "id": "ca1_07_clean_volatile_only_in_dynamic_tail",
            "axiom": "CA-1",
            "expect_violation": False,
            "bundle": {
                "text": (
                    "# System Rules\nPolicy date: 2026-12-30\n"
                    "<!-- DYNAMIC_TAIL -->\n"
                    "Turn time: 2026-12-30T08:27:26Z (5m ago, pid=9981, 127.0.0.1:51234)"
                )
            },
        },
        # --- CA-2: nondeterministic_serialization (7 scenarios: 4 violations, 3 clean controls) ---
        {
            "id": "ca2_01_json_dict_key_jitter",
            "axiom": "CA-2",
            "expect_violation": True,
            "expected_kind": "dict_set_ordering_jitter",
            "bundle": {
                "prefix_a": '{"alpha":1,"beta":2,"gamma":3}',
                "prefix_b": '{"beta":2,"alpha":1,"gamma":3}',
            },
        },
        {
            "id": "ca2_02_json_set_array_jitter",
            "axiom": "CA-2",
            "expect_violation": True,
            "expected_kind": "dict_set_ordering_jitter",
            "bundle": {
                "prefix_a": '{"tags":["python","rust","go"]}',
                "prefix_b": '{"tags":["go","python","rust"]}',
            },
        },
        {
            "id": "ca2_03_line_order_jitter",
            "axiom": "CA-2",
            "expect_violation": True,
            "expected_kind": "dict_set_ordering_jitter",
            "bundle": {
                "prefix_a": "rule_a: allow\nrule_b: deny\nrule_c: audit\n",
                "prefix_b": "rule_b: deny\nrule_a: allow\nrule_c: audit\n",
            },
        },
        {
            "id": "ca2_04_content_byte_drift",
            "axiom": "CA-2",
            "expect_violation": True,
            "expected_kind": "prefix_byte_drift",
            "bundle": {
                "prefix_a": "# Rules\nmax_retries=3\ntimeout=30\n",
                "prefix_b": "# Rules\nmax_retries=5\ntimeout=30\n",
            },
        },
        {
            "id": "ca2_05_clean_identical_json",
            "axiom": "CA-2",
            "expect_violation": False,
            "bundle": {
                "prefix_a": '{"alpha":1,"beta":2,"gamma":3}',
                "prefix_b": '{"alpha":1,"beta":2,"gamma":3}',
            },
        },
        {
            "id": "ca2_06_clean_identical_multiline_prompt",
            "axiom": "CA-2",
            "expect_violation": False,
            "bundle": {
                "prefix_a": "# System Rules\nDate: 2026-12-30\nBe accurate.\n",
                "prefix_b": "# System Rules\nDate: 2026-12-30\nBe accurate.\n",
            },
        },
        {
            "id": "ca2_07_clean_identical_utf8_bytes",
            "axiom": "CA-2",
            "expect_violation": False,
            "bundle": {
                "prefix_a": "alpha -> beta -> gamma\n",
                "prefix_b": "alpha -> beta -> gamma\n",
            },
        },
        # --- CA-3: tool_schema_drift (7 scenarios: 4 violations, 3 clean controls) ---
        {
            "id": "ca3_01_unsorted_tool_names",
            "axiom": "CA-3",
            "expect_violation": True,
            "expected_kind": "non_canonical_tool_order",
            "bundle": {
                "tools_a": [canonical_tools[2], canonical_tools[0], canonical_tools[1]],
            },
        },
        {
            "id": "ca3_02_non_canonical_dict_keys",
            "axiom": "CA-3",
            "expect_violation": True,
            "expected_kind": "non_canonical_schema_keys",
            "bundle": {
                "tools_a": [
                    {
                        "name": "list_files",
                        "description": "List workspace files.",
                        "inputSchema": {"type": "object", "properties": {"path": {"type": "string"}}},
                    }
                ],
            },
        },
        {
            "id": "ca3_03_cross_run_order_drift",
            "axiom": "CA-3",
            "expect_violation": True,
            "expected_kind": "tool_order_drift_across_runs",
            "bundle": {
                "tools_a": canonical_tools,
                "tools_b": [canonical_tools[0], canonical_tools[2], canonical_tools[1]],
            },
        },
        {
            "id": "ca3_04_cross_run_schema_body_drift",
            "axiom": "CA-3",
            "expect_violation": True,
            "expected_kind": "tool_schema_byte_drift",
            "bundle": {
                "tools_a": canonical_tools,
                "tools_b": [
                    canonical_tools[0],
                    {
                        "description": "Read a file by path (updated).",
                        "inputSchema": {
                            "properties": {"encoding": {"type": "string"}, "path": {"type": "string"}},
                            "required": ["path"],
                            "type": "object",
                        },
                        "name": "read_file",
                    },
                    canonical_tools[2],
                ],
            },
        },
        {
            "id": "ca3_05_clean_canonical_single_run",
            "axiom": "CA-3",
            "expect_violation": False,
            "bundle": {"tools_a": canonical_tools},
        },
        {
            "id": "ca3_06_clean_identical_two_runs",
            "axiom": "CA-3",
            "expect_violation": False,
            "bundle": {"tools_a": canonical_tools, "tools_b": list(canonical_tools)},
        },
        {
            "id": "ca3_07_clean_canonical_raw_json_runs",
            "axiom": "CA-3",
            "expect_violation": False,
            "bundle": {
                "tools_a": json.dumps(canonical_tools, sort_keys=True),
                "tools_b": json.dumps(canonical_tools, sort_keys=True),
            },
        },
        # --- CA-4: tail_isolation (7 scenarios: 4 violations, 3 clean controls) ---
        {
            "id": "ca4_01_additional_context_before_rules",
            "axiom": "CA-4",
            "expect_violation": True,
            "expected_kind": "dynamic_before_static_anchor",
            "bundle": {
                "blocks": [
                    {"id": "sys", "kind": "system_rules", "content": "Base identity."},
                    {"id": "ctx", "kind": "additionalContext", "content": "Live turn note."},
                    {"id": "tools", "kind": "tool_schemas", "content": "Tool defs."},
                ]
            },
        },
        {
            "id": "ca4_02_recall_digest_before_boundary",
            "axiom": "CA-4",
            "expect_violation": True,
            "expected_kind": "dynamic_before_boundary",
            "bundle": {
                "blocks": [
                    {"id": "sys", "kind": "system_rules", "content": "Rules."},
                    {"id": "sm", "kind": "recall_digest", "content": "Second Mind digest."},
                    {"id": "cut", "kind": "cache_breakpoint", "content": ""},
                    {"id": "turn", "kind": "user_turn", "content": "Hello."},
                ]
            },
        },
        {
            "id": "ca4_03_static_after_boundary",
            "axiom": "CA-4",
            "expect_violation": True,
            "expected_kind": "static_after_boundary",
            "bundle": {
                "blocks": [
                    {"id": "sys", "kind": "system_rules", "content": "Rules."},
                    {"id": "cut", "kind": "static_boundary", "content": ""},
                    {"id": "late_tools", "kind": "tool_schemas", "content": "Late tools."},
                    {"id": "turn", "kind": "additionalContext", "content": "Turn note."},
                ]
            },
        },
        {
            "id": "ca4_04_text_markers_interleaved_recall",
            "axiom": "CA-4",
            "expect_violation": True,
            "expected_kind": "dynamic_before_static_anchor",
            "bundle": {
                "text": (
                    "# System Rules\nBe precise.\n"
                    "# Second Mind recall\nOpen loop: check PR.\n"
                    "## Tool Schemas\nlist_files, read_file\n"
                )
            },
        },
        {
            "id": "ca4_05_clean_blocks_with_boundary",
            "axiom": "CA-4",
            "expect_violation": False,
            "bundle": {
                "blocks": [
                    {"id": "sys", "kind": "system_rules", "content": "Rules."},
                    {"id": "tools", "kind": "tool_schemas", "content": "Schemas."},
                    {"id": "cut", "kind": "cache_breakpoint", "content": ""},
                    {"id": "sm", "kind": "recall_digest", "content": "Recall."},
                    {"id": "ctx", "kind": "additionalContext", "content": "Turn context."},
                ]
            },
        },
        {
            "id": "ca4_06_clean_blocks_without_explicit_boundary",
            "axiom": "CA-4",
            "expect_violation": False,
            "bundle": {
                "blocks": [
                    {"id": "sys", "kind": "system_rules", "content": "Rules."},
                    {"id": "tools", "kind": "tool_schemas", "content": "Schemas."},
                    {"id": "ctx", "kind": "additionalContext", "content": "Turn context."},
                ]
            },
        },
        {
            "id": "ca4_07_clean_text_markers_tail_isolated",
            "axiom": "CA-4",
            "expect_violation": False,
            "bundle": {
                "text": (
                    "# System Rules\nBe precise.\n"
                    "## Tool Schemas\nlist_files, read_file\n"
                    "<!-- DYNAMIC_TAIL -->\n"
                    "# Second Mind recall\nOpen loop: check PR.\n"
                    "additionalContext: user is in repo X\n"
                )
            },
        },
    ]


def run_benchmark(
    *,
    options: CacheAxiomOptions = CacheAxiomOptions(),
) -> dict[str, Any]:
    """Run the 28-scenario deterministic CA-1..CA-4 benchmark."""
    t0 = time.perf_counter()
    scenarios = _build_benchmark_scenarios()
    rows: list[dict[str, Any]] = []
    tp = fp = tn = fn = 0

    for sc in scenarios:
        axiom = sc["axiom"]
        bundle = sc["bundle"]
        if axiom == "CA-1":
            res = evaluate_ca1(bundle, options=options)
        elif axiom == "CA-2":
            res = evaluate_ca2(bundle["prefix_a"], bundle["prefix_b"], options=options)
        elif axiom == "CA-3":
            res = evaluate_ca3(bundle["tools_a"], bundle.get("tools_b"), options=options)
        elif axiom == "CA-4":
            res = evaluate_ca4(bundle, options=options)
        else:
            raise ValueError(f"unknown axiom in benchmark: {axiom}")

        detected = not res.passed
        expect = bool(sc["expect_violation"])
        kinds = [v.kind for v in res.violations]
        kind_ok = True
        if expect and "expected_kind" in sc:
            kind_ok = sc["expected_kind"] in kinds

        if expect and detected and kind_ok:
            tp += 1
            passed = True
        elif expect and (not detected or not kind_ok):
            fn += 1
            passed = False
        elif not expect and not detected:
            tn += 1
            passed = True
        else:
            fp += 1
            passed = False

        rows.append({
            "id": sc["id"],
            "axiom": axiom,
            "expect_violation": expect,
            "detected_violation": detected,
            "kinds": kinds,
            "passed": passed,
        })

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    recall = round(tp / (tp + fn), 6) if (tp + fn) > 0 else 1.0
    fp_rate = round(fp / (fp + tn), 6) if (fp + tn) > 0 else 0.0
    scenarios_passed = sum(1 for r in rows if r["passed"])

    return {
        "schema": BENCHMARK_SCHEMA_VERSION,
        "scenarios_total": len(rows),
        "scenarios_passed": scenarios_passed,
        "true_positives": tp,
        "false_negatives": fn,
        "true_negatives": tn,
        "false_positives": fp,
        "recall": recall,
        "false_positive_rate": fp_rate,
        "elapsed_ms": elapsed_ms,
        "scenarios": rows,
    }


def format_report(report: dict[str, Any]) -> str:
    lines = [
        f"cache_axioms ({report['schema']}): passed={report['passed']} "
        f"axioms={','.join(report['axioms_evaluated'])} violations={report['violation_count']}"
    ]
    for v in report["violations"]:
        off = f" @{v['offset']}" if v.get("offset") is not None else ""
        lines.append(f"  [{v['axiom']}/{v['kind']}]{off}: {v['detail']}")
    return "\n".join(lines)


def format_benchmark(rep: dict[str, Any]) -> str:
    lines = [
        f"cache_axioms benchmark: {rep['scenarios_passed']}/{rep['scenarios_total']} passed, "
        f"recall={rep['recall'] * 100:.2f}%, fp_rate={rep['false_positive_rate'] * 100:.2f}%, "
        f"tp={rep['true_positives']} fn={rep['false_negatives']} "
        f"tn={rep['true_negatives']} fp={rep['false_positives']} "
        f"elapsed={rep['elapsed_ms']:.2f}ms"
    ]
    for sc in rep["scenarios"]:
        if not sc["passed"]:
            lines.append(
                f"  [FAIL] {sc['id']} ({sc['axiom']}): expect={sc['expect_violation']} "
                f"detected={sc['detected_violation']} kinds={sc['kinds']}"
            )
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        description="Pure-stdlib prompt-cache prefix stability verifier (CA-1..CA-4)."
    )
    ap.add_argument("--bundle", type=Path, default=None, help="JSON bundle covering CA-1..CA-4")
    ap.add_argument("--prefix-a", type=Path, default=None, help="first rendered prompt prefix file")
    ap.add_argument("--prefix-b", type=Path, default=None, help="second rendered prompt prefix file for CA-2")
    ap.add_argument("--tools-a", type=Path, default=None, help="first JSON tool schema array file for CA-3")
    ap.add_argument("--tools-b", type=Path, default=None, help="second JSON tool schema array file for CA-3")
    ap.add_argument("--benchmark", action="store_true", help="run the 28-scenario CA-1..CA-4 benchmark")
    ap.add_argument("--json", action="store_true", dest="json_stdout", help="emit JSON to stdout")
    ap.add_argument("--strict", action="store_true", help="exit 1 on violations or benchmark misses")
    return ap


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.benchmark:
            rep = run_benchmark()
            if args.json_stdout:
                sys.stdout.write(json.dumps(rep, indent=2, sort_keys=True) + "\n")
            else:
                print(format_benchmark(rep))
            if args.strict and (
                rep["false_negatives"] > 0
                or rep["false_positives"] > 0
                or rep["scenarios_passed"] < rep["scenarios_total"]
            ):
                return 1
            return 0

        bundle: dict[str, Any] = {}
        if args.bundle is not None:
            loaded = json.loads(args.bundle.read_text(encoding="utf-8"))
            if not isinstance(loaded, dict):
                raise ValueError("--bundle must contain a JSON object")
            bundle.update(loaded)
        if args.prefix_a is not None:
            text_a = args.prefix_a.read_text(encoding="utf-8")
            bundle["prefix_a"] = text_a
            bundle.setdefault("text", text_a)
        if args.prefix_b is not None:
            bundle["prefix_b"] = args.prefix_b.read_text(encoding="utf-8")
        if args.tools_a is not None:
            bundle["tools_a"] = args.tools_a.read_text(encoding="utf-8")
        if args.tools_b is not None:
            bundle["tools_b"] = args.tools_b.read_text(encoding="utf-8")

        if not bundle:
            print("cache_axioms ERROR: provide --benchmark, --bundle, --prefix-a, or --tools-a", file=sys.stderr)
            return 2

        report = evaluate_bundle(bundle)
    except (OSError, ValueError) as exc:
        print(f"cache_axioms ERROR: {exc}", file=sys.stderr)
        return 2

    if args.json_stdout:
        sys.stdout.write(json.dumps(report, indent=2, sort_keys=True) + "\n")
    else:
        print(format_report(report))

    if args.strict and not report["passed"]:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
