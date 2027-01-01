"""Tests for the v3.3.4 fixes and new pre-flight / preview features."""

from __future__ import annotations

import base64
import struct
import tempfile
import unittest
from types import SimpleNamespace
from typing import Any
from unittest import mock

try:
    import numpy as np
except ImportError:  # pragma: no cover - optional in bare environments
    np = None  # type: ignore[assignment]

from orca_ai_assistant.controller.controller import AssistantController
from orca_ai_assistant.core.storage import StorageManager
from orca_ai_assistant.mcp import server
from orca_ai_assistant.orca_bridge import geometry, presets
from orca_ai_assistant.orca_bridge.mesh_renderer import (
    _FONT_5X7,
    _MESH_LEGEND,
    append_legend,
    render_meshes_orthographic_png,
)
from orca_ai_assistant.orca_bridge.preflight import run_preflight_checks
from orca_ai_assistant.orca_bridge.slice_renderer import _SLICE_LEGEND, render_slice_preview


class _Preset:
    def __init__(self, name: str, values: dict[str, Any], is_dirty: bool = False) -> None:
        self.name = name
        self.values = values
        self.is_dirty = is_dirty

    def config_keys(self) -> list[str]:
        return list(self.values)

    def config_value(self, key: str) -> Any:
        return self.values.get(key)


def _fake_orca(
    filaments: list[_Preset],
    selected: _Preset | None = None,
    found: _Preset | None = None,
    full: dict[str, Any] | None = None,
) -> Any:
    bundle = SimpleNamespace(
        current_printer_preset=lambda: _Preset("Printer", {"nozzle_type": "brass"}),
        current_process_preset=lambda: _Preset("Process", {"support_filament": "2"}),
        current_filament_presets=lambda: filaments,
        current_filament_preset_names=lambda: [f.name for f in filaments],
        full_config_value=(full or {}).get,
        filaments=SimpleNamespace(selected_preset=lambda: selected, find_preset=lambda _name: found),
    )
    return SimpleNamespace(host=SimpleNamespace(preset_bundle=lambda: bundle))


class PresetTests(unittest.TestCase):
    def _use(self, fake: Any) -> None:
        patcher = mock.patch.object(presets, "orca", fake)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_dirty_diff_compares_active_filament_with_selected_preset(self) -> None:
        edited = _Preset("PLA", {"nozzle_temperature": "230"}, is_dirty=True)
        saved = _Preset("PLA", {"nozzle_temperature": "220"})
        # Like OrcaSlicer, find_preset() returns the edited copy
        self._use(_fake_orca([edited], selected=saved, found=edited))
        diff = presets.inspect_slicer_presets("en")["dirty_diff"]
        self.assertEqual([(d["key"], d["saved"], d["current"]) for d in diff], [("nozzle_temperature", "220", "230")])

    def test_dirty_diff_marks_missing_saved_preset(self) -> None:
        edited = _Preset("Gone", {"nozzle_temperature": "230"}, is_dirty=True)
        self._use(_fake_orca([edited]))
        diff = presets.inspect_slicer_presets("en")["dirty_diff"]
        self.assertEqual([(d["key"], d["slot"], d["current"]) for d in diff], [("saved_preset_not_found", 1, "Gone")])

    def test_slots_expose_cooling_and_ranges(self) -> None:
        keys = (
            "slow_down_layer_time", "additional_cooling_fan_speed", "overhang_fan_speed", "overhang_fan_threshold",
            "nozzle_temperature_range_low", "nozzle_temperature_range_high",
        )
        slots = [_Preset(f"F{n}", {k: f"{n}{i}" for i, k in enumerate(keys)}) for n in (1, 2)]
        self._use(_fake_orca(slots))
        res = presets.inspect_slicer_presets("en")
        for slot, preset in zip(res["filament_slots"], slots, strict=True):
            self.assertEqual({k: slot[k] for k in keys}, preset.values)
        self.assertEqual((res["nozzle_type"], res["support_filament"]), ("brass", "2"))
        self.assertNotIn("nozzle_type", res["flat_values"])

    def test_missing_slot_is_not_read_as_slot_1(self) -> None:
        self._use(_fake_orca([_Preset("PLA", {"nozzle_temperature": "220"})], full={"nozzle_temperature": "220"}))
        self.assertEqual(presets.read_live_setting_value("nozzle_temperature", "filament", 1), "220")
        self.assertEqual(presets.read_live_setting_value("nozzle_temperature", "filament", 5), "")


