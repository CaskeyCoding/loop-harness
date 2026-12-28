#!/usr/bin/env python3
'''visual_axioms.py - pure-stdlib perceptual, layout, motion, and CSS token verifier.

Implements seven deterministic visual axioms (VA-1 through VA-7), a pure-stdlib
8-bit PNG decoder and writer (color types 0, 2, 6; all 5 scanline filters),
scene JSON, static CSS, and multi-frame sequence evaluators, and a 41-scenario
benchmark.

VA-5 measures its mid-dissolve brightness dip from a captured mid-dissolve frame
(`--mid-frames`, or `mid_frames=` in the API). Without one the dip is reported as
not measured, never as passed, and `--strict` exits 3 unless `--allow-unmeasured`
is given. `--dissolve-mode` is a reference label only.

Exit codes: 0 clean, 1 violation under `--strict`, 2 usage error, 3 a check was
not measured under `--strict`.

Stdlib-only (Python 3.10+). Zero third-party runtime dependencies.
'''
from __future__ import annotations

import argparse
import json
import math
import re
import statistics
import struct
import sys
import time
import zlib
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Sequence

SCHEMA_VERSION = 'visual-axioms.v1'

PNG_SIGNATURE = b'\x89PNG\r\n\x1a\n'
COLOR_TYPE_CHANNELS = {0: 1, 2: 3, 6: 4}

# Canonical axiom thresholds
VA1_INSET_PX = 1.0
VA1_IOMIN_THRESHOLD = 0.04
VA2_OVERFLOW_THRESHOLD_PX = 1.5
VA3_MOBILE_MAX_WIDTH_PX = 480.0
VA3_TARGET_SIZE_PX = 44.0
VA3_MIN_SPACING_PX = 24.0
VA3_MIN_TARGET_PX = 24.0
VA3_TIGHT_GAP_PX = 8.0
VA4_NORMAL_CONTRAST = 4.5
VA4_LARGE_CONTRAST = 3.0
VA4_LARGE_FONT_PX = 24.0
VA4_LARGE_BOLD_FONT_PX = 18.66
VA5_BACKDROP_JUMP_THRESHOLD = 12.0
VA5_DISSOLVE_DIP_THRESHOLD_PCT = 8.0
VA6_SHIFT_THRESHOLD_PX = 4.0
VA6_ASPECT_THRESHOLD = 0.08
VA7_MAX_UNRESOLVED = 0

_CSS_PROP_RE = re.compile(r'^(?:--[A-Za-z0-9_-]+|[A-Za-z-][A-Za-z0-9_-]*)$')
_CSS_CUSTOM_PROP_RE = re.compile(r'^--[A-Za-z0-9_-]+$')
_CSS_AT_PROPERTY_RE = re.compile(r'^@property\s+(--[A-Za-z0-9_-]+)\b', re.IGNORECASE)
_CSS_SKIP_DIRS = frozenset({'.git', 'node_modules'})


class PNGError(ValueError):
    '''Raised when a PNG byte stream is malformed or uses unsupported features.'''


@dataclass(frozen=True)
class PNGImage:
    '''Decoded 8-bit PNG image in row-major channel byte order.'''

    width: int
    height: int
    color_type: int
    pixels: bytes

    @property
    def channels(self) -> int:
        return COLOR_TYPE_CHANNELS[self.color_type]

    def get_rgba(self, x: int, y: int) -> tuple[int, int, int, int]:
        if x < 0 or x >= self.width or y < 0 or y >= self.height:
            raise IndexError(f'pixel out of bounds: ({x}, {y}) for {self.width}x{self.height}')
        bpp = self.channels
        idx = (y * self.width + x) * bpp
        p = self.pixels
        if bpp == 1:
            g = p[idx]
            return (g, g, g, 255)
        if bpp == 3:
            return (p[idx], p[idx + 1], p[idx + 2], 255)
        return (p[idx], p[idx + 1], p[idx + 2], p[idx + 3])

    def to_luma_flat(self) -> list[float]:
        '''Convert image to flat row-major 8-bit perceptual luma [0.0, 255.0].'''
        p = self.pixels
        n = self.width * self.height
        bpp = self.channels
        if bpp == 1:
            return [float(v) for v in p]
        out = [0.0] * n
        if bpp == 3:
            for i in range(n):
                j = i * 3
                out[i] = 0.2126 * p[j] + 0.7152 * p[j + 1] + 0.0722 * p[j + 2]
        else:
            for i in range(n):
                j = i * 4
                out[i] = 0.2126 * p[j] + 0.7152 * p[j + 1] + 0.0722 * p[j + 2]
        return out


@dataclass(frozen=True)
class Violation:
    axiom: str
    kind: str
    detail: str
    measured: float
    threshold: float
    subject: str = ''


@dataclass(frozen=True)
class AxiomResult:
    axiom: str
    passed: bool
    violations: tuple[Violation, ...] = ()
    metrics: dict[str, Any] = field(default_factory=dict)
    # Checks this axiom defines that could not run on the supplied input.
    # `passed` only covers the checks that did run.
    not_measured: tuple[str, ...] = ()


def _paeth_predictor(a: int, b: int, c: int) -> int:
    p = a + b - c
    pa = abs(p - a)
    pb = abs(p - b)
    pc = abs(p - c)
    if pa <= pb and pa <= pc:
        return a
    if pb <= pc:
        return b
    return c


def decode_png(data: bytes) -> PNGImage:
    '''Decode an 8-bit non-interlaced PNG (color types 0, 2, 6; filters 0..4).'''
    if len(data) < 8 or data[:8] != PNG_SIGNATURE:
        raise PNGError('invalid PNG signature')

    pos = 8
    width = 0
    height = 0
    bit_depth = 0
    color_type = -1
    saw_ihdr = False
    saw_iend = False
    idat_parts: list[bytes] = []

    data_len = len(data)
    while pos + 12 <= data_len:
        length, ctype = struct.unpack('>I4s', data[pos : pos + 8])
        pos += 8
        if pos + length + 4 > data_len:
            raise PNGError(f'truncated PNG chunk {ctype!r}')
        cdata = data[pos : pos + length]
        pos += length
        (expected_crc,) = struct.unpack('>I', data[pos : pos + 4])
        pos += 4

        actual_crc = zlib.crc32(ctype)
        actual_crc = zlib.crc32(cdata, actual_crc) & 0xFFFFFFFF
        if actual_crc != expected_crc:
            raise PNGError(f'CRC mismatch in chunk {ctype!r}')

        if ctype == b'IHDR':
            if length != 13:
                raise PNGError('invalid IHDR length')
            (
                width,
                height,
                bit_depth,
                color_type,
                compression,
                filter_method,
                interlace,
            ) = struct.unpack('>IIBBBBB', cdata)
            if width <= 0 or height <= 0:
                raise PNGError('invalid PNG dimensions')
            if bit_depth != 8:
                raise PNGError(f'unsupported bit depth: {bit_depth}')
            if color_type not in COLOR_TYPE_CHANNELS:
                raise PNGError(f'unsupported color type: {color_type}')
            if compression != 0 or filter_method != 0 or interlace != 0:
                raise PNGError('unsupported PNG compression, filter, or interlace mode')
            saw_ihdr = True
        elif ctype == b'IDAT':
            if not saw_ihdr:
                raise PNGError('IDAT encountered before IHDR')
            idat_parts.append(cdata)
        elif ctype == b'IEND':
            saw_iend = True
            break

    if not saw_ihdr or not saw_iend:
        raise PNGError('missing IHDR or IEND chunk')

    bpp = COLOR_TYPE_CHANNELS[color_type]
    row_bytes = width * bpp
    expected_raw_len = height * (1 + row_bytes)
    try:
        raw = zlib.decompress(b''.join(idat_parts))
    except zlib.error as exc:
        raise PNGError(f'zlib decompression failed: {exc}') from exc

    if len(raw) != expected_raw_len:
        raise PNGError(
            f'decompressed data length {len(raw)} does not match expected {expected_raw_len}'
        )

    out = bytearray(height * row_bytes)
    prev_row = bytearray(row_bytes)
    stride = 1 + row_bytes

    for y in range(height):
        row_start = y * stride
        ftype = raw[row_start]
        src_start = row_start + 1
        dst_start = y * row_bytes
        curr_row = bytearray(row_bytes)

        if ftype == 0:
            curr_row[:] = raw[src_start : src_start + row_bytes]
        elif ftype == 1:
            for x in range(row_bytes):
                left = curr_row[x - bpp] if x >= bpp else 0
                curr_row[x] = (raw[src_start + x] + left) & 0xFF
        elif ftype == 2:
            for x in range(row_bytes):
                curr_row[x] = (raw[src_start + x] + prev_row[x]) & 0xFF
        elif ftype == 3:
            for x in range(row_bytes):
                left = curr_row[x - bpp] if x >= bpp else 0
                up = prev_row[x]
                curr_row[x] = (raw[src_start + x] + ((left + up) >> 1)) & 0xFF
        elif ftype == 4:
            for x in range(row_bytes):
                left = curr_row[x - bpp] if x >= bpp else 0
                up = prev_row[x]
                up_left = prev_row[x - bpp] if x >= bpp else 0
                curr_row[x] = (
                    raw[src_start + x] + _paeth_predictor(left, up, up_left)
                ) & 0xFF
        else:
            raise PNGError(f'unknown PNG scanline filter type: {ftype}')

        out[dst_start : dst_start + row_bytes] = curr_row
        prev_row = curr_row

    return PNGImage(width=width, height=height, color_type=color_type, pixels=bytes(out))


def load_png(path: str | Path) -> PNGImage:
    return decode_png(Path(path).read_bytes())


def _png_chunk(ctype: bytes, cdata: bytes) -> bytes:
    crc = zlib.crc32(ctype)
    crc = zlib.crc32(cdata, crc) & 0xFFFFFFFF
    return struct.pack('>I', len(cdata)) + ctype + cdata + struct.pack('>I', crc)


def encode_png(
    width: int,
    height: int,
    pixels: bytes | bytearray,
    *,
    color_type: int = 6,
    filter_type: int = 0,
) -> bytes:
    '''Encode raw 8-bit pixels to a valid PNG using the requested filter (0..4).'''
    if width <= 0 or height <= 0:
        raise PNGError('width and height must be positive')
    if color_type not in COLOR_TYPE_CHANNELS:
        raise PNGError(f'unsupported color_type: {color_type}')
    if filter_type not in (0, 1, 2, 3, 4):
        raise PNGError(f'unsupported filter_type: {filter_type}')

    bpp = COLOR_TYPE_CHANNELS[color_type]
    row_bytes = width * bpp
    expected_len = height * row_bytes
    if len(pixels) != expected_len:
        raise PNGError(f'expected {expected_len} pixel bytes, got {len(pixels)}')

    raw = bytearray(height * (1 + row_bytes))
    prev_row = bytes(row_bytes)
    stride = 1 + row_bytes

    for y in range(height):
        src = pixels[y * row_bytes : (y + 1) * row_bytes]
        dst_off = y * stride
        raw[dst_off] = filter_type
        dst_data = dst_off + 1

        if filter_type == 0:
            raw[dst_data : dst_data + row_bytes] = src
        elif filter_type == 1:
            for x in range(row_bytes):
                left = src[x - bpp] if x >= bpp else 0
                raw[dst_data + x] = (src[x] - left) & 0xFF
        elif filter_type == 2:
            for x in range(row_bytes):
                raw[dst_data + x] = (src[x] - prev_row[x]) & 0xFF
        elif filter_type == 3:
            for x in range(row_bytes):
                left = src[x - bpp] if x >= bpp else 0
                up = prev_row[x]
                raw[dst_data + x] = (src[x] - ((left + up) >> 1)) & 0xFF
        elif filter_type == 4:
            for x in range(row_bytes):
                left = src[x - bpp] if x >= bpp else 0
                up = prev_row[x]
                up_left = prev_row[x - bpp] if x >= bpp else 0
                raw[dst_data + x] = (
                    src[x] - _paeth_predictor(left, up, up_left)
                ) & 0xFF
        prev_row = bytes(src)

    ihdr = struct.pack('>IIBBBBB', width, height, 8, color_type, 0, 0, 0)
    idat = zlib.compress(bytes(raw), level=6)
    return (
        PNG_SIGNATURE
        + _png_chunk(b'IHDR', ihdr)
        + _png_chunk(b'IDAT', idat)
        + _png_chunk(b'IEND', b'')
    )


