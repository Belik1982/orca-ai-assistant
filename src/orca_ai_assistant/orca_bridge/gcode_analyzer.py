from __future__ import annotations

from array import array
import collections
import io
import math
import random
import re
import time
import zipfile
from pathlib import Path
from typing import Any, Iterable

_PLATE_BOUNDARY_SENTINEL = "__ORCA_PLATE_BOUNDARY__"
_MAX_GCODE_FILE_BYTES = 250 * 1024 * 1024  # 250 MB
_MAX_ZIP_UNCOMPRESSED_BYTES = 400 * 1024 * 1024  # 400 MB
_RE_PLATE_NUM = re.compile(r"(\d+)")

_RE_DURATION_PART = re.compile(r"(\d+)\s*([dhms])", re.IGNORECASE)
_RE_NOZZLE_TEMP = re.compile(r"\bS(\d+(?:\.\d+)?)\b", re.IGNORECASE)
_RE_Z_MOVE = re.compile(r"\bZ(\d+(?:\.\d+)?)\b", re.IGNORECASE)
_RE_NUM_LIST = re.compile(r"[-+]?(?:\d+(?:\.\d*)?|\.\d+)")

# OrcaSlicer / Bambu Studio / PrusaSlicer comment matchers
_RE_EST_TIME_NORMAL = re.compile(
    r";\s*estimated printing time\s*(?:\(normal mode\))?\s*[:=]\s*(.+)$", re.IGNORECASE
)
_RE_EST_TIME_SILENT = re.compile(
    r";\s*estimated printing time\s*\(silent mode\)\s*[:=]\s*(.+)$", re.IGNORECASE
)
_RE_TOTAL_EST_TIME = re.compile(
    r"total estimated time\s*[:=]\s*([^;]+)", re.IGNORECASE
)
_RE_TOTAL_FILAMENT_G = re.compile(
    r";\s*(?:total\s+filament\s+(?:weight|used)|filament\s+used)\s*\[g\]\s*[:=]\s*(.+)$",
    re.IGNORECASE,
)
_RE_FLUSH_G = re.compile(
    r";\s*(?:total\s+)?(?:flush(?:ed)?(?:\s+filament)?|filament_flushed)\s*\[g\]\s*[:=]\s*(.+)$",
    re.IGNORECASE,
)
_RE_TOWER_G = re.compile(
    r";\s*(?:wipe|prime)\s+tower(?:\s+filament)?\s*\[g\]\s*[:=]\s*(.+)$",
    re.IGNORECASE,
)
_RE_TOTAL_LAYERS = re.compile(r";\s*total layer number\s*[:=]\s*(\d+)", re.IGNORECASE)
_RE_MAX_Z_COMMENT = re.compile(r";\s*(?:Z_HEIGHT|max_z_height)\s*[:=]\s*(\d+(?:\.\d+)?)", re.IGNORECASE)
_RE_END_GCODE_MARKER = re.compile(
    r";\s*(?:EXECUTABLE_BLOCK_END|machine_end_gcode|={3,}.*end gcode)",
    re.IGNORECASE,
)
_RE_FILAMENT_CHANGES_COMMENT = re.compile(r";\s*total filament change\s*[:=]\s*(\d+)", re.IGNORECASE)
_RE_TOOL_CMD = re.compile(r"^T(\d+)\b")

_EXTERIOR_FEATURE_CODES: dict[str, int] = {
    "outer wall": 1,
    "external perimeter": 1,
    "top surface": 1,
    "bottom surface": 1,
    "ironing": 1,
    "support": 2,
    "support transition": 2,
    "support material": 2,
    "support interface": 3,
    "support material interface": 3,
    "overhang wall": 4,
    "overhang perimeter": 4,
    "bridge": 4,
    "bridge infill": 4,
    "internal bridge": 4,
    "brim": 5,
    "skirt": 5,
    "skirt/brim": 5,
    "prime tower": 5,
    "wipe tower": 5,
}


def _natural_plate_sort_key(name: str) -> tuple[int, str]:
    m = re.search(r"plate_(\d+)", name, re.IGNORECASE)
    if m:
        return (int(m.group(1)), name.lower())
    nums = _RE_PLATE_NUM.findall(name)
    if nums:
        return (int(nums[-1]), name.lower())
    return (10**9, name.lower())


def _subdivide_arc(
    x0: float,
    y0: float,
    x1: float,
    y1: float,
    z0: float,
    z1: float,
    i_off: float,
    j_off: float,
    *,
    cw: bool,
    steps: int = 6,
) -> list[tuple[float, float, float, float, float, float]]:
    """Approximate a G2 (CW) / G3 (CCW) arc into short linear 3D chord segments."""
    r = math.hypot(i_off, j_off)
    if r < 1e-5:
        return [(x0, y0, z0, x1, y1, z1)]
    cx = x0 + i_off
    cy = y0 + j_off
    a0 = math.atan2(y0 - cy, x0 - cx)
    a1 = math.atan2(y1 - cy, x1 - cx)
    da = a1 - a0
    if cw:
        if da >= -1e-6:
            da -= 2.0 * math.pi
    else:
        if da <= 1e-6:
            da += 2.0 * math.pi
    n_steps = max(4, min(12, steps if abs(da) < math.pi else 10))
    segs: list[tuple[float, float, float, float, float, float]] = []
    px, py, pz = x0, y0, z0
    for s_idx in range(1, n_steps):
        frac = s_idx / n_steps
        ang = a0 + da * frac
        nx = cx + r * math.cos(ang)
        ny = cy + r * math.sin(ang)
        nz = z0 + (z1 - z0) * frac
        segs.append((px, py, pz, nx, ny, nz))
        px, py, pz = nx, ny, nz
    segs.append((px, py, pz, x1, y1, z1))
    return segs