class McpTests(unittest.TestCase):
    def setUp(self) -> None:
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.srv = server.OrcaMCPServer(AssistantController(storage=StorageManager(storage_dir=td.name)), port=0)
        fake = _fake_orca([_Preset("PLA", {"nozzle_temperature": "220"})], full={"layer_height": "0.2"})
        patcher = mock.patch.object(presets, "orca", fake)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_get_setting_rejects_missing_slot(self) -> None:
        res, is_error, _ = self.srv._execute_tool("get_setting", {"key": "nozzle_temperature", "slot": 5})
        self.assertTrue(is_error)
        self.assertIn("does not exist", res["error"])
        res, is_error, _ = self.srv._execute_tool("get_setting", {"key": "nozzle_temperature", "slot": 1})
        self.assertFalse(is_error)
        self.assertEqual(res["values"], {"nozzle_temperature": "220"})
        # The slot is irrelevant for process settings
        res, is_error, _ = self.srv._execute_tool("get_setting", {"key": "layer_height", "slot": 5})
        self.assertEqual((is_error, res["values"]), (False, {"layer_height": "0.2"}))

    def test_get_custom_gcode_rejects_missing_slot(self) -> None:
        res, is_error, _ = self.srv._execute_tool("get_custom_gcode", {"key": "filament_start_gcode", "slot": 5})
        self.assertTrue(is_error, res)

    def test_get_presets_logs_process_name(self) -> None:
        snapshots = ({}, {"process_preset": "0.20mm Standard", "filament_slots": []}, {})
        with mock.patch.object(self.srv.controller, "capture_ui_snapshots", return_value=snapshots):
            summary = self.srv._execute_tool("get_presets", {})[2]
        self.assertIn("0.20mm Standard", summary)

    def test_get_presets_description_explains_slot_1(self) -> None:
        desc = next(t["description"] for t in server._TOOL_DEFINITIONS if t["name"] == "get_presets")
        self.assertIn("Slot 1 only", desc)


