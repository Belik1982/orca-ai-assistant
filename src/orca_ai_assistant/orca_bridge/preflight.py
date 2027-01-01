from __future__ import annotations

import math
import re
from typing import Any

from ..core.constants import norm_lang, tr
from .enums import FLAT_SETTING_INFO, bed_temp_key
from .gcode_codec import lint_custom_gcode

# Material family -> (max nozzle, suggested nozzle, max bed, suggested bed), deg C
_FAMILY_TEMPS: dict[str, tuple[float, float, float, float]] = {
    "PLA": (245.0, 210.0, 70.0, 60.0),
    "PETG": (280.0, 240.0, 100.0, 75.0),
    "ABS": (290.0, 260.0, 120.0, 100.0),
    "ASA": (290.0, 260.0, 120.0, 100.0),
    "TPU": (260.0, 225.0, 80.0, 45.0),
    "PA": (330.0, 280.0, 120.0, 100.0),
    "PC": (330.0, 280.0, 130.0, 110.0),
}
_ABRASIVE_RE = re.compile(
    r"(?:(?<![A-Z])(?:CF|GF)\d*(?![A-Z])"
    r"|(?:PA|PETG|PLA|ABS|ASA|PC|PET)(?:HT)?(?:CF|GF)\d*(?![A-Z])"
    r"|CARBON[\s_-]*FIBER|GLASS[\s_-]*FIBER)"
)
_SOFT_NOZZLES = frozenset({"brass", "stainless_steel"})
_MIN_SHELL_MM = 0.5
_ORGANIC_FLAT_TOP_PCT = 20.0


def _to_float(val: Any, default: float = 0.0) -> float:
    if val is None:
        return default
    if isinstance(val, (list, tuple)):
        if not val:
            return default
        val = val[0]
    s = str(val).strip()
    if not s:
        return default
    if "," in s or ";" in s:
        for part in s.replace(";", ",").split(","):
            tok = part.strip().strip('"').strip("'")
            if tok and tok.lower() != "nil":
                s = tok
                break
        else:
            return default
    else:
        s = s.strip('"').strip("'")
    if s.endswith("%"):
        s = s[:-1].strip()
    if not s or s.lower() == "nil":
        return default
    try:
        return float(s)
    except ValueError:
        return default


def _to_int(val: Any, default: int = 0) -> int:
    return int(round(_to_float(val, float(default))))


def _parse_line_width_mm(val: Any, nozzle_mm: float) -> float:
    s = str(val or "").strip()
    if not s:
        return nozzle_mm * 1.05
    if s.endswith("%"):
        pct = _to_float(s[:-1], 0.0)
        return (nozzle_mm * pct / 100.0) if pct > 0 else (nozzle_mm * 1.05)
    mm = _to_float(s, 0.0)
    return mm if mm > 0 else (nozzle_mm * 1.05)


def _material_family(raw_type: str) -> str:
    t = str(raw_type or "").strip().upper()
    if not t:
        return ""
    if "PETG" in t or "PCTG" in t:
        return "PETG"
    if "PLA" in t:
        return "PLA"
    if "ASA" in t:
        return "ASA"
    if "ABS" in t:
        return "ABS"
    if "TPU" in t or "TPE" in t:
        return "TPU"
    if "PA" in t or "NYLON" in t:
        return "PA"
    if "PC" in t:
        return "PC"
    return t


def _fix_item(key: str, value: str, lang: str, category: str = "", slot: int | None = None) -> dict[str, Any]:
    info = FLAT_SETTING_INFO.get(key, {})
    cat = category or info.get("category", "process")
    label = info.get(lang) or info.get("en") or key
    item: dict[str, Any] = {
        "category": cat,
        "key": key,
        "label": label,
        "value": str(value),
    }
    if cat == "filament":
        item["slot"] = max(1, int(slot or 1))
    return item