def save_png(
    path: str | Path,
    width: int,
    height: int,
    pixels: bytes | bytearray,
    *,
    color_type: int = 6,
    filter_type: int = 0,
) -> Path:
    target = Path(path)
    target.write_bytes(
        encode_png(
            width,
            height,
            pixels,
            color_type=color_type,
            filter_type=filter_type,
        )
    )
    return target


def _box_xywh(item: dict[str, Any]) -> tuple[float, float, float, float]:
    x = float(item.get('x', 0.0))
    y = float(item.get('y', 0.0))
    w = float(item.get('width', item.get('w', 0.0)))
    h = float(item.get('height', item.get('h', 0.0)))
    return (x, y, w, h)


def compute_iomin(
    box_a: tuple[float, float, float, float],
    box_b: tuple[float, float, float, float],
    *,
    inset_px: float = VA1_INSET_PX,
) -> float:
    ax, ay, aw, ah = box_a
    bx, by, bw, bh = box_b
    ax0, ay0, ax1, ay1 = ax + inset_px, ay + inset_px, ax + aw - inset_px, ay + ah - inset_px
    bx0, by0, bx1, by1 = bx + inset_px, by + inset_px, bx + bw - inset_px, by + bh - inset_px
    if ax1 <= ax0 or ay1 <= ay0 or bx1 <= bx0 or by1 <= by0:
        return 0.0
    iw = max(0.0, min(ax1, bx1) - max(ax0, bx0))
    ih = max(0.0, min(ay1, by1) - max(ay0, by0))
    inter = iw * ih
    if inter <= 0.0:
        return 0.0
    min_area = min((ax1 - ax0) * (ay1 - ay0), (bx1 - bx0) * (by1 - by0))
    if min_area <= 0.0:
        return 0.0
    return inter / min_area


def evaluate_va1(
    scene: dict[str, Any],
    *,
    iomin_threshold: float = VA1_IOMIN_THRESHOLD,
    inset_px: float = VA1_INSET_PX,
) -> AxiomResult:
    '''VA-1: DOM and SVG text/label collision check (IoMin > 0.04 after 1px inset).'''
    raw_boxes = list(scene.get('text_boxes', [])) + list(scene.get('labels', []))
    visible = [b for b in raw_boxes if not b.get('hidden', False)]
    violations: list[Violation] = []
    max_iomin = 0.0
    pairs_checked = 0

    for i in range(len(visible)):
        a = visible[i]
        ba = _box_xywh(a)
        id_a = str(a.get('id', f'box_{i}'))
        for j in range(i + 1, len(visible)):
            b = visible[j]
            bb = _box_xywh(b)
            id_b = str(b.get('id', f'box_{j}'))
            pairs_checked += 1
            iomin = compute_iomin(ba, bb, inset_px=inset_px)
            if iomin > max_iomin:
                max_iomin = iomin
            if iomin > iomin_threshold:
                violations.append(
                    Violation(
                        axiom='VA-1',
                        kind='text_label_collision',
                        detail=f'{id_a} collides with {id_b} (IoMin={iomin:.4f})',
                        measured=round(iomin, 6),
                        threshold=iomin_threshold,
                        subject=f'{id_a}<->{id_b}',
                    )
                )

    return AxiomResult(
        axiom='VA-1',
        passed=len(violations) == 0,
        violations=tuple(violations),
        metrics={
            'boxes_checked': len(visible),
            'pairs_checked': pairs_checked,
            'max_iomin': round(max_iomin, 6),
            'threshold': iomin_threshold,
            'inset_px': inset_px,
        },
    )


def evaluate_va2(
    scene: dict[str, Any],
    *,
    overflow_threshold_px: float = VA2_OVERFLOW_THRESHOLD_PX,
) -> AxiomResult:
    '''VA-2: Horizontal viewport overflow and ancestor/SVG viewBox clipping (> 1.5px).'''
    viewport = scene.get('viewport', {})
    vp_width = float(viewport.get('width', 1280.0))
    scroll_width = float(viewport.get('scroll_width', vp_width))
    violations: list[Violation] = []

    vp_overflow = max(0.0, scroll_width - vp_width)
    max_clip_px = vp_overflow

    if vp_overflow > overflow_threshold_px:
        violations.append(
            Violation(
                axiom='VA-2',
                kind='viewport_horizontal_overflow',
                detail=f'scroll_width {scroll_width:.2f} exceeds viewport {vp_width:.2f} by {vp_overflow:.2f}px',
                measured=round(vp_overflow, 4),
                threshold=overflow_threshold_px,
                subject='viewport',
            )
        )

    for idx, cont in enumerate(scene.get('containers', [])):
        overflow_mode = str(cont.get('overflow', 'visible')).lower()
        if overflow_mode not in ('hidden', 'clip'):
            continue
        cx, cy, cw, ch = _box_xywh(cont)
        cx1, cy1 = cx + cw, cy + ch
        cid = str(cont.get('id', f'container_{idx}'))
        for cidx, child in enumerate(cont.get('children', [])):
            if child.get('hidden', False):
                continue
            x, y, w, h = _box_xywh(child)
            over = max(0.0, cx - x, (x + w) - cx1, cy - y, (y + h) - cy1)
            if over > max_clip_px:
                max_clip_px = over
            if over > overflow_threshold_px:
                chid = str(child.get('id', f'child_{cidx}'))
                violations.append(
                    Violation(
                        axiom='VA-2',
                        kind='ancestor_container_clip',
                        detail=f'{chid} overflows {overflow_mode} container {cid} by {over:.2f}px',
                        measured=round(over, 4),
                        threshold=overflow_threshold_px,
                        subject=f'{cid}/{chid}',
                    )
                )

    for idx, svg in enumerate(scene.get('svg_viewboxes', [])):
        vb = svg.get('viewbox', [0.0, 0.0, 0.0, 0.0])
        vx, vy, vw, vh = (float(vb[0]), float(vb[1]), float(vb[2]), float(vb[3]))
        vx1, vy1 = vx + vw, vy + vh
        sid = str(svg.get('id', f'svg_{idx}'))
        for cidx, child in enumerate(svg.get('children', [])):
            if child.get('hidden', False):
                continue
            x, y, w, h = _box_xywh(child)
            over = max(0.0, vx - x, (x + w) - vx1, vy - y, (y + h) - vy1)
            if over > max_clip_px:
                max_clip_px = over
            if over > overflow_threshold_px:
                chid = str(child.get('id', f'svg_child_{cidx}'))
                violations.append(
                    Violation(
                        axiom='VA-2',
                        kind='svg_viewbox_clip',
                        detail=f'{chid} overflows SVG viewBox {sid} by {over:.2f}px',
                        measured=round(over, 4),
                        threshold=overflow_threshold_px,
                        subject=f'{sid}/{chid}',
                    )
                )

    return AxiomResult(
        axiom='VA-2',
        passed=len(violations) == 0,
        violations=tuple(violations),
        metrics={
            'viewport_overflow_px': round(vp_overflow, 4),
            'max_clip_overflow_px': round(max_clip_px, 4),
            'threshold_px': overflow_threshold_px,
        },
    )


def _edge_gap(
    box_a: tuple[float, float, float, float],
    box_b: tuple[float, float, float, float],
) -> float:
    ax, ay, aw, ah = box_a
    bx, by, bw, bh = box_b
    dx = max(0.0, ax - (bx + bw), bx - (ax + aw))
    dy = max(0.0, ay - (by + bh), by - (ay + ah))
    return math.hypot(dx, dy)


def evaluate_va3(
    scene: dict[str, Any],
    *,
    mobile_max_width: float = VA3_MOBILE_MAX_WIDTH_PX,
    target_size_px: float = VA3_TARGET_SIZE_PX,
    min_spacing_px: float = VA3_MIN_SPACING_PX,
    min_target_px: float = VA3_MIN_TARGET_PX,
    tight_gap_px: float = VA3_TIGHT_GAP_PX,
) -> AxiomResult:
    '''VA-3: Narrow-viewport (<= 480px) mobile touch-target size and spacing.'''
    viewport = scene.get('viewport', {})
    vp_width = float(viewport.get('width', 1280.0))
    targets = [t for t in scene.get('touch_targets', []) if not t.get('hidden', False)]

    if vp_width > mobile_max_width:
        return AxiomResult(
            axiom='VA-3',
            passed=True,
            violations=(),
            metrics={
                'active': False,
                'viewport_width': vp_width,
                'targets_checked': len(targets),
            },
        )

    boxes = [_box_xywh(t) for t in targets]
    violations: list[Violation] = []
    min_dim_seen: float | None = None
    min_gap_seen: float | None = None

    for i, target in enumerate(targets):
        tid = str(target.get('id', f'target_{i}'))
        x, y, w, h = boxes[i]
        min_dim = min(w, h)
        if min_dim_seen is None or min_dim < min_dim_seen:
            min_dim_seen = min_dim

        gaps = [_edge_gap(boxes[i], boxes[j]) for j in range(len(boxes)) if j != i]
        min_gap = min(gaps) if gaps else float('inf')
        if math.isfinite(min_gap):
            if min_gap_seen is None or min_gap < min_gap_seen:
                min_gap_seen = min_gap

        if w >= target_size_px and h >= target_size_px:
            continue
        if min_dim >= min_target_px and min_gap >= min_spacing_px:
            continue

        if min_dim < min_target_px and min_gap < tight_gap_px:
            kind = 'tight_gap_below_24px'
            detail = f'{tid} is {w:.1f}x{h:.1f}px with tight gap {min_gap:.1f}px (< {tight_gap_px:.0f}px below {min_target_px:.0f}px)'
            measured = round(min_gap, 4)
            thresh = tight_gap_px
        elif min_dim < min_target_px:
            kind = 'below_24px_minimum'
            detail = f'{tid} is {w:.1f}x{h:.1f}px (below {min_target_px:.0f}px floor)'
            measured = round(min_dim, 4)
            thresh = min_target_px
        else:
            kind = 'below_44px_insufficient_spacing'
            detail = f'{tid} is {w:.1f}x{h:.1f}px (< {target_size_px:.0f}px) with gap {min_gap:.1f}px (< {min_spacing_px:.0f}px)'
            measured = round(min_gap, 4)
            thresh = min_spacing_px

        violations.append(
            Violation(
                axiom='VA-3',
                kind=kind,
                detail=detail,
                measured=measured,
                threshold=thresh,
                subject=tid,
            )
        )

    return AxiomResult(
        axiom='VA-3',
        passed=len(violations) == 0,
        violations=tuple(violations),
        metrics={
            'active': True,
            'viewport_width': vp_width,
            'targets_checked': len(targets),
            'min_target_dim_px': round(min_dim_seen, 4) if min_dim_seen is not None else None,
            'min_edge_gap_px': round(min_gap_seen, 4) if min_gap_seen is not None else None,
        },
    )


def parse_color_rgba(value: str | Sequence[float]) -> tuple[float, float, float, float]:
    if isinstance(value, str):
        s = value.strip()
        if s.startswith('#'):
            h = s[1:]
            if len(h) == 3:
                return (
                    float(int(h[0] * 2, 16)),
                    float(int(h[1] * 2, 16)),
                    float(int(h[2] * 2, 16)),
                    255.0,
                )
            if len(h) == 6:
                return (
                    float(int(h[0:2], 16)),
                    float(int(h[2:4], 16)),
                    float(int(h[4:6], 16)),
                    255.0,
                )
            if len(h) == 8:
                return (
                    float(int(h[0:2], 16)),
                    float(int(h[2:4], 16)),
                    float(int(h[4:6], 16)),
                    float(int(h[6:8], 16)),
                )
        raise ValueError(f'unsupported color string: {value!r}')
    seq = list(value)
    if len(seq) == 3:
        return (float(seq[0]), float(seq[1]), float(seq[2]), 255.0)
    if len(seq) == 4:
        a = float(seq[3])
        if 0.0 <= a <= 1.0 and isinstance(seq[3], float):
            a = a * 255.0
        return (float(seq[0]), float(seq[1]), float(seq[2]), a)
    raise ValueError(f'unsupported color sequence: {value!r}')