class PreflightTests(unittest.TestCase):
    def _run(
        self,
        fv: dict[str, Any] | None = None,
        obj: dict[str, Any] | None = None,
        slots: list[dict[str, Any]] | None = None,
        **preset_kw: Any,
    ) -> dict[str, dict[str, Any]]:
        flat = {"nozzle_diameter": "0.4", "layer_height": "0.2", "brim_type": "outer_only", **(fv or {})}
        objects = [{"name": "part", "bed_contact_mm2": 400, "size_z": 20, **(obj or {})}]
        presets_d = {"flat_values": flat, "filament_slots": slots or [self._slot(1, "PLA", 210, 60)], **preset_kw}
        res = run_preflight_checks({"objects": objects}, presets_d, lang="en")
        return {c["id"]: c for c in res["checks"]}

    @staticmethod
    def _slot(num: int, ftype: str, nozzle: int, bed: int, **kw: Any) -> dict[str, Any]:
        return {"slot": num, "name": ftype, "type": ftype, "nozzle_temp": str(nozzle), "bed_temp": str(bed), **kw}

    def test_baseline_is_clean(self) -> None:
        self.assertEqual(list(self._run()), ["all_clear"])

    def test_initial_layer_height(self) -> None:
        cid = "initial_layer_height_vs_nozzle"
        self.assertNotIn(cid, self._run({"initial_layer_print_height": "0.3"}))
        check = self._run({"initial_layer_print_height": "0.32"})[cid]
        self.assertEqual((check["level"], check["fix"][0]["value"]), ("warn", "0.2"))
        self.assertEqual(self._run({"initial_layer_print_height": "0.36"})[cid]["level"], "danger")
        small = self._run({"initial_layer_print_height": "0.2", "nozzle_diameter": "0.2", "layer_height": "0.1"})[cid]
        self.assertEqual((small["level"], small["fix"][0]["value"]), ("danger", "0.1"))

    def test_tiny_contact_warns_even_with_brim(self) -> None:
        cid = "tiny_bed_contact_with_brim"
        self.assertEqual(self._run(obj={"bed_contact_mm2": 5, "size_z": 50})[cid]["level"], "warn")
        self.assertNotIn(cid, self._run(obj={"bed_contact_mm2": 50, "size_z": 50}))
        self.assertNotIn(cid, self._run(obj={"bed_contact_mm2": 5, "size_z": 8}))
        for brim in ("no_brim", "auto_brim"):
            self.assertNotIn(cid, self._run({"brim_type": brim}, {"bed_contact_mm2": 5, "size_z": 50}))

    def test_upper_temperature_limits(self) -> None:
        cid = "temp_above_limit_s1"
        check = self._run(slots=[self._slot(1, "PETG", 380, 130)])[cid]
        self.assertEqual(check["level"], "danger")
        self.assertEqual([f["value"] for f in check["fix"]], ["240", "75"])
        self.assertNotIn(cid, self._run(slots=[self._slot(1, "PETG", 250, 80)]))
        # The filament's own range wins over the family default
        ranged = self._slot(1, "PETG", 265, 80, nozzle_temperature_range_high="260")
        self.assertEqual(self._run(slots=[ranged])[cid]["level"], "warn")
        ranged["nozzle_temperature_range_high"] = "270"
        self.assertNotIn(cid, self._run(slots=[ranged]))
        initial = self._slot(1, "PLA", 210, 60, nozzle_temp_initial="260")
        self.assertEqual(self._run(slots=[initial])[cid]["fix"][0]["key"], "nozzle_temperature_initial_layer")

    def test_modifier_and_support_filaments_are_active(self) -> None:
        slots = [self._slot(1, "PLA", 210, 60), self._slot(2, "ABS", 260, 100)]
        cid = "ams_material_clash"
        self.assertNotIn(cid, self._run(obj={"extruder_ids": [1]}, slots=slots))
        modifier = {"type": "ParameterModifier", "extruder_id": 2, "overrides": {}}
        self.assertIn(cid, self._run(obj={"extruder_ids": [1], "modifier_overrides": [modifier]}, slots=slots))
        blocker = {**modifier, "type": "SupportBlocker"}
        self.assertNotIn(cid, self._run(obj={"extruder_ids": [1], "modifier_overrides": [blocker]}, slots=slots))
        for enabled, expected in (("1", True), ("0", False)):
            got = self._run({"enable_support": enabled}, {"extruder_ids": [1]}, slots, support_interface_filament="2")
            self.assertEqual(cid in got, expected)
        # Modifier with OrcaSlicer's -1 extruder_id must still honor overrides["extruder"]
        mod_neg = {"type": "ParameterModifier", "extruder_id": -1, "overrides": {"extruder": "2"}}
        self.assertIn(cid, self._run(obj={"extruder_ids": [1], "modifier_overrides": [mod_neg]}, slots=slots))
        # PLA model + PETG support interface (classic breakaway combo) must not raise ams_material_clash
        petg_slots = [self._slot(1, "PLA", 210, 60), self._slot(2, "PETG", 240, 70)]
        self.assertNotIn(
            cid,
            self._run({"enable_support": "1"}, {"extruder_ids": [1]}, petg_slots, support_interface_filament="2"),
        )

    def test_shell_thickness(self) -> None:
        top, bottom = "thin_top_shell", "thin_bottom_shell"
        thin = self._run({"top_shell_layers": "2", "bottom_shell_layers": "2"})
        self.assertEqual((thin[top]["fix"][0]["value"], thin[bottom]["fix"][0]["value"]), ("4", "3"))
        for ok in (
            {"top_shell_layers": "3", "bottom_shell_layers": "3"},
            {"top_shell_layers": "0", "bottom_shell_layers": "0"},
            {"top_shell_layers": "2", "bottom_shell_layers": "2", "top_shell_thickness": "0.8", "bottom_shell_thickness": "0.6"},
            # First layer 0.20 + 4 * 0.08 = 0.52 mm >= 0.50 mm -> not thin
            {"layer_height": "0.08", "initial_layer_print_height": "0.2", "top_shell_layers": "7", "bottom_shell_layers": "5"},
        ):
            checks = self._run(ok)
            self.assertNotIn(top, checks, ok)
            self.assertNotIn(bottom, checks, ok)

    def test_abrasive_filament_on_soft_nozzle(self) -> None:
        cid = "abrasive_filament_soft_nozzle_s1"
        cf = [self._slot(1, "PLA-CF", 220, 60)]
        for nozzle in ("brass", "stainless_steel", "brass,stainless_steel"):
            self.assertIn(cid, self._run(slots=cf, nozzle_type=nozzle), nozzle)
        for nozzle in ("", "undefine", "hardened_steel", "brass,hardened_steel"):
            self.assertNotIn(cid, self._run(slots=cf, nozzle_type=nozzle), nozzle)
        self.assertNotIn(cid, self._run(nozzle_type="brass"))

    def test_disjoint_nozzle_ranges(self) -> None:
        slots = [
            self._slot(1, "PLA", 210, 60, nozzle_temperature_range_low="190", nozzle_temperature_range_high="220"),
            self._slot(2, "TPU", 230, 60, nozzle_temperature_range_low="225", nozzle_temperature_range_high="250"),
        ]
        self.assertIn("do not overlap", self._run(slots=slots)["ams_material_clash"]["detail"])
        slots[1]["nozzle_temperature_range_low"] = "200"
        self.assertNotIn("ams_material_clash", self._run(slots=slots))

    def test_ironing_on_organic(self) -> None:
        cid = "ironing_on_organic"
        organic = {"flat_top_mm2": 5, "flat_top_pct": 8}
        self.assertEqual(self._run({"ironing_type": "top"}, organic)[cid]["fix"][0]["value"], "no ironing")
        self.assertNotIn(cid, self._run({"ironing_type": "no ironing"}, organic))
        self.assertNotIn(cid, self._run({"ironing_type": "top"}, {"flat_top_mm2": 400, "flat_top_pct": 100}))
        self.assertNotIn(cid, self._run({"ironing_type": "top"}))

    def test_near_bed_islands(self) -> None:
        cid = "near_bed_islands"
        obj = {"near_bed_islands": [{"x": 0, "y": 0, "gap_mm": 0.8, "area_mm2": 20}]}
        self.assertEqual(self._run(obj=obj)[cid]["fix"][0]["key"], "enable_support")
        self.assertEqual(self._run({"enable_support": "1"}, obj)[cid]["fix"], [])