def _new_render_layer(z_val: float | None = None) -> dict[str, Any]:
    return {
        "coords": array("f"),
        "codes": array("B"),
        "seams": array("f"),
        "z": z_val,
        "has_critical": False,
    }


def _select_balanced_indices(codes: array, budget: int) -> list[int]:
    """Select up to `budget` indices while protecting half for walls/supports and half for criticals."""
    n = len(codes)
    if n <= budget:
        return list(range(n))
    crit_idx = [i for i, c in enumerate(codes) if c in (3, 4)]
    other_idx = [i for i, c in enumerate(codes) if c not in (3, 4)]

    if not other_idx:
        step = max(2, math.ceil(len(crit_idx) / budget))
        return crit_idx[::step][:budget]

    if not crit_idx:
        step = max(2, math.ceil(len(other_idx) / budget))
        return other_idx[::step][:budget]

    crit_cap = max(1, budget // 2)
    if len(crit_idx) > crit_cap:
        c_step = max(2, math.ceil(len(crit_idx) / crit_cap))
        kept_crit = crit_idx[::c_step][:crit_cap]
    else:
        kept_crit = crit_idx

    other_budget = max(1, budget - len(kept_crit))
    if len(other_idx) > other_budget:
        o_step = max(2, math.ceil(len(other_idx) / other_budget))
        kept_other = other_idx[::o_step][:other_budget]
    else:
        kept_other = other_idx

    return sorted(kept_crit + kept_other)


def _compact_layer_record(
    lr: dict[str, Any],
    max_segs_per_layer: int = 2000,
    max_seams_per_layer: int = 250,
) -> dict[str, Any]:
    """Bound per-layer memory as soon as a layer closes while keeping walls and critical features."""
    codes = lr["codes"]
    coords = lr["coords"]
    seams = lr["seams"]
    if lr["z"] is None:
        if len(coords) >= 3:
            lr["z"] = float(coords[2])
        elif len(seams) >= 3:
            lr["z"] = float(seams[2])
        else:
            lr["z"] = 0.0

    n_segs = len(codes)
    if n_segs > max_segs_per_layer:
        keep_idx = _select_balanced_indices(codes, max_segs_per_layer)
        new_coords = array("f")
        new_codes = array("B")
        for i in keep_idx:
            base = i * 6
            new_coords.extend(coords[base : base + 6])
            new_codes.append(codes[i])
        lr["coords"] = new_coords
        lr["codes"] = new_codes

    n_seams = len(seams) // 3
    if n_seams > max_seams_per_layer:
        s_step = max(2, math.ceil(n_seams / max_seams_per_layer))
        new_seams = array("f")
        for i in range(0, n_seams, s_step):
            sb = i * 3
            new_seams.extend(seams[sb : sb + 3])
        lr["seams"] = new_seams

    return lr


def _finalize_plate_render_data(
    layer_records: list[dict[str, Any]],
    feature_counts: dict[int, int],
) -> dict[str, Any]:
    """Bucket tall layer stacks uniformly by Z height and pack into compact render buffers."""
    try:
        from .geometry import np  # type: ignore
    except Exception:
        np = None

    non_empty = [lr for lr in layer_records if len(lr["codes"]) > 0 or len(lr["seams"]) > 0]
    total_layers = len(non_empty)
    if total_layers == 0:
        return {
            "segments": [],
            "seams": [],
            "bbox_min": [0.0, 0.0, 0.0],
            "bbox_max": [0.0, 0.0, 0.0],
            "feature_counts": dict(feature_counts),
            "layer_count": 0,
            "kept_layers": 0,
        }

    for lr in non_empty:
        if lr.get("z") is None:
            if len(lr["coords"]) >= 3:
                lr["z"] = float(lr["coords"][2])
            elif len(lr["seams"]) >= 3:
                lr["z"] = float(lr["seams"][2])
            else:
                lr["z"] = 0.0

    # Each bucket entry holds (layer_indices_for_full_layer, extra_critical_coords, extra_critical_codes)
    bucket_payloads: list[tuple[list[int], array, array]] = []
    kept_layer_indices: set[int] = set()

    if total_layers <= 560:
        for i in range(total_layers):
            bucket_payloads.append(([i], array("f"), array("B")))
            kept_layer_indices.add(i)
    else:
        z_min = min(float(lr["z"]) for lr in non_empty)
        z_max = max(float(lr["z"]) for lr in non_empty)
        z_span = max(z_max - z_min, 1e-3)
        num_buckets = 540
        bucket_step = z_span / num_buckets
        always_indices = set(range(min(3, total_layers))) | set(range(max(0, total_layers - 3), total_layers))

        buckets: dict[int, list[int]] = {}
        for idx, lr in enumerate(non_empty):
            frac = (float(lr["z"]) - z_min) / z_span
            b_idx = min(num_buckets - 1, max(0, int(frac * num_buckets)))
            buckets.setdefault(b_idx, []).append(idx)

        for b_idx in sorted(buckets):
            cand_indices = buckets[b_idx]
            bucket_mid_z = z_min + (b_idx + 0.5) * bucket_step
            rep_idx = min(
                cand_indices,
                key=lambda i: (abs(float(non_empty[i]["z"]) - bucket_mid_z), -len(non_empty[i]["codes"])),
            )
            bucket_kept = sorted({rep_idx} | (set(cand_indices) & always_indices))
            kept_layer_indices.update(bucket_kept)

            extra_coords = array("f")
            extra_codes = array("B")
            extra_budget = 200
            for other_i in cand_indices:
                if other_i in bucket_kept or not non_empty[other_i]["has_critical"]:
                    continue
                o_codes = non_empty[other_i]["codes"]
                o_coords = non_empty[other_i]["coords"]
                for s_i, code in enumerate(o_codes):
                    if code in (3, 4):
                        sb = s_i * 6
                        extra_coords.extend(o_coords[sb : sb + 6])
                        extra_codes.append(code)
                        if len(extra_codes) >= extra_budget:
                            break
                if len(extra_codes) >= extra_budget:
                    break

            bucket_payloads.append((bucket_kept, extra_coords, extra_codes))

    # Compute total segment count and apply per-bucket proportional cap if > 220k
    max_segs = 220000
    bucket_seg_counts = [
        sum(len(non_empty[i]["codes"]) for i in layer_idxs) + len(ex_codes)
        for layer_idxs, _, ex_codes in bucket_payloads
    ]
    total_segs = sum(bucket_seg_counts)
    per_bucket_cap = max(120, max_segs // max(1, len(bucket_payloads))) if total_segs > max_segs else 0

    seg_chunks: list[Any] = []
    seam_chunks: list[Any] = []
    fallback_segs: list[tuple[float, float, float, float, float, float, int]] = []
    fallback_seams: list[tuple[float, float, float]] = []

    for layer_idxs, ex_coords, ex_codes in bucket_payloads:
        b_coords = array("f")
        b_codes = array("B")
        for i in layer_idxs:
            lr = non_empty[i]
            b_coords.extend(lr["coords"])
            b_codes.extend(lr["codes"])
            if len(lr["seams"]) >= 3:
                if np is not None:
                    seam_chunks.append(np.frombuffer(lr["seams"], dtype=np.float32).reshape(-1, 3).copy())
                else:
                    sm = lr["seams"]
                    for si in range(0, len(sm) - 2, 3):
                        fallback_seams.append((sm[si], sm[si + 1], sm[si + 2]))
        if ex_codes:
            b_coords.extend(ex_coords)
            b_codes.extend(ex_codes)

        if per_bucket_cap and len(b_codes) > per_bucket_cap:
            keep_idx = _select_balanced_indices(b_codes, per_bucket_cap)
            trimmed_coords = array("f")
            trimmed_codes = array("B")
            for ki in keep_idx:
                kb = ki * 6
                trimmed_coords.extend(b_coords[kb : kb + 6])
                trimmed_codes.append(b_codes[ki])
            b_coords = trimmed_coords
            b_codes = trimmed_codes

        if len(b_codes) > 0:
            if np is not None:
                c_np = np.frombuffer(b_coords, dtype=np.float32).reshape(-1, 6)
                f_np = np.frombuffer(b_codes, dtype=np.uint8).astype(np.float32).reshape(-1, 1)
                seg_chunks.append(np.hstack((c_np, f_np)))
            else:
                for si, code in enumerate(b_codes):
                    sb = si * 6
                    fallback_segs.append((
                        b_coords[sb], b_coords[sb + 1], b_coords[sb + 2],
                        b_coords[sb + 3], b_coords[sb + 4], b_coords[sb + 5],
                        int(code),
                    ))

    if np is not None:
        seg_out: Any = np.vstack(seg_chunks) if seg_chunks else np.zeros((0, 7), dtype=np.float32)
        seam_out: Any = np.vstack(seam_chunks) if seam_chunks else np.zeros((0, 3), dtype=np.float32)
        if len(seam_out) > 15000:
            s_step = max(2, math.ceil(len(seam_out) / 15000))
            seam_out = seam_out[::s_step]

        bmin = [math.inf, math.inf, math.inf]
        bmax = [-math.inf, -math.inf, -math.inf]
        if len(seg_out) > 0:
            smin0 = np.min(seg_out[:, 0:3], axis=0)
            smin1 = np.min(seg_out[:, 3:6], axis=0)
            smax0 = np.max(seg_out[:, 0:3], axis=0)
            smax1 = np.max(seg_out[:, 3:6], axis=0)
            for ax in range(3):
                bmin[ax] = min(bmin[ax], float(smin0[ax]), float(smin1[ax]))
                bmax[ax] = max(bmax[ax], float(smax0[ax]), float(smax1[ax]))
        if len(seam_out) > 0:
            sm_min = np.min(seam_out, axis=0)
            sm_max = np.max(seam_out, axis=0)
            for ax in range(3):
                bmin[ax] = min(bmin[ax], float(sm_min[ax]))
                bmax[ax] = max(bmax[ax], float(sm_max[ax]))
        if not math.isfinite(bmin[0]):
            bmin = [0.0, 0.0, 0.0]
            bmax = [0.0, 0.0, 0.0]
    else:
        seg_out = fallback_segs
        seam_out = fallback_seams
        if len(seam_out) > 15000:
            s_step = max(2, math.ceil(len(seam_out) / 15000))
            seam_out = seam_out[::s_step]
        bmin = [math.inf, math.inf, math.inf]
        bmax = [-math.inf, -math.inf, -math.inf]
        for x0, y0, z0, x1, y1, z1, _fc in seg_out:
            bmin[0] = min(bmin[0], x0, x1)
            bmin[1] = min(bmin[1], y0, y1)
            bmin[2] = min(bmin[2], z0, z1)
            bmax[0] = max(bmax[0], x0, x1)
            bmax[1] = max(bmax[1], y0, y1)
            bmax[2] = max(bmax[2], z0, z1)
        for sx, sy, sz in seam_out:
            bmin[0] = min(bmin[0], sx)
            bmin[1] = min(bmin[1], sy)
            bmin[2] = min(bmin[2], sz)
            bmax[0] = max(bmax[0], sx)
            bmax[1] = max(bmax[1], sy)
            bmax[2] = max(bmax[2], sz)
        if not math.isfinite(bmin[0]):
            bmin = [0.0, 0.0, 0.0]
            bmax = [0.0, 0.0, 0.0]

    return {
        "segments": seg_out,
        "seams": seam_out,
        "bbox_min": bmin,
        "bbox_max": bmax,
        "feature_counts": dict(feature_counts),
        "layer_count": total_layers,
        "kept_layers": len(kept_layer_indices),
    }


def _percentile(sorted_vals: list[float], pct: float) -> float:
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return float(sorted_vals[0])
    pos = max(0.0, min(1.0, pct / 100.0)) * (len(sorted_vals) - 1)
    lo = int(math.floor(pos))
    hi = min(len(sorted_vals) - 1, lo + 1)
    frac = pos - lo
    return float(sorted_vals[lo] * (1.0 - frac) + sorted_vals[hi] * frac)


def _compute_peak_retracts_per_10mm(
    events_e: list[float],
    use_volumetric_e: bool,
    filament_diameter: float,
) -> int:
    if not events_e:
        return 0
    diam = filament_diameter if filament_diameter > 0.5 else 1.75
    area_mm2 = math.pi * (diam * 0.5) ** 2
    window_span = (10.0 * area_mm2) if use_volumetric_e else 10.0
    peak = 0
    left = 0
    n = len(events_e)
    for right in range(n):
        while left < right and (events_e[right] - events_e[left]) > window_span:
            left += 1
        cnt = right - left + 1
        if cnt > peak:
            peak = cnt
    return peak


def parse_duration_to_seconds(text: str) -> int:
    """Parse duration strings like '1d 3h 42m 15s' into integer seconds."""
    if not text:
        return 0
    total = 0
    for val_s, unit in _RE_DURATION_PART.findall(str(text)):
        val = int(val_s)
        u = unit.lower()
        if u == "d":
            total += val * 86400
        elif u == "h":
            total += val * 3600
        elif u == "m":
            total += val * 60
        elif u == "s":
            total += val
    return total


def format_duration(seconds: int, signed: bool = False) -> str:
    """Format integer seconds into concise 'Xh Ym' / 'Ym Zs' string."""
    sign = ""
    if signed:
        sign = "+" if seconds > 0 else ("-" if seconds < 0 else "")
    elif seconds < 0:
        sign = "-"
    rem = abs(int(seconds))
    days, rem = divmod(rem, 86400)
    hours, rem = divmod(rem, 3600)
    mins, secs = divmod(rem, 60)

    parts: list[str] = []
    if days:
        parts.append(f"{days}d")
    if hours:
        parts.append(f"{hours}h")
    if mins or (not parts and secs == 0):
        parts.append(f"{mins}m")
    if not days and not hours and secs:
        parts.append(f"{secs}s")
    return f"{sign}{' '.join(parts)}"


def _extract_floats(raw: str) -> list[float]:
    out: list[float] = []
    for tok in _RE_NUM_LIST.findall(raw):
        try:
            out.append(float(tok))
        except ValueError:
            pass
    return out


def _summarize_gcode_lines(
    lines: Iterable[str],
    filename: str = "sliced.gcode",
    size_bytes: int | None = None,
    *,
    include_render_data: bool = False,
) -> dict[str, Any]:
    """Stream-analyze G-code lines in O(1) memory using collections.deque."""
    head_lines: list[str] = []
    tail_lines: collections.deque[str] = collections.deque(maxlen=90)

    layer_count = 0
    declared_layers = 0
    declared_max_z = 0.0
    move_max_z = 0.0
    in_end_gcode = False
    in_config_block = False
    in_thumbnail_block = False
    m104_set: set[str] = set()
    m140_set: set[str] = set()
    has_pause = False

    est_time_str = ""
    est_time_silent_str = ""
    total_filament_g = 0.0
    filament_per_slot: list[float] = []
    flush_g = 0.0
    tower_g = 0.0
    declared_changes = -1
    tool_changes = 0
    last_tool: str | None = None
    counted_bytes = 0

    # Per-plate physics & optional exterior render state (reset across multi-plate .gcode.3mf boundaries)
    cur_x = 0.0
    cur_y = 0.0
    cur_z = 0.0
    cur_e = 0.0
    cur_f_mm_s = 60.0
    rel_e = True
    cur_feature = ""
    cur_line_width = 0.0
    cur_layer_height = 0.0
    plate_layer_count = 0
    in_retract_seq = False
    saw_travel_since_extrude = True
    cum_pos_e = 0.0
    use_volumetric_e = False
    filament_diameter = 1.75
    plate_retract_events: list[float] = []
    completed_plate_retracts: list[tuple[list[float], bool, float]] = []

    render_layers: list[dict[str, Any]] = []
    render_cur_layer: dict[str, Any] = _new_render_layer()
    render_feat_counts: dict[int, int] = {1: 0, 2: 0, 3: 0, 4: 0, 5: 0}
    completed_render_plates: list[dict[str, Any]] = []

    total_retractions = 0
    rng = random.Random(42)
    outer_wall_speeds: list[float] = []
    outer_wall_seen = 0
    flow_samples: list[float] = []
    flow_seen = 0

    for idx, raw_line in enumerate(lines):
        if (idx & 0xFFFF) == 0 and idx > 0:
            time.sleep(0)

        if raw_line == _PLATE_BOUNDARY_SENTINEL:
            if plate_retract_events:
                completed_plate_retracts.append((plate_retract_events, use_volumetric_e, filament_diameter))
            if include_render_data:
                if len(render_cur_layer["codes"]) > 0 or len(render_cur_layer["seams"]) > 0:
                    render_layers.append(_compact_layer_record(render_cur_layer))
                completed_render_plates.append(_finalize_plate_render_data(render_layers, render_feat_counts))
                render_layers = []
                render_cur_layer = _new_render_layer()
                render_feat_counts = {1: 0, 2: 0, 3: 0, 4: 0, 5: 0}
            cur_x = 0.0
            cur_y = 0.0
            cur_z = 0.0
            cur_e = 0.0
            cur_f_mm_s = 60.0
            rel_e = True
            in_end_gcode = False
            in_config_block = False
            in_thumbnail_block = False
            cur_feature = ""
            cur_line_width = 0.0
            cur_layer_height = 0.0
            plate_layer_count = 0
            in_retract_seq = False
            saw_travel_since_extrude = True
            cum_pos_e = 0.0
            use_volumetric_e = False
            filament_diameter = 1.75
            plate_retract_events = []
            last_tool = None
            continue

        if size_bytes is None:
            counted_bytes += len(raw_line.encode("utf-8", errors="ignore"))
        s = raw_line.strip()
        if not s:
            continue

        if s[0] == ";":
            cs = s[1:].lstrip()
            csl = cs.lower()

            if csl.startswith("config_block_start"):
                in_config_block = True
                continue
            if csl.startswith("config_block_end"):
                in_config_block = False
                continue
            if csl.startswith("thumbnail begin"):
                in_thumbnail_block = True
                continue
            if csl.startswith("thumbnail end"):
                in_thumbnail_block = False
                continue
            if csl.startswith("executable_block_start"):
                in_end_gcode = False

            if not in_config_block and not in_thumbnail_block:
                if len(head_lines) < 60 and len(s) > 2:
                    head_lines.append(s)
                if len(s) > 2:
                    tail_lines.append(s)

            if in_thumbnail_block:
                continue

            if csl.startswith(("change_layer", "layer_change", "layer:")):
                in_end_gcode = False
                layer_count += 1
                plate_layer_count += 1
                cur_feature = ""
                if include_render_data and (len(render_cur_layer["codes"]) > 0 or len(render_cur_layer["seams"]) > 0):
                    render_layers.append(_compact_layer_record(render_cur_layer))
                    render_cur_layer = _new_render_layer()
                continue

            if csl.startswith("feature:"):
                cur_feature = csl[8:].strip()
                continue
            if csl.startswith("type:"):
                cur_feature = csl[5:].strip()
                continue
            if csl.startswith("line_width:"):
                try:
                    cur_line_width = float(cs[11:].strip().split()[0])
                except (ValueError, IndexError):
                    pass
                continue
            if csl.startswith("width:"):
                try:
                    cur_line_width = float(cs[6:].strip().split()[0])
                except (ValueError, IndexError):
                    pass
                continue
            if csl.startswith("layer_height:"):
                try:
                    cur_layer_height = float(cs[13:].strip().split()[0])
                except (ValueError, IndexError):
                    pass
                continue
            if csl.startswith("height:"):
                try:
                    cur_layer_height = float(cs[7:].strip().split()[0])
                except (ValueError, IndexError):
                    pass
                continue
            if csl.startswith("use_volumetric_e") and "=" in cs:
                rhs = cs.split("=", 1)[1].strip().lower()
                use_volumetric_e = rhs in ("1", "true", "yes")
                continue
            if csl.startswith("filament_diameter") and "=" in cs:
                vals = _extract_floats(cs.split("=", 1)[1])
                if vals and vals[0] > 0.5:
                    filament_diameter = vals[0]
                continue

            if not in_config_block and "=" not in s and _RE_END_GCODE_MARKER.search(s):
                in_end_gcode = True
                continue

            m_z = _RE_MAX_Z_COMMENT.match(s)
            if m_z:
                try:
                    zv_c = float(m_z.group(1))
                    declared_max_z = max(declared_max_z, zv_c)
                    if cur_z == 0.0 and csl.startswith("z_height:"):
                        cur_z = zv_c
                except ValueError:
                    pass
                continue

            m_tl = _RE_TOTAL_LAYERS.match(s)
            if m_tl:
                try:
                    declared_layers = max(declared_layers, int(m_tl.group(1)))
                except ValueError:
                    pass
                continue

            m_tn = _RE_EST_TIME_NORMAL.match(s)
            if m_tn:
                cand = m_tn.group(1).strip()
                if parse_duration_to_seconds(cand) > 0:
                    est_time_str = cand
                continue

            m_ts = _RE_EST_TIME_SILENT.match(s)
            if m_ts:
                cand = m_ts.group(1).strip()
                if parse_duration_to_seconds(cand) > 0:
                    est_time_silent_str = cand
                continue

            if "total estimated time" in csl:
                m_te = _RE_TOTAL_EST_TIME.search(s)
                if m_te:
                    cand = m_te.group(1).strip()
                    if parse_duration_to_seconds(cand) > 0 and not est_time_str:
                        est_time_str = cand
                continue

            m_fl = _RE_FLUSH_G.match(s)
            if m_fl:
                vals = _extract_floats(m_fl.group(1))
                if vals:
                    flush_g = round(sum(vals), 2)
                continue

            m_tw = _RE_TOWER_G.match(s)
            if m_tw:
                vals = _extract_floats(m_tw.group(1))
                if vals:
                    tower_g = round(sum(vals), 2)
                continue

            m_fg = _RE_TOTAL_FILAMENT_G.match(s)
            if m_fg:
                vals = _extract_floats(m_fg.group(1))
                if vals:
                    if len(vals) > 1 or ("filament used [g]" in csl and "total" not in csl):
                        filament_per_slot = [round(v, 2) for v in vals]
                        if total_filament_g <= 0:
                            total_filament_g = round(sum(vals), 2)
                    else:
                        total_filament_g = round(vals[0], 2)
                continue

            m_fc = _RE_FILAMENT_CHANGES_COMMENT.match(s)
            if m_fc:
                try:
                    declared_changes = int(m_fc.group(1))
                except ValueError:
                    pass
                continue

            continue

        # Non-comment G-code commands
        code = s.split(";", 1)[0].strip() if ";" in s else s
        if not code:
            continue

        c0_cmd = code[0]
        if c0_cmd == "G" and len(code) >= 2 and code[1] in ("0", "1", "2", "3") and (len(code) == 2 or code[2] == " "):
            parts = code.split()
            cmd = parts[0]
            nx, ny, nz = cur_x, cur_y, cur_z
            has_xy = False
            has_z = False
            has_e = False
            e_val = 0.0
            i_off = 0.0
            j_off = 0.0
            has_ij = False
            for tok in parts[1:]:
                if len(tok) < 2:
                    continue
                tc = tok[0]
                if tc == "X":
                    try:
                        nx = float(tok[1:])
                        has_xy = True
                    except ValueError:
                        pass
                elif tc == "Y":
                    try:
                        ny = float(tok[1:])
                        has_xy = True
                    except ValueError:
                        pass
                elif tc == "Z":
                    try:
                        zv = float(tok[1:])
                        if 0.0 <= zv <= 2000.0:
                            nz = zv
                            has_z = True
                            if not in_end_gcode:
                                move_max_z = max(move_max_z, zv)
                    except ValueError:
                        pass
                elif tc == "I":
                    try:
                        i_off = float(tok[1:])
                        has_ij = True
                    except ValueError:
                        pass
                elif tc == "J":
                    try:
                        j_off = float(tok[1:])
                        has_ij = True
                    except ValueError:
                        pass
                elif tc == "E":
                    try:
                        e_val = float(tok[1:])
                        has_e = True
                    except ValueError:
                        pass
                elif tc == "F":
                    try:
                        fv = float(tok[1:])
                        if fv > 0.0:
                            cur_f_mm_s = fv / 60.0
                    except ValueError:
                        pass

            if not in_end_gcode:
                de = 0.0
                if has_e:
                    de = e_val if rel_e else (e_val - cur_e)
                    cur_e = (cur_e + de) if rel_e else e_val

                    if de < -0.05:
                        if not in_retract_seq:
                            total_retractions += 1
                            plate_retract_events.append(cum_pos_e)
                            in_retract_seq = True
                    elif de > 0.01:
                        in_retract_seq = False
                        cum_pos_e += de

                if cmd in ("G1", "G2", "G3") and has_xy and de > 0.001:
                    seg_len = math.hypot(nx - cur_x, ny - cur_y)
                    if cur_feature == "outer wall" and plate_layer_count > 2 and cur_f_mm_s > 0.0:
                        outer_wall_seen += 1
                        if len(outer_wall_speeds) < 4000:
                            outer_wall_speeds.append(cur_f_mm_s)
                        else:
                            pos = rng.randint(0, outer_wall_seen - 1)
                            if pos < 4000:
                                outer_wall_speeds[pos] = cur_f_mm_s

                    if cmd == "G1" and seg_len >= 1.5 and cur_f_mm_s > 0.0:
                        # Bound effective speed by typical 5000 mm/s^2 accel ramp so short segments do not inflate flow
                        v_eff = min(cur_f_mm_s, math.sqrt(2.0 * 5000.0 * seg_len))
                        if cur_line_width > 0.0 and cur_layer_height > 0.0:
                            flow = cur_line_width * cur_layer_height * v_eff
                        else:
                            diam = filament_diameter if filament_diameter > 0.5 else 1.75
                            area_mm2 = math.pi * (diam * 0.5) ** 2
                            vol_mm3 = de if use_volumetric_e else (de * area_mm2)
                            flow = vol_mm3 / max(seg_len / max(v_eff, 0.1), 1e-6)
                        flow_seen += 1
                        if len(flow_samples) < 4000:
                            flow_samples.append(flow)
                        else:
                            pos = rng.randint(0, flow_seen - 1)
                            if pos < 4000:
                                flow_samples[pos] = flow

                    if include_render_data:
                        if render_cur_layer["z"] is None:
                            render_cur_layer["z"] = float(cur_z)
                        if cur_feature in ("outer wall", "external perimeter") and saw_travel_since_extrude:
                            render_cur_layer["seams"].extend((float(cur_x), float(cur_y), float(cur_z)))
                        saw_travel_since_extrude = False
                        feat_code = _EXTERIOR_FEATURE_CODES.get(cur_feature, 0)
                        if feat_code > 0:
                            if feat_code in (3, 4):
                                render_cur_layer["has_critical"] = True
                            if cmd in ("G2", "G3") and has_ij and (abs(i_off) > 1e-5 or abs(j_off) > 1e-5):
                                arc_segs = _subdivide_arc(cur_x, cur_y, nx, ny, cur_z, nz, i_off, j_off, cw=(cmd == "G2"))
                                r_coords = render_cur_layer["coords"]
                                r_codes = render_cur_layer["codes"]
                                for ax0, ay0, az0, ax1, ay1, az1 in arc_segs:
                                    r_coords.extend((ax0, ay0, az0, ax1, ay1, az1))
                                    r_codes.append(feat_code)
                                render_feat_counts[feat_code] = render_feat_counts.get(feat_code, 0) + len(arc_segs)
                            else:
                                render_cur_layer["coords"].extend((cur_x, cur_y, cur_z, nx, ny, nz))
                                render_cur_layer["codes"].append(feat_code)
                                render_feat_counts[feat_code] = render_feat_counts.get(feat_code, 0) + 1
                else:
                    saw_travel_since_extrude = True

            if has_xy:
                cur_x, cur_y = nx, ny
            if has_z:
                cur_z = nz
            continue

        if code.startswith("G10"):
            if not in_end_gcode and not in_retract_seq:
                total_retractions += 1
                plate_retract_events.append(cum_pos_e)
                in_retract_seq = True
            continue
        if code.startswith("G11"):
            in_retract_seq = False
            continue
        if code.startswith("M83"):
            rel_e = True
            continue
        if code.startswith("M82"):
            rel_e = False
            continue
        if code.startswith("G92"):
            for tok in code.split()[1:]:
                if tok.startswith("E"):
                    try:
                        cur_e = float(tok[1:])
                    except ValueError:
                        pass
            continue

        if code.startswith(("M104 ", "M109 ")):
            m = _RE_NOZZLE_TEMP.search(code)
            if m:
                try:
                    if float(m.group(1)) > 50.0:
                        m104_set.add(m.group(1))
                except ValueError:
                    pass
        elif code.startswith(("M140 ", "M190 ")):
            m = _RE_NOZZLE_TEMP.search(code)
            if m:
                try:
                    if float(m.group(1)) > 20.0:
                        m140_set.add(m.group(1))
                except ValueError:
                    pass
        elif code.startswith(("M600", "M25", "PAUSE")):
            has_pause = True
        else:
            m_t = _RE_TOOL_CMD.match(code)
            if m_t:
                t_num = int(m_t.group(1))
                # Ignore Bambu special tool codes like T255 / T1000
                if 0 <= t_num <= 31:
                    t_id = str(t_num)
                    if last_tool is not None and t_id != last_tool:
                        tool_changes += 1
                    last_tool = t_id

    if plate_retract_events:
        completed_plate_retracts.append((plate_retract_events, use_volumetric_e, filament_diameter))
    if include_render_data:
        if len(render_cur_layer["codes"]) > 0 or len(render_cur_layer["seams"]) > 0:
            render_layers.append(_compact_layer_record(render_cur_layer))
        completed_render_plates.append(_finalize_plate_render_data(render_layers, render_feat_counts))

    retraction_peak_per_10mm = 0
    for ev_list, vol_e, f_diam in completed_plate_retracts:
        peak = _compute_peak_retracts_per_10mm(ev_list, vol_e, f_diam)
        if peak > retraction_peak_per_10mm:
            retraction_peak_per_10mm = peak

    outer_wall_speeds_sorted = sorted(outer_wall_speeds)
    ow_min = round(outer_wall_speeds_sorted[0], 1) if outer_wall_speeds_sorted else 0.0
    ow_max = round(outer_wall_speeds_sorted[-1], 1) if outer_wall_speeds_sorted else 0.0
    ow_p10 = round(_percentile(outer_wall_speeds_sorted, 10.0), 1)
    ow_p90 = round(_percentile(outer_wall_speeds_sorted, 90.0), 1)
    ow_ratio = round(ow_p90 / ow_p10, 2) if ow_p10 > 0.0 else 0.0

    flow_sorted = sorted(flow_samples)
    peak_mvs_p99 = round(_percentile(flow_sorted, 99.0), 2)

    final_time_str = est_time_str or est_time_silent_str
    final_time_sec = parse_duration_to_seconds(final_time_str)
    final_layers = declared_layers if declared_layers > 0 else layer_count
    if total_filament_g <= 0 and filament_per_slot:
        total_filament_g = round(sum(filament_per_slot), 2)
    if not filament_per_slot and total_filament_g > 0:
        filament_per_slot = [round(total_filament_g, 2)]

    waste_g = round(flush_g + tower_g, 2)
    waste_pct = round((waste_g / total_filament_g) * 100.0, 1) if total_filament_g > 0 else 0.0
    model_g = round(max(0.0, total_filament_g - waste_g), 2) if total_filament_g > 0 else 0.0
    changes_count = declared_changes if declared_changes >= 0 else tool_changes

    total_bytes = size_bytes if size_bytes is not None else counted_bytes

    def _float_sort_key(v: str) -> float:
        try:
            return float(v)
        except ValueError:
            return 0.0

    final_max_z = declared_max_z if declared_max_z > 0.0 else move_max_z
    tail_list = list(tail_lines)
    out: dict[str, Any] = {
        "ok": True,
        "filename": filename,
        "size_mb": round(total_bytes / (1024 * 1024), 2),
        "estimated_time_str": final_time_str,
        "estimated_time_sec": final_time_sec,
        "total_filament_g": round(total_filament_g, 2),
        "model_filament_g": model_g,
        "filament_used_g_per_slot": filament_per_slot,
        "flush_g": round(flush_g, 2),
        "tower_g": round(tower_g, 2),
        "waste_g": waste_g,
        "waste_pct": waste_pct,
        "filament_changes": changes_count,
        "header_comments": head_lines[:60],
        "footer_comments": tail_list[-80:],
        "layer_count": final_layers,
        "max_z": round(final_max_z, 2),
        "m104_temps": sorted(m104_set, key=_float_sort_key),
        "m140_temps": sorted(m140_set, key=_float_sort_key),
        "has_m600_pause": has_pause,
        "physics": {
            "total_retractions": total_retractions,
            "retraction_peak_per_10mm": retraction_peak_per_10mm,
            "outer_wall_speed_min": ow_min,
            "outer_wall_speed_max": ow_max,
            "outer_wall_speed_p10": ow_p10,
            "outer_wall_speed_p90": ow_p90,
            "outer_wall_speed_ratio": ow_ratio,
            "peak_mvs_p99_mm3_s": peak_mvs_p99,
            "use_volumetric_e": use_volumetric_e,
            "filament_diameter_mm": round(filament_diameter, 2),
        },
    }
    if include_render_data:
        out["_render_data"] = {"plates": completed_render_plates}
    return out


def summarize_gcode_text(
    gcode_text: str,
    filename: str = "sliced.gcode",
    *,
    include_render_data: bool = False,
) -> dict[str, Any]:
    """Summarize G-code from an in-memory string."""
    text = "" if gcode_text is None else str(gcode_text)
    size_bytes = len(text.encode("utf-8", errors="ignore"))
    return _summarize_gcode_lines(
        io.StringIO(text),
        filename=filename,
        size_bytes=size_bytes,
        include_render_data=include_render_data,
    )


def summarize_gcode_file(
    path: str | Path,
    *,
    include_render_data: bool = False,
) -> dict[str, Any]:
    """
    Stream-summarize a `.gcode` or `.gcode.3mf` file directly from disk
    without loading large files into RAM.
    """
    p = Path(path)
    if not p.is_file():
        return {"ok": False, "filename": p.name, "error": f"File not found: {p}"}

    size_bytes = p.stat().st_size
    if size_bytes > _MAX_GCODE_FILE_BYTES:
        return {
            "ok": False,
            "filename": p.name,
            "error": f"File too large ({size_bytes / (1024 * 1024):.1f} MB > 250 MB limit).",
        }

    # Support `.gcode.3mf` (ZIP archive containing Metadata/plate_*.gcode)
    if p.suffix.lower() == ".3mf" or zipfile.is_zipfile(p):
        try:
            with zipfile.ZipFile(p, "r") as zf:
                names = zf.namelist()
                plate_gcodes = sorted(
                    (
                        n for n in names
                        if re.match(r"^Metadata/plate_\d+\.gcode$", n, re.IGNORECASE)
                    ),
                    key=_natural_plate_sort_key,
                )
                if not plate_gcodes:
                    plate_gcodes = sorted(
                        (n for n in names if n.lower().endswith(".gcode")),
                        key=_natural_plate_sort_key,
                    )
                if not plate_gcodes:
                    return {
                        "ok": False,
                        "filename": p.name,
                        "error": "No embedded plate_*.gcode found inside 3MF archive.",
                    }
                total_uncompressed = sum(zf.getinfo(m).file_size for m in plate_gcodes)
                if total_uncompressed > _MAX_ZIP_UNCOMPRESSED_BYTES:
                    return {
                        "ok": False,
                        "filename": p.name,
                        "error": (
                            f"Embedded G-code uncompressed size too large "
                            f"({total_uncompressed / (1024 * 1024):.1f} MB > 400 MB limit)."
                        ),
                    }

                def _iter_zip_lines() -> Iterable[str]:
                    for m_idx, member in enumerate(plate_gcodes):
                        if m_idx > 0:
                            yield _PLATE_BOUNDARY_SENTINEL
                        with zf.open(member, "r") as raw_stream:
                            text_stream = io.TextIOWrapper(raw_stream, encoding="utf-8", errors="replace")
                            yield from text_stream

                res = _summarize_gcode_lines(
                    _iter_zip_lines(),
                    filename=p.name,
                    size_bytes=size_bytes,
                    include_render_data=include_render_data,
                )
                res["embedded_gcode_files"] = plate_gcodes
                return res
        except Exception as exc:
            return {"ok": False, "filename": p.name, "error": f"Failed to read 3MF G-code: {exc}"}

    try:
        with p.open("r", encoding="utf-8", errors="replace") as fh:
            return _summarize_gcode_lines(
                fh,
                filename=p.name,
                size_bytes=size_bytes,
                include_render_data=include_render_data,
            )
    except Exception as exc:
        return {"ok": False, "filename": p.name, "error": f"Failed to read G-code file: {exc}"}


def compute_slice_delta(
    baseline: dict[str, Any] | None,
    current: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """
    Compute Before -> After slicing impact deltas (time, total filament grams, purge/tower waste).
    """
    if not isinstance(baseline, dict) or not isinstance(current, dict):
        return None
    if not baseline.get("ok") or not current.get("ok"):
        return None

    base_sec = int(baseline.get("estimated_time_sec") or 0)
    cur_sec = int(current.get("estimated_time_sec") or 0)
    time_delta_sec: int | None = (cur_sec - base_sec) if (base_sec > 0 and cur_sec > 0) else None
    time_delta_str = format_duration(time_delta_sec, signed=True) if time_delta_sec is not None else ""

    base_g = float(baseline.get("total_filament_g") or 0.0)
    cur_g = float(current.get("total_filament_g") or 0.0)
    grams_delta: float | None = round(cur_g - base_g, 2) if (base_g > 0 and cur_g > 0) else None

    base_waste = float(baseline.get("waste_g") or 0.0)
    cur_waste = float(current.get("waste_g") or 0.0)
    waste_delta_g: float | None = round(cur_waste - base_waste, 2) if (base_waste > 0 or cur_waste > 0) else None

    parts: list[str] = []
    if time_delta_sec is not None:
        parts.append(
            f"{format_duration(base_sec)} -> {format_duration(cur_sec)} ({time_delta_str})"
        )
    if grams_delta is not None:
        sign = "+" if grams_delta > 0 else ""
        parts.append(f"{base_g:.1f}g -> {cur_g:.1f}g ({sign}{grams_delta:.1f}g)")
    if waste_delta_g is not None and (base_waste > 0 or cur_waste > 0):
        wsign = "+" if waste_delta_g > 0 else ""
        parts.append(f"waste {base_waste:.1f}g -> {cur_waste:.1f}g ({wsign}{waste_delta_g:.1f}g)")

    return {
        "time_delta_sec": time_delta_sec,
        "time_delta_str": time_delta_str,
        "baseline_time_str": baseline.get("estimated_time_str") or (format_duration(base_sec) if base_sec > 0 else ""),
        "current_time_str": current.get("estimated_time_str") or (format_duration(cur_sec) if cur_sec > 0 else ""),
        "grams_delta": grams_delta,
        "baseline_grams": round(base_g, 2),
        "current_grams": round(cur_g, 2),
        "waste_delta_g": waste_delta_g,
        "baseline_waste_g": round(base_waste, 2),
        "current_waste_g": round(cur_waste, 2),
        "summary": " | ".join(parts),
    }