def composite_rgba_over_rgb(
    fg: tuple[float, float, float, float],
    bg: tuple[float, float, float],
) -> tuple[float, float, float]:
    alpha = max(0.0, min(1.0, fg[3] / 255.0))
    inv = 1.0 - alpha
    return (
        fg[0] * alpha + bg[0] * inv,
        fg[1] * alpha + bg[1] * inv,
        fg[2] * alpha + bg[2] * inv,
    )


def srgb_channel_to_linear(c8: float) -> float:
    c = max(0.0, min(1.0, c8 / 255.0))
    if c <= 0.03928:
        return c / 12.92
    return ((c + 0.055) / 1.055) ** 2.4


def relative_luminance(rgb: tuple[float, float, float]) -> float:
    return (
        0.2126 * srgb_channel_to_linear(rgb[0])
        + 0.7152 * srgb_channel_to_linear(rgb[1])
        + 0.0722 * srgb_channel_to_linear(rgb[2])
    )


def contrast_ratio(
    rgb1: tuple[float, float, float],
    rgb2: tuple[float, float, float],
) -> float:
    l1 = relative_luminance(rgb1)
    l2 = relative_luminance(rgb2)
    hi, lo = (l1, l2) if l1 >= l2 else (l2, l1)
    return (hi + 0.05) / (lo + 0.05)


def sample_patch_rgb(
    image: PNGImage,
    rect: dict[str, Any],
) -> tuple[float, float, float]:
    x, y, w, h = _box_xywh(rect)
    x0 = max(0, min(image.width - 1, int(math.floor(x))))
    y0 = max(0, min(image.height - 1, int(math.floor(y))))
    x1 = max(x0 + 1, min(image.width, int(math.ceil(x + w))))
    y1 = max(y0 + 1, min(image.height, int(math.ceil(y + h))))
    rs: list[int] = []
    gs: list[int] = []
    bs: list[int] = []
    for py in range(y0, y1):
        for px in range(x0, x1):
            r, g, b, _ = image.get_rgba(px, py)
            rs.append(r)
            gs.append(g)
            bs.append(b)
    return (
        float(statistics.median(rs)),
        float(statistics.median(gs)),
        float(statistics.median(bs)),
    )


def evaluate_va4(
    scene: dict[str, Any],
    *,
    image: PNGImage | None = None,
    normal_threshold: float = VA4_NORMAL_CONTRAST,
    large_threshold: float = VA4_LARGE_CONTRAST,
) -> AxiomResult:
    '''VA-4: Pixel-sampled or composited WCAG sRGB luminance contrast.'''
    checks = scene.get('contrast_checks', [])
    violations: list[Violation] = []
    min_ratio: float | None = None

    for idx, item in enumerate(checks):
        cid = str(item.get('id', f'contrast_{idx}'))
        fg_rgba = parse_color_rgba(item['fg'])
        if 'fg_alpha' in item:
            fg_rgba = (fg_rgba[0], fg_rgba[1], fg_rgba[2], float(item['fg_alpha']) * 255.0)

        if 'bg' in item and item['bg'] is not None:
            bg_rgba = parse_color_rgba(item['bg'])
            bg_rgb = (bg_rgba[0], bg_rgba[1], bg_rgba[2])
        elif image is not None and 'rect' in item:
            bg_rgb = sample_patch_rgb(image, item['rect'])
        else:
            raise ValueError(f'contrast check {cid} requires bg color or PNG image + rect')

        fg_rgb = composite_rgba_over_rgb(fg_rgba, bg_rgb)
        ratio = contrast_ratio(fg_rgb, bg_rgb)
        if min_ratio is None or ratio < min_ratio:
            min_ratio = ratio

        font_size = float(item.get('font_size', 16.0))
        bold = bool(item.get('bold', False))
        is_large = bool(item.get('large_text', False)) or (
            font_size >= VA4_LARGE_FONT_PX
            or (bold and font_size >= VA4_LARGE_BOLD_FONT_PX)
        )
        threshold = large_threshold if is_large else normal_threshold
        if ratio < threshold:
            scale_tag = 'large' if is_large else 'normal'
            violations.append(
                Violation(
                    axiom='VA-4',
                    kind=f'low_contrast_{scale_tag}',
                    detail=f'{cid} contrast {ratio:.2f}:1 is below {threshold:.1f}:1 ({scale_tag} text)',
                    measured=round(ratio, 4),
                    threshold=threshold,
                    subject=cid,
                )
            )

    return AxiomResult(
        axiom='VA-4',
        passed=len(violations) == 0,
        violations=tuple(violations),
        metrics={
            'checks_evaluated': len(checks),
            'min_contrast_ratio': round(min_ratio, 4) if min_ratio is not None else None,
            'normal_threshold': normal_threshold,
            'large_threshold': large_threshold,
        },
    )