_BOX_TRIS = (
    np.array([
        [0, 2, 1], [0, 3, 2], [4, 5, 6], [4, 6, 7], [0, 1, 5], [0, 5, 4],
        [1, 2, 6], [1, 6, 5], [2, 3, 7], [2, 7, 6], [3, 0, 4], [3, 4, 7],
    ])
    if np is not None
    else None
)


def _box(lo: tuple[float, float, float], hi: tuple[float, float, float]) -> dict[str, Any]:
    (x0, y0, z0), (x1, y1, z1) = lo, hi
    verts = [(x0, y0, z0), (x1, y0, z0), (x1, y1, z0), (x0, y1, z0), (x0, y0, z1), (x1, y0, z1), (x1, y1, z1), (x0, y1, z1)]
    return {"vertices": np.array(verts), "triangles": _BOX_TRIS}


def _sphere(radius: float, steps: int = 40) -> dict[str, Any]:
    """Triangulated UV sphere with outward normals."""
    verts = [
        (radius * np.sin(t) * np.cos(p), radius * np.sin(t) * np.sin(p), radius * np.cos(t))
        for t in np.linspace(0, np.pi, steps + 1)
        for p in np.linspace(0, 2 * np.pi, steps, endpoint=False)
    ]
    tris = []
    for i in range(steps):
        for j in range(steps):
            a, b = i * steps + j, i * steps + (j + 1) % steps
            tris += [(a, a + steps, b), (b, a + steps, b + steps)]
    return {"vertices": np.array(verts), "triangles": np.array(tris)}


