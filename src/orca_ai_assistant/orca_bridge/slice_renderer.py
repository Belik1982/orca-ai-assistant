"""Pure-NumPy Z-buffered orthographic renderer for sliced G-code & supports."""

from __future__ import annotations

import base64
import threading
import time
from pathlib import Path
from typing import Any

from ..core.constants import norm_lang, tr
from .gcode_analyzer import summarize_gcode_file
from .geometry import np
from .mesh_renderer import SUPPORTED_VIEWS, _stamp_label, append_legend, encode_rgb_png

_FILE_PARSE_CACHE_LOCK = threading.Lock()
_FILE_PARSE_CACHE: dict[str, Any] = {
    "key": None,
    "filename": "",
    "render_data": None,
}

DEFAULT_SLICE_VIEWS: tuple[str, ...] = ("front", "side", "back", "bottom")

_BASE_FEATURE_RGB: dict[int, tuple[int, int, int]] = {
    1: (230, 126, 34),   # Outer wall / Top / Bottom / Ironing (orange)
    2: (34, 197, 94),    # Support / Tree support (bright green)
    3: (21, 128, 61),    # Support interface (dark green)
    4: (37, 99, 235),    # Overhang wall / Bridge (vivid blue)
    5: (2, 132, 199),    # Brim / Skirt / Prime tower (cyan-teal)
}

_SLICE_LEGEND: tuple[tuple[str, tuple[int, int, int]], ...] = (
    ("WALL", _BASE_FEATURE_RGB[1]),
    ("SUPPORT", _BASE_FEATURE_RGB[2]),
    ("INTERFACE", _BASE_FEATURE_RGB[3]),
    ("OVERHANG", _BASE_FEATURE_RGB[4]),
    ("BRIM", _BASE_FEATURE_RGB[5]),
)

_FEATURE_KEY_NAMES: dict[int, str] = {
    1: "outer_wall",
    2: "support",
    3: "support_interface",
    4: "overhang_bridge",
    5: "brim_skirt_tower",
}


def _view_projection_params(view_name: str) -> tuple[int, int, int, bool, bool, bool]:
    """Match mesh_renderer._render_panel axis mapping cleanly for all 5 views."""
    if view_name == "top":
        return 0, 1, 2, False, True, False
    if view_name == "front":
        return 0, 2, 1, False, True, True
    if view_name == "side":
        return 1, 2, 0, False, True, False
    if view_name == "back":
        return 0, 2, 1, True, True, False
    return 0, 1, 2, False, False, True  # bottom


