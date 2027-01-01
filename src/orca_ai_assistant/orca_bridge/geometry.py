from __future__ import annotations

import math
import os
import re
import sys
import threading
from pathlib import Path
from typing import Any

from ..core.constants import norm_lang, tr

_RE_XY_PAIR = re.compile(r"(-?\d+(?:\.\d+)?)\s*[xX]\s*(-?\d+(?:\.\d+)?)")
_ORCA_HOST_LOCK = threading.RLock()

BED_CONTACT_Z_TOL = 0.30
OVERHANG_Z_MARGIN = 0.35
OVERHANG_45_NZ = -0.71  # just past 45 deg, so exact 45-degree chamfers are not flagged
OVERHANG_60_NZ = -0.8660
FLAT_TOP_NZ = 0.95
NEAR_BED_Z_MAX = 3.0
NEAR_BED_MIN_CELLS = 3  # ignore specks smaller than ~3 mm2


def _ensure_orca_packages_on_path() -> None:
    """Attach OrcaSlicer's bundled Python packages dir (cross-platform) if numpy is not already importable."""
    candidates: list[Path] = []
    if sys.platform == "win32":
        appdata = os.environ.get("APPDATA")
        if appdata:
            candidates.append(Path(appdata) / "OrcaSlicer" / "python" / "packages")
    elif sys.platform == "darwin":
        candidates.append(Path.home() / "Library" / "Application Support" / "OrcaSlicer" / "python" / "packages")
    else:
        xdg = os.environ.get("XDG_CONFIG_HOME")
        base = Path(xdg) if xdg else (Path.home() / ".config")
        candidates.append(base / "OrcaSlicer" / "python" / "packages")

    for pkg_root in candidates:
        if not pkg_root.is_dir():
            continue
        py_tag = f"cp{sys.version_info.major}{sys.version_info.minor}"
        preferred = pkg_root / py_tag
        if preferred.is_dir() and str(preferred) not in sys.path:
            sys.path.append(str(preferred))
        try:
            for sub in sorted(pkg_root.iterdir()):
                if sub.is_dir() and sub.name.startswith("cp3") and str(sub) not in sys.path:
                    sys.path.append(str(sub))
        except OSError:
            pass


_ensure_orca_packages_on_path()

try:
    import numpy as np  # type: ignore
except Exception:
    np = None  # type: ignore

try:
    import orca  # type: ignore
    import orca.host  # type: ignore
except Exception:
    orca = None  # type: ignore


def _combine_matrices(vol_mat: Any | None, inst_mat: Any | None) -> Any:
    """Compose 4x4 volume matrix and instance matrix into world transform `inst @ vol`."""
    total = np.eye(4, dtype=np.float64)
    if vol_mat is not None:
        try:
            vm = np.asarray(vol_mat, dtype=np.float64)
            if vm.shape == (4, 4):
                total = vm @ total
        except Exception:
            pass
    if inst_mat is not None:
        try:
            im = np.asarray(inst_mat, dtype=np.float64)
            if im.shape == (4, 4):
                total = im @ total
        except Exception:
            pass
    return total


def _dilate8(mask: Any) -> Any:
    """Grow a boolean 2D mask by one cell in all 8 directions."""
    rows = mask.copy()
    rows[1:] |= mask[:-1]
    rows[:-1] |= mask[1:]
    out = rows.copy()
    out[:, 1:] |= rows[:, :-1]
    out[:, :-1] |= rows[:, 1:]
    return out