@unittest.skipIf(np is None, "numpy not installed")
class GeometryTests(unittest.TestCase):
    def _geo(self, *items: dict[str, Any]) -> dict[str, Any]:
        geo = geometry.analyze_object_meshes_numpy(list(items))
        assert geo is not None
        return geo

    def test_flat_top_share(self) -> None:
        box = self._geo(_box((0, 0, 0), (10, 20, 30)))
        self.assertEqual((box["flat_top_mm2"], box["flat_top_pct"]), (200.0, 100.0))
        self.assertLess(self._geo(_sphere(20.0))["flat_top_pct"], 20.0)

    def test_hanging_hoof_is_found(self) -> None:
        rear = _box((0, 0, 0), (10, 10, 20))
        body = _box((0, 0, 20), (40, 10, 30))
        islands = self._geo(rear, body, _box((30, 0, 1), (40, 10, 20)))["near_bed_islands"]
        self.assertEqual(len(islands), 1)
        self.assertEqual(islands[0]["gap_mm"], 1.0)
        self.assertAlmostEqual(islands[0]["x"], 35.0, delta=1.0)
        self.assertAlmostEqual(islands[0]["area_mm2"], 110.0, delta=15.0)

    def test_no_islands_for_grounded_connected_or_high_parts(self) -> None:
        rear = _box((0, 0, 0), (10, 10, 20))
        for other in (
            _box((30, 0, 0), (40, 10, 20)),  # stands on the bed
            _box((30, 0, 5), (40, 10, 20)),  # an ordinary overhang
            _box((10, 0, 1), (20, 10, 20)),  # grows out of the grounded part
        ):
            self.assertEqual(self._geo(rear, other)["near_bed_islands"], [])
        self.assertEqual(self._geo(_sphere(20.0))["near_bed_islands"], [])

    def test_scene_info_reports_islands(self) -> None:
        items = [_box((0, 0, 0), (10, 10, 20)), _box((30, 0, 1), (40, 10, 20))]
        snap = {
            "has_model": True,
            "objects": [{
                "index": 1, "raw_name": "horse", "inst_count": 1, "bbox_size": (40, 10, 20), "object_overrides": {},
                "modifier_overrides": [], "extruder_ids": [1], "triangles": 24, "mesh_errors": 0, "is_manifold": True,
                "has_modifiers": False, "support_painted": False, "seam_painted": False, "fallback_vol_cm3": 0.0,
                "numpy_vol_items": items,
            }],
        }
        with mock.patch.object(geometry, "snapshot_active_plate_meshes", return_value=snap):
            plate = geometry.inspect_plate_geometry("en")
        self.assertEqual(len(plate["objects"][0]["near_bed_islands"]), 1)
        self.assertTrue(any("do not touch the bed" in w["text"] for w in plate["warnings"]))


@unittest.skipIf(np is None, "numpy not installed")
class LegendTests(unittest.TestCase):
    def _png_size(self, res: dict[str, Any]) -> tuple[int, int]:
        self.assertTrue(res["ok"], res)
        return struct.unpack("!II", base64.b64decode(res["png_b64"])[16:24])

    def test_font_covers_legend_texts(self) -> None:
        for text, _ in (*_MESH_LEGEND, *_SLICE_LEGEND, ("SEAM", ())):
            self.assertEqual([ch for ch in text if ch != " " and ch not in _FONT_5X7], [], text)
        self.assertTrue(all(len(g) == 7 and all(len(r) == 5 for r in g) for g in _FONT_5X7.values()))

    def test_legend_wraps_and_shows_every_color(self) -> None:
        heights = []
        for width in (96, 800):
            out = append_legend(np.zeros((10, width, 3), dtype=np.uint8), _MESH_LEGEND, bg=(248,) * 3, fg=(0, 0, 0))
            self.assertEqual(out.shape[1], width)
            heights.append(out.shape[0])
            pixels = {tuple(p) for p in out[10:].reshape(-1, 3).tolist()}
            self.assertTrue({rgb for _, rgb in _MESH_LEGEND} <= pixels)
            self.assertTrue((out[10:, -1] == 248).all())  # no text cut at the right edge
        self.assertGreater(heights[0], heights[1])

    def test_rendered_pngs_include_legend(self) -> None:
        mesh = render_meshes_orthographic_png([[_box((0, 0, 0), (10, 10, 10))]], panel_size=160)
        self.assertEqual(self._png_size(mesh), (mesh["width"], mesh["height"]))
        self.assertGreater(mesh["height"], 160)
        plate = {"segments": [[0, 0, 0, 10, 10, 5, 1]], "bbox_min": [0, 0, 0], "bbox_max": [10, 10, 5]}
        sliced = render_slice_preview({"plates": [plate]}, views=["front"], panel_size=96)
        self.assertEqual(self._png_size(sliced), (96, sliced["height"]))
        self.assertGreater(sliced["height"], 96)


if __name__ == "__main__":
    unittest.main()
