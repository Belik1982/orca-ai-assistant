"""Pure-NumPy hybrid orthographic 3D mesh preview renderer (zero external deps)."""

from __future__ import annotations

import base64
import struct
import zlib
from typing import Any

from ..core.constants import norm_lang, tr
from .geometry import (
    BED_CONTACT_Z_TOL,
    FLAT_TOP_NZ,
    OVERHANG_45_NZ,
    OVERHANG_60_NZ,
    OVERHANG_Z_MARGIN,
    _combine_matrices,
    np,
    snapshot_active_plate_meshes,
)

SUPPORTED_VIEWS: tuple[str, ...] = ("top", "front", "side", "back", "bottom")
DEFAULT_VIEWS: tuple[str, ...] = ("top", "front", "bottom")

_MESH_RGB: dict[str, tuple[int, int, int]] = {
    "BED": (14, 165, 233),
    "OVERHANG >45": (239, 68, 68),
    "OVERHANG >60": (245, 158, 11),
    "FLAT TOP": (16, 185, 129),
}
_MESH_LEGEND: tuple[tuple[str, tuple[int, int, int]], ...] = (*_MESH_RGB.items(), ("WALL", (99, 132, 172)))

# 5x7 bitmap glyphs for panel labels (TOP, FRONT, ...) and the color legend
_FONT_5X7: dict[str, tuple[str, ...]] = {
    "G": ("01111", "10000", "10000", "10011", "10001", "10001", "01111"),
    "H": ("10001", "10001", "10001", "11111", "10001", "10001", "10001"),
    "L": ("10000", "10000", "10000", "10000", "10000", "10000", "11111"),
    "U": ("10001", "10001", "10001", "10001", "10001", "10001", "01110"),
    "V": ("10001", "10001", "10001", "10001", "10001", "01010", "00100"),
    "W": ("10001", "10001", "10001", "10101", "10101", "11011", "10001"),
    "0": ("01110", "10001", "10011", "10101", "11001", "10001", "01110"),
    "4": ("00010", "00110", "01010", "10010", "11111", "00010", "00010"),
    "5": ("11111", "10000", "11110", "00001", "00001", "10001", "01110"),
    "6": ("01110", "10000", "10000", "11110", "10001", "10001", "01110"),
    ">": ("10000", "01000", "00100", "00010", "00100", "01000", "10000"),
    "A": ("01110", "10001", "10001", "11111", "10001", "10001", "10001"),
    "C": ("01111", "10000", "10000", "10000", "10000", "10000", "01111"),
    "K": ("10001", "10010", "10100", "11000", "10100", "10010", "10001"),
    "T": ("11111", "00100", "00100", "00100", "00100", "00100", "00100"),
    "O": ("01110", "10001", "10001", "10001", "10001", "10001", "01110"),
    "P": ("11110", "10001", "10001", "11110", "10000", "10000", "10000"),
    "F": ("11111", "10000", "10000", "11110", "10000", "10000", "10000"),
    "R": ("11110", "10001", "10001", "11110", "10100", "10010", "10001"),
    "N": ("10001", "11001", "10101", "10011", "10001", "10001", "10001"),
    "S": ("01111", "10000", "10000", "01110", "00001", "00001", "11110"),
    "I": ("11111", "00100", "00100", "00100", "00100", "00100", "11111"),
    "D": ("11110", "10001", "10001", "10001", "10001", "10001", "11110"),
    "E": ("11111", "10000", "10000", "11110", "10000", "10000", "11111"),
    "B": ("11110", "10001", "10001", "11110", "10001", "10001", "11110"),
    "M": ("10001", "11011", "10101", "10101", "10001", "10001", "10001"),
}