def _find_near_bed_islands(parts: list[dict[str, Any]], obj_min: Any, obj_max: Any) -> list[dict[str, float]]:
    """
    Find lower regions that hang 0.3..3 mm above the bed and are not connected to the
    bed contact within that band (e.g. raised front hooves while the rear ones stand).

    The surface below 3 mm is sampled onto a 1 mm XY grid of lowest heights.
    """
    x0, y0, z0 = (float(c) for c in obj_min)
    # One empty border cell on each side
    grid_w = int(float(obj_max[0]) - x0) + 3
    grid_h = int(float(obj_max[1]) - y0) + 3
    if grid_w * grid_h > 4_000_000:
        return []
    low = np.full((grid_h, grid_w), np.inf)
    step = 0.7  # dense enough to never skip a grid cell along a surface

    for part in parts:
        sel = part["tri_z_min"] <= z0 + NEAR_BED_Z_MAX
        tri = np.stack([part["v0"][sel], part["v1"][sel], part["v2"][sel]], axis=1)
        if len(tri) == 0:
            continue
        # Fan from the vertex opposite to the shortest edge: few samples even for long slivers
        edges = np.linalg.norm(tri - tri[:, [1, 2, 0]], axis=2)
        rows = np.arange(len(tri))
        short = np.argmin(edges, axis=1)
        a = tri[rows, short]
        b = tri[rows, (short + 1) % 3]
        c = tri[rows, (short + 2) % 3]
        ns = np.ceil(edges.min(axis=1) / step).astype(np.int64) + 1
        nt = np.ceil(edges.max(axis=1) / step).astype(np.int64) + 1
        counts = ns * nt
        cum = np.cumsum(counts)
        if cum[-1] > 50_000_000:
            return []
        for idx in np.split(rows, np.flatnonzero(np.diff(cum // 2_000_000)) + 1):
            n = counts[idx]
            rep = np.repeat(idx, n)
            local = np.arange(len(rep)) - np.repeat(np.cumsum(n) - n, n)
            s = (local % ns[rep]) / np.maximum(ns[rep] - 1, 1)
            t = (local // ns[rep]) / np.maximum(nt[rep] - 1, 1)
            base = a[rep] + (b[rep] - a[rep]) * s[:, None]
            pts = base + (c[rep] - base) * t[:, None]
            pts = pts[pts[:, 2] <= z0 + NEAR_BED_Z_MAX]
            ix = np.clip((pts[:, 0] - x0).astype(np.int64) + 1, 1, grid_w - 2)
            iy = np.clip((pts[:, 1] - y0).astype(np.int64) + 1, 1, grid_h - 2)
            np.minimum.at(low, (iy, ix), pts[:, 2] - z0)

    near = low <= NEAR_BED_Z_MAX
    grounded = low <= BED_CONTACT_Z_TOL
    while True:
        grown = _dilate8(grounded) & near
        if np.array_equal(grown, grounded):
            break
        grounded = grown

    islands: list[dict[str, float]] = []
    cells = {(y, x) for y, x in np.argwhere(near & ~grounded).tolist()}
    while cells:
        stack = [cells.pop()]
        comp: list[tuple[int, int]] = []
        while stack:
            y, x = stack.pop()
            comp.append((y, x))
            for nb in ((y + dy, x + dx) for dy in (-1, 0, 1) for dx in (-1, 0, 1)):
                if nb in cells:
                    cells.remove(nb)
                    stack.append(nb)
        if len(comp) < NEAR_BED_MIN_CELLS:
            continue
        ys, xs = np.array(comp).T
        islands.append({
            "x": round(x0 + float(xs.mean()) - 0.5, 1),
            "y": round(y0 + float(ys.mean()) - 0.5, 1),
            "gap_mm": round(float(low[ys, xs].min()), 2),
            "area_mm2": float(len(comp)),
        })
    islands.sort(key=lambda i: -i["area_mm2"])
    return islands[:10]


def analyze_object_meshes_numpy(
    volume_items: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """
    Pure-NumPy geometry analysis across ALL model-part volumes of a single ModelObject.

    Fixes all 4 v2.x geometry bugs:
      1. Mirroring normal flip: negates cross product when `det(rot) < 0` so mirrored
         parts keep outward-pointing normals (overhangs are not swapped with tops).
      2. Global object `z_min`: computes object-wide minimum Z across all volumes so
         floating upper sub-volumes are never misclassified as build-plate contact.
      3. Union bounding box: computes true min/max union extents across all volumes
         instead of taking `max(size_x, ...)`.
      4. Scaled volume: multiplies raw mesh volume by `|det(rot)|` (or uses exact
         signed tetrahedron volume of transformed triangles when raw volume is absent).

    Each item in `volume_items` is a dict:
        {
            "vertices": array-like (N, 3),
            "triangles": array-like (M, 3),
            "matrix": array-like (4, 4) | None,
            "raw_volume_mm3": float | None,
        }
    """
    if np is None or not volume_items:
        return None

    transformed_parts: list[dict[str, Any]] = []
    global_min = np.array([np.inf, np.inf, np.inf], dtype=np.float64)
    global_max = np.array([-np.inf, -np.inf, -np.inf], dtype=np.float64)

    for item in volume_items:
        try:
            verts = np.asarray(item["vertices"], dtype=np.float64)
            tris = np.asarray(item["triangles"], dtype=np.int32)
            if verts.ndim != 2 or verts.shape[1] != 3 or tris.ndim != 2 or tris.shape[1] != 3 or len(tris) == 0:
                continue

            mat = item.get("matrix")
            if mat is not None:
                m4 = np.asarray(mat, dtype=np.float64)
                if m4.shape != (4, 4):
                    m4 = np.eye(4, dtype=np.float64)
            else:
                m4 = np.eye(4, dtype=np.float64)

            rot = m4[:3, :3]
            trans = m4[:3, 3]
            det = float(np.linalg.det(rot))

            t_verts = verts @ rot.T + trans
            part_min = np.min(t_verts, axis=0)
            part_max = np.max(t_verts, axis=0)
            global_min = np.minimum(global_min, part_min)
            global_max = np.maximum(global_max, part_max)

            v0 = t_verts[tris[:, 0]]
            v1 = t_verts[tris[:, 1]]
            v2 = t_verts[tris[:, 2]]

            cross_vec = np.cross(v1 - v0, v2 - v0)
            # Fix (a): Mirroring (negative determinant) inverts triangle winding / normals
            if det < 0.0:
                cross_vec = -cross_vec

            norms = np.linalg.norm(cross_vec, axis=1)
            areas = 0.5 * norms
            valid = norms > 1e-7
            nz = np.zeros_like(norms)
            nz[valid] = cross_vec[valid, 2] / norms[valid]

            tri_z_max = np.maximum(np.maximum(v0[:, 2], v1[:, 2]), v2[:, 2])
            tri_z_min = np.minimum(np.minimum(v0[:, 2], v1[:, 2]), v2[:, 2])

            # Fix (d): Scaled volume using |det(rot)| * raw_volume_mm3, fallback signed tetrahedron volume
            raw_vol_mm3 = item.get("raw_volume_mm3")
            if raw_vol_mm3 is not None and float(raw_vol_mm3) > 0.0:
                vol_mm3 = abs(det) * float(raw_vol_mm3)
            else:
                signed_vol = float(np.sum(np.einsum("ij,ij->i", v0, cross_vec)) / 6.0)
                vol_mm3 = abs(signed_vol)

            transformed_parts.append({
                "v0": v0,
                "v1": v1,
                "v2": v2,
                "areas": areas,
                "nz": nz,
                "tri_z_max": tri_z_max,
                "tri_z_min": tri_z_min,
                "vol_mm3": vol_mm3,
            })
        except Exception:
            continue

    if not transformed_parts or not np.all(np.isfinite(global_min)):
        return None

    # Fix (b): Global object z_min across all model-part volumes
    obj_z_min = float(global_min[2])

    # Fix (c): True union bounding box across all volumes
    size_x = max(0.0, float(global_max[0] - global_min[0]))
    size_y = max(0.0, float(global_max[1] - global_min[1]))
    size_z = max(0.0, float(global_max[2] - global_min[2]))

    total_area = 0.0
    bed_contact_area = 0.0
    overhang_45_area = 0.0
    overhang_60_area = 0.0
    flat_top_area = 0.0
    top_projected_area = 0.0
    total_vol_mm3 = 0.0

    for part in transformed_parts:
        areas = part["areas"]
        nz = part["nz"]
        tri_z_max = part["tri_z_max"]
        tri_z_min = part["tri_z_min"]

        total_area += float(np.sum(areas))
        total_vol_mm3 += float(part["vol_mm3"])
        flat_top_area += float(np.sum(areas[nz > FLAT_TOP_NZ]))
        top_projected_area += float(np.sum(areas * np.maximum(nz, 0.0)))

        bed_mask = (tri_z_max <= (obj_z_min + BED_CONTACT_Z_TOL)) & (nz < -0.5)
        bed_contact_area += float(np.sum(areas[bed_mask]))

        above_first_layer = tri_z_min > (obj_z_min + OVERHANG_Z_MARGIN)
        overhang_45_mask = above_first_layer & (nz < OVERHANG_45_NZ)
        overhang_60_mask = above_first_layer & (nz < OVERHANG_60_NZ)

        overhang_45_area += float(np.sum(areas[overhang_45_mask]))
        overhang_60_area += float(np.sum(areas[overhang_60_mask]))

    return {
        "min_x": round(float(global_min[0]), 2),
        "max_x": round(float(global_max[0]), 2),
        "min_y": round(float(global_min[1]), 2),
        "max_y": round(float(global_max[1]), 2),
        "min_z": round(float(global_min[2]), 2),
        "max_z": round(float(global_max[2]), 2),
        "size_x": round(size_x, 2),
        "size_y": round(size_y, 2),
        "size_z": round(size_z, 2),
        "volume_cm3": round(total_vol_mm3 / 1000.0, 2),
        "total_surface_mm2": round(total_area, 1),
        "bed_contact_mm2": round(bed_contact_area, 1),
        "overhang_45_mm2": round(overhang_45_area, 1),
        "overhang_60_mm2": round(overhang_60_area, 1),
        "overhang_45_pct": round((overhang_45_area / total_area * 100.0) if total_area > 0 else 0.0, 1),
        "overhang_60_pct": round((overhang_60_area / total_area * 100.0) if total_area > 0 else 0.0, 1),
        "flat_top_mm2": round(flat_top_area, 1),
        # Share of the upward-facing footprint that is flat (box = 100, sphere = ~10)
        "flat_top_pct": round(
            min(100.0, flat_top_area / top_projected_area * 100.0) if top_projected_area > 0 else 0.0, 1
        ),
        "near_bed_islands": _find_near_bed_islands(transformed_parts, global_min, global_max),
    }


def _read_config_overrides(obj_or_vol: Any, max_keys: int = 30) -> dict[str, str]:
    overrides: dict[str, str] = {}
    try:
        keys_fn = getattr(obj_or_vol, "config_keys", None)
        val_fn = getattr(obj_or_vol, "config_value", None)
        if not callable(keys_fn) or not callable(val_fn):
            return overrides
        for k in list(keys_fn() or [])[:max_keys]:
            try:
                v = val_fn(k)
                if v is not None and str(v) != "":
                    overrides[str(k)] = str(v)
            except Exception:
                continue
    except Exception:
        pass
    return overrides


def _read_extruder_id(vol: Any) -> int | None:
    try:
        attr = getattr(vol, "extruder_id", None)
        val = attr() if callable(attr) else attr
        if val is not None:
            iv = int(val)
            if iv > 0:
                return iv
    except Exception:
        pass
    return None


def _extract_bbox_size(bb: Any) -> tuple[float, float, float]:
    if bb is None:
        return 0.0, 0.0, 0.0
    try:
        sz = bb.size() if callable(getattr(bb, "size", None)) else getattr(bb, "size", None)
        if sz is None:
            return 0.0, 0.0, 0.0
        if hasattr(sz, "x"):
            return round(float(sz.x), 2), round(float(sz.y), 2), round(float(sz.z), 2)
        if isinstance(sz, (list, tuple)) and len(sz) >= 3:
            return round(float(sz[0]), 2), round(float(sz[1]), 2), round(float(sz[2]), 2)
    except Exception:
        pass
    return 0.0, 0.0, 0.0


def _extract_xy_from_point(pt: Any) -> tuple[float, float] | None:
    if pt is None:
        return None
    if hasattr(pt, "x") and hasattr(pt, "y"):
        return float(pt.x), float(pt.y)
    if isinstance(pt, (list, tuple)) and len(pt) >= 2:
        return float(pt[0]), float(pt[1])
    return None


def _parse_printable_area_bounds(raw: Any) -> tuple[float, float, float, float] | None:
    """Parse OrcaSlicer `printable_area` polygon into `(min_x, min_y, max_x, max_y)`."""
    if raw is None:
        return None
    pts: list[tuple[float, float]] = []
    if isinstance(raw, (list, tuple)):
        for item in raw:
            xy = _extract_xy_from_point(item)
            if xy is not None:
                pts.append(xy)
            else:
                for mx, my in _RE_XY_PAIR.findall(str(item)):
                    pts.append((float(mx), float(my)))
    else:
        for mx, my in _RE_XY_PAIR.findall(str(raw)):
            pts.append((float(mx), float(my)))

    if len(pts) < 2:
        return None
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    min_x, max_x = min(xs), max(xs)
    min_y, max_y = min(ys), max(ys)
    if max_x <= min_x or max_y <= min_y:
        return None
    return min_x, min_y, max_x, max_y


def _read_bed_bounds() -> tuple[float, float, float, float] | None:
    if orca is None or getattr(orca, "host", None) is None:
        return None
    try:
        bundle_fn = getattr(orca.host, "preset_bundle", None)
        if not callable(bundle_fn):
            return None
        bundle = bundle_fn()
        if bundle is None:
            return None
        raw = bundle.full_config_value("printable_area")
        return _parse_printable_area_bounds(raw)
    except Exception:
        return None


def _extract_instance_xy_center(inst: Any) -> tuple[float, float] | None:
    """Return world XY center of a ModelInstance via bounding_box() or matrix()."""
    if inst is None:
        return None
    try:
        bb_fn = getattr(inst, "bounding_box", None)
        bb = bb_fn() if callable(bb_fn) else bb_fn
        if bb is not None:
            b_min = bb.min() if callable(getattr(bb, "min", None)) else getattr(bb, "min", None)
            b_max = bb.max() if callable(getattr(bb, "max", None)) else getattr(bb, "max", None)
            p_min = _extract_xy_from_point(b_min)
            p_max = _extract_xy_from_point(b_max)
            if p_min is not None and p_max is not None:
                return 0.5 * (p_min[0] + p_max[0]), 0.5 * (p_min[1] + p_max[1])
            ctr = bb.center() if callable(getattr(bb, "center", None)) else getattr(bb, "center", None)
            p_ctr = _extract_xy_from_point(ctr)
            if p_ctr is not None:
                return p_ctr
    except Exception:
        pass
    try:
        mat_fn = getattr(inst, "matrix", None)
        mat = mat_fn() if callable(mat_fn) else mat_fn
        if mat is not None:
            return float(mat[0][3]), float(mat[1][3])
    except Exception:
        pass
    return None


def filter_instances_for_active_plate(
    objs: list[Any],
    plate_index: int,
    bed_bounds: tuple[float, float, float, float] | None,
) -> tuple[list[tuple[Any, list[Any]]], bool]:
    """Filter ModelObject instances to only those located on `plate_index`.

    Uses OrcaSlicer's `PartPlateList` layout math (`LOGICAL_PART_PLATE_GAP = 0.2`,
    so plate stride is `1.2 * bed_size` and rows step downward in `-Y`).
    Falls back to returning all objects unfiltered when bed bounds or instance
    coordinates are unavailable.
    """
    if not objs or bed_bounds is None:
        return [(o, list(getattr(o, "instances", lambda: [])() or [])) for o in objs], False

    min_x, min_y, max_x, max_y = bed_bounds
    bed_w = max_x - min_x
    bed_d = max_y - min_y
    if bed_w <= 0.0 or bed_d <= 0.0:
        return [(o, list(getattr(o, "instances", lambda: [])() or [])) for o in objs], False

    stride_x = bed_w * 1.2
    stride_y = bed_d * 1.2
    bed_cx = 0.5 * (min_x + max_x)
    bed_cy = 0.5 * (min_y + max_y)

    scanned: list[tuple[Any, list[tuple[Any, tuple[float, float] | None, bool]]]] = []
    positioned_pts: list[tuple[tuple[float, float], bool]] = []

    for obj in objs:
        insts = list(getattr(obj, "instances", lambda: [])() or [])
        inst_rows: list[tuple[Any, tuple[float, float] | None, bool]] = []
        for inst in insts:
            xy = _extract_instance_xy_center(inst)
            printable = True
            try:
                ip_attr = getattr(inst, "is_printable", None)
                if ip_attr is not None:
                    printable = bool(ip_attr() if callable(ip_attr) else ip_attr)
            except Exception:
                printable = True
            inst_rows.append((inst, xy, printable))
            if xy is not None:
                positioned_pts.append((xy, printable))
        scanned.append((obj, inst_rows))

    if not positioned_pts:
        return [(o, [r[0] for r in rows]) for o, rows in scanned], False

    grid_source = [xy for xy, pr in positioned_pts if pr] or [xy for xy, _ in positioned_pts]
    max_col = 0
    max_row = 0
    for cx, cy in grid_source:
        col = int(round((cx - bed_cx) / stride_x))
        row = int(round((bed_cy - cy) / stride_y))
        if col >= 0 and row >= 0:
            if col > max_col:
                max_col = col
            if row > max_row:
                max_row = row

    pidx = max(0, int(plate_index))
    plate_cols = max(1, max_col + 1, max_row + 1, math.ceil(math.sqrt(pidx + 1)))
    target_col = pidx % plate_cols
    target_row = pidx // plate_cols

    ox = target_col * stride_x
    oy = -target_row * stride_y
    margin_x = bed_w * 0.09
    margin_y = bed_d * 0.09
    x_lo, x_hi = min_x + ox - margin_x, max_x + ox + margin_x
    y_lo, y_hi = min_y + oy - margin_y, max_y + oy + margin_y

    filtered: list[tuple[Any, list[Any]]] = []
    for obj, inst_rows in scanned:
        kept = [
            inst
            for inst, xy, _ in inst_rows
            if xy is not None and x_lo <= xy[0] <= x_hi and y_lo <= xy[1] <= y_hi
        ]
        if kept:
            filtered.append((obj, kept))

    return filtered, True


def detect_orientation_issues(
    volume_items: list[dict[str, Any]],
    bed_contact_mm2: float,
    overhang_60_mm2: float,
    total_surface_mm2: float,
    *,
    obj_name: str,
    support_painted: bool = False,
    seam_painted: bool = False,
    lang: str = "ru",
) -> dict[str, Any] | None:
    """Detect high-confidence tilted planar faces or clearly better orthogonal orientations.

    Skips pure organic/sculptural meshes (`planar_share < 0.15` for orthogonal check)
    to avoid false positives on figurines.
    """
    if np is None or not volume_items or total_surface_mm2 <= 0.0:
        return None
    l = norm_lang(lang)

    all_n: list[Any] = []
    all_a: list[Any] = []
    all_c: list[Any] = []

    for item in volume_items:
        try:
            verts = np.asarray(item["vertices"], dtype=np.float64)
            tris = np.asarray(item["triangles"], dtype=np.int32)
            if verts.ndim != 2 or verts.shape[1] != 3 or tris.ndim != 2 or tris.shape[1] != 3 or len(tris) == 0:
                continue
            mat = item.get("matrix")
            m4 = np.asarray(mat, dtype=np.float64) if mat is not None else np.eye(4, dtype=np.float64)
            if m4.shape != (4, 4):
                m4 = np.eye(4, dtype=np.float64)
            rot = m4[:3, :3]
            trans = m4[:3, 3]
            det = float(np.linalg.det(rot))
            t_verts = verts @ rot.T + trans
            v0 = t_verts[tris[:, 0]]
            v1 = t_verts[tris[:, 1]]
            v2 = t_verts[tris[:, 2]]
            cross_vec = np.cross(v1 - v0, v2 - v0)
            if det < 0.0:
                cross_vec = -cross_vec
            norms = np.linalg.norm(cross_vec, axis=1)
            valid = norms > 1e-7
            if not np.any(valid):
                continue
            n_unit = cross_vec[valid] / norms[valid, None]
            areas = 0.5 * norms[valid]
            centroids = (v0[valid] + v1[valid] + v2[valid]) / 3.0
            all_n.append(n_unit)
            all_a.append(areas)
            all_c.append(centroids)
        except Exception:
            continue

    if not all_n:
        return None

    N = np.concatenate(all_n, axis=0)
    A = np.concatenate(all_a, axis=0)
    C = np.concatenate(all_c, axis=0)
    raw_sum_a = float(np.sum(A))
    if raw_sum_a <= 0.0:
        return None

    if len(N) > 25000:
        step = max(1, len(N) // 25000)
        N = N[::step]
        A = A[::step]
        C = C[::step]
        sampled_sum_a = float(np.sum(A))
        if sampled_sum_a > 0.0:
            A = A * (raw_sum_a / sampled_sum_a)

    # Planar face clustering (~3 deg normal quantization bins)
    q_norm = np.round(N * 18.0) / 18.0
    uniq_n, inv = np.unique(q_norm, axis=0, return_inverse=True)
    cluster_areas = np.bincount(inv, weights=A)
    if len(cluster_areas) == 0:
        return None

    dom_idx = int(np.argmax(cluster_areas))
    dom_area = float(cluster_areas[dom_idx])
    planar_share = dom_area / total_surface_mm2
    paint_note = (
        tr(
            l,
            " (Внимание: поворот сбросит покраску поддержек/шва.)",
            " (Увага: поворот скине фарбування підтримок/шва.)",
            " (Note: rotating clears painted supports/seams.)",
        )
        if (support_painted or seam_painted)
        else ""
    )

    # Detector A: large planar face tilted 5..55 deg from bed while current contact is small
    min_cluster_area = max(120.0, 0.12 * total_surface_mm2)
    tilted_candidates = np.where(cluster_areas >= min_cluster_area)[0]
    best_tilted: tuple[float, float] | None = None
    for ci in tilted_candidates:
        c_area = float(cluster_areas[ci])
        n_c = uniq_n[ci]
        n_len = float(np.linalg.norm(n_c))
        if n_len < 1e-6:
            continue
        nz_down = float(-n_c[2] / n_len)
        nz_down = max(-1.0, min(1.0, nz_down))
        deg = math.degrees(math.acos(nz_down))
        if 5.0 <= deg <= 55.0 and bed_contact_mm2 < min(120.0, 0.5 * c_area):
            if best_tilted is None or c_area > best_tilted[0]:
                best_tilted = (c_area, deg)

    if best_tilted is not None:
        c_area, deg = best_tilted
        return {
            "kind": "tilted_planar_face",
            "object": obj_name,
            "tilt_deg": round(deg, 1),
            "planar_face_mm2": round(c_area, 1),
            "current_bed_contact_mm2": round(bed_contact_mm2, 1),
            "painted_warning": bool(support_painted or seam_painted),
            "advice": tr(
                l,
                f"«{obj_name}»: плоская грань ({c_area:.0f} мм²) наклонена на {deg:.0f}° при контакте {bed_contact_mm2:.0f} мм² — уложите на грань клавишей F (Place on Face).{paint_note}",
                f"«{obj_name}»: плоска грань ({c_area:.0f} мм²) нахилена на {deg:.0f}° при контакті {bed_contact_mm2:.0f} мм² — покладіть на грань клавішею F (Place on Face).{paint_note}",
                f'"{obj_name}": planar face ({c_area:.0f} mm²) is tilted {deg:.0f}° with only {bed_contact_mm2:.0f} mm² bed contact — use Place on Face (F).{paint_note}',
            ),
        }

    # Detector B: better orthogonal orientation (only for non-organic parts with high >60 overhangs)
    if planar_share < 0.15 or overhang_60_mm2 < 60.0:
        return None

    rot_specs: tuple[tuple[str, Any, Any], ...] = (
        ("+90° X", np.array([N[:, 0], -N[:, 2], N[:, 1]]).T, np.array([C[:, 0], -C[:, 2], C[:, 1]]).T),
        ("-90° X", np.array([N[:, 0], N[:, 2], -N[:, 1]]).T, np.array([C[:, 0], C[:, 2], -C[:, 1]]).T),
        ("180° X", np.array([N[:, 0], -N[:, 1], -N[:, 2]]).T, np.array([C[:, 0], -C[:, 1], -C[:, 2]]).T),
        ("+90° Y", np.array([N[:, 2], N[:, 1], -N[:, 0]]).T, np.array([C[:, 2], C[:, 1], -C[:, 0]]).T),
        ("-90° Y", np.array([-N[:, 2], N[:, 1], N[:, 0]]).T, np.array([-C[:, 2], C[:, 1], C[:, 0]]).T),
    )

    best_label = ""
    best_oh60 = overhang_60_mm2
    best_bed = 0.0
    for rot_label, rN, rC in rot_specs:
        rcz = rC[:, 2]
        rnz = rN[:, 2]
        z_min = float(np.min(rcz))
        z_max = float(np.max(rcz))
        height = max(1.0, z_max - z_min)
        bed_tol = max(0.5, 0.015 * height)
        ov_margin = max(0.6, 0.02 * height)
        cand_bed = float(np.sum(A[(rcz <= z_min + bed_tol) & (rnz < -0.88)]))
        cand_oh60 = float(np.sum(A[(rcz > z_min + ov_margin) & (rnz < OVERHANG_60_NZ)]))
        if (cand_oh60 < best_oh60 - 1e-6) or (abs(cand_oh60 - best_oh60) <= 1e-6 and cand_bed > best_bed):
            best_oh60 = cand_oh60
            best_bed = cand_bed
            best_label = rot_label

    if (
        best_label
        and best_oh60 <= (overhang_60_mm2 / 3.0)
        and (overhang_60_mm2 - best_oh60) >= 60.0
        and best_bed >= max(80.0, 1.5 * bed_contact_mm2)
    ):
        return {
            "kind": "better_orthogonal_orientation",
            "object": obj_name,
            "rotation": best_label,
            "current_overhang_60_mm2": round(overhang_60_mm2, 1),
            "projected_overhang_60_mm2": round(best_oh60, 1),
            "projected_bed_contact_mm2": round(best_bed, 1),
            "painted_warning": bool(support_painted or seam_painted),
            "advice": tr(
                l,
                f"«{obj_name}»: поворот {best_label} (или Auto-orient / клавиша F) снизит критические нависания >60° с {overhang_60_mm2:.0f} до ~{best_oh60:.0f} мм² (контакт ~{best_bed:.0f} мм²).{paint_note}",
                f"«{obj_name}»: поворот {best_label} (або Auto-orient / клавіша F) зменшить критичні нависання >60° з {overhang_60_mm2:.0f} до ~{best_oh60:.0f} мм² (контакт ~{best_bed:.0f} мм²).{paint_note}",
                f'"{obj_name}": rotating {best_label} (or Place on Face F / Auto-Orient) cuts critical >60° overhangs from {overhang_60_mm2:.0f} to ~{best_oh60:.0f} mm² (bed contact ~{best_bed:.0f} mm²).{paint_note}',
            ),
        }

    return None


def snapshot_active_plate_meshes(object_name: str = "") -> dict[str, Any]:
    """Thread-safe snapshot of active-plate objects, metadata, and copied NumPy meshes.

    Acquires `_ORCA_HOST_LOCK` strictly while reading/copying C++ `orca.host`
    objects so callers can run heavy NumPy analysis/rendering outside the lock.
    """
    snap: dict[str, Any] = {
        "has_model": False,
        "plate_index": 0,
        "material_count": 0,
        "is_mm_painted": False,
        "is_fuzzy_skin_painted": False,
        "project_object_count": 0,
        "active_plate_filtered": False,
        "objects": [],
    }
    if orca is None or getattr(orca, "host", None) is None:
        return snap

    name_filter = str(object_name or "").strip().lower()

    with _ORCA_HOST_LOCK:
        try:
            model = orca.host.model()
            if model is None:
                return snap

            try:
                fn = getattr(model, "current_plate_index", None)
                if callable(fn):
                    snap["plate_index"] = int(fn())
                elif fn is not None:
                    snap["plate_index"] = int(fn)
            except Exception:
                pass
            try:
                fn = getattr(model, "material_count", None)
                if callable(fn):
                    snap["material_count"] = int(fn())
            except Exception:
                pass
            try:
                fn = getattr(model, "is_mm_painted", None)
                if callable(fn):
                    snap["is_mm_painted"] = bool(fn())
            except Exception:
                pass
            try:
                fn = getattr(model, "is_fuzzy_skin_painted", None)
                if callable(fn):
                    snap["is_fuzzy_skin_painted"] = bool(fn())
            except Exception:
                pass

            all_objs = list(model.objects() or [])
            snap["project_object_count"] = len(all_objs)
            if not all_objs:
                return snap

            active_pairs, was_filtered = filter_instances_for_active_plate(
                all_objs,
                snap["plate_index"],
                _read_bed_bounds(),
            )
            snap["active_plate_filtered"] = was_filtered
            if not active_pairs:
                return snap

            snap["has_model"] = True
            copied_objs: list[dict[str, Any]] = []

            for idx, (obj, instances) in enumerate(active_pairs, start=1):
                obj_name = str(getattr(obj, "name", "") or f"Object #{idx}")
                if name_filter and name_filter not in obj_name.lower():
                    continue

                inst_count = max(1, len(instances))
                inst_mats: list[Any] = []
                for inst in instances:
                    try:
                        im = inst.matrix()
                        if im is not None:
                            inst_mats.append(np.array(im, dtype=np.float64, copy=True) if np is not None else im)
                    except Exception:
                        pass
                first_inst_mat = inst_mats[0] if inst_mats else None

                size_x = size_y = size_z = 0.0
                if instances:
                    try:
                        size_x, size_y, size_z = _extract_bbox_size(instances[0].bounding_box())
                    except Exception:
                        pass
                if size_x == 0.0 and size_y == 0.0:
                    try:
                        size_x, size_y, size_z = _extract_bbox_size(obj.raw_mesh_bounding_box())
                    except Exception:
                        pass

                object_overrides = _read_config_overrides(obj)
                modifier_overrides: list[dict[str, Any]] = []
                extruder_ids_set: set[int] = set()
                triangles = 0
                mesh_errors = 0
                is_manifold = True
                has_modifiers = False
                support_painted = False
                seam_painted = False
                fallback_vol_cm3 = 0.0
                numpy_vol_items: list[dict[str, Any]] = []

                for vol in list(obj.volumes() or []):
                    is_mod_or_special = False
                    try:
                        if (
                            vol.is_modifier()
                            or vol.is_negative_volume()
                            or vol.is_support_enforcer()
                            or vol.is_support_blocker()
                        ):
                            has_modifiers = True
                            is_mod_or_special = True
                    except Exception:
                        pass

                    if is_mod_or_special:
                        mod_ov = _read_config_overrides(vol)
                        mod_ext = _read_extruder_id(vol)
                        if mod_ov or mod_ext is not None:
                            mod_entry: dict[str, Any] = {
                                "name": str(getattr(vol, "name", "") or "modifier"),
                                "type": str(getattr(vol, "type", "") or ""),
                                "overrides": mod_ov,
                            }
                            if mod_ext is not None:
                                mod_entry["extruder_id"] = mod_ext
                            modifier_overrides.append(mod_entry)

                    try:
                        if not vol.is_model_part():
                            continue
                    except Exception:
                        pass

                    ext_id = _read_extruder_id(vol)
                    if ext_id is not None:
                        extruder_ids_set.add(ext_id)

                    try:
                        mesh_errors += int(vol.mesh_errors_count() or 0)
                    except Exception:
                        pass
                    try:
                        if vol.is_fdm_support_painted():
                            support_painted = True
                        if vol.is_seam_painted():
                            seam_painted = True
                    except Exception:
                        pass

                    raw_mesh_vol_mm3 = 0.0
                    try:
                        m = vol.mesh()
                        if m is not None:
                            raw_mesh_vol_mm3 = float(m.volume() or 0.0)
                            triangles += int(m.triangle_count() or 0)
                            if not m.is_manifold():
                                is_manifold = False

                            if np is not None:
                                v_mat = None
                                try:
                                    v_mat = vol.matrix()
                                except Exception:
                                    v_mat = None
                                total_mat = _combine_matrices(v_mat, first_inst_mat)
                                numpy_vol_items.append({
                                    "vertices": np.array(m.vertices(), dtype=np.float64, copy=True),
                                    "triangles": np.array(m.triangles(), dtype=np.int32, copy=True),
                                    "matrix": total_mat,
                                    "vol_matrix": np.array(v_mat, dtype=np.float64, copy=True) if v_mat is not None else None,
                                    "raw_volume_mm3": raw_mesh_vol_mm3 if raw_mesh_vol_mm3 > 0 else None,
                                })
                            else:
                                scale_prod = 1.0
                                try:
                                    sf_fn = getattr(vol, "scaling_factor", None)
                                    sf = sf_fn() if callable(sf_fn) else sf_fn
                                    if sf is not None:
                                        if hasattr(sf, "x"):
                                            scale_prod = abs(float(sf.x) * float(sf.y) * float(sf.z))
                                        elif isinstance(sf, (list, tuple)) and len(sf) >= 3:
                                            scale_prod = abs(float(sf[0]) * float(sf[1]) * float(sf[2]))
                                except Exception:
                                    scale_prod = 1.0
                                fallback_vol_cm3 += (raw_mesh_vol_mm3 * scale_prod) / 1000.0
                    except Exception:
                        pass

                copied_objs.append({
                    "index": idx,
                    "raw_name": str(getattr(obj, "name", "") or ""),
                    "inst_count": inst_count,
                    "inst_matrices": inst_mats,
                    "bbox_size": (size_x, size_y, size_z),
                    "object_overrides": object_overrides,
                    "modifier_overrides": modifier_overrides,
                    "extruder_ids": sorted(extruder_ids_set),
                    "triangles": triangles,
                    "mesh_errors": mesh_errors,
                    "is_manifold": is_manifold,
                    "has_modifiers": has_modifiers,
                    "support_painted": support_painted,
                    "seam_painted": seam_painted,
                    "fallback_vol_cm3": fallback_vol_cm3,
                    "numpy_vol_items": numpy_vol_items,
                })

            snap["objects"] = copied_objs
        except Exception as exc:
            snap["error"] = str(exc)

    return snap


def inspect_plate_geometry(lang: str = "ru") -> dict[str, Any]:
    """
    Inspect all objects on the active OrcaSlicer build plate with full NumPy
    3D geometry analysis, overhang detection, orientation checks, per-part AMS
    extruder slots, and per-object / modifier setting overrides.
    """
    l = norm_lang(lang)
    snap = snapshot_active_plate_meshes()
    summary: dict[str, Any] = {
        "has_model": bool(snap.get("has_model")),
        "plate_index": int(snap.get("plate_index") or 0),
        "material_count": int(snap.get("material_count") or 0),
        "is_mm_painted": bool(snap.get("is_mm_painted")),
        "is_fuzzy_skin_painted": bool(snap.get("is_fuzzy_skin_painted")),
        "object_count": len(snap.get("objects") or []),
        "project_object_count": int(snap.get("project_object_count") or 0),
        "active_plate_filtered": bool(snap.get("active_plate_filtered")),
        "total_instances": 0,
        "total_volume_cm3": 0.0,
        "total_triangles": 0,
        "total_bed_contact_mm2": 0.0,
        "total_overhang_45_mm2": 0.0,
        "total_overhang_60_mm2": 0.0,
        "objects": [],
        "orientation_hints": [],
        "warnings": [],
    }
    if snap.get("error"):
        summary["error"] = snap["error"]
    if not snap.get("has_model") or not snap.get("objects"):
        return summary

    for item in snap["objects"]:
        idx = int(item["index"])
        default_obj_name = tr(l, f"Объект #{idx}", f"Об'єкт #{idx}", f"Object #{idx}")
        obj_name = item["raw_name"] or default_obj_name
        inst_count = int(item["inst_count"])
        size_x, size_y, size_z = item["bbox_size"]
        vol_cm3 = float(item["fallback_vol_cm3"])
        bed_contact_mm2 = 0.0
        overhang_45_mm2 = 0.0
        overhang_60_mm2 = 0.0
        total_surface_mm2 = 0.0

        numpy_vol_items = item["numpy_vol_items"]
        geo = analyze_object_meshes_numpy(numpy_vol_items)
        if geo:
            size_x = geo["size_x"]
            size_y = geo["size_y"]
            size_z = geo["size_z"]
            vol_cm3 = geo["volume_cm3"]
            bed_contact_mm2 = geo["bed_contact_mm2"]
            overhang_45_mm2 = geo["overhang_45_mm2"]
            overhang_60_mm2 = geo["overhang_60_mm2"]
            total_surface_mm2 = geo["total_surface_mm2"]

        orient_hint = detect_orientation_issues(
            numpy_vol_items,
            bed_contact_mm2,
            overhang_60_mm2,
            total_surface_mm2,
            obj_name=obj_name,
            support_painted=bool(item["support_painted"]),
            seam_painted=bool(item["seam_painted"]),
            lang=l,
        )
        if orient_hint is not None and len(summary["orientation_hints"]) < 10:
            summary["orientation_hints"].append(orient_hint)

        min_base = max(0.1, min(size_x, size_y))
        height_ratio = round(size_z / min_base, 2) if (size_x > 0 and size_y > 0) else 0.0
        overhang_45_pct = round(
            (overhang_45_mm2 / total_surface_mm2 * 100.0) if total_surface_mm2 > 0 else 0.0, 1
        )

        obj_info: dict[str, Any] = {
            "name": obj_name,
            "instances": inst_count,
            "size_x": round(size_x, 2),
            "size_y": round(size_y, 2),
            "size_z": round(size_z, 2),
            "volume_cm3": round(vol_cm3, 2),
            "triangles": int(item["triangles"]),
            "is_manifold": bool(item["is_manifold"]),
            "mesh_errors": int(item["mesh_errors"]),
            "bed_contact_mm2": round(bed_contact_mm2, 1),
            "total_surface_mm2": round(total_surface_mm2, 1),
            "overhang_45_mm2": round(overhang_45_mm2, 1),
            "overhang_60_mm2": round(overhang_60_mm2, 1),
            "overhang_45_pct": overhang_45_pct,
            "height_to_base_ratio": height_ratio,
            "has_modifiers": bool(item["has_modifiers"]),
            "support_painted": bool(item["support_painted"]),
            "seam_painted": bool(item["seam_painted"]),
            "extruder_ids": item["extruder_ids"],
            "object_overrides": item["object_overrides"],
            "modifier_overrides": item["modifier_overrides"],
        }
        islands = geo["near_bed_islands"] if geo else []
        if geo:
            obj_info["flat_top_mm2"] = geo["flat_top_mm2"]
            obj_info["flat_top_pct"] = geo["flat_top_pct"]
            obj_info["near_bed_islands"] = islands
        if orient_hint is not None:
            obj_info["orientation_hint"] = orient_hint
        summary["objects"].append(obj_info)

        summary["total_instances"] += inst_count
        summary["total_volume_cm3"] = round(summary["total_volume_cm3"] + vol_cm3 * inst_count, 2)
        summary["total_triangles"] += int(item["triangles"]) * inst_count
        summary["total_bed_contact_mm2"] = round(
            summary["total_bed_contact_mm2"] + bed_contact_mm2 * inst_count, 1
        )
        summary["total_overhang_45_mm2"] = round(
            summary["total_overhang_45_mm2"] + overhang_45_mm2 * inst_count, 1
        )
        summary["total_overhang_60_mm2"] = round(
            summary["total_overhang_60_mm2"] + overhang_60_mm2 * inst_count, 1
        )

        if not item["is_manifold"] or item["mesh_errors"] > 0:
            summary["warnings"].append({
                "level": "danger",
                "text": tr(
                    l,
                    f"«{obj_name}»: незамкнутая сетка (non-manifold) или ошибки геометрии ({item['mesh_errors']} шт.). Рекомендуется выполнить ремонт модели.",
                    f"«{obj_name}»: незамкнена сітка (non-manifold) або помилки геометрії ({item['mesh_errors']} шт.). Рекомендується виконати ремонт моделі.",
                    f'"{obj_name}": non-manifold mesh or geometry errors ({item["mesh_errors"]}). Mesh repair is recommended.',
                ),
            })
        if bed_contact_mm2 < 120.0 and size_z > 15.0:
            summary["warnings"].append({
                "level": "warn",
                "text": tr(
                    l,
                    f"«{obj_name}»: малая площадь контакта первого слоя со столом ({bed_contact_mm2:.0f} мм²) при высоте {size_z:.1f} мм — высокий риск отрыва, рекомендуется кайма (Brim).",
                    f"«{obj_name}»: мала площа контакту першого шару зі столом ({bed_contact_mm2:.0f} мм²) при висоті {size_z:.1f} мм — високий ризик відриву, рекомендується кайма (Brim).",
                    f'"{obj_name}": small first-layer bed contact area ({bed_contact_mm2:.0f} mm²) at height {size_z:.1f} mm — detachment risk, Brim is recommended.',
                ),
            })
        elif height_ratio >= 2.8 and size_z >= 40.0:
            summary["warnings"].append({
                "level": "warn",
                "text": tr(
                    l,
                    f"«{obj_name}»: высокая и узкая деталь (отношение высоты к базе {height_ratio}:1) — рекомендуется кайма (Brim) и снижение ускорений.",
                    f"«{obj_name}»: висока та вузька деталь (відношення висоти до бази {height_ratio}:1) — рекомендується кайма (Brim) та зниження прискорень.",
                    f'"{obj_name}": tall and narrow part (height-to-base ratio {height_ratio}:1) — Brim and reduced accelerations recommended.',
                ),
            })
        if islands:
            gap = min(i["gap_mm"] for i in islands)
            summary["warnings"].append({
                "level": "warn",
                "text": tr(
                    l,
                    f"«{obj_name}»: нижние области ({len(islands)}) не касаются стола, зазор от {gap:g} мм — они начнут печататься в воздухе.",
                    f"«{obj_name}»: нижні області ({len(islands)}) не торкаються столу, зазор від {gap:g} мм — вони почнуть друкуватися в повітрі.",
                    f'"{obj_name}": {len(islands)} lower region(s) do not touch the bed (gap from {gap:g} mm) and would start printing in mid-air.',
                ),
            })
        if overhang_60_mm2 > 25.0 or overhang_45_mm2 > 80.0:
            summary["warnings"].append({
                "level": "warn",
                "text": tr(
                    l,
                    f"«{obj_name}»: обнаружены нависания >45° ({overhang_45_mm2:.0f} мм², {overhang_45_pct}% поверхности; критических >60°: {overhang_60_mm2:.0f} мм²) — проверьте включение поддержек или ориентацию.",
                    f"«{obj_name}»: виявлено нависання >45° ({overhang_45_mm2:.0f} мм², {overhang_45_pct}% поверхні; критичних >60°: {overhang_60_mm2:.0f} мм²) — перевірте увімкнення підтримок або орієнтацію.",
                    f'"{obj_name}": overhangs >45° detected ({overhang_45_mm2:.0f} mm², {overhang_45_pct}% surface; critical >60°: {overhang_60_mm2:.0f} mm²) — check supports or part orientation.',
                ),
            })

    return summary