def render_slice_preview(
    render_data: dict[str, Any] | None,
    *,
    plate_index: int = 0,
    views: tuple[str, ...] | list[str] = DEFAULT_SLICE_VIEWS,
    panel_size: int = 240,
    include_seams: bool = True,
    lang: str = "ru",
) -> dict[str, Any]:
    """Render exterior G-code segments (walls, supports, overhangs, brim, seams) to PNG."""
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

    plates = (render_data or {}).get("plates") if isinstance(render_data, dict) else None
    if not isinstance(plates, list) or not plates:
        return {
            "ok": False,
            "error": tr(
                l,
                "Нет данных нарезки для рендера. Сначала нарежьте модель в OrcaSlicer.",
                "Немає даних нарізання для рендеру. Спочатку наріжте модель в OrcaSlicer.",
                "No sliced G-code toolpath data available yet. Slice a plate in OrcaSlicer first.",
            ),
        }

    p_idx = int(plate_index or 0)
    if p_idx < 0 or p_idx >= len(plates):
        return {
            "ok": False,
            "error": tr(
                l,
                f"Стол {p_idx} не найден в нарезке (доступно столов: {len(plates)}).",
                f"Стіл {p_idx} не знайдено у нарізанні (доступно столів: {len(plates)}).",
                f"Plate index {p_idx} out of range (available plates: {len(plates)}).",
            ),
        }

    plate = plates[p_idx]
    raw_segs = plate.get("segments")
    raw_seams = plate.get("seams")
    if raw_segs is None or len(raw_segs) == 0:
        return {
            "ok": False,
            "error": tr(
                l,
                "В выбранном G-code не найдено видимых линий экструзии.",
                "У вибраному G-code не знайдено видимих ліній екструзії.",
                "No visible extrusion segments found in the sliced G-code.",
            ),
        }

    norm_views: list[str] = []
    for v in (views or DEFAULT_SLICE_VIEWS):
        vs = str(v or "").strip().lower()
        if vs in SUPPORTED_VIEWS and vs not in norm_views:
            norm_views.append(vs)
    if not norm_views:
        norm_views = list(DEFAULT_SLICE_VIEWS)

    psize = max(96, min(320, int(panel_size or 240)))

    seg_arr = np.asarray(raw_segs, dtype=np.float32)
    p0 = seg_arr[:, 0:3]
    p1 = seg_arr[:, 3:6]
    fc = seg_arr[:, 6].astype(np.int32)

    bmin = np.asarray(plate.get("bbox_min") or [0.0, 0.0, 0.0], dtype=np.float64)
    bmax = np.asarray(plate.get("bbox_max") or [1.0, 1.0, 1.0], dtype=np.float64)
    span = np.maximum(bmax - bmin, 1.0)
    max_dim = float(np.max(span))
    pad = 12.0
    usable = max(16.0, float(psize) - 2.0 * pad)
    scale = usable / max_dim
    half = psize * 0.5

    seam_arr = (
        np.asarray(raw_seams, dtype=np.float32)
        if (include_seams and raw_seams is not None and len(raw_seams) > 0)
        else None
    )

    base_rgb = np.zeros((len(fc), 3), dtype=np.float32)
    for code, rgb in _BASE_FEATURE_RGB.items():
        mask = fc == code
        if np.any(mask):
            base_rgb[mask] = rgb

    divider_w = 2
    total_w = len(norm_views) * psize + max(0, len(norm_views) - 1) * divider_w
    canvas = np.full((psize, total_w, 3), 24, dtype=np.uint8)
    canvas[:, :, 1] = 28
    canvas[:, :, 2] = 34

    for v_idx, vname in enumerate(norm_views):
        if v_idx > 0:
            time.sleep(0)
        u_i, v_i, d_i, flip_u, flip_v, flip_d = _view_projection_params(vname)
        cu = 0.5 * (bmin[u_i] + bmax[u_i])
        cv = 0.5 * (bmin[v_i] + bmax[v_i])

        su_sign = -scale if flip_u else scale
        sv_sign = -scale if flip_v else scale
        sd_sign = -1.0 if flip_d else 1.0

        u0 = (p0[:, u_i].astype(np.float32) - np.float32(cu)) * np.float32(su_sign) + np.float32(half)
        v0 = (p0[:, v_i].astype(np.float32) - np.float32(cv)) * np.float32(sv_sign) + np.float32(half)
        d0 = p0[:, d_i].astype(np.float32) * np.float32(sd_sign)

        u1 = (p1[:, u_i].astype(np.float32) - np.float32(cu)) * np.float32(su_sign) + np.float32(half)
        v1 = (p1[:, v_i].astype(np.float32) - np.float32(cv)) * np.float32(sv_sign) + np.float32(half)
        d1 = p1[:, d_i].astype(np.float32) * np.float32(sd_sign)

        px_len = np.hypot(u1 - u0, v1 - v0)
        steps = np.clip(np.ceil(px_len / 1.2).astype(np.int32), 1, 12)

        # Vectorized segment expansion
        total_pts = int(np.sum(steps))
        rep_idx = np.repeat(np.arange(len(steps), dtype=np.int32), steps)
        cum_steps = np.cumsum(steps)
        seg_starts = cum_steps - steps
        local_idx = np.arange(total_pts, dtype=np.int32) - np.repeat(seg_starts, steps)
        denom = np.maximum(steps[rep_idx] - 1, 1).astype(np.float32)
        t = local_idx.astype(np.float32) / denom

        pu = u0[rep_idx] + (u1[rep_idx] - u0[rep_idx]) * t
        pv = v0[rep_idx] + (v1[rep_idx] - v0[rep_idx]) * t
        pd = d0[rep_idx] + (d1[rep_idx] - d0[rep_idx]) * t

        # Subtle depth bias so overhang contours stay crisp over inner layers
        rep_fc = fc[rep_idx]
        pd = np.where(rep_fc == 4, pd + np.float32(0.25), pd)

        d_min = float(np.min(pd))
        d_max = float(np.max(pd))
        d_span = max(d_max - d_min, 1e-3)
        shade = (0.65 + 0.40 * ((pd - d_min) / d_span)).astype(np.float32)
        pcol = np.clip(base_rgb[rep_idx] * shade[:, None], 0.0, 255.0).astype(np.uint8)

        ix = np.round(pu).astype(np.int32)
        iy = np.round(pv).astype(np.int32)

        if seam_arr is not None and len(seam_arr) > 0:
            s_u = np.round(
                (seam_arr[:, u_i] - np.float32(cu)) * np.float32(su_sign) + np.float32(half)
            ).astype(np.int32)
            s_v = np.round(
                (seam_arr[:, v_i] - np.float32(cv)) * np.float32(sv_sign) + np.float32(half)
            ).astype(np.int32)
            s_d = seam_arr[:, d_i] * np.float32(sd_sign) + np.float32(0.35)
            s_c = np.full((len(seam_arr), 3), 255, dtype=np.uint8)
            ix = np.concatenate([ix, s_u])
            iy = np.concatenate([iy, s_v])
            pd = np.concatenate([pd, s_d])
            pcol = np.concatenate([pcol, s_c])

        valid = (ix >= 0) & (ix < psize) & (iy >= 0) & (iy < psize)
        x_start = v_idx * (psize + divider_w)
        panel = canvas[:, x_start : x_start + psize]

        if np.any(valid):
            vx, vy, vd, vc = ix[valid], iy[valid], pd[valid], pcol[valid]
            pix_idx = vy.astype(np.int64) * psize + vx.astype(np.int64)
            order = np.lexsort((vd, pix_idx))
            pix_sorted = pix_idx[order]
            keep = np.empty(len(order), dtype=bool)
            keep[-1] = True
            if len(order) > 1:
                keep[:-1] = pix_sorted[:-1] != pix_sorted[1:]
            winners = order[keep]
            panel[vy[winners], vx[winners]] = vc[winners]

        _stamp_label(panel, 6, 6, vname, color=(226, 232, 240))
        if v_idx < len(norm_views) - 1:
            canvas[:, x_start + psize : x_start + psize + divider_w] = 58

    legend = (*_SLICE_LEGEND, ("SEAM", (255, 255, 255))) if include_seams else _SLICE_LEGEND
    canvas = append_legend(canvas, legend, bg=(24, 28, 34), fg=(226, 232, 240))
    png_bytes = encode_rgb_png(canvas)
    png_b64 = base64.b64encode(png_bytes).decode("ascii")
    raw_counts = plate.get("feature_counts") or {}
    named_counts = {_FEATURE_KEY_NAMES[k]: int(raw_counts.get(k, 0)) for k in sorted(_FEATURE_KEY_NAMES)}

    return {
        "ok": True,
        "png_b64": png_b64,
        "width": total_w,
        "height": int(canvas.shape[0]),
        "views": norm_views,
        "plate_index": p_idx,
        "plate_count": len(plates),
        "segment_count": int(len(seg_arr)),
        "seam_count": int(len(raw_seams)) if (include_seams and raw_seams is not None) else 0,
        "feature_counts": named_counts,
        "legend": {
            "orange": "Outer wall / top / bottom",
            "green": "Supports (tree / normal)",
            "dark_green": "Support interface",
            "blue": "Overhang wall / bridge",
            "cyan": "Brim / skirt / prime tower",
            "white": "Seam points",
        },
    }