def run_preflight_checks(
    plate: dict[str, Any] | None,
    presets: dict[str, Any] | None,
    last_slice: dict[str, Any] | None = None,
    lang: str = "ru",
) -> dict[str, Any]:
    """
    Deterministic zero-token FDM pre-flight engine (<50 ms).

    Evaluates 3D geometry, process/printer settings, ALL AMS filament slots,
    custom Start/End G-code safety, and last-slice waste metrics.
    """
    l = norm_lang(lang)
    plate_d = plate if isinstance(plate, dict) else {}
    presets_d = presets if isinstance(presets, dict) else {}
    fv = presets_d.get("flat_values") if isinstance(presets_d.get("flat_values"), dict) else {}
    slots = presets_d.get("filament_slots") if isinstance(presets_d.get("filament_slots"), list) else []
    objects = plate_d.get("objects") if isinstance(plate_d.get("objects"), list) else []
    custom_gcode = presets_d.get("custom_gcode") if isinstance(presets_d.get("custom_gcode"), dict) else {}

    # Synthesize slot 1 if filament_slots wasn't populated
    if not slots and fv:
        slots = [{
            "slot": 1,
            "name": (presets_d.get("filament_presets") or ["Slot 1"])[0],
            "type": fv.get("filament_type", ""),
            "nozzle_temp": fv.get("nozzle_temperature", ""),
            "bed_temp": (
                fv.get("textured_plate_temp")
                or fv.get("hot_plate_temp")
                or fv.get("eng_plate_temp")
                or fv.get("cool_plate_temp")
                or ""
            ),
            "max_volumetric_speed": fv.get("filament_max_volumetric_speed", ""),
            "fan_max": fv.get("fan_max_speed", ""),
            "close_fan_first_layers": fv.get("close_fan_the_first_x_layers", ""),
        }]

    enable_support = str(fv.get("enable_support") or "0").strip()

    def supports_enabled(obj: dict[str, Any]) -> bool:
        overrides = obj.get("object_overrides") or {}
        return str(overrides.get("enable_support", enable_support)).strip() == "1"

    used_slot_nums: set[int] = set()
    modifier_slot_nums: set[int] = set()
    support_slot_nums: set[int] = set()
    for o in objects:
        if not isinstance(o, dict):
            continue
        for eid in (o.get("extruder_ids") or []):
            iv = _to_int(eid, 0)
            if iv > 0:
                used_slot_nums.add(iv)
        obj_ov = o.get("object_overrides")
        if isinstance(obj_ov, dict) and obj_ov.get("extruder") is not None:
            iv = _to_int(obj_ov.get("extruder"), 0)
            if iv > 0:
                used_slot_nums.add(iv)
        for mod in o.get("modifier_overrides") or []:
            if not isinstance(mod, dict):
                continue
            # Negative volumes and support enforcers/blockers do not print their own filament
            if re.search(r"negative|support", str(mod.get("type") or ""), re.IGNORECASE):
                continue
            ov = _to_int((mod.get("overrides") or {}).get("extruder"), 0)
            eid = ov if ov > 0 else _to_int(mod.get("extruder_id"), 0)
            if eid > 0:
                modifier_slot_nums.add(eid)
        if supports_enabled(o):
            for skey in ("support_filament", "support_interface_filament"):
                sid = _to_int((o.get("object_overrides") or {}).get(skey) or presets_d.get(skey), 0)
                if sid > 0:
                    support_slot_nums.add(sid)

    model_and_mod_slots = used_slot_nums | modifier_slot_nums
    support_only_slot_nums = support_slot_nums - model_and_mod_slots

    # Without known object slots every loaded slot stays active, so there is nothing to add
    if used_slot_nums:
        used_slot_nums |= modifier_slot_nums | support_slot_nums

    if used_slot_nums and not bool(plate_d.get("is_mm_painted", False)):
        matched_slots = [s for s in slots if _to_int(s.get("slot"), 1) in used_slot_nums]
        active_slots = matched_slots if matched_slots else slots
    else:
        active_slots = slots

    checks: list[dict[str, Any]] = []
    penalty = 0

    def add_check(
        rule_id: str,
        level: str,
        category: str,
        title: str,
        detail: str,
        points: int,
        fix: list[dict[str, Any]] | None = None,
        ask_prompt: str = "",
    ) -> None:
        nonlocal penalty
        penalty += points
        checks.append({
            "id": rule_id,
            "level": level,
            "category": category,
            "title": title,
            "detail": detail,
            "fix": fix or [],
            "ask_prompt": ask_prompt or detail,
        })

    # --- 1. Non-manifold / mesh errors ---
    bad_meshes = [
        o for o in objects
        if not o.get("is_manifold", True) or _to_int(o.get("mesh_errors", 0)) > 0
    ]
    if bad_meshes:
        names = ", ".join(str(o.get("name") or "object") for o in bad_meshes[:3])
        err_total = sum(_to_int(o.get("mesh_errors", 0)) for o in bad_meshes)
        add_check(
            "non_manifold_mesh",
            "danger",
            "geometry",
            tr(l, "Ошибки 3D-сетки (Non-Manifold)", "Помилки 3D-сітки (Non-Manifold)", "Non-Manifold / Mesh Errors"),
            tr(
                l,
                f"Объекты ({names}) содержат незамкнутую геометрию или ошибки сетки ({err_total}). Выполните «Исправить модель» в OrcaSlicer перед печатью.",
                f"Об'єкти ({names}) містять незамкнену геометрію або помилки сітки ({err_total}). Виконайте «Виправити модель» в OrcaSlicer перед друком.",
                f"Objects ({names}) have non-manifold geometry or mesh errors ({err_total}). Repair the model in OrcaSlicer before slicing.",
            ),
            25,
            ask_prompt=tr(
                l,
                f"На столе обнаружены ошибки сетки (non-manifold) у {names}. Как безопасно исправить это и на что обратить внимание?",
                f"На столі виявлено помилки сітки (non-manifold) у {names}. Як безпечно виправити це та на що звернути увагу?",
                f"Non-manifold mesh errors were detected on {names}. How should I repair this safely and what slicing artifacts could occur?",
            ),
        )

    # --- 2. Small first-layer bed contact without Brim ---
    brim_type = str(fv.get("brim_type") or "no_brim").strip().lower()
    has_outer_brim = brim_type in ("outer_only", "outer_and_inner", "auto_brim", "brim_ears", "painted")
    small_base_objs = [
        o for o in objects
        if _to_float(o.get("bed_contact_mm2", 9999.0), 9999.0) < 120.0
        and _to_float(o.get("size_z", 0.0)) > 15.0
    ]
    if small_base_objs and not has_outer_brim:
        o0 = small_base_objs[0]
        add_check(
            "small_bed_contact_no_brim",
            "warn",
            "adhesion",
            tr(l, "Малая площадь контакта со столом без Brim", "Мала площа контакту зі столом без Brim", "Small Bed Contact Without Brim"),
            tr(
                l,
                f"«{o0.get('name')}»: контакт 1-го слоя всего {_to_float(o0.get('bed_contact_mm2')):.0f} мм² при высоте {_to_float(o0.get('size_z')):.1f} мм, а кайма выключена ({brim_type}). Риск отрыва детали!",
                f"«{o0.get('name')}»: контакт 1-го шару лише {_to_float(o0.get('bed_contact_mm2')):.0f} мм² при висоті {_to_float(o0.get('size_z')):.1f} мм, а кайма вимкнена ({brim_type}). Ризик відриву деталі!",
                f'"{o0.get("name")}": first-layer contact is only {_to_float(o0.get("bed_contact_mm2")):.0f} mm² at height {_to_float(o0.get("size_z")):.1f} mm with brim disabled ({brim_type}). High detachment risk!',
            ),
            12,
            fix=[
                _fix_item("brim_type", "outer_only", l),
                _fix_item("brim_width", "5", l),
            ],
        )
    elif brim_type == "auto_brim":
        tiny_base_objs = [
            o for o in objects
            if _to_float(o.get("bed_contact_mm2", 9999.0), 9999.0) < 30.0
            and _to_float(o.get("size_z", 0.0)) > 10.0
        ]
        if tiny_base_objs:
            o0 = min(tiny_base_objs, key=lambda o: _to_float(o.get("bed_contact_mm2", 9999.0), 9999.0))
            add_check(
                "tiny_bed_contact_auto_brim",
                "warn",
                "adhesion",
                tr(
                    l,
                    "Крошечный контакт со столом при Auto Brim",
                    "Крихітний контакт зі столом при Auto Brim",
                    "Tiny Bed Contact With Auto Brim",
                ),
                tr(
                    l,
                    f"«{o0.get('name')}»: контакт 1-го слоя всего {_to_float(o0.get('bed_contact_mm2')):.1f} мм² при высоте {_to_float(o0.get('size_z')):.1f} мм. Режим auto_brim часто пропускает невысокие детали — надёжнее включить outer_only.",
                    f"«{o0.get('name')}»: контакт 1-го шару лише {_to_float(o0.get('bed_contact_mm2')):.1f} мм² при висоті {_to_float(o0.get('size_z')):.1f} мм. Режим auto_brim часто пропускає невисокі деталі — надійніше увімкнути outer_only.",
                    f'"{o0.get("name")}": first-layer contact is only {_to_float(o0.get("bed_contact_mm2")):.1f} mm² at height {_to_float(o0.get("size_z")):.1f} mm. auto_brim often skips shorter parts — switch to outer_only.',
                ),
                10,
                fix=[
                    _fix_item("brim_type", "outer_only", l),
                    _fix_item("brim_width", "5", l),
                ],
            )

    elif has_outer_brim:
        # A brim helps, but a near-point contact can still break off
        point_base_objs = [o for o in small_base_objs if _to_float(o.get("bed_contact_mm2")) < 10.0]
        if point_base_objs:
            o0 = min(point_base_objs, key=lambda o: _to_float(o.get("bed_contact_mm2")))
            add_check(
                "tiny_bed_contact_with_brim",
                "warn",
                "adhesion",
                tr(l, "Почти точечный контакт со столом", "Майже точковий контакт зі столом", "Near-Point Bed Contact"),
                tr(
                    l,
                    f"«{o0.get('name')}»: контакт всего {_to_float(o0.get('bed_contact_mm2')):.1f} мм² при высоте {_to_float(o0.get('size_z')):.1f} мм. Одной каймы может не хватить: срежьте низ, добавьте поддержки или смените ориентацию.",
                    f"«{o0.get('name')}»: контакт лише {_to_float(o0.get('bed_contact_mm2')):.1f} мм² при висоті {_to_float(o0.get('size_z')):.1f} мм. Самої кайми може не вистачити: зріжте низ, додайте підтримки або змініть орієнтацію.",
                    f'"{o0.get("name")}": bed contact is only {_to_float(o0.get("bed_contact_mm2")):.1f} mm² at height {_to_float(o0.get("size_z")):.1f} mm. A brim alone may not hold it: cut the base flat, add supports, or reorient.',
                ),
                4,
            )

    # --- 2b. Lower regions hanging just above the bed ---
    hanging_objs = [o for o in objects if o.get("near_bed_islands")]
    if hanging_objs:
        o0 = hanging_objs[0]
        islands = o0["near_bed_islands"]
        gap = min(_to_float(i.get("gap_mm")) for i in islands)
        unsupported = not all(supports_enabled(o) or o.get("support_painted") for o in hanging_objs)
        add_check(
            "near_bed_islands",
            "warn",
            "geometry",
            tr(l, "Нижние части не касаются стола", "Нижні частини не торкаються столу", "Lower Regions Do Not Touch the Bed"),
            tr(
                l,
                f"«{o0.get('name')}»: областей, висящих над столом: {len(islands)}, зазор от {gap:g} мм. Без опоры они начнут печататься в воздухе. Поверните деталь, срежьте низ или проверьте поддержки под ними.",
                f"«{o0.get('name')}»: областей, що висять над столом: {len(islands)}, зазор від {gap:g} мм. Без опори вони почнуть друкуватися в повітрі. Поверніть деталь, зріжте низ або перевірте підтримки під ними.",
                f'"{o0.get("name")}": {len(islands)} region(s) hang above the bed, gap from {gap:g} mm. Unsupported, they start printing in mid-air. Reorient the part, cut the base flat, or check the supports under them.',
            ),
            12 if unsupported else 5,
            fix=[_fix_item("enable_support", "1", l)] if unsupported and enable_support != "1" else None,
        )

    # --- 3. Tall / narrow part stability (H/B >= 2.8 & Z >= 40) ---
    infill_pattern = str(fv.get("sparse_infill_pattern") or "").strip().lower()
    tall_objs = [
        o for o in objects
        if _to_float(o.get("height_to_base_ratio", 0.0)) >= 2.8
        and _to_float(o.get("size_z", 0.0)) >= 40.0
    ]
    tall_triggered = False
    if tall_objs and (not has_outer_brim or infill_pattern == "grid"):
        tall_triggered = True
        o0 = tall_objs[0]
        fixes = []
        if not has_outer_brim:
            fixes.append(_fix_item("brim_type", "outer_only", l))
            fixes.append(_fix_item("brim_width", "6", l))
        if infill_pattern == "grid":
            fixes.append(_fix_item("sparse_infill_pattern", "gyroid", l))
        add_check(
            "tall_narrow_stability",
            "warn",
            "adhesion",
            tr(l, "Высокая узкая деталь — риск опрокидывания", "Висока вузька деталь — ризик перекидання", "Tall/Narrow Part Stability Risk"),
            tr(
                l,
                f"«{o0.get('name')}»: отношение высоты к базе {_to_float(o0.get('height_to_base_ratio')):.1f}:1 (Z={_to_float(o0.get('size_z')):.1f} мм). Рекомендуется внешняя кайма (outer_only) и безударное заполнение gyroid.",
                f"«{o0.get('name')}»: відношення висоти до бази {_to_float(o0.get('height_to_base_ratio')):.1f}:1 (Z={_to_float(o0.get('size_z')):.1f} мм). Рекомендується зовнішня кайма (outer_only) та безударне заповнення gyroid.",
                f'"{o0.get("name")}": height-to-base ratio {_to_float(o0.get("height_to_base_ratio")):.1f}:1 (Z={_to_float(o0.get("size_z")):.1f} mm). Enable outer brim and non-crossing gyroid infill.',
            ),
            12,
            fix=fixes,
        )

    # --- 4. Grid infill nozzle-knock risk on tall/fast prints ---
    max_obj_z = max((_to_float(o.get("size_z", 0.0)) for o in objects), default=0.0)
    infill_speed = _to_float(fv.get("sparse_infill_speed", 0.0))
    def_accel = _to_float(fv.get("default_acceleration", 0.0))
    if infill_pattern == "grid" and not tall_triggered and (max_obj_z >= 25.0 or infill_speed >= 120.0 or def_accel >= 3000.0):
        add_check(
            "grid_infill_knock_risk",
            "warn",
            "quality",
            tr(l, "Заполнение Grid — риск задевания соплом", "Заповнення Grid — ризик зачеплення соплом", "Grid Infill Nozzle-Knock Risk"),
            tr(
                l,
                "Шаблон «grid» пересекает собственные линии на одном слое, что на высоких скоростях/деталях вызывает стук сопла и отрыв модели. Лучше использовать «gyroid» или «crosshatch».",
                "Шаблон «grid» перетинає власні лінії на одному шарі, що на високих швидкостях/деталях спричиняє стукіт сопла та відрив моделі. Краще обрати «gyroid» або «crosshatch».",
                "'grid' infill crosses its own extrusions on the same layer, risking nozzle strikes and part knock-off at speed. Switch to 'gyroid' or 'crosshatch'.",
            ),
            8,
            fix=[_fix_item("sparse_infill_pattern", "gyroid", l)],
        )

    # --- 5. Critical overhangs with supports disabled ---
    oh60 = _to_float(plate_d.get("total_overhang_60_mm2", 0.0))
    oh45 = _to_float(plate_d.get("total_overhang_45_mm2", 0.0))
    all_painted = bool(objects) and all(bool(o.get("support_painted", False)) for o in objects)
    if enable_support == "0" and not all_painted and (oh60 > 25.0 or oh45 > 100.0):
        is_crit = oh60 > 60.0
        add_check(
            "critical_overhangs_no_support",
            "danger" if is_crit else "warn",
            "supports",
            tr(l, "Критические нависания без поддержек", "Критичні нависання без підтримок", "Critical Overhangs Without Supports"),
            tr(
                l,
                f"Обнаружены нависания >60°: {oh60:.0f} мм² (>45°: {oh45:.0f} мм²), но поддержки выключены (enable_support = 0).",
                f"Виявлено нависання >60°: {oh60:.0f} мм² (>45°: {oh45:.0f} мм²), але підтримки вимкнено (enable_support = 0).",
                f"Detected overhangs >60°: {oh60:.0f} mm² (>45°: {oh45:.0f} mm²), but supports are disabled (enable_support = 0).",
            ),
            18 if is_crit else 12,
            fix=[
                _fix_item("enable_support", "1", l),
                _fix_item("support_type", "tree(auto)", l),
            ],
        )

    # --- 6. Multi-slot AMS material / thermal clash ---
    if len(active_slots) >= 2:
        slot_summaries = []
        for s in active_slots:
            fam = _material_family(str(s.get("type") or ""))
            nt = _to_float(s.get("nozzle_temp"), 0.0)
            bt = _to_float(s.get("bed_temp"), 0.0)
            if fam or nt > 0:
                slot_summaries.append((int(s.get("slot") or 1), fam or "?", nt, bt))
        fams = {x[1] for x in slot_summaries if x[1] != "?"}
        nozzle_vals = [x[2] for x in slot_summaries if x[2] > 0]
        bed_vals = [x[3] for x in slot_summaries if x[3] > 0]
        nozzle_diff = (max(nozzle_vals) - min(nozzle_vals)) if len(nozzle_vals) >= 2 else 0.0
        bed_diff = (max(bed_vals) - min(bed_vals)) if len(bed_vals) >= 2 else 0.0

        non_support_fams = {
            x[1] for x in slot_summaries if x[1] != "?" and x[0] not in support_only_slot_nums
        }
        incompatible_pair = (
            ("PLA" in fams and bool(fams & {"ABS", "ASA", "PC", "PA"}))
            or ("PLA" in non_support_fams and "PETG" in non_support_fams and (nozzle_diff >= 25.0 or bed_diff >= 15.0))
        )
        temp_ranges = [
            (_to_float(s.get("nozzle_temperature_range_low")), _to_float(s.get("nozzle_temperature_range_high")))
            for s in active_slots
        ]
        temp_ranges = [(lo, hi) for lo, hi in temp_ranges if lo > 0 and hi > 0]
        no_common_temp = len(temp_ranges) >= 2 and max(r[0] for r in temp_ranges) > min(r[1] for r in temp_ranges)
        if incompatible_pair or bed_diff >= 20.0 or nozzle_diff >= 40.0 or no_common_temp:
            desc = ", ".join(
                f"Slot {sn}: {fam} ({nt:g}/{bt:g}°C)" for sn, fam, nt, bt in slot_summaries
            )
            if no_common_temp:
                desc += tr(
                    l,
                    "; рекомендованные диапазоны температур сопла не пересекаются",
                    "; рекомендовані діапазони температур сопла не перетинаються",
                    "; recommended nozzle temperature ranges do not overlap",
                )
            add_check(
                "ams_material_clash",
                "warn",
                "filament",
                tr(l, "Конфликт материалов/температур в слотах AMS", "Конфлікт матеріалів/температур у слотах AMS", "Multi-Slot AMS Material/Thermal Clash"),
                tr(
                    l,
                    f"Загружены несовместимые пластики или большой разброс температур: {desc}. Убедитесь, что это намеренная интерфейсная поддержка (PLA↔PETG), иначе возможна плохая адгезия слоёв или пробка.",
                    f"Завантажено несумісні пластики або великий розкид температур: {desc}. Переконайтесь, що це навмисна інтерфейсна підтримка (PLA↔PETG), інакше можлива погана адгезія шарів або корок.",
                    f"Loaded AMS slots have mixed materials or large temperature mismatch: {desc}. Verify whether this is intentional breakaway support interface (PLA/PETG) to avoid delamination or heat creep.",
                ),
                15,
            )

    # --- 7. Thermal & Build Plate Mismatches ---
    curr_bed = str(fv.get("curr_bed_type") or "").strip()
    is_cool_plate = "cool" in curr_bed.lower()

    for s in active_slots:
        slot_num = int(s.get("slot") or 1)
        fam = _material_family(str(s.get("type") or ""))
        nt = _to_float(s.get("nozzle_temp"), 0.0)
        bt = _to_float(s.get("bed_temp"), 0.0)
        slot_tag = f"Slot {slot_num}"

        if is_cool_plate and fam in ("PETG", "ABS", "ASA", "PC", "PA"):
            add_check(
                f"cool_plate_mismatch_s{slot_num}",
                "danger",
                "thermal",
                tr(l, f"{fam} на Cool Plate ({slot_tag})", f"{fam} на Cool Plate ({slot_tag})", f"{fam} on Cool Plate ({slot_tag})"),
                tr(
                    l,
                    f"{slot_tag} ({fam}) выбран при активном типе стола «{curr_bed}». Высокотемпературные пластики требуют Textured PEI / High Temp / Engineering Plate.",
                    f"{slot_tag} ({fam}) обрано при активному типі столу «{curr_bed}». Високотемпературні пластики потребують Textured PEI / High Temp / Engineering Plate.",
                    f'{slot_tag} ({fam}) is paired with "{curr_bed}". High-temp materials require Textured PEI, High Temp, or Engineering Plate.',
                ),
                20,
                fix=[_fix_item("curr_bed_type", "Textured PEI Plate", l)],
            )

        if fam == "PLA":
            if bt > 70.0:
                bed_key = bed_temp_key(curr_bed)
                add_check(
                    f"pla_bed_too_hot_s{slot_num}",
                    "warn",
                    "thermal",
                    tr(l, f"Слишком горячий стол для PLA ({bt:g}°C, {slot_tag})", f"Занадто гарячий стіл для PLA ({bt:g}°C, {slot_tag})", f"Bed Temp Too High for PLA ({bt:g}°C, {slot_tag})"),
                    tr(
                        l,
                        f"Для PLA ({slot_tag}) стол {bt:g}°C выше температуры стеклования (~60°C) — риск «слоновьей ноги» и коробления. Рекомендуется 55–65°C.",
                        f"Для PLA ({slot_tag}) стіл {bt:g}°C вище температури склування (~60°C) — ризик «слонячої ноги» та деформації. Рекомендується 55–65°C.",
                        f"PLA ({slot_tag}) bed temp {bt:g}°C exceeds PLA glass transition (~60°C), causing elephant's foot and poor overhang cooling. Recommended: 55–65°C.",
                    ),
                    10,
                    fix=[_fix_item(bed_key, "60", l, category="filament", slot=slot_num)],
                )
            if nt > 0 and (nt < 185.0 or nt > 245.0):
                add_check(
                    f"pla_nozzle_out_of_range_s{slot_num}",
                    "warn",
                    "thermal",
                    tr(l, f"Нестандартная температура сопла для PLA ({nt:g}°C, {slot_tag})", f"Нестандартна температура сопла для PLA ({nt:g}°C, {slot_tag})", f"PLA Nozzle Temp Out of Range ({nt:g}°C, {slot_tag})"),
                    tr(
                        l,
                        f"Температура сопла {nt:g}°C для PLA ({slot_tag}) выходит за рабочий диапазон 185–245°C.",
                        f"Температура сопла {nt:g}°C для PLA ({slot_tag}) виходить за робочий діапазон 185–245°C.",
                        f"Nozzle temperature {nt:g}°C for PLA ({slot_tag}) is outside the typical 185–245°C envelope.",
                    ),
                    10,
                    fix=[_fix_item("nozzle_temperature", "210", l, category="filament", slot=slot_num)],
                )
        elif fam == "PETG":
            if (nt > 0 and nt < 220.0) or (bt > 0 and bt < 65.0):
                fixes = []
                if nt > 0 and nt < 220.0:
                    fixes.append(_fix_item("nozzle_temperature", "240", l, category="filament", slot=slot_num))
                if bt > 0 and bt < 65.0:
                    bed_key = bed_temp_key(curr_bed)
                    fixes.append(_fix_item(bed_key, "75", l, category="filament", slot=slot_num))
                add_check(
                    f"petg_thermal_low_s{slot_num}",
                    "warn",
                    "thermal",
                    tr(l, f"Низкие температуры для PETG ({slot_tag})", f"Низькі температури для PETG ({slot_tag})", f"Low Temperatures for PETG ({slot_tag})"),
                    tr(
                        l,
                        f"PETG ({slot_tag}): сопло {nt:g}°C / стол {bt:g}°C. Для прочной межслойной адгезии обычно требуется сопло ≥220°C и стол ≥65–80°C.",
                        f"PETG ({slot_tag}): сопло {nt:g}°C / стіл {bt:g}°C. Для міцної міжшарової адгезії зазвичай потрібно сопло ≥220°C та стіл ≥65–80°C.",
                        f"PETG ({slot_tag}): nozzle {nt:g}°C / bed {bt:g}°C. Reliable layer bonding typically needs nozzle ≥220°C and bed ≥65–80°C.",
                    ),
                    10,
                    fix=fixes,
                )
        elif fam in ("ABS", "ASA"):
            if (nt > 0 and nt < 240.0) or (bt > 0 and bt < 90.0):
                fixes = []
                if nt > 0 and nt < 240.0:
                    fixes.append(_fix_item("nozzle_temperature", "260", l, category="filament", slot=slot_num))
                if bt > 0 and bt < 90.0:
                    bed_key = bed_temp_key(curr_bed)
                    fixes.append(_fix_item(bed_key, "100", l, category="filament", slot=slot_num))
                add_check(
                    f"abs_asa_thermal_low_s{slot_num}",
                    "warn",
                    "thermal",
                    tr(l, f"Низкие температуры для {fam} ({slot_tag})", f"Низькі температури для {fam} ({slot_tag})", f"Low Temperatures for {fam} ({slot_tag})"),
                    tr(
                        l,
                        f"{fam} ({slot_tag}): сопло {nt:g}°C / стол {bt:g}°C. Риск расслоения и сильного коробления (обычно сопло ≥240°C, стол ≥90–105°C).",
                        f"{fam} ({slot_tag}): сопло {nt:g}°C / стіл {bt:g}°C. Ризик розшарування та сильного жолоблення (зазвичай сопло ≥240°C, стіл ≥90–105°C).",
                        f"{fam} ({slot_tag}): nozzle {nt:g}°C / bed {bt:g}°C. High warping/delamination risk (typically nozzle ≥240°C, bed ≥90–105°C).",
                    ),
                    12,
                    fix=fixes,
                )

        # Upper limits: the filament's own range wins over the material family default
        nozzle_max, nozzle_rec, bed_max, bed_rec = _FAMILY_TEMPS.get(fam, (0.0, 0.0, 0.0, 0.0))
        nozzle_max = _to_float(s.get("nozzle_temperature_range_high")) or nozzle_max
        too_hot: list[tuple[str, float, float, float]] = []
        for tkey, temp in (
            ("nozzle_temperature", nt),
            ("nozzle_temperature_initial_layer", _to_float(s.get("nozzle_temp_initial"))),
        ):
            if fam == "PLA" and tkey == "nozzle_temperature" and temp > 245.0:
                continue  # reported above
            if 0 < nozzle_max < temp:
                too_hot.append((tkey, temp, nozzle_max, min(nozzle_rec or nozzle_max, nozzle_max)))
        if fam != "PLA" and 0 < bed_max < bt:
            too_hot.append((bed_temp_key(curr_bed), bt, bed_max, bed_rec))
        if too_hot:
            listed = ", ".join(f"{tkey} {temp:g}°C > {lim:g}°C" for tkey, temp, lim, _ in too_hot)
            is_extreme = any(temp - lim > 20.0 for _, temp, lim, _ in too_hot)
            add_check(
                f"temp_above_limit_s{slot_num}",
                "danger" if is_extreme else "warn",
                "thermal",
                tr(l, f"Температура выше допустимой ({slot_tag})", f"Температура вище допустимої ({slot_tag})", f"Temperature Above Limit ({slot_tag})"),
                tr(
                    l,
                    f"{slot_tag} ({fam or '?'}): {listed}. Риск разложения пластика, подтёков и пробки.",
                    f"{slot_tag} ({fam or '?'}): {listed}. Ризик розкладання пластику, підтікань і корка.",
                    f"{slot_tag} ({fam or '?'}): {listed}. Risk of polymer degradation, oozing and clogs.",
                ),
                20 if is_extreme else 10,
                fix=[_fix_item(tkey, f"{rec:g}", l, category="filament", slot=slot_num) for tkey, _, _, rec in too_hot],
            )

    # --- 7b. Abrasive (carbon/glass-filled) filament on a soft nozzle ---
    nozzle_types = [
        t.strip().strip('"').lower() for t in str(presets_d.get("nozzle_type") or "").replace(";", ",").split(",")
    ]
    if all(t in _SOFT_NOZZLES for t in nozzle_types):
        for s in active_slots:
            fil_label = str(s.get("type") or s.get("name") or "")
            if not _ABRASIVE_RE.search(f"{s.get('type') or ''} {s.get('name') or ''}".upper()):
                continue
            slot_num = int(s.get("slot") or 1)
            add_check(
                f"abrasive_filament_soft_nozzle_s{slot_num}",
                "warn",
                "filament",
                tr(l, f"Абразивный филамент и мягкое сопло (Slot {slot_num})", f"Абразивний філамент і м'яке сопло (Slot {slot_num})", f"Abrasive Filament on a Soft Nozzle (Slot {slot_num})"),
                tr(
                    l,
                    f"{fil_label} (Slot {slot_num}) с углеродным или стеклянным волокном быстро изнашивает сопло {nozzle_types[0]}. Нужна закалённая сталь или карбид вольфрама.",
                    f"{fil_label} (Slot {slot_num}) з вуглецевим або скляним волокном швидко зношує сопло {nozzle_types[0]}. Потрібна загартована сталь або карбід вольфраму.",
                    f"{fil_label} (Slot {slot_num}) is carbon/glass-filled and quickly wears a {nozzle_types[0]} nozzle. Use hardened steel or tungsten carbide.",
                ),
                10,
            )

    # --- 8. Estimated peak volumetric flow > filament_max_volumetric_speed ---
    nozzle_mm = _to_float(fv.get("nozzle_diameter", 0.4), 0.4)
    if nozzle_mm <= 0:
        nozzle_mm = 0.4
    layer_h = _to_float(fv.get("layer_height", 0.0), 0.0)
    line_w = max(
        _parse_line_width_mm(fv.get("outer_wall_line_width"), nozzle_mm),
        _parse_line_width_mm(fv.get("inner_wall_line_width"), nozzle_mm),
    )
    peak_speed = max(
        _to_float(fv.get("outer_wall_speed", 0.0)),
        _to_float(fv.get("inner_wall_speed", 0.0)),
        _to_float(fv.get("sparse_infill_speed", 0.0)),
    )
    mvs_candidates = [
        _to_float(s.get("max_volumetric_speed"), 0.0)
        for s in active_slots
    ]
    positive_mvs = [v for v in mvs_candidates if v > 0.0]
    mvs_limit = (
        min(positive_mvs)
        if positive_mvs
        else _to_float(fv.get("filament_max_volumetric_speed"), 0.0)
    )
    if layer_h > 0 and peak_speed > 0 and mvs_limit > 0:
        est_flow = line_w * layer_h * peak_speed
        if est_flow > mvs_limit * 1.05:
            add_check(
                "volumetric_flow_exceeded",
                "warn",
                "speed",
                tr(l, "Пиковый расход превышает предел филамента", "Пікова витрата перевищує ліміт філаменту", "Peak Volumetric Flow Exceeds Filament Limit"),
                tr(
                    l,
                    f"Расчётный пиковый поток {est_flow:.1f} мм³/с ({line_w:.2f} мм × {layer_h:.2f} мм × {peak_speed:.0f} мм/с) превышает лимит филамента {mvs_limit:.1f} мм³/с — слайсер обрежет скорость или возможна недоэкструзия.",
                    f"Розрахунковий піковий потік {est_flow:.1f} мм³/с ({line_w:.2f} мм × {layer_h:.2f} мм × {peak_speed:.0f} мм/с) перевищує ліміт філаменту {mvs_limit:.1f} мм³/с — слайсер обмежить швидкість або можлива недоекструзія.",
                    f"Estimated peak flow {est_flow:.1f} mm³/s ({line_w:.2f} mm × {layer_h:.2f} mm × {peak_speed:.0f} mm/s) exceeds filament max volumetric speed {mvs_limit:.1f} mm³/s — speeds will be throttled or cause under-extrusion.",
                ),
                10,
            )

    # --- 9. Classic wall generator without detect_thin_wall ---
    wall_gen = str(fv.get("wall_generator") or "").strip().lower()
    detect_thin = str(fv.get("detect_thin_wall") or "0").strip()
    if wall_gen == "classic" and detect_thin == "0":
        add_check(
            "thin_walls_classic",
            "warn",
            "quality",
            tr(l, "Генератор Classic без обнаружения тонких стенок", "Генератор Classic без виявлення тонких стінок", "Classic Wall Generator Without Thin Wall Detection"),
            tr(
                l,
                "Активен wall_generator = classic и detect_thin_wall = 0: тонкие элементы и мелкий текст могут исчезнуть при нарезке. Рекомендуется Arachne.",
                "Активний wall_generator = classic та detect_thin_wall = 0: тонкі елементи та дрібний текст можуть зникнути під час нарізки. Рекомендується Arachne.",
                "wall_generator is 'classic' with detect_thin_wall disabled: thin walls and fine text may vanish when sliced. Switch to 'arachne'.",
            ),
            6,
            fix=[_fix_item("wall_generator", "arachne", l)],
        )

    # --- 10. Layer height > 75% of nozzle diameter ---
    if layer_h > 0 and nozzle_mm > 0 and layer_h > (0.75 * nozzle_mm + 1e-6):
        is_extreme = layer_h > (0.85 * nozzle_mm + 1e-6)
        safe_lh = round(nozzle_mm * 0.70, 2)
        add_check(
            "layer_height_vs_nozzle",
            "danger" if is_extreme else "warn",
            "quality",
            tr(l, f"Высота слоя {layer_h:g} мм > 75% сопла ({nozzle_mm:g} мм)", f"Висота шару {layer_h:g} мм > 75% сопла ({nozzle_mm:g} мм)", f"Layer Height {layer_h:g} mm > 75% of Nozzle ({nozzle_mm:g} mm)"),
            tr(
                l,
                f"При высоте слоя {layer_h:g} мм для сопла {nozzle_mm:g} мм нити плохо сплющиваются и деталь расслаивается. Безопасный предел ≤ {nozzle_mm * 0.75:.2f} мм.",
                f"При висоті шару {layer_h:g} мм для сопла {nozzle_mm:g} мм нитки погано сплющуються і деталь розшаровується. Безпечна межа ≤ {nozzle_mm * 0.75:.2f} мм.",
                f"Layer height {layer_h:g} mm exceeds 75% of {nozzle_mm:g} mm nozzle diameter, causing poor layer adhesion. Keep ≤ {nozzle_mm * 0.75:.2f} mm.",
            ),
            20 if is_extreme else 12,
            fix=[_fix_item("layer_height", f"{safe_lh:g}", l)],
        )

    # --- 10b. First layer height > 75% of nozzle diameter ---
    first_h = _to_float(fv.get("initial_layer_print_height"))
    if first_h > 0.75 * nozzle_mm + 1e-6:
        is_extreme = first_h > 0.85 * nozzle_mm + 1e-6
        # 0.20 mm is a safe default from a 0.4 mm nozzle up; smaller nozzles need less
        safe_first = 0.2 if nozzle_mm >= 0.4 else round(min(layer_h or nozzle_mm, 0.5 * nozzle_mm), 2)
        add_check(
            "initial_layer_height_vs_nozzle",
            "danger" if is_extreme else "warn",
            "adhesion",
            tr(l, f"Первый слой {first_h:g} мм > 75% сопла ({nozzle_mm:g} мм)", f"Перший шар {first_h:g} мм > 75% сопла ({nozzle_mm:g} мм)", f"First Layer {first_h:g} mm > 75% of Nozzle ({nozzle_mm:g} mm)"),
            tr(
                l,
                f"Первый слой {first_h:g} мм для сопла {nozzle_mm:g} мм плохо прижимается к столу. Безопасный предел ≤ {nozzle_mm * 0.75:.2f} мм.",
                f"Перший шар {first_h:g} мм для сопла {nozzle_mm:g} мм погано притискається до столу. Безпечна межа ≤ {nozzle_mm * 0.75:.2f} мм.",
                f"A {first_h:g} mm first layer is poorly squished onto the bed by a {nozzle_mm:g} mm nozzle. Keep ≤ {nozzle_mm * 0.75:.2f} mm.",
            ),
            20 if is_extreme else 12,
            fix=[_fix_item("initial_layer_print_height", f"{safe_first:g}", l)],
        )

    # --- 11. High flush / prime-tower waste in last_slice ---
    if isinstance(last_slice, dict) and last_slice.get("ok"):
        total_g = _to_float(last_slice.get("total_filament_g", 0.0))
        flush_g = _to_float(last_slice.get("flush_g", 0.0))
        tower_g = _to_float(last_slice.get("tower_g", 0.0))
        waste_g = flush_g + tower_g
        if total_g > 0 and (waste_g / total_g) > 0.35:
            waste_pct = round(waste_g / total_g * 100.0, 1)
            add_check(
                "high_flush_purge_waste",
                "warn",
                "slice",
                tr(l, f"Высокие потери на продувку/башню ({waste_pct}%)", f"Високі втрати на продувку/вежу ({waste_pct}%)", f"High Purge/Tower Waste ({waste_pct}%)"),
                tr(
                    l,
                    f"В последнем G-code отходы (flush {flush_g:.1f} г + башня {tower_g:.1f} г = {waste_g:.1f} г) составляют {waste_pct}% от общих {total_g:.1f} г. Попробуйте снизить flush_multiplier или включить flush_into_infill.",
                    f"В останньому G-code відходи (flush {flush_g:.1f} г + вежа {tower_g:.1f} г = {waste_g:.1f} г) складають {waste_pct}% від загальних {total_g:.1f} г. Спробуйте знизити flush_multiplier або увімкнути flush_into_infill.",
                    f"Last slice purge/tower waste ({flush_g:.1f}g flush + {tower_g:.1f}g tower = {waste_g:.1f}g) is {waste_pct}% of {total_g:.1f}g total. Lower flush_multiplier or enable flush-into-infill.",
                ),
                10,
                fix=[_fix_item("flush_multiplier", "0.7", l)],
            )

    # --- 12. Cooling disabled too long / too weak for PLA ---
    for s in active_slots:
        slot_num = int(s.get("slot") or 1)
        fam = _material_family(str(s.get("type") or ""))
        if fam != "PLA":
            continue
        close_layers = _to_int(s.get("close_fan_first_layers"), 0)
        if close_layers >= 4:
            add_check(
                f"pla_cooling_disabled_too_long_s{slot_num}",
                "warn",
                "thermal",
                tr(l, f"Обдув PLA выключен на первых {close_layers} слоях (Slot {slot_num})", f"Обдув PLA вимкнено на перших {close_layers} шарах (Slot {slot_num})", f"PLA Fan Disabled for First {close_layers} Layers (Slot {slot_num})"),
                tr(
                    l,
                    f"Для PLA (Slot {slot_num}) отключение вентилятора на {close_layers} слоях вызывает заворачивание нижних фасок и «слоновью ногу». Обычно достаточно 1 слоя.",
                    f"Для PLA (Slot {slot_num}) вимкнення вентилятора на {close_layers} шарах спричиняє загортання нижніх фасок та «слонячу ногу». Зазвичай достатньо 1 шару.",
                    f"Disabling cooling for {close_layers} layers on PLA (Slot {slot_num}) causes lower chamfer curling and elephant's foot. 1 layer is usually optimal.",
                ),
                8,
                fix=[_fix_item("close_fan_the_first_x_layers", "1", l, category="filament", slot=slot_num)],
            )
        fan_max = _to_int(s.get("fan_max"), -1)
        if 0 <= fan_max < 60:
            add_check(
                f"pla_low_fan_s{slot_num}",
                "warn",
                "thermal",
                tr(l, f"Слабый макс. обдув для PLA ({fan_max}%, Slot {slot_num})", f"Слабкий макс. обдув для PLA ({fan_max}%, Slot {slot_num})", f"Low Max Fan Speed for PLA ({fan_max}%, Slot {slot_num})"),
                tr(
                    l,
                    f"Для PLA (Slot {slot_num}) fan_max_speed = {fan_max}% слишком мал для качественных мостов и нависаний. Рекомендуется 80–100%.",
                    f"Для PLA (Slot {slot_num}) fan_max_speed = {fan_max}% замалий для якісних мостів та нависань. Рекомендується 80–100%.",
                    f"PLA (Slot {slot_num}) max fan speed {fan_max}% is too low for clean bridges and overhangs. Recommended: 80–100%.",
                ),
                8,
                fix=[_fix_item("fan_max_speed", "100", l, category="filament", slot=slot_num)],
            )

    # --- 13. Weak shell / top surface pillowing risk ---
    wall_loops = _to_int(fv.get("wall_loops"), 0)
    top_layers = _to_int(fv.get("top_shell_layers"), 0)
    bottom_layers = _to_int(fv.get("bottom_shell_layers"), 0)
    # OrcaSlicer adds layers until the shell thickness is reached; 0 layers disables the shell
    first_shell_h = first_h if first_h > 0 else layer_h
    top_mm = max(top_layers * layer_h, _to_float(fv.get("top_shell_thickness")))
    bottom_mm = max(
        (first_shell_h + (bottom_layers - 1) * layer_h) if bottom_layers > 0 else 0.0,
        _to_float(fv.get("bottom_shell_thickness")),
    )
    if wall_loops == 1:
        add_check(
            "single_wall_loop",
            "warn",
            "quality",
            tr(l, "Всего 1 периметр (wall_loops = 1)", "Лише 1 периметр (wall_loops = 1)", "Single Wall Loop (wall_loops = 1)"),
            tr(
                l,
                "Одна стенка делает деталь хрупкой и проявляет рисунок заполнения снаружи. Для большинства деталей рекомендуется ≥ 2–3 стенки.",
                "Одна стінка робить деталь крихкою та проявляє візерунок заповнення зовні. Для більшості деталей рекомендується ≥ 2–3 стінки.",
                "A single wall loop results in fragile parts and infill ghosting. Use at least 2–3 walls for standard parts.",
            ),
            6,
            fix=[_fix_item("wall_loops", "3", l)],
        )
    if top_layers > 0 and layer_h > 0 and top_mm < _MIN_SHELL_MM - 1e-6:
        want_top = max(4, math.ceil(0.8 / layer_h - 1e-6))
        add_check(
            "thin_top_shell",
            "warn",
            "quality",
            tr(l, f"Тонкая верхняя крышка ({top_layers} сл. при {layer_h:g} мм)", f"Тонка верхня кришка ({top_layers} ш. при {layer_h:g} мм)", f"Thin Top Shell ({top_layers} layers at {layer_h:g} mm)"),
            tr(
                l,
                f"Верхняя крышка {top_mm:.2f} мм (слоёв: {top_layers}, высота {layer_h:g} мм) часто даёт «подушки» (pillowing) и просветы над заполнением. Рекомендуется слоёв: ≥ {want_top}.",
                f"Верхня кришка {top_mm:.2f} мм (шарів: {top_layers}, висота {layer_h:g} мм) часто дає «подушки» (pillowing) та просвіти над заповненням. Рекомендується шарів: ≥ {want_top}.",
                f"Only {top_layers} top layers at {layer_h:g} mm ({top_mm:.2f} mm) often causes pillowing or gaps over infill. Use ≥ {want_top} layers.",
            ),
            6,
            fix=[_fix_item("top_shell_layers", str(want_top), l)],
        )
    if bottom_layers > 0 and layer_h > 0 and bottom_mm < _MIN_SHELL_MM - 1e-6:
        want_bottom = max(3, 1 + math.ceil(max(0.0, 0.6 - first_shell_h) / layer_h - 1e-6))
        add_check(
            "thin_bottom_shell",
            "warn",
            "quality",
            tr(l, f"Тонкое дно ({bottom_mm:.2f} мм)", f"Тонке дно ({bottom_mm:.2f} мм)", f"Thin Bottom Shell ({bottom_mm:.2f} mm)"),
            tr(
                l,
                f"Дно {bottom_mm:.2f} мм (слоёв: {bottom_layers}, высота {layer_h:g} мм) может просвечивать и продавливаться. Рекомендуется слоёв: ≥ {want_bottom}.",
                f"Дно {bottom_mm:.2f} мм (шарів: {bottom_layers}, висота {layer_h:g} мм) може просвічувати та продавлюватися. Рекомендується шарів: ≥ {want_bottom}.",
                f"A {bottom_mm:.2f} mm bottom ({bottom_layers} layers at {layer_h:g} mm) may be see-through and weak. Use ≥ {want_bottom} layers.",
            ),
            6,
            fix=[_fix_item("bottom_shell_layers", str(want_bottom), l)],
        )

    # --- 13b. Ironing on models without flat tops ---
    global_ironing = str(fv.get("ironing_type") or "no ironing").strip().lower()
    ironed_organic = [
        o for o in objects
        if str((o.get("object_overrides") or {}).get("ironing_type", global_ironing)).strip().lower() != "no ironing"
        and _to_float(o.get("flat_top_pct"), 100.0) < _ORGANIC_FLAT_TOP_PCT
    ]
    if ironed_organic:
        o0 = ironed_organic[0]
        add_check(
            "ironing_on_organic",
            "warn",
            "quality",
            tr(l, "Глажка на модели без плоских верхов", "Прасування на моделі без пласких верхів", "Ironing on a Model Without Flat Tops"),
            tr(
                l,
                f"«{o0.get('name')}»: плоских верхов всего {_to_float(o0.get('flat_top_mm2')):.0f} мм² ({_to_float(o0.get('flat_top_pct')):.0f}% верхней поверхности). Глажка ступенчатых склонов оставляет следы и удлиняет печать.",
                f"«{o0.get('name')}»: пласких верхів лише {_to_float(o0.get('flat_top_mm2')):.0f} мм² ({_to_float(o0.get('flat_top_pct')):.0f}% верхньої поверхні). Прасування східчастих схилів залишає сліди та подовжує друк.",
                f'"{o0.get("name")}": only {_to_float(o0.get("flat_top_mm2")):.0f} mm² of flat tops ({_to_float(o0.get("flat_top_pct")):.0f}% of the upper surface). Ironing stepped slopes leaves marks and adds print time.',
            ),
            6,
            # On a mixed plate the flat parts may still need ironing
            fix=(
                [_fix_item("ironing_type", "no ironing", l)]
                if global_ironing != "no ironing" and len(ironed_organic) == len(objects)
                else None
            ),
        )

    # --- 14. Custom Start/End G-code safety audit ---
    for gkey in ("machine_start_gcode", "machine_end_gcode"):
        gtext = custom_gcode.get(gkey)
        if not gtext:
            continue
        lint_findings = lint_custom_gcode(gkey, str(gtext), lang=l)
        for idx, lf in enumerate(lint_findings):
            lvl = "danger" if lf.get("level") == "danger" else "warn"
            add_check(
                f"gcode_{gkey}_{idx}",
                lvl,
                "gcode",
                tr(
                    l,
                    f"Предупреждение безопасности G-code ({gkey})",
                    f"Попередження безпеки G-code ({gkey})",
                    f"Custom G-code Safety Issue ({gkey})",
                ),
                str(lf.get("text") or ""),
                18 if lvl == "danger" else 8,
            )

    # --- 15. High-confidence orientation hints ---
    orient_hints = plate_d.get("orientation_hints") if isinstance(plate_d.get("orientation_hints"), list) else []
    if orient_hints:
        top_hint = orient_hints[0] if isinstance(orient_hints[0], dict) else {}
        extra_cnt = max(0, len(orient_hints) - 1)
        more_note = (
            tr(l, f" (и ещё {extra_cnt} дет.)", f" (і ще {extra_cnt} дет.)", f" (+{extra_cnt} more)")
            if extra_cnt > 0
            else ""
        )
        advice = str(top_hint.get("advice") or "")
        add_check(
            "suboptimal_orientation",
            "warn",
            "geometry",
            tr(
                l,
                f"Неоптимальная ориентация деталей{more_note}",
                f"Неоптимальна орієнтація деталей{more_note}",
                f"Suboptimal Part Orientation{more_note}",
            ),
            advice or tr(
                l,
                "Обнаружены детали с наклонённой плоской гранью или крупными нависаниями, которые уменьшатся после переворота (клавиша F / Auto-orient).",
                "Виявлено деталі з нахиленою плоскою гранню або великими нависаннями, які зменшаться після повороту (клавіша F / Auto-orient).",
                "Parts with tilted planar faces or large avoidable overhangs were detected — use Place on Face (F) or Auto-Orient.",
            ),
            8,
        )

    # --- 16. G-code Physics Audit (retraction density & Silk gloss banding) ---
    physics = last_slice.get("physics") if isinstance(last_slice, dict) else None
    if isinstance(physics, dict):
        retract_peak = _to_int(physics.get("retraction_peak_per_10mm"), 0)
        if retract_peak >= 25:
            add_check(
                "high_retraction_density",
                "warn",
                "slice",
                tr(
                    l,
                    f"Высокая плотность ретрактов ({retract_peak} на 10 мм)",
                    f"Висока щільність ретрактів ({retract_peak} на 10 мм)",
                    f"High Retraction Density ({retract_peak} per 10mm)",
                ),
                tr(
                    l,
                    f"Пик {retract_peak} ретрактов на 10 мм прутка — риск перетирания нити или пробки (heat creep). Проверьте длину ретракта или снижение заполнения/комбинга.",
                    f"Пік {retract_peak} ретрактів на 10 мм філаменту — ризик перетирання нитки або корку (heat creep). Перевірте довжину ретракту.",
                    f"Peak {retract_peak} retractions per 10mm filament window — risk of filament grinding or heat creep.",
                ),
                10,
            )

        ow_ratio = _to_float(physics.get("outer_wall_speed_ratio"), 0.0)
        has_silk_slot = any(
            "silk" in str(s.get("name") or "").lower() or "silk" in str(s.get("type") or "").lower()
            for s in active_slots
        )
        if ow_ratio >= 2.2 and has_silk_slot:
            ow_p10 = _to_float(physics.get("outer_wall_speed_p10"), 0.0)
            ow_p90 = _to_float(physics.get("outer_wall_speed_p90"), 0.0)
            add_check(
                "outer_wall_speed_variance",
                "warn",
                "slice",
                tr(
                    l,
                    f"Разброс скорости внешней стенки для Silk PLA ({ow_p10:g}–{ow_p90:g} мм/с)",
                    f"Розкид швидкості зовнішньої стінки для Silk PLA ({ow_p10:g}–{ow_p90:g} мм/с)",
                    f"Outer Wall Speed Variance on Silk PLA ({ow_p10:g}–{ow_p90:g} mm/s)",
                ),
                tr(
                    l,
                    f"Скорость внешней стенки колеблется в {ow_ratio:g}× ({ow_p10:g}–{ow_p90:g} мм/с) — на Silk PLA это даёт матово-глянцевые полосы. Выровняйте outer_wall_speed (~50–60 мм/с).",
                    f"Швидкість зовнішньої стінки коливається у {ow_ratio:g}× ({ow_p10:g}–{ow_p90:g} мм/с) — на Silk PLA це дає матово-глянсові смуги. Вирівняйте outer_wall_speed (~50–60 мм/с).",
                    f"Outer wall speed varies {ow_ratio:g}× ({ow_p10:g}–{ow_p90:g} mm/s), causing matte/gloss banding on Silk PLA. Lower/stabilize outer_wall_speed (~50–60 mm/s).",
                ),
                6,
                fix=[_fix_item("outer_wall_speed", "55", l)],
            )

    # Summary scoring
    score = max(0, min(100, 100 - penalty))
    danger_cnt = sum(1 for c in checks if c["level"] == "danger")
    warn_cnt = sum(1 for c in checks if c["level"] == "warn")

    if not checks:
        checks.append({
            "id": "all_clear",
            "level": "ok",
            "category": "geometry",
            "title": tr(l, "Критических проблем не обнаружено", "Критичних проблем не виявлено", "No Pre-Flight Issues Detected"),
            "detail": tr(
                l,
                "Геометрия, температуры, объёмный расход и пользовательский G-code в пределах нормы.",
                "Геометрія, температури, об'ємна витрата та користувацький G-code в межах норми.",
                "Geometry, temperatures, volumetric flow, and custom G-code all look within safe envelopes.",
            ),
            "fix": [],
            "ask_prompt": "",
        })

    ok_cnt = sum(1 for c in checks if c["level"] == "ok")
    status = "danger" if danger_cnt > 0 else ("warn" if warn_cnt > 0 else "ok")

    return {
        "score": score,
        "status": status,
        "counts": {
            "danger": danger_cnt,
            "warn": warn_cnt,
            "ok": ok_cnt,
        },
        "checks": checks,
    }