def _outer_border_median_luma(luma: list[float], width: int, height: int) -> float:
    band = max(2, min(width, height) // 16)
    vals: list[float] = []
    for y in range(height):
        row_off = y * width
        if y < band or y >= height - band:
            vals.extend(luma[row_off : row_off + width])
        else:
            vals.extend(luma[row_off : row_off + band])
            vals.extend(luma[row_off + width - band : row_off + width])
    return float(statistics.median(vals))


def evaluate_va5(
    frames: Sequence[PNGImage],
    *,
    mid_frames: Sequence[PNGImage | None] | None = None,
    dissolve_mode: str = 'stacked',
    backdrop_jump_threshold: float = VA5_BACKDROP_JUMP_THRESHOLD,
    dissolve_dip_threshold_pct: float = VA5_DISSOLVE_DIP_THRESHOLD_PCT,
) -> AxiomResult:
    '''VA-5: Outer-backdrop median luma jump (> 12.0) and measured mid-dissolve dip (> 8%).

    The backdrop jump is measured between consecutive `frames`.

    The dip is measured only from `mid_frames`: one frame captured midway through
    each transition (`mid_frames[t]` sits between `frames[t]` and `frames[t + 1]`;
    use None for a transition with no capture). The dip is how far the mid frame's
    mean luma falls below the darker of its two endpoints, as a percentage.

    With no mid frame the dip is reported as not measured: `dissolve_dip_pct` is
    None, `dip_source` is 'not_measured', and the result lists 'mid_dissolve_dip'
    in `not_measured`. It is never reported as a passing 0%.

    `dissolve_mode` no longer affects the verdict. The value a compositing model
    predicts for the declared mode is kept as `modelled_dip_pct` for reference.
    A declaration is not a measurement: only a captured frame can pass or fail.
    '''
    if dissolve_mode not in ('stacked', 'unstacked'):
        raise ValueError(f'dissolve_mode must be stacked or unstacked, got {dissolve_mode!r}')
    if len(frames) < 2:
        raise ValueError('VA-5 requires at least 2 frames')

    w0, h0 = frames[0].width, frames[0].height
    for idx, frame in enumerate(frames):
        if frame.width != w0 or frame.height != h0:
            raise ValueError(
                f'frame {idx} size {frame.width}x{frame.height} differs from frame 0 ({w0}x{h0})'
            )

    transition_count = len(frames) - 1
    mids: list[PNGImage | None] = (
        [None] * transition_count if mid_frames is None else list(mid_frames)
    )
    if len(mids) != transition_count:
        raise ValueError(
            f'mid_frames needs one entry per transition ({transition_count}), got {len(mids)}'
        )
    for idx, mid in enumerate(mids):
        if mid is not None and (mid.width != w0 or mid.height != h0):
            raise ValueError(
                f'mid frame {idx} size {mid.width}x{mid.height} differs from frame 0 ({w0}x{h0})'
            )

    lumas = [f.to_luma_flat() for f in frames]
    border_medians = [_outer_border_median_luma(lu, w0, h0) for lu in lumas]
    mean_lumas = [sum(lu) / len(lu) for lu in lumas]

    violations: list[Violation] = []
    transitions: list[dict[str, Any]] = []
    max_jump = 0.0
    max_dip_pct: float | None = None
    measured_count = 0

    for t in range(transition_count):
        jump = abs(border_medians[t + 1] - border_medians[t])
        if jump > max_jump:
            max_jump = jump

        mu_a = mean_lumas[t]
        mu_b = mean_lumas[t + 1]
        ref_min = min(mu_a, mu_b)

        # Reference only. Stacked: base held at opacity 1.0, next frame at alpha 0.5.
        # Unstacked: two opacity 0.5 layers over a black canvas, 0.25 * A + 0.5 * B.
        if dissolve_mode == 'stacked':
            modelled_mid = 0.5 * mu_a + 0.5 * mu_b
        else:
            modelled_mid = 0.25 * mu_a + 0.5 * mu_b
        modelled_dip_pct = max(0.0, (ref_min - modelled_mid) / max(ref_min, 1e-6) * 100.0)

        mid = mids[t]
        mid_mean: float | None = None
        dip_pct: float | None = None
        if mid is not None:
            mid_luma = mid.to_luma_flat()
            mid_mean = sum(mid_luma) / len(mid_luma)
            dip_pct = max(0.0, (ref_min - mid_mean) / max(ref_min, 1e-6) * 100.0)
            measured_count += 1
            if max_dip_pct is None or dip_pct > max_dip_pct:
                max_dip_pct = dip_pct

        transitions.append(
            {
                'pair': f'{t}->{t + 1}',
                'backdrop_median_from': round(border_medians[t], 4),
                'backdrop_median_to': round(border_medians[t + 1], 4),
                'backdrop_jump': round(jump, 4),
                'mean_luma_from': round(mu_a, 4),
                'mean_luma_to': round(mu_b, 4),
                'dip_source': 'measured' if mid is not None else 'not_measured',
                'midpoint_luma': round(mid_mean, 4) if mid_mean is not None else None,
                'dissolve_dip_pct': round(dip_pct, 4) if dip_pct is not None else None,
                'modelled_dip_pct': round(modelled_dip_pct, 4),
            }
        )

        if jump > backdrop_jump_threshold:
            violations.append(
                Violation(
                    axiom='VA-5',
                    kind='backdrop_luminance_jump',
                    detail=f'frame {t}->{t + 1} outer backdrop median jumped {jump:.2f} luma units (> {backdrop_jump_threshold:.1f})',
                    measured=round(jump, 4),
                    threshold=backdrop_jump_threshold,
                    subject=f'frame_{t}->{t + 1}',
                )
            )

        if dip_pct is not None and dip_pct > dissolve_dip_threshold_pct:
            violations.append(
                Violation(
                    axiom='VA-5',
                    kind='mid_dissolve_brightness_dip',
                    detail=f'frame {t}->{t + 1} measured mid-dissolve brightness dipped {dip_pct:.2f}% (> {dissolve_dip_threshold_pct:.1f}%)',
                    measured=round(dip_pct, 4),
                    threshold=dissolve_dip_threshold_pct,
                    subject=f'frame_{t}->{t + 1}',
                )
            )

    if measured_count == transition_count:
        dip_status = 'measured'
    elif measured_count == 0:
        dip_status = 'not_measured'
    else:
        dip_status = 'partial'

    return AxiomResult(
        axiom='VA-5',
        passed=len(violations) == 0,
        violations=tuple(violations),
        metrics={
            'dissolve_mode': dissolve_mode,
            'frame_count': len(frames),
            'border_medians': [round(m, 4) for m in border_medians],
            'mean_lumas': [round(m, 4) for m in mean_lumas],
            'max_backdrop_jump': round(max_jump, 4),
            'dip_status': dip_status,
            'dip_transitions_measured': measured_count,
            'max_dissolve_dip_pct': round(max_dip_pct, 4) if max_dip_pct is not None else None,
            'transitions': transitions,
        },
        not_measured=() if dip_status == 'measured' else ('mid_dissolve_dip',),
    )


def _sobel_magnitude(luma: list[float], width: int, height: int) -> list[float]:
    grad = [0.0] * (width * height)
    hypot = math.hypot
    for y in range(1, height - 1):
        row_m = (y - 1) * width
        row_0 = y * width
        row_p = (y + 1) * width
        for x in range(1, width - 1):
            tl = luma[row_m + x - 1]
            tc = luma[row_m + x]
            tr = luma[row_m + x + 1]
            ml = luma[row_0 + x - 1]
            mr = luma[row_0 + x + 1]
            bl = luma[row_p + x - 1]
            bc = luma[row_p + x]
            br = luma[row_p + x + 1]
            gx = -tl + tr - 2.0 * ml + 2.0 * mr - bl + br
            gy = -tl - 2.0 * tc - tr + bl + 2.0 * bc + br
            grad[row_0 + x] = hypot(gx, gy)
    return grad


def _downsample_grid(grid: list[float], width: int, height: int, factor: int) -> tuple[list[float], int, int]:
    if factor <= 1:
        return (grid, width, height)
    nw = max(1, width // factor)
    nh = max(1, height // factor)
    out = [0.0] * (nw * nh)
    inv = 1.0 / (factor * factor)
    for ny in range(nh):
        by = ny * factor
        out_row = ny * nw
        for nx in range(nw):
            bx = nx * factor
            acc = 0.0
            for dy in range(factor):
                r_off = (by + dy) * width + bx
                for dx in range(factor):
                    acc += grid[r_off + dx]
            out[out_row + nx] = acc * inv
    return (out, nw, nh)


def _ncc_at_shift(
    ga: list[float],
    gb: list[float],
    width: int,
    height: int,
    dx: int,
    dy: int,
    margin: int,
) -> float:
    x0 = max(margin, margin - dx)
    x1 = min(width - margin, width - margin - dx)
    y0 = max(margin, margin - dy)
    y1 = min(height - margin, height - margin - dy)
    if x1 <= x0 or y1 <= y0:
        return -1.0

    count = (x1 - x0) * (y1 - y0)
    sum_a = 0.0
    sum_b = 0.0
    for y in range(y0, y1):
        ra = y * width
        rb = (y + dy) * width + dx
        for x in range(x0, x1):
            sum_a += ga[ra + x]
            sum_b += gb[rb + x]
    mean_a = sum_a / count
    mean_b = sum_b / count

    num = 0.0
    den_a = 0.0
    den_b = 0.0
    for y in range(y0, y1):
        ra = y * width
        rb = (y + dy) * width + dx
        for x in range(x0, x1):
            va = ga[ra + x] - mean_a
            vb = gb[rb + x] - mean_b
            num += va * vb
            den_a += va * va
            den_b += vb * vb
    denom = math.sqrt(den_a * den_b)
    if denom <= 1e-12:
        return 0.0
    return num / denom


def _estimate_edge_shift(
    ga: list[float],
    gb: list[float],
    width: int,
    height: int,
) -> tuple[int, int, float]:
    '''Find peak 2D normalized gradient-edge cross-correlation shift (dx, dy).'''
    max_dim = max(width, height)
    if max_dim <= 64:
        max_shift = min(14, width // 4, height // 4)
        margin = max(2, min(width, height) // 12)
        best_dx, best_dy, best_ncc = 0, 0, -2.0
        for dy in range(-max_shift, max_shift + 1):
            for dx in range(-max_shift, max_shift + 1):
                score = _ncc_at_shift(ga, gb, width, height, dx, dy, margin)
                if score > best_ncc or (
                    abs(score - best_ncc) <= 1e-9
                    and (dx * dx + dy * dy) < (best_dx * best_dx + best_dy * best_dy)
                ):
                    best_dx, best_dy, best_ncc = dx, dy, score
        return (best_dx, best_dy, best_ncc)

    # Coarse-to-fine pyramid for larger frames (e.g. 256x256)
    coarse_factor = max(2, max_dim // 32)
    ga_c, cw, ch = _downsample_grid(ga, width, height, coarse_factor)
    gb_c, _, _ = _downsample_grid(gb, width, height, coarse_factor)
    c_max = min(6, cw // 4, ch // 4)
    c_margin = max(1, min(cw, ch) // 10)

    candidates: list[tuple[float, int, int]] = []
    for dy in range(-c_max, c_max + 1):
        for dx in range(-c_max, c_max + 1):
            score = _ncc_at_shift(ga_c, gb_c, cw, ch, dx, dy, c_margin)
            candidates.append((score, dx, dy))
    candidates.sort(key=lambda item: (-item[0], item[1] * item[1] + item[2] * item[2]))
    top_coarse = candidates[:3]

    # Mid-level refinement if coarse_factor >= 4
    mid_seeds: list[tuple[int, int]] = []
    if coarse_factor >= 4:
        mid_factor = coarse_factor // 2
        ga_m, mw, mh = _downsample_grid(ga, width, height, mid_factor)
        gb_m, _, _ = _downsample_grid(gb, width, height, mid_factor)
        m_margin = max(2, min(mw, mh) // 10)
        ratio = coarse_factor / mid_factor
        seen_m: set[tuple[int, int]] = set()
        mid_scores: list[tuple[float, int, int]] = []
        for _, cdx, cdy in top_coarse:
            bx = int(round(cdx * ratio))
            by = int(round(cdy * ratio))
            for ddy in range(-2, 3):
                for ddx in range(-2, 3):
                    cand = (bx + ddx, by + ddy)
                    if cand in seen_m:
                        continue
                    seen_m.add(cand)
                    s = _ncc_at_shift(ga_m, gb_m, mw, mh, cand[0], cand[1], m_margin)
                    mid_scores.append((s, cand[0], cand[1]))
        mid_scores.sort(key=lambda item: (-item[0], item[1] * item[1] + item[2] * item[2]))
        for _, mdx, mdy in mid_scores[:2]:
            mid_seeds.append((mdx * mid_factor, mdy * mid_factor))
    else:
        for _, cdx, cdy in top_coarse[:2]:
            mid_seeds.append((cdx * coarse_factor, cdy * coarse_factor))

    # Include (0, 0) anchor so small registered shifts are always evaluated exactly
    mid_seeds.append((0, 0))

    full_margin = max(4, min(width, height) // 12)
    seen_full: set[tuple[int, int]] = set()
    best_dx, best_dy, best_ncc = 0, 0, -2.0
    radius = max(3, coarse_factor // 2)
    for sx, sy in mid_seeds:
        for ddy in range(-radius, radius + 1):
            for ddx in range(-radius, radius + 1):
                dx = sx + ddx
                dy = sy + ddy
                if (dx, dy) in seen_full:
                    continue
                seen_full.add((dx, dy))
                score = _ncc_at_shift(ga, gb, width, height, dx, dy, full_margin)
                if score > best_ncc or (
                    abs(score - best_ncc) <= 1e-9
                    and (dx * dx + dy * dy) < (best_dx * best_dx + best_dy * best_dy)
                ):
                    best_dx, best_dy, best_ncc = dx, dy, score

    return (best_dx, best_dy, best_ncc)


def _subject_bbox(
    luma: list[float],
    grad: list[float],
    width: int,
    height: int,
    backdrop_luma: float,
) -> tuple[int, int, int, int]:
    devs = [abs(v - backdrop_luma) for v in luma]
    max_dev = max(devs) if devs else 0.0
    max_grad = max(grad) if grad else 0.0
    dev_thresh = max(18.0, 0.22 * max_dev)
    grad_thresh = max(45.0, 0.25 * max_grad)

    rim = 2 if min(width, height) >= 32 else 1
    row_counts = [0] * height
    col_counts = [0] * width
    for y in range(rim, height - rim):
        row_off = y * width
        rc = 0
        for x in range(rim, width - rim):
            idx = row_off + x
            if devs[idx] > dev_thresh or grad[idx] > grad_thresh:
                rc += 1
                col_counts[x] += 1
        row_counts[y] = rc

    max_row = max(row_counts) if row_counts else 0
    max_col = max(col_counts) if col_counts else 0
    min_row_px = max(2, int(max_row * 0.15)) if max_row >= 8 else 1
    min_col_px = max(2, int(max_col * 0.15)) if max_col >= 8 else 1
    active_rows = [y for y, c in enumerate(row_counts) if c >= min_row_px]
    active_cols = [x for x, c in enumerate(col_counts) if c >= min_col_px]
    if not active_rows:
        active_rows = [y for y, c in enumerate(row_counts) if c > 0]
    if not active_cols:
        active_cols = [x for x, c in enumerate(col_counts) if c > 0]
    if not active_rows or not active_cols:
        return (0, 0, width, height)

    x0, x1 = active_cols[0], active_cols[-1]
    y0, y1 = active_rows[0], active_rows[-1]
    return (x0, y0, x1 - x0 + 1, y1 - y0 + 1)


def evaluate_va6(
    frames: Sequence[PNGImage],
    *,
    shift_threshold_px: float = VA6_SHIFT_THRESHOLD_PX,
    aspect_threshold: float = VA6_ASPECT_THRESHOLD,
) -> AxiomResult:
    '''VA-6: Registered subject 2D gradient-edge NCC shift (> 4px) and aspect jump (> 0.08).'''
    if len(frames) < 2:
        raise ValueError('VA-6 requires at least 2 frames')

    w0, h0 = frames[0].width, frames[0].height
    for idx, frame in enumerate(frames):
        if frame.width != w0 or frame.height != h0:
            raise ValueError(
                f'frame {idx} size {frame.width}x{frame.height} differs from frame 0 ({w0}x{h0})'
            )

    lumas = [f.to_luma_flat() for f in frames]
    grads = [_sobel_magnitude(lu, w0, h0) for lu in lumas]
    borders = [_outer_border_median_luma(lu, w0, h0) for lu in lumas]
    bboxes = [
        _subject_bbox(lumas[i], grads[i], w0, h0, borders[i])
        for i in range(len(frames))
    ]
    aspects = [bb[2] / max(1, bb[3]) for bb in bboxes]

    violations: list[Violation] = []
    transitions: list[dict[str, Any]] = []
    max_shift = 0.0
    max_aspect_jump = 0.0

    for t in range(len(frames) - 1):
        dx, dy, ncc = _estimate_edge_shift(grads[t], grads[t + 1], w0, h0)
        shift_px = math.hypot(dx, dy)
        aspect_jump = abs(aspects[t + 1] - aspects[t])
        if shift_px > max_shift:
            max_shift = shift_px
        if aspect_jump > max_aspect_jump:
            max_aspect_jump = aspect_jump

        transitions.append(
            {
                'pair': f'{t}->{t + 1}',
                'dx': dx,
                'dy': dy,
                'shift_px': round(shift_px, 4),
                'ncc_peak': round(ncc, 4),
                'bbox_from': list(bboxes[t]),
                'bbox_to': list(bboxes[t + 1]),
                'aspect_from': round(aspects[t], 4),
                'aspect_to': round(aspects[t + 1], 4),
                'aspect_jump': round(aspect_jump, 4),
            }
        )

        if shift_px > shift_threshold_px:
            violations.append(
                Violation(
                    axiom='VA-6',
                    kind='registration_shift',
                    detail=f'frame {t}->{t + 1} edge NCC shift ({dx}, {dy}) = {shift_px:.2f}px (> {shift_threshold_px:.1f}px)',
                    measured=round(shift_px, 4),
                    threshold=shift_threshold_px,
                    subject=f'frame_{t}->{t + 1}',
                )
            )
        if aspect_jump > aspect_threshold:
            violations.append(
                Violation(
                    axiom='VA-6',
                    kind='aspect_ratio_jump',
                    detail=f'frame {t}->{t + 1} subject aspect ratio jumped {aspect_jump:.4f} ({aspects[t]:.3f}->{aspects[t + 1]:.3f}, > {aspect_threshold:.2f})',
                    measured=round(aspect_jump, 4),
                    threshold=aspect_threshold,
                    subject=f'frame_{t}->{t + 1}',
                )
            )

    return AxiomResult(
        axiom='VA-6',
        passed=len(violations) == 0,
        violations=tuple(violations),
        metrics={
            'frame_count': len(frames),
            'max_shift_px': round(max_shift, 4),
            'max_aspect_jump': round(max_aspect_jump, 4),
            'transitions': transitions,
        },
    )


def _strip_css_comments_and_strings(css_text: str) -> str:
    '''Strip CSS block comments (/* ... */) and string literal contents safely.'''
    out: list[str] = []
    n = len(css_text)
    i = 0
    while i < n:
        ch = css_text[i]
        if ch == '/' and i + 1 < n and css_text[i + 1] == '*':
            i += 2
            while i < n:
                if css_text[i] == '*' and i + 1 < n and css_text[i + 1] == '/':
                    i += 2
                    break
                out.append('\n' if css_text[i] == '\n' else ' ')
                i += 1
            out.append(' ')
            continue
        if ch in ('"', "'"):
            quote = ch
            out.append(quote)
            i += 1
            while i < n:
                c = css_text[i]
                if c == '\\' and i + 1 < n:
                    out.append('\n' if css_text[i + 1] == '\n' else ' ')
                    i += 2
                    continue
                if c == quote:
                    out.append(quote)
                    i += 1
                    break
                out.append('\n' if c == '\n' else ' ')
                i += 1
            continue
        out.append(ch)
        i += 1
    return ''.join(out)


def _find_top_level_char(text: str, target: str) -> int:
    depth = 0
    for idx, ch in enumerate(text):
        if ch == '(':
            depth += 1
        elif ch == ')':
            depth = max(0, depth - 1)
        elif ch == target and depth == 0:
            return idx
    return -1


def _extract_css_declarations(
    stripped_css: str,
    *,
    default_selector: str = '<inline>',
) -> tuple[list[tuple[str, str, str]], set[str]]:
    '''Extract (selector, property, value) declarations and @property tokens.'''
    declarations: list[tuple[str, str, str]] = []
    at_properties: set[str] = set()
    block_stack: list[str] = []
    buf: list[str] = []
    paren_depth = 0

    def _current_selector() -> str:
        for entry in reversed(block_stack):
            if entry and not entry.startswith('@'):
                return entry
        if block_stack:
            return block_stack[-1]
        return default_selector

    def _flush_decl() -> None:
        raw = ''.join(buf).strip()
        buf.clear()
        if not raw or raw.startswith('@'):
            return
        colon = _find_top_level_char(raw, ':')
        if colon < 0:
            return
        prop = raw[:colon].strip()
        val = raw[colon + 1 :].strip()
        if not _CSS_PROP_RE.match(prop):
            return
        declarations.append((_current_selector(), prop, val))

    for ch in stripped_css:
        if ch == '(':
            paren_depth += 1
            buf.append(ch)
        elif ch == ')':
            paren_depth = max(0, paren_depth - 1)
            buf.append(ch)
        elif ch == '{' and paren_depth == 0:
            prelude = ' '.join(''.join(buf).split())
            buf.clear()
            m = _CSS_AT_PROPERTY_RE.match(prelude)
            if m:
                at_properties.add(m.group(1))
            block_stack.append(prelude)
        elif ch == ';' and paren_depth == 0:
            _flush_decl()
        elif ch == '}' and paren_depth == 0:
            _flush_decl()
            if block_stack:
                block_stack.pop()
        else:
            buf.append(ch)

    _flush_decl()
    return declarations, at_properties


def _iter_top_level_var_calls(expr: str) -> list[tuple[str, str | None, str]]:
    '''Return top-level (token_name, fallback_or_none, raw_call) from a CSS value.'''
    calls: list[tuple[str, str | None, str]] = []
    n = len(expr)
    i = 0
    while i < n:
        if (
            i + 4 <= n
            and expr[i : i + 4].lower() == 'var('
            and (i == 0 or not (expr[i - 1].isalnum() or expr[i - 1] in ('_', '-')))
        ):
            start = i
            j = i + 4
            depth = 1
            while j < n and depth > 0:
                c = expr[j]
                if c == '(':
                    depth += 1
                elif c == ')':
                    depth -= 1
                j += 1
            if depth != 0:
                break
            raw_call = expr[start:j]
            inner = expr[i + 4 : j - 1]
            comma = _find_top_level_char(inner, ',')
            if comma >= 0:
                token = inner[:comma].strip()
                fallback: str | None = inner[comma + 1 :].strip()
            else:
                token = inner.strip()
                fallback = None
            calls.append((token, fallback, raw_call))
            i = j
        else:
            i += 1
    return calls


def _validate_var_call(
    token: str,
    fallback: str | None,
    defined_tokens: set[str],
    *,
    check_nested_fallbacks: bool = True,
    chain: tuple[str, ...] = (),
) -> list[tuple[str, str, tuple[str, ...]]]:
    '''Recursively validate var(--name[, fallback]).

    Returns a list of (unresolved_token, kind, resolution_chain) failures.
    '''
    if not _CSS_CUSTOM_PROP_RE.match(token):
        return [(token or '<invalid>', 'invalid_css_var_name', chain + (token,))]

    if token in defined_tokens:
        return []

    next_chain = chain + (token,)
    if fallback is None:
        kind = 'undefined_nested_css_token' if chain else 'undefined_css_token'
        return [(token, kind, next_chain)]

    if fallback.strip() == '':
        kind = (
            'undefined_nested_css_token_empty_fallback'
            if chain
            else 'undefined_css_token_empty_fallback'
        )
        return [(token, kind, next_chain)]

    nested_calls = _iter_top_level_var_calls(fallback)
    if not nested_calls or not check_nested_fallbacks:
        return []

    failures: list[tuple[str, str, tuple[str, ...]]] = []
    for nested_token, nested_fallback, _ in nested_calls:
        failures.extend(
            _validate_var_call(
                nested_token,
                nested_fallback,
                defined_tokens,
                check_nested_fallbacks=check_nested_fallbacks,
                chain=next_chain,
            )
        )
    return failures


def collect_css_files(paths: Sequence[str | Path]) -> list[Path]:
    '''Expand CSS file and directory paths into a sorted deterministic file list.'''
    collected: list[Path] = []
    seen: set[Path] = set()
    for raw in paths:
        p = Path(raw)
        if not p.exists():
            raise FileNotFoundError(f'CSS path does not exist: {p}')
        if p.is_file():
            resolved = p.resolve()
            if resolved not in seen:
                seen.add(resolved)
                collected.append(p)
        elif p.is_dir():
            for child in sorted(p.rglob('*.css')):
                if any(part in _CSS_SKIP_DIRS for part in child.parts):
                    continue
                if child.is_file():
                    resolved = child.resolve()
                    if resolved not in seen:
                        seen.add(resolved)
                        collected.append(child)
    return collected


def _load_css_sources(paths: Sequence[str | Path]) -> list[tuple[str, str]]:
    files = collect_css_files(paths)
    return [(str(f), f.read_text(encoding='utf-8')) for f in files]


def check_va7_undefined_css_tokens(
    scene: dict[str, Any] | None = None,
    *,
    css_sources: Sequence[tuple[str, str]] | None = None,
    root_css_sources: Sequence[tuple[str, str]] | None = None,
    defined_tokens: Sequence[str] | set[str] | None = None,
    max_unresolved: int = VA7_MAX_UNRESOLVED,
    check_nested_fallbacks: bool = True,
) -> AxiomResult:
    '''VA-7: Undefined CSS custom property and dead-token gate.

    Supports both probe/DOM JSON mode (unresolved_css_vars, stylesheet,
    stylesheets, inline_styles, defined_custom_properties) and static CSS
    corpus mode (--css and optional --css-root).
    '''
    declared: set[str] = set()
    if defined_tokens:
        for tok in defined_tokens:
            name = str(tok).strip()
            if _CSS_CUSTOM_PROP_RE.match(name):
                declared.add(name)

    target_sources: list[tuple[str, str, str]] = []  # (source_label, default_selector, css_text)
    root_only_sources: list[tuple[str, str]] = []

    if root_css_sources:
        root_only_sources.extend(root_css_sources)
    if css_sources:
        for src_label, css_text in css_sources:
            target_sources.append((src_label, '<stylesheet>', css_text))

    probe_entries: list[dict[str, Any]] = []
    if scene is not None:
        raw_defined = scene.get('defined_custom_properties')
        if isinstance(raw_defined, dict):
            for k, v in raw_defined.items():
                name = str(k).strip()
                if _CSS_CUSTOM_PROP_RE.match(name) and str(v).strip() != '':
                    declared.add(name)
        elif isinstance(raw_defined, (list, tuple, set)):
            for item in raw_defined:
                name = str(item).strip()
                if _CSS_CUSTOM_PROP_RE.match(name):
                    declared.add(name)

        if isinstance(scene.get('stylesheet'), str) and scene['stylesheet'].strip():
            target_sources.append(('scene:stylesheet', '<stylesheet>', scene['stylesheet']))

        for idx, sheet in enumerate(scene.get('stylesheets', [])):
            if isinstance(sheet, str):
                target_sources.append((f'scene:stylesheets[{idx}]', '<stylesheet>', sheet))
            elif isinstance(sheet, dict):
                src = str(sheet.get('sourceHref', sheet.get('source', f'scene:stylesheets[{idx}]')))
                txt = str(sheet.get('css', sheet.get('text', '')))
                if txt.strip():
                    target_sources.append((src, '<stylesheet>', txt))

        for idx, entry in enumerate(scene.get('inline_styles', [])):
            if isinstance(entry, str):
                target_sources.append((f'scene:inline_styles[{idx}]', '<inline>', entry))
            elif isinstance(entry, dict):
                selector = str(entry.get('selector', entry.get('id', f'inline_{idx}')))
                source = str(entry.get('sourceHref', entry.get('source', f'inline:{selector}')))
                if 'style' in entry and isinstance(entry['style'], str):
                    target_sources.append((source, selector, entry['style']))
                elif 'property' in entry and 'value' in entry:
                    decl_css = f"{entry['property']}: {entry['value']};"
                    target_sources.append((source, selector, decl_css))

        for item in scene.get('unresolved_css_vars', []):
            if isinstance(item, dict):
                probe_entries.append(item)

    # Pass 1: strip comments/strings and collect all declared custom properties
    for _, css_text in root_only_sources:
        stripped = _strip_css_comments_and_strings(css_text)
        decls, at_props = _extract_css_declarations(stripped)
        declared.update(at_props)
        for _, prop, val in decls:
            if prop.startswith('--') and val.strip() != '':
                declared.add(prop)

    parsed_targets: list[tuple[str, list[tuple[str, str, str]]]] = []
    for src_label, default_sel, css_text in target_sources:
        stripped = _strip_css_comments_and_strings(css_text)
        decls, at_props = _extract_css_declarations(stripped, default_selector=default_sel)
        declared.update(at_props)
        for _, prop, val in decls:
            if prop.startswith('--') and val.strip() != '':
                declared.add(prop)
        parsed_targets.append((src_label, decls))

    # Pass 2: validate every var(...) expression in target declarations + probe entries
    violations: list[Violation] = []
    var_calls_checked = 0

    for src_label, decls in parsed_targets:
        for selector, prop, val in decls:
            calls = _iter_top_level_var_calls(val)
            for token, fallback, raw_call in calls:
                var_calls_checked += 1
                failures = _validate_var_call(
                    token,
                    fallback,
                    declared,
                    check_nested_fallbacks=check_nested_fallbacks,
                )
                for bad_tok, kind, chain in failures:
                    chain_str = ' -> '.join(chain)
                    violations.append(
                        Violation(
                            axiom='VA-7',
                            kind=kind,
                            detail=(
                                f'{src_label} ({selector}) {prop}: unresolved {bad_tok} '
                                f'in {raw_call} (chain: {chain_str})'
                            ),
                            measured=1.0,
                            threshold=float(max_unresolved),
                            subject=f'{src_label}::{selector}::{prop}::{bad_tok}',
                        )
                    )

    for idx, entry in enumerate(probe_entries):
        token = str(entry.get('token', '')).strip()
        selector = str(entry.get('selector', f'element_{idx}')).strip()
        prop = str(entry.get('property', 'style')).strip()
        source_href = str(
            entry.get('sourceHref', entry.get('source_href', entry.get('source', 'dom')))
        ).strip()
        fallback_val = entry.get('fallback')
        var_calls_checked += 1

        if fallback_val is not None and str(fallback_val).strip() != '':
            stripped_fb = _strip_css_comments_and_strings(str(fallback_val)).strip()
            nested_calls = _iter_top_level_var_calls(stripped_fb)
            if not nested_calls or not check_nested_fallbacks:
                continue
            nested_failures: list[tuple[str, str, tuple[str, ...]]] = []
            for nt, nfb, _ in nested_calls:
                nested_failures.extend(
                    _validate_var_call(
                        nt,
                        nfb,
                        declared,
                        check_nested_fallbacks=check_nested_fallbacks,
                        chain=(token,),
                    )
                )
            if not nested_failures:
                continue
            for bad_tok, kind, chain in nested_failures:
                chain_str = ' -> '.join(chain)
                violations.append(
                    Violation(
                        axiom='VA-7',
                        kind=kind,
                        detail=(
                            f'{source_href} ({selector}) {prop}: unresolved probe token '
                            f'{bad_tok} (chain: {chain_str})'
                        ),
                        measured=1.0,
                        threshold=float(max_unresolved),
                        subject=f'{source_href}::{selector}::{prop}::{bad_tok}',
                    )
                )
        else:
            violations.append(
                Violation(
                    axiom='VA-7',
                    kind='probe_unresolved_css_var',
                    detail=(
                        f'{source_href} ({selector}) {prop}: unresolved CSS custom '
                        f'property {token or "<missing>"} without fallback'
                    ),
                    measured=1.0,
                    threshold=float(max_unresolved),
                    subject=f'{source_href}::{selector}::{prop}::{token}',
                )
            )

    return AxiomResult(
        axiom='VA-7',
        passed=len(violations) <= max_unresolved,
        violations=tuple(violations),
        metrics={
            'defined_tokens_count': len(declared),
            'sources_scanned': len(target_sources),
            'root_sources_loaded': len(root_only_sources),
            'probe_entries_checked': len(probe_entries),
            'var_calls_checked': var_calls_checked,
            'unresolved_count': len(violations),
            'max_unresolved': max_unresolved,
        },
    )


evaluate_va7 = check_va7_undefined_css_tokens


def evaluate_scene(
    scene: dict[str, Any],
    *,
    image: PNGImage | None = None,
) -> list[AxiomResult]:
    if image is None and scene.get('screenshot'):
        image = load_png(scene['screenshot'])
    return [
        evaluate_va1(scene),
        evaluate_va2(scene),
        evaluate_va3(scene),
        evaluate_va4(scene, image=image),
        check_va7_undefined_css_tokens(scene),
    ]


def evaluate_frames(
    frames: Sequence[PNGImage],
    *,
    mid_frames: Sequence[PNGImage | None] | None = None,
    dissolve_mode: str = 'stacked',
) -> list[AxiomResult]:
    return [
        evaluate_va5(frames, mid_frames=mid_frames, dissolve_mode=dissolve_mode),
        evaluate_va6(frames),
    ]


# ---------------------------------------------------------------------------
# Synthetic raster helpers and 41-scenario deterministic benchmark
# ---------------------------------------------------------------------------


def make_synthetic_frame(
    width: int,
    height: int,
    *,
    bg_rgb: tuple[int, int, int] = (20, 24, 30),
    rect: tuple[int, int, int, int] | None = None,
    fg_rgb: tuple[int, int, int] = (210, 220, 235),
    inner_notch: tuple[int, int, int, int] | None = None,
    notch_rgb: tuple[int, int, int] = (90, 140, 200),
) -> PNGImage:
    buf = bytearray(width * height * 3)
    br, bg, bb = bg_rgb
    for i in range(width * height):
        j = i * 3
        buf[j] = br
        buf[j + 1] = bg
        buf[j + 2] = bb

    def _fill(box: tuple[int, int, int, int], color: tuple[int, int, int]) -> None:
        bx, by, bw, bh = box
        r, g, b = color
        x0 = max(0, bx)
        y0 = max(0, by)
        x1 = min(width, bx + bw)
        y1 = min(height, by + bh)
        for py in range(y0, y1):
            row = py * width
            for px in range(x0, x1):
                j = (row + px) * 3
                buf[j] = r
                buf[j + 1] = g
                buf[j + 2] = b

    if rect is not None:
        _fill(rect, fg_rgb)
    if inner_notch is not None:
        _fill(inner_notch, notch_rgb)

    return PNGImage(width=width, height=height, color_type=2, pixels=bytes(buf))


def blend_frames(
    frame_a: PNGImage,
    frame_b: PNGImage,
    weight_a: float,
    weight_b: float,
) -> PNGImage:
    '''Per-pixel weight_a * A + weight_b * B over black, as an RGB frame.

    Builds the synthetic mid-dissolve captures the benchmark feeds to VA-5:
    (0.5, 0.5) is a stacked dissolve at its midpoint, (0.25, 0.5) is two
    opacity 0.5 layers crossfading over a black canvas.
    '''
    if (frame_a.width, frame_a.height) != (frame_b.width, frame_b.height):
        raise ValueError('blend_frames needs two frames of the same size')
    buf = bytearray(frame_a.width * frame_a.height * 3)
    i = 0
    for y in range(frame_a.height):
        for x in range(frame_a.width):
            pa = frame_a.get_rgba(x, y)
            pb = frame_b.get_rgba(x, y)
            for c in range(3):
                buf[i] = max(0, min(255, int(round(weight_a * pa[c] + weight_b * pb[c]))))
                i += 1
    return PNGImage(width=frame_a.width, height=frame_a.height, color_type=2, pixels=bytes(buf))


def _benchmark_scenarios() -> list[dict[str, Any]]:
    scenarios: list[dict[str, Any]] = []

    # --- 8 Clean Controls ---
    scenarios.append(
        {
            'name': 'ctrl_01_va1_clean_labels',
            'expected_pass': True,
            'expected_axiom': None,
            'scene': {
                'viewport': {'width': 1280, 'height': 800, 'scroll_width': 1280},
                'text_boxes': [
                    {'id': 'title', 'x': 20, 'y': 20, 'width': 200, 'height': 24},
                    {'id': 'subtitle', 'x': 20, 'y': 45, 'width': 200, 'height': 18},
                    {'id': 'svg_tick', 'x': 219, 'y': 20, 'width': 60, 'height': 18},
                ],
            },
        }
    )
    scenarios.append(
        {
            'name': 'ctrl_02_va2_clean_containers_and_svg',
            'expected_pass': True,
            'expected_axiom': None,
            'scene': {
                'viewport': {'width': 1280, 'height': 800, 'scroll_width': 1281.0},
                'containers': [
                    {
                        'id': 'card',
                        'x': 10,
                        'y': 10,
                        'width': 300,
                        'height': 180,
                        'overflow': 'hidden',
                        'children': [
                            {'id': 'body', 'x': 20, 'y': 20, 'width': 280, 'height': 150},
                        ],
                    }
                ],
                'svg_viewboxes': [
                    {
                        'id': 'chart',
                        'viewbox': [0, 0, 400, 200],
                        'children': [
                            {'id': 'axis', 'x': 10, 'y': 10, 'width': 380, 'height': 180},
                        ],
                    }
                ],
            },
        }
    )
    scenarios.append(
        {
            'name': 'ctrl_03_va3_mobile_44px_targets',
            'expected_pass': True,
            'expected_axiom': None,
            'scene': {
                'viewport': {'width': 390, 'height': 844, 'scroll_width': 390},
                'touch_targets': [
                    {'id': 'btn_a', 'x': 16, 'y': 16, 'width': 48, 'height': 48},
                    {'id': 'btn_b', 'x': 72, 'y': 16, 'width': 48, 'height': 48},
                ],
            },
        }
    )
    scenarios.append(
        {
            'name': 'ctrl_04_va3_mobile_28px_spaced_28px',
            'expected_pass': True,
            'expected_axiom': None,
            'scene': {
                'viewport': {'width': 390, 'height': 844, 'scroll_width': 390},
                'touch_targets': [
                    {'id': 'chip_a', 'x': 16, 'y': 16, 'width': 28, 'height': 28},
                    {'id': 'chip_b', 'x': 72, 'y': 16, 'width': 28, 'height': 28},
                ],
            },
        }
    )
    clean_bg_png = make_synthetic_frame(48, 48, bg_rgb=(18, 22, 28))
    scenarios.append(
        {
            'name': 'ctrl_05_va4_wcag_aa_and_sampled_png',
            'expected_pass': True,
            'expected_axiom': None,
            'image': clean_bg_png,
            'scene': {
                'viewport': {'width': 1280, 'height': 800, 'scroll_width': 1280},
                'contrast_checks': [
                    {'id': 'body', 'fg': '#f1f5f9', 'bg': '#0f172a', 'font_size': 16},
                    {'id': 'heading', 'fg': '#94a3b8', 'bg': '#1e293b', 'font_size': 24},
                    {
                        'id': 'sampled',
                        'fg': '#e2e8f0',
                        'rect': {'x': 8, 'y': 8, 'width': 24, 'height': 16},
                        'font_size': 16,
                    },
                ],
            },
        }
    )
    f_clean_a = make_synthetic_frame(
        48, 48, bg_rgb=(22, 22, 24), rect=(14, 14, 20, 20), inner_notch=(18, 18, 6, 6)
    )
    f_clean_b = make_synthetic_frame(
        48, 48, bg_rgb=(24, 24, 26), rect=(15, 14, 20, 20), inner_notch=(19, 18, 6, 6)
    )
    scenarios.append(
        {
            'name': 'ctrl_06_va5_stacked_matched_backdrop',
            'expected_pass': True,
            'expected_axiom': None,
            'frames': [f_clean_a, f_clean_b],
            'mid_frames': [blend_frames(f_clean_a, f_clean_b, 0.5, 0.5)],
            'dissolve_mode': 'stacked',
        }
    )
    # Declared unstacked, but the captured mid frame holds its brightness.
    # The declaration alone must not fail it.
    scenarios.append(
        {
            'name': 'ctrl_12_va5_unstacked_declared_measured_clean',
            'expected_pass': True,
            'expected_axiom': None,
            'frames': [f_clean_a, f_clean_b],
            'mid_frames': [blend_frames(f_clean_a, f_clean_b, 0.5, 0.5)],
            'dissolve_mode': 'unstacked',
        }
    )
    f_reg_a = make_synthetic_frame(
        48, 48, bg_rgb=(20, 22, 26), rect=(14, 14, 20, 20), inner_notch=(17, 17, 5, 5)
    )
    f_reg_b = make_synthetic_frame(
        48, 48, bg_rgb=(20, 22, 26), rect=(16, 15, 20, 20), inner_notch=(19, 18, 5, 5)
    )
    scenarios.append(
        {
            'name': 'ctrl_07_va6_registered_small_shift',
            'expected_pass': True,
            'expected_axiom': None,
            'frames': [f_reg_a, f_reg_b],
            'dissolve_mode': 'stacked',
        }
    )
    scenarios.append(
        {
            'name': 'ctrl_08_desktop_small_targets_exempt',
            'expected_pass': True,
            'expected_axiom': None,
            'scene': {
                'viewport': {'width': 1280, 'height': 800, 'scroll_width': 1280},
                'touch_targets': [
                    {'id': 'desk_a', 'x': 10, 'y': 10, 'width': 20, 'height': 20},
                    {'id': 'desk_b', 'x': 34, 'y': 10, 'width': 20, 'height': 20},
                ],
                'contrast_checks': [
                    {'id': 'ok_text', 'fg': '#ffffff', 'bg': '#111827', 'font_size': 15},
                ],
            },
            'frames': [f_clean_a, f_clean_b],
            'dissolve_mode': 'stacked',
        }
    )

    scale_tokens = {
        '--space-1': '0.25rem',
        '--space-2': '0.5rem',
        '--space-3': '0.75rem',
        '--space-4': '1rem',
        '--space-6': '1.5rem',
        '--space-8': '2rem',
    }
    scenarios.append(
        {
            'name': 'ctrl_09_va7_defined_css_token',
            'expected_pass': True,
            'expected_axiom': None,
            'scene': {
                'defined_custom_properties': scale_tokens,
                'stylesheet': '.panel { padding: var(--space-6); gap: var(--space-4); }',
            },
        }
    )
    scenarios.append(
        {
            'name': 'ctrl_10_va7_undefined_token_with_fallback',
            'expected_pass': True,
            'expected_axiom': None,
            'scene': {
                'defined_custom_properties': scale_tokens,
                'stylesheet': '.panel { padding: var(--space-5, 1.25rem); }',
            },
        }
    )
    scenarios.append(
        {
            'name': 'ctrl_11_va7_nested_var_resolved_fallback',
            'expected_pass': True,
            'expected_axiom': None,
            'scene': {
                'defined_custom_properties': scale_tokens,
                'stylesheet': '.panel { margin: var(--missing, var(--space-6)); }',
            },
        }
    )

    # --- 28 Planted Violations (4 per axiom VA-1..VA-7) ---
    # VA-1 (4)
    scenarios.append(
        {
            'name': 'viol_01_va1_dom_overlap',
            'expected_pass': False,
            'expected_axiom': 'VA-1',
            'scene': {
                'text_boxes': [
                    {'id': 'h1', 'x': 10, 'y': 10, 'width': 120, 'height': 28},
                    {'id': 'h2', 'x': 50, 'y': 18, 'width': 120, 'height': 28},
                ]
            },
        }
    )
    scenarios.append(
        {
            'name': 'viol_02_va1_svg_label_collision',
            'expected_pass': False,
            'expected_axiom': 'VA-1',
            'scene': {
                'labels': [
                    {'id': 'tick_1', 'x': 100, 'y': 180, 'width': 44, 'height': 14},
                    {'id': 'tick_2', 'x': 120, 'y': 180, 'width': 44, 'height': 14},
                ]
            },
        }
    )
    scenarios.append(
        {
            'name': 'viol_03_va1_dom_svg_cross_collision',
            'expected_pass': False,
            'expected_axiom': 'VA-1',
            'scene': {
                'text_boxes': [
                    {'id': 'dom_pill', 'x': 40, 'y': 40, 'width': 80, 'height': 24},
                ],
                'labels': [
                    {'id': 'svg_cap', 'x': 60, 'y': 48, 'width': 80, 'height': 20},
                ],
            },
        }
    )
    scenarios.append(
        {
            'name': 'viol_04_va1_marginal_overlap',
            'expected_pass': False,
            'expected_axiom': 'VA-1',
            'scene': {
                'text_boxes': [
                    {'id': 'left', 'x': 0, 'y': 0, 'width': 102, 'height': 22},
                    {'id': 'right', 'x': 94, 'y': 0, 'width': 102, 'height': 22},
                ]
            },
        }
    )

    # VA-2 (4)
    scenarios.append(
        {
            'name': 'viol_05_va2_viewport_horizontal_overflow',
            'expected_pass': False,
            'expected_axiom': 'VA-2',
            'scene': {
                'viewport': {'width': 390, 'height': 844, 'scroll_width': 412},
            },
        }
    )
    scenarios.append(
        {
            'name': 'viol_06_va2_hidden_container_clip_right',
            'expected_pass': False,
            'expected_axiom': 'VA-2',
            'scene': {
                'viewport': {'width': 1280, 'height': 800, 'scroll_width': 1280},
                'containers': [
                    {
                        'id': 'panel',
                        'x': 20,
                        'y': 20,
                        'width': 200,
                        'height': 120,
                        'overflow': 'hidden',
                        'children': [
                            {'id': 'badge', 'x': 140, 'y': 40, 'width': 90, 'height': 24},
                        ],
                    }
                ],
            },
        }
    )
    scenarios.append(
        {
            'name': 'viol_07_va2_clip_container_bottom',
            'expected_pass': False,
            'expected_axiom': 'VA-2',
            'scene': {
                'viewport': {'width': 1280, 'height': 800, 'scroll_width': 1280},
                'containers': [
                    {
                        'id': 'drawer',
                        'x': 0,
                        'y': 0,
                        'width': 240,
                        'height': 100,
                        'overflow': 'clip',
                        'children': [
                            {'id': 'footer', 'x': 10, 'y': 88, 'width': 200, 'height': 20},
                        ],
                    }
                ],
            },
        }
    )
    scenarios.append(
        {
            'name': 'viol_08_va2_svg_viewbox_clip',
            'expected_pass': False,
            'expected_axiom': 'VA-2',
            'scene': {
                'viewport': {'width': 1280, 'height': 800, 'scroll_width': 1280},
                'svg_viewboxes': [
                    {
                        'id': 'plot',
                        'viewbox': [0, 0, 300, 150],
                        'children': [
                            {'id': 'y_label', 'x': -8, 'y': 50, 'width': 40, 'height': 14},
                        ],
                    }
                ],
            },
        }
    )

    # VA-3 (4)
    scenarios.append(
        {
            'name': 'viol_09_va3_tight_gap_below_24px',
            'expected_pass': False,
            'expected_axiom': 'VA-3',
            'scene': {
                'viewport': {'width': 375, 'height': 812, 'scroll_width': 375},
                'touch_targets': [
                    {'id': 'icon_1', 'x': 10, 'y': 10, 'width': 20, 'height': 20},
                    {'id': 'icon_2', 'x': 34, 'y': 10, 'width': 20, 'height': 20},
                ],
            },
        }
    )
    scenarios.append(
        {
            'name': 'viol_10_va3_below_24px_isolated',
            'expected_pass': False,
            'expected_axiom': 'VA-3',
            'scene': {
                'viewport': {'width': 390, 'height': 844, 'scroll_width': 390},
                'touch_targets': [
                    {'id': 'tiny_x', 'x': 20, 'y': 20, 'width': 18, 'height': 18},
                ],
            },
        }
    )
    scenarios.append(
        {
            'name': 'viol_11_va3_32px_cramped_spacing',
            'expected_pass': False,
            'expected_axiom': 'VA-3',
            'scene': {
                'viewport': {'width': 414, 'height': 896, 'scroll_width': 414},
                'touch_targets': [
                    {'id': 'tab_1', 'x': 10, 'y': 10, 'width': 32, 'height': 32},
                    {'id': 'tab_2', 'x': 52, 'y': 10, 'width': 32, 'height': 32},
                ],
            },
        }
    )
    scenarios.append(
        {
            'name': 'viol_12_va3_short_link_stack',
            'expected_pass': False,
            'expected_axiom': 'VA-3',
            'scene': {
                'viewport': {'width': 480, 'height': 800, 'scroll_width': 480},
                'touch_targets': [
                    {'id': 'nav_1', 'x': 12, 'y': 12, 'width': 180, 'height': 20},
                    {'id': 'nav_2', 'x': 12, 'y': 36, 'width': 180, 'height': 20},
                ],
            },
        }
    )

    # VA-4 (4)
    scenarios.append(
        {
            'name': 'viol_13_va4_low_contrast_normal_hex',
            'expected_pass': False,
            'expected_axiom': 'VA-4',
            'scene': {
                'contrast_checks': [
                    {'id': 'muted', 'fg': '#777777', 'bg': '#999999', 'font_size': 15},
                ]
            },
        }
    )
    scenarios.append(
        {
            'name': 'viol_14_va4_low_contrast_large_hex',
            'expected_pass': False,
            'expected_axiom': 'VA-4',
            'scene': {
                'contrast_checks': [
                    {'id': 'hero_h1', 'fg': '#8a8a8a', 'bg': '#cccccc', 'font_size': 28},
                ]
            },
        }
    )
    scenarios.append(
        {
            'name': 'viol_15_va4_low_contrast_alpha_composite',
            'expected_pass': False,
            'expected_axiom': 'VA-4',
            'scene': {
                'contrast_checks': [
                    {
                        'id': 'ghost_label',
                        'fg': '#ffffff',
                        'fg_alpha': 0.35,
                        'bg': '#555555',
                        'font_size': 16,
                    },
                ]
            },
        }
    )
    bright_png = make_synthetic_frame(48, 48, bg_rgb=(210, 215, 220))
    scenarios.append(
        {
            'name': 'viol_16_va4_low_contrast_pixel_sampled',
            'expected_pass': False,
            'expected_axiom': 'VA-4',
            'image': bright_png,
            'scene': {
                'contrast_checks': [
                    {
                        'id': 'caption_over_img',
                        'fg': '#9ca3af',
                        'rect': {'x': 10, 'y': 10, 'width': 20, 'height': 14},
                        'font_size': 14,
                    }
                ]
            },
        }
    )

    # VA-5 (4)
    f_bright_bg = make_synthetic_frame(48, 48, bg_rgb=(160, 160, 160), rect=(14, 14, 20, 20), fg_rgb=(20, 20, 20))
    f_dark_bg = make_synthetic_frame(48, 48, bg_rgb=(20, 20, 20), rect=(14, 14, 20, 20), fg_rgb=(220, 220, 220))
    scenarios.append(
        {
            'name': 'viol_17_va5_backdrop_jump_large',
            'expected_pass': False,
            'expected_axiom': 'VA-5',
            'frames': [f_bright_bg, f_dark_bg],
            'dissolve_mode': 'stacked',
        }
    )
    f_bg_48 = make_synthetic_frame(48, 48, bg_rgb=(48, 48, 48), rect=(14, 14, 20, 20))
    f_bg_22 = make_synthetic_frame(48, 48, bg_rgb=(22, 22, 22), rect=(14, 14, 20, 20))
    scenarios.append(
        {
            'name': 'viol_18_va5_backdrop_jump_26',
            'expected_pass': False,
            'expected_axiom': 'VA-5',
            'frames': [f_bg_48, f_bg_22],
            'dissolve_mode': 'stacked',
        }
    )
    scenarios.append(
        {
            'name': 'viol_19_va5_unstacked_dip_equal_luma',
            'expected_pass': False,
            'expected_axiom': 'VA-5',
            'frames': [f_clean_a, f_clean_a],
            # The dip is planted as a captured mid frame (two opacity 0.5
            # layers over black), not as a declared mode.
            'mid_frames': [blend_frames(f_clean_a, f_clean_a, 0.25, 0.5)],
            'dissolve_mode': 'unstacked',
        }
    )
    f_mid_a = make_synthetic_frame(48, 48, bg_rgb=(24, 24, 24), rect=(14, 14, 20, 20), fg_rgb=(190, 195, 200))
    f_mid_b = make_synthetic_frame(48, 48, bg_rgb=(25, 25, 25), rect=(14, 14, 20, 20), fg_rgb=(210, 215, 220))
    scenarios.append(
        {
            'name': 'viol_20_va5_unstacked_dip_ramp',
            'expected_pass': False,
            'expected_axiom': 'VA-5',
            'frames': [f_mid_a, f_mid_b],
            'mid_frames': [blend_frames(f_mid_a, f_mid_b, 0.25, 0.5)],
            'dissolve_mode': 'unstacked',
        }
    )
    # Declared stacked, but the captured mid frame dips. Before the dip was
    # measured, no stacked input could fail this check.
    scenarios.append(
        {
            'name': 'viol_29_va5_stacked_declared_measured_dip',
            'expected_pass': False,
            'expected_axiom': 'VA-5',
            'frames': [f_clean_a, f_clean_b],
            'mid_frames': [blend_frames(f_clean_a, f_clean_b, 0.25, 0.5)],
            'dissolve_mode': 'stacked',
        }
    )

    # VA-6 (4)
    f_shift_a = make_synthetic_frame(48, 48, bg_rgb=(20, 22, 26), rect=(10, 14, 18, 18), inner_notch=(13, 17, 5, 5))
    f_shift_b = make_synthetic_frame(48, 48, bg_rgb=(20, 22, 26), rect=(18, 14, 18, 18), inner_notch=(21, 17, 5, 5))
    scenarios.append(
        {
            'name': 'viol_21_va6_horizontal_shift_8px',
            'expected_pass': False,
            'expected_axiom': 'VA-6',
            'frames': [f_shift_a, f_shift_b],
            'dissolve_mode': 'stacked',
        }
    )
    f_diag_a = make_synthetic_frame(48, 48, bg_rgb=(20, 22, 26), rect=(10, 10, 18, 18), inner_notch=(13, 13, 5, 5))
    f_diag_b = make_synthetic_frame(48, 48, bg_rgb=(20, 22, 26), rect=(16, 16, 18, 18), inner_notch=(19, 19, 5, 5))
    scenarios.append(
        {
            'name': 'viol_22_va6_diagonal_shift',
            'expected_pass': False,
            'expected_axiom': 'VA-6',
            'frames': [f_diag_a, f_diag_b],
            'dissolve_mode': 'stacked',
        }
    )
    f_ar_a = make_synthetic_frame(48, 48, bg_rgb=(20, 22, 26), rect=(14, 14, 20, 20))
    f_ar_b = make_synthetic_frame(48, 48, bg_rgb=(20, 22, 26), rect=(9, 16, 30, 16))
    scenarios.append(
        {
            'name': 'viol_23_va6_aspect_ratio_jump',
            'expected_pass': False,
            'expected_axiom': 'VA-6',
            'frames': [f_ar_a, f_ar_b],
            'dissolve_mode': 'stacked',
        }
    )
    f_combo_a = make_synthetic_frame(48, 48, bg_rgb=(20, 22, 26), rect=(10, 14, 18, 18), inner_notch=(12, 16, 5, 5))
    f_combo_b = make_synthetic_frame(48, 48, bg_rgb=(20, 22, 26), rect=(17, 17, 24, 14), inner_notch=(19, 19, 5, 5))
    scenarios.append(
        {
            'name': 'viol_24_va6_shift_and_aspect',
            'expected_pass': False,
            'expected_axiom': 'VA-6',
            'frames': [f_combo_a, f_combo_b],
            'dissolve_mode': 'stacked',
        }
    )

    # VA-7 (4)
    scenarios.append(
        {
            'name': 'viol_25_va7_undefined_space_5_token',
            'expected_pass': False,
            'expected_axiom': 'VA-7',
            'scene': {
                'defined_custom_properties': scale_tokens,
                'stylesheet': '.card { padding: var(--space-5); }',
            },
        }
    )
    scenarios.append(
        {
            'name': 'viol_26_va7_nested_missing_fallbacks',
            'expected_pass': False,
            'expected_axiom': 'VA-7',
            'scene': {
                'defined_custom_properties': scale_tokens,
                'stylesheet': '.card { gap: var(--missing-a, var(--missing-b)); }',
            },
        }
    )
    scenarios.append(
        {
            'name': 'viol_27_va7_missing_inline_style_token',
            'expected_pass': False,
            'expected_axiom': 'VA-7',
            'scene': {
                'defined_custom_properties': scale_tokens,
                'inline_styles': [
                    {'selector': '#hero-cta', 'style': 'margin-top: var(--space-5);'},
                ],
            },
        }
    )
    scenarios.append(
        {
            'name': 'viol_28_va7_probe_unresolved_css_var',
            'expected_pass': False,
            'expected_axiom': 'VA-7',
            'scene': {
                'unresolved_css_vars': [
                    {
                        'token': '--space-5',
                        'selector': '.article-card',
                        'property': 'padding',
                        'sourceHref': 'globals.css',
                    }
                ],
            },
        }
    )

    return scenarios


def run_benchmark() -> dict[str, Any]:
    '''Execute the 41-scenario benchmark (12 clean controls + 29 planted violations).'''
    t0 = time.perf_counter()
    scenarios = _benchmark_scenarios()
    records: list[dict[str, Any]] = []

    controls_total = 0
    false_positives = 0
    violations_total = 0
    true_positives = 0

    for sc in scenarios:
        results: list[AxiomResult] = []
        if 'scene' in sc:
            results.extend(evaluate_scene(sc['scene'], image=sc.get('image')))
        if 'frames' in sc:
            results.extend(
                evaluate_frames(
                    sc['frames'],
                    mid_frames=sc.get('mid_frames'),
                    dissolve_mode=sc.get('dissolve_mode', 'stacked'),
                )
            )

        failed_axioms = sorted({r.axiom for r in results if not r.passed})
        actual_pass = len(failed_axioms) == 0
        expected_pass = bool(sc['expected_pass'])
        expected_axiom = sc['expected_axiom']

        if expected_pass:
            controls_total += 1
            if not actual_pass:
                false_positives += 1
            matched = actual_pass
        else:
            violations_total += 1
            matched = (not actual_pass) and (expected_axiom in failed_axioms)
            if matched:
                true_positives += 1

        records.append(
            {
                'name': sc['name'],
                'expected_pass': expected_pass,
                'expected_axiom': expected_axiom,
                'actual_pass': actual_pass,
                'failed_axioms': failed_axioms,
                'matched': matched,
            }
        )

    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    recall = (true_positives / violations_total) if violations_total else 0.0
    fpr = (false_positives / controls_total) if controls_total else 0.0

    return {
        'schema_version': SCHEMA_VERSION,
        'scenarios_total': len(scenarios),
        'controls_total': controls_total,
        'violations_total': violations_total,
        'true_positives': true_positives,
        'false_positives': false_positives,
        'recall': round(recall, 6),
        'false_positive_rate': round(fpr, 6),
        'elapsed_ms': round(elapsed_ms, 2),
        'records': records,
    }


_NOT_MEASURED_HINTS = {
    'mid_dissolve_dip': 'no mid-dissolve frame for every transition; pass --mid-frames',
}


def _format_results_text(results: Sequence[AxiomResult]) -> str:
    lines: list[str] = []
    for res in results:
        if not res.passed:
            status = 'FAIL'
        elif res.not_measured:
            # Never print PASS for an axiom with a check that did not run.
            status = 'PARTIAL'
        else:
            status = 'PASS'
        lines.append(f'[{status}] {res.axiom} (violations={len(res.violations)})')
        for v in res.violations:
            lines.append(f'  - {v.kind}: {v.detail}')
        for check in res.not_measured:
            lines.append(f'  ~ {check}: not measured ({_NOT_MEASURED_HINTS.get(check, "input not supplied")})')
    return '\n'.join(lines)


def build_benchmark_text(report: dict[str, Any]) -> str:
    scenarios_total = report['scenarios_total']
    true_positives = report['true_positives']
    violations_total = report['violations_total']
    false_positives = report['false_positives']
    controls_total = report['controls_total']
    elapsed_ms = report['elapsed_ms']
    recall_pct = report['recall'] * 100.0
    fpr_pct = report['false_positive_rate'] * 100.0
    lines = [
        f'Visual Axioms Benchmark ({scenarios_total} scenarios)',
        f'  Recall: {true_positives}/{violations_total} ({recall_pct:.1f}%)',
        f'  False positives: {false_positives}/{controls_total} ({fpr_pct:.1f}%)',
        f'  Elapsed: {elapsed_ms:.2f} ms',
    ]
    return '\n'.join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description='Pure-stdlib visual, layout, motion, and CSS token axiom verifier (VA-1..VA-7).'
    )
    parser.add_argument(
        '--scene-json',
        type=str,
        default=None,
        help='Path to a scene JSON snapshot for VA-1..VA-4 and VA-7 evaluation.',
    )
    parser.add_argument(
        '--screenshot',
        type=str,
        default=None,
        help='Optional PNG path for pixel-sampled VA-4 background contrast checks.',
    )
    parser.add_argument(
        '--css',
        nargs='+',
        action='extend',
        default=None,
        help='CSS file(s) or directory(ies) to scan statically for VA-7 undefined custom properties.',
    )
    parser.add_argument(
        '--css-root',
        nargs='+',
        action='extend',
        default=None,
        help='Optional CSS token root file(s) or directory(ies) providing custom property declarations for VA-7.',
    )
    parser.add_argument(
        '--frames',
        nargs='+',
        default=None,
        help='Ordered sequence of PNG frames for VA-5 and VA-6 evaluation.',
    )
    parser.add_argument(
        '--mid-frames',
        nargs='+',
        default=None,
        help=(
            'PNG frames captured midway through each transition, one per consecutive '
            '--frames pair, in order ("-" skips a pair). VA-5 measures the brightness '
            'dip from these. Without them the dip is reported as not measured.'
        ),
    )
    parser.add_argument(
        '--dissolve-mode',
        choices=('stacked', 'unstacked'),
        default='stacked',
        help=(
            'Declared compositing model. Reference only: it sets modelled_dip_pct in the '
            'VA-5 metrics and never decides pass or fail (default: stacked).'
        ),
    )
    parser.add_argument(
        '--benchmark',
        action='store_true',
        help='Run the 41-scenario deterministic benchmark (12 controls + 29 planted violations).',
    )
    parser.add_argument(
        '--json',
        action='store_true',
        dest='as_json',
        help='Emit machine-readable JSON output.',
    )
    parser.add_argument(
        '--strict',
        action='store_true',
        help=(
            'Exit with code 1 if any evaluated axiom fails, or code 3 if a check '
            'could not be measured (see --allow-unmeasured).'
        ),
    )
    parser.add_argument(
        '--allow-unmeasured',
        action='store_true',
        help=(
            'With --strict, accept checks that were not measured (for example VA-5 '
            'with no --mid-frames) instead of exiting 3. They stay listed in not_measured.'
        ),
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if not args.benchmark and not args.scene_json and not args.frames and not args.css:
        parser.error('specify at least one of --scene-json, --css, --frames, or --benchmark')

    if args.benchmark:
        report = run_benchmark()
        if args.as_json:
            print(json.dumps(report, indent=2))
        else:
            print(build_benchmark_text(report))
        ok = (
            report['true_positives'] == report['violations_total']
            and report['false_positives'] == 0
        )
        return 0 if (ok or not args.strict) else 1

    results: list[AxiomResult] = []
    if args.scene_json:
        scene = json.loads(Path(args.scene_json).read_text(encoding='utf-8'))
        img = load_png(args.screenshot) if args.screenshot else None
        results.extend(evaluate_scene(scene, image=img))

    if args.css:
        css_sources = _load_css_sources(args.css)
        root_sources = _load_css_sources(args.css_root) if args.css_root else None
        results.append(
            check_va7_undefined_css_tokens(
                css_sources=css_sources,
                root_css_sources=root_sources,
            )
        )

    if args.mid_frames and not args.frames:
        parser.error('--mid-frames requires --frames')

    if args.frames:
        imgs = [load_png(p) for p in args.frames]
        mids = None
        if args.mid_frames:
            if len(args.mid_frames) != len(imgs) - 1:
                parser.error(
                    f'--mid-frames needs one entry per transition ({len(imgs) - 1}), '
                    f'got {len(args.mid_frames)}'
                )
            mids = [None if p == '-' else load_png(p) for p in args.mid_frames]
        results.extend(
            evaluate_frames(imgs, mid_frames=mids, dissolve_mode=args.dissolve_mode)
        )

    passed = all(r.passed for r in results)
    not_measured = [f'{r.axiom}:{check}' for r in results for check in r.not_measured]
    # Under --strict an unmeasured check is not a pass: exit 3 and report
    # passed=false, unless the caller accepts the gap with --allow-unmeasured.
    strict_unmeasured = bool(args.strict and not_measured and not args.allow_unmeasured)
    result_dicts = [asdict(r) for r in results]
    if strict_unmeasured:
        for res, item in zip(results, result_dicts):
            if res.not_measured:
                item['passed'] = False
    payload = {
        'schema_version': SCHEMA_VERSION,
        # Without --strict: true when no check that ran found a violation; read
        # it with `fully_measured`. With --strict it is also false when a check
        # was not measured and --allow-unmeasured was not given.
        'passed': passed and not strict_unmeasured,
        'fully_measured': not not_measured,
        'not_measured': not_measured,
        'results': result_dicts,
    }

    if args.as_json:
        print(json.dumps(payload, indent=2))
    else:
        print(_format_results_text(results))
        if strict_unmeasured:
            print(
                f'strict: not measured: {", ".join(not_measured)}. '
                'Exit 3. Supply the missing input or pass --allow-unmeasured.'
            )

    if args.strict and not passed:
        return 1
    if strict_unmeasured:
        return 3
    return 0


if __name__ == '__main__':
    sys.exit(main())