def render_slice_preview_from_file(
    gcode_path: str | Path,
    *,
    plate_index: int = 0,
    views: tuple[str, ...] | list[str] = DEFAULT_SLICE_VIEWS,
    panel_size: int = 240,
    include_seams: bool = True,
    lang: str = "ru",
) -> dict[str, Any]:
    """Stream-parse a `.gcode` / `.gcode.3mf` file and render its exterior slice preview PNG."""
    l = norm_lang(lang)
    p = Path(gcode_path)
    cache_key: tuple[str, int, int] | None = None
    rdata = None
    filename = p.name
    try:
        if p.is_file():
            st = p.stat()
            cache_key = (str(p.resolve()), int(st.st_mtime_ns), int(st.st_size))
    except OSError:
        cache_key = None

    if cache_key is not None:
        with _FILE_PARSE_CACHE_LOCK:
            if _FILE_PARSE_CACHE["key"] == cache_key and _FILE_PARSE_CACHE["render_data"] is not None:
                rdata = _FILE_PARSE_CACHE["render_data"]
                filename = str(_FILE_PARSE_CACHE["filename"] or p.name)

    if rdata is None:
        summary = summarize_gcode_file(p, include_render_data=True)
        if not summary.get("ok"):
            return {
                "ok": False,
                "error": str(summary.get("error") or tr(l, "Ошибка чтения G-code.", "Помилка читання G-code.", "Failed to read G-code.")),
            }
        rdata = summary.pop("_render_data", None)
        filename = str(summary.get("filename") or p.name)
        if cache_key is not None and rdata is not None:
            with _FILE_PARSE_CACHE_LOCK:
                _FILE_PARSE_CACHE["key"] = cache_key
                _FILE_PARSE_CACHE["filename"] = filename
                _FILE_PARSE_CACHE["render_data"] = rdata

    rendered = render_slice_preview(
        rdata,
        plate_index=plate_index,
        views=views,
        panel_size=panel_size,
        include_seams=include_seams,
        lang=l,
    )
    if rendered.get("ok"):
        rendered["gcode_filename"] = filename
        rendered["gcode_age_sec"] = 0.0
    return rendered