def encode_rgb_png(rgb_array: Any) -> bytes:
    """Encode an `(H, W, 3)` uint8 NumPy array into a valid RGB PNG byte string."""
    h, w, _ = rgb_array.shape
    raw_rows = b"".join(b"\x00" + rgb_array[y].tobytes() for y in range(h))

    def _chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack("!I", len(data)) + tag + data + struct.pack("!I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    ihdr = struct.pack("!IIBBBBB", w, h, 8, 2, 0, 0, 0)
    idat = zlib.compress(raw_rows, level=6)
    return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", idat) + _chunk(b"IEND", b"")


def _stamp_label(
    canvas: Any,
    x0: int,
    y0: int,
    text: str,
    color: tuple[int, int, int] = (45, 55, 72),
) -> None:
    if np is None:
        return
    h, w, _ = canvas.shape
    cx = x0
    for ch in text.upper():
        glyph = _FONT_5X7.get(ch)
        if glyph is None:
            cx += 4
            continue
        for ry, row in enumerate(glyph):
            py = y0 + ry
            if py < 0 or py >= h:
                continue
            for rx, bit in enumerate(row):
                if bit == "1":
                    px = cx + rx
                    if 0 <= px < w:
                        canvas[py, px] = color
        cx += 6


def append_legend(
    canvas: Any,
    items: tuple[tuple[str, tuple[int, int, int]], ...],
    *,
    bg: tuple[int, int, int],
    fg: tuple[int, int, int],
) -> Any:
    """Return `canvas` with a color legend strip below it, wrapped to the canvas width."""
    width = canvas.shape[1]
    placed: list[tuple[int, int, str, tuple[int, int, int]]] = []
    x = y = 4
    for text, rgb in items:
        item_w = 10 + sum(6 if ch in _FONT_5X7 else 4 for ch in text)
        if x > 4 and x + item_w > width:
            x, y = 4, y + 11
        placed.append((x, y, text, rgb))
        x += item_w + 8

    strip = np.full((y + 11, width, 3), bg, dtype=np.uint8)
    for x, y, text, rgb in placed:
        strip[y : y + 7, x : x + 7] = rgb
        _stamp_label(strip, x + 10, y, text, color=fg)
    return np.concatenate([canvas, strip], axis=0)


def _render_panel(
    panel: Any,
    v0: Any,
    v1: Any,
    v2: Any,
    normals: Any,
    colors: Any,
    *,
    view_name: str,
    w_min: Any,
    w_max: Any,
    scale: float,
    panel_size: int,
) -> None:
    """Hybrid z-buffered rasterizer for a single orthographic panel."""
    # Axis mapping: (u_idx, v_idx, d_idx, flip_v, flip_u, flip_d, view_dir)
    if view_name == "top":
        u_i, v_i, d_i, flip_u, flip_v, flip_d = 0, 1, 2, False, True, False
        view_dir = np.array([0.0, 0.0, 1.0], dtype=np.float64)
    elif view_name == "front":
        u_i, v_i, d_i, flip_u, flip_v, flip_d = 0, 2, 1, False, True, True
        view_dir = np.array([0.0, -1.0, 0.0], dtype=np.float64)
    elif view_name == "side":
        u_i, v_i, d_i, flip_u, flip_v, flip_d = 1, 2, 0, False, True, False
        view_dir = np.array([1.0, 0.0, 0.0], dtype=np.float64)
    elif view_name == "back":
        u_i, v_i, d_i, flip_u, flip_v, flip_d = 0, 2, 1, True, True, False
        view_dir = np.array([0.0, 1.0, 0.0], dtype=np.float64)
    else:  # "bottom"
        u_i, v_i, d_i, flip_u, flip_v, flip_d = 0, 1, 2, False, False, True
        view_dir = np.array([0.0, 0.0, -1.0], dtype=np.float64)

    # Skip edge-on / zero-projected-area faces
    ndotv = np.abs(normals @ view_dir)
    vis = ndotv > 1e-3
    if not np.any(vis):
        return

    tv0 = v0[vis]
    tv1 = v1[vis]
    tv2 = v2[vis]
    tcol = colors[vis]

    cu = 0.5 * (w_min[u_i] + w_max[u_i])
    cv = 0.5 * (w_min[v_i] + w_max[v_i])
    half = panel_size * 0.5

    def _proj(pts: Any) -> tuple[Any, Any, Any]:
        pu = (pts[:, u_i] - cu) * (-scale if flip_u else scale) + half
        pv = (pts[:, v_i] - cv) * (-scale if flip_v else scale) + half
        pd = -pts[:, d_i] if flip_d else pts[:, d_i]
        return pu, pv, pd

    x0, y0, d0 = _proj(tv0)
    x1, y1, d1 = _proj(tv1)
    x2, y2, d2 = _proj(tv2)

    min_x = np.floor(np.minimum(np.minimum(x0, x1), x2)).astype(np.int32)
    max_x = np.ceil(np.maximum(np.maximum(x0, x1), x2)).astype(np.int32)
    min_y = np.floor(np.minimum(np.minimum(y0, y1), y2)).astype(np.int32)
    max_y = np.ceil(np.maximum(np.maximum(y0, y1), y2)).astype(np.int32)

    in_bounds = (max_x >= 0) & (min_x < panel_size) & (max_y >= 0) & (min_y < panel_size)
    if not np.any(in_bounds):
        return

    bw = max_x - min_x
    bh = max_y - min_y
    small_mask = in_bounds & (bw <= 2) & (bh <= 2)
    large_mask = in_bounds & (~small_mask)

    zbuf = np.full((panel_size, panel_size), -np.inf, dtype=np.float64)

    # 1) Fast vectorized z-buffered centroid splat for small/organic triangles
    if np.any(small_mask):
        sx = np.clip(np.round((x0[small_mask] + x1[small_mask] + x2[small_mask]) / 3.0).astype(np.int32), 0, panel_size - 1)
        sy = np.clip(np.round((y0[small_mask] + y1[small_mask] + y2[small_mask]) / 3.0).astype(np.int32), 0, panel_size - 1)
        sd = (d0[small_mask] + d1[small_mask] + d2[small_mask]) / 3.0
        sc = tcol[small_mask]

        if len(sx) > 40000:
            stride = max(1, len(sx) // 40000)
            sx, sy, sd, sc = sx[::stride], sy[::stride], sd[::stride], sc[::stride]

        # lexsort sorts ascending; last item per pixel wins -> largest depth overwrites
        pix_idx = sy * panel_size + sx
        order = np.lexsort((sd, pix_idx))
        sx_o, sy_o, sd_o, sc_o = sx[order], sy[order], sd[order], sc[order]
        zbuf[sy_o, sx_o] = sd_o
        panel[sy_o, sx_o] = sc_o

    # 2) Exact barycentric rasterization for larger triangles (low-poly CAD / flat faces)
    large_idxs = np.where(large_mask)[0]
    if len(large_idxs) > 4000:
        areas_px = (bw[large_idxs].astype(np.int64) + 1) * (bh[large_idxs].astype(np.int64) + 1)
        top_k = np.argpartition(areas_px, -4000)[-4000:]
        large_idxs = large_idxs[top_k]

    for ti in large_idxs:
        lx0, ly0, ld0 = float(x0[ti]), float(y0[ti]), float(d0[ti])
        lx1, ly1, ld1 = float(x1[ti]), float(y1[ti]), float(d1[ti])
        lx2, ly2, ld2 = float(x2[ti]), float(y2[ti]), float(d2[ti])
        denom = (lx1 - lx0) * (ly2 - ly0) - (ly1 - ly0) * (lx2 - lx0)
        if abs(denom) < 1e-6:
            continue

        xl = max(0, int(min_x[ti]))
        xh = min(panel_size - 1, int(max_x[ti]))
        yl = max(0, int(min_y[ti]))
        yh = min(panel_size - 1, int(max_y[ti]))
        if xl > xh or yl > yh:
            continue

        gx, gy = np.meshgrid(np.arange(xl, xh + 1, dtype=np.float64), np.arange(yl, yh + 1, dtype=np.float64))
        w0 = ((lx1 - gx) * (ly2 - gy) - (ly1 - gy) * (lx2 - gx)) / denom
        w1 = ((lx2 - gx) * (ly0 - gy) - (ly2 - gy) * (lx0 - gx)) / denom
        w2 = 1.0 - w0 - w1
        inside = (w0 >= -1e-4) & (w1 >= -1e-4) & (w2 >= -1e-4)
        if not np.any(inside):
            continue

        depth = w0 * ld0 + w1 * ld1 + w2 * ld2
        z_sub = zbuf[yl : yh + 1, xl : xh + 1]
        hit = inside & (depth > z_sub)
        if not np.any(hit):
            continue

        z_sub[hit] = depth[hit]
        p_sub = panel[yl : yh + 1, xl : xh + 1]
        p_sub[hit] = tcol[ti]


def render_meshes_orthographic_png(
    mesh_groups: list[list[dict[str, Any]]],
    *,
    views: tuple[str, ...] | list[str] = DEFAULT_VIEWS,
    panel_size: int = 240,
) -> dict[str, Any]:
    """Render one or more objects (each as a list of volume items) to an orthographic PNG."""
    if np is None:
        return {"ok": False, "error": "NumPy is unavailable in this environment."}

    norm_views: list[str] = []
    for v in (views or DEFAULT_VIEWS):
        vs = str(v or "").strip().lower()
        if vs in SUPPORTED_VIEWS and vs not in norm_views:
            norm_views.append(vs)
    if not norm_views:
        norm_views = list(DEFAULT_VIEWS)

    psize = max(96, min(320, int(panel_size or 240)))

    all_v0: list[Any] = []
    all_v1: list[Any] = []
    all_v2: list[Any] = []
    all_normals: list[Any] = []
    all_colors: list[Any] = []
    global_min = np.array([np.inf, np.inf, np.inf], dtype=np.float64)
    global_max = np.array([-np.inf, -np.inf, -np.inf], dtype=np.float64)

    for obj_volumes in mesh_groups:
        obj_parts: list[dict[str, Any]] = []
        obj_z_min = np.inf
        for item in obj_volumes:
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

                global_min = np.minimum(global_min, np.min(t_verts, axis=0))
                global_max = np.maximum(global_max, np.max(t_verts, axis=0))
                obj_z_min = min(obj_z_min, float(np.min(t_verts[:, 2])))

                pv0 = t_verts[tris[:, 0]]
                pv1 = t_verts[tris[:, 1]]
                pv2 = t_verts[tris[:, 2]]
                cross_vec = np.cross(pv1 - pv0, pv2 - pv0)
                if det < 0.0:
                    cross_vec = -cross_vec
                norms = np.linalg.norm(cross_vec, axis=1)
                valid = norms > 1e-7
                if not np.any(valid):
                    continue
                n_unit = cross_vec[valid] / norms[valid, None]
                pv0, pv1, pv2 = pv0[valid], pv1[valid], pv2[valid]
                tri_z_max = np.maximum(np.maximum(pv0[:, 2], pv1[:, 2]), pv2[:, 2])
                tri_z_min = np.minimum(np.minimum(pv0[:, 2], pv1[:, 2]), pv2[:, 2])
                obj_parts.append({
                    "v0": pv0,
                    "v1": pv1,
                    "v2": pv2,
                    "n": n_unit,
                    "tri_z_max": tri_z_max,
                    "tri_z_min": tri_z_min,
                })
            except Exception:
                continue

        if not obj_parts or not np.isfinite(obj_z_min):
            continue

        for part in obj_parts:
            n_unit = part["n"]
            nz = n_unit[:, 2]
            lum = np.clip(0.45 + 0.40 * np.abs(nz) + 0.25 * np.abs(n_unit[:, 0]), 0.30, 1.0)
            col = np.zeros((len(n_unit), 3), dtype=np.uint8)
            col[:, 0] = np.clip(75.0 * lum + 35.0, 0, 255).astype(np.uint8)
            col[:, 1] = np.clip(102.0 * lum + 45.0, 0, 255).astype(np.uint8)
            col[:, 2] = np.clip(138.0 * lum + 55.0, 0, 255).astype(np.uint8)

            flat_top = nz > FLAT_TOP_NZ
            above_first = part["tri_z_min"] > (obj_z_min + OVERHANG_Z_MARGIN)
            ov45 = above_first & (nz < OVERHANG_45_NZ)
            ov60 = above_first & (nz < OVERHANG_60_NZ)
            bed_contact = (part["tri_z_max"] <= (obj_z_min + BED_CONTACT_Z_TOL)) & (nz < -0.5)

            col[flat_top] = _MESH_RGB["FLAT TOP"]
            col[ov45] = _MESH_RGB["OVERHANG >45"]
            col[ov60] = _MESH_RGB["OVERHANG >60"]
            col[bed_contact] = _MESH_RGB["BED"]

            all_v0.append(part["v0"])
            all_v1.append(part["v1"])
            all_v2.append(part["v2"])
            all_normals.append(n_unit)
            all_colors.append(col)

    if not all_v0 or not np.all(np.isfinite(global_min)):
        return {"ok": False, "error": "No valid mesh triangles available to render."}

    V0 = np.concatenate(all_v0, axis=0)
    V1 = np.concatenate(all_v1, axis=0)
    V2 = np.concatenate(all_v2, axis=0)
    N = np.concatenate(all_normals, axis=0)
    C = np.concatenate(all_colors, axis=0)

    span = np.maximum(global_max - global_min, 1.0)
    max_dim = float(np.max(span))
    pad = 12.0
    usable = max(16.0, float(psize) - 2.0 * pad)
    scale = usable / max_dim

    divider_w = 2
    total_w = len(norm_views) * psize + max(0, len(norm_views) - 1) * divider_w
    canvas = np.full((psize, total_w, 3), 248, dtype=np.uint8)

    for idx, vname in enumerate(norm_views):
        x_start = idx * (psize + divider_w)
        panel = canvas[:, x_start : x_start + psize]
        _render_panel(
            panel,
            V0,
            V1,
            V2,
            N,
            C,
            view_name=vname,
            w_min=global_min,
            w_max=global_max,
            scale=scale,
            panel_size=psize,
        )
        _stamp_label(panel, 6, 6, vname)
        if idx < len(norm_views) - 1:
            canvas[:, x_start + psize : x_start + psize + divider_w] = 203

    canvas = append_legend(canvas, _MESH_LEGEND, bg=(248, 248, 248), fg=(45, 55, 72))
    png_bytes = encode_rgb_png(canvas)
    png_b64 = base64.b64encode(png_bytes).decode("ascii")
    return {
        "ok": True,
        "png_b64": png_b64,
        "width": total_w,
        "height": int(canvas.shape[0]),
        "views": norm_views,
        "triangle_count": int(len(V0)),
        "legend": {
            "cyan": "1st-layer bed contact",
            "red": "Overhang >45 deg",
            "amber": "Critical overhang >60 deg",
            "green": "Flat top",
            "blue_grey": "Regular walls/surfaces",
        },
    }


def capture_and_render_plate_preview(
    *,
    object_name: str = "",
    views: tuple[str, ...] | list[str] = DEFAULT_VIEWS,
    panel_size: int = 240,
    lang: str = "ru",
) -> dict[str, Any]:
    """Thread-safely snapshot active-plate meshes and render an orthographic PNG preview."""
    l = norm_lang(lang)
    if np is None:
        return {
            "ok": False,
            "error": tr(
                l,
                "NumPy недоступен в текущей среде OrcaSlicer.",
                "NumPy недоступний у поточному середовищі OrcaSlicer.",
                "NumPy is unavailable in this OrcaSlicer runtime.",
            ),
        }

    snap = snapshot_active_plate_meshes(object_name=object_name)
    objs = snap.get("objects") or []
    if not snap.get("has_model") or not objs:
        return {
            "ok": False,
            "error": tr(
                l,
                "На активном столе не найдено подходящих 3D-объектов для рендера.",
                "На активному столі не знайдено відповідних 3D-об'єктів для рендеру.",
                "No matching 3D objects found on the active build plate to render.",
            ),
        }

    mesh_groups: list[list[dict[str, Any]]] = []
    object_names: list[str] = []
    for item in objs:
        obj_label = item["raw_name"] or f"Object #{item['index']}"
        object_names.append(obj_label)
        base_vols = item.get("numpy_vol_items") or []
        inst_mats = item.get("inst_matrices") or [None]
        for im in inst_mats:
            group: list[dict[str, Any]] = []
            for v in base_vols:
                mat = _combine_matrices(v.get("vol_matrix"), im) if im is not None else v.get("matrix")
                group.append({
                    "vertices": v["vertices"],
                    "triangles": v["triangles"],
                    "matrix": mat,
                })
            if group:
                mesh_groups.append(group)

    rendered = render_meshes_orthographic_png(mesh_groups, views=views, panel_size=panel_size)
    if not rendered.get("ok"):
        return rendered

    rendered["plate_index"] = int(snap.get("plate_index") or 0)
    rendered["rendered_objects"] = object_names
    return rendered
