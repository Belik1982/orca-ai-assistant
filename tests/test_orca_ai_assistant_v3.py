"""Comprehensive automated test suite for Orca AI Assistant v3.0.0.

Compatible with both ``pytest`` and ``python -m unittest discover -s tests -v``.
"""

from __future__ import annotations

import ast
import http.server
import json
import os
import re
import shutil
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import Any
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

import orca_ai_assistant.orca_bridge.geometry as geometry_mod
from orca_ai_assistant.controller.controller import (
    AssistantController,
    load_asset,
    load_ui_html,
)
from orca_ai_assistant.controller.settings_parser import extract_suggested_settings
from orca_ai_assistant.core.constants import (
    PLUGIN_ID,
    PLUGIN_VERSION,
    RETIRED_MODEL_MIGRATIONS,
    detect_default_language,
    norm_lang,
)
from orca_ai_assistant.core.storage import StorageManager
from orca_ai_assistant.orca_bridge.enums import (
    CUSTOM_GCODE_KEYS,
    ENUM_VALID_VALUES,
    FLAT_SETTING_INFO,
    normalize_and_validate_setting,
    normalize_setting_category,
)
from orca_ai_assistant.orca_bridge.gcode_analyzer import (
    compute_slice_delta,
    summarize_gcode_file,
    summarize_gcode_text,
)
from orca_ai_assistant.orca_bridge.gcode_codec import (
    escape_orca_string,
    escape_orca_strings_single,
    lint_custom_gcode,
    make_unified_diff,
    unescape_orca_string,
    unescape_orca_strings_single,
)
from orca_ai_assistant.orca_bridge.preflight import run_preflight_checks
from orca_ai_assistant.orca_bridge.presets import (
    apply_settings_to_orcaslicer,
    capture_full_preset_snapshot,
    inspect_slicer_presets,
    read_live_setting_value,
)
from orca_ai_assistant.orca_bridge.prompts import (
    DEFECT_CATALOG,
    build_context_markdown,
    calculate_calibration_values,
    get_system_prompt,
)
from orca_ai_assistant.providers.client import (
    CancelToken,
    _sanitize_anthropic_messages,
    fetch_provider_models,
    send_chat_completion,
)
from orca_ai_assistant.providers.registry import PROVIDER_PRESETS, is_chat_model

HAS_NUMPY = geometry_mod.np is not None
HAS_NODE = shutil.which("node") is not None


# ============================================================================
# Mock OrcaSlicer Host Infrastructure
# ============================================================================

class FakePresetObj:
    def __init__(self, name: str, values: dict[str, Any], is_dirty: bool = False) -> None:
        self.name = name
        self._values = dict(values)
        self.is_dirty = is_dirty

    def config_value(self, key: str) -> Any:
        return self._values.get(key)

    def config_keys(self) -> list[str]:
        return list(self._values.keys())


class FakePresetTransaction:
    def __init__(self, store: dict[str, Any], fail_keys: set[str] | None = None) -> None:
        self._store = store
        self._fail_keys = fail_keys or set()
        self._staged: dict[str, str] = {}

    def set(self, key: str, value: str) -> None:
        self._staged[key] = value

    def commit(self) -> None:
        # Mirror OrcaSlicer.dll all-or-nothing batch validation on commit()
        for k in self._staged:
            if k in self._fail_keys:
                raise RuntimeError(f"OrcaSlicer rejected invalid key/value: {k}={self._staged[k]}")
        self._store.update(self._staged)


class FakePresetEditor:
    def __init__(self, targets: dict[int, dict[str, Any]], fail_keys: set[str] | None = None) -> None:
        self._targets = targets
        self._fail_keys = fail_keys or set()
        self.begin_calls: list[int] = []

    def begin_update(self, slot: int = 0) -> FakePresetTransaction:
        self.begin_calls.append(slot)
        store = self._targets.setdefault(slot, {})
        return FakePresetTransaction(store, fail_keys=self._fail_keys)


class FakeOrcaEnvironment:
    """In-memory mock of ``orca`` / ``orca.host`` matching OrcaSlicer 2.5.2 APIs."""

    def __init__(self, fail_keys: set[str] | None = None) -> None:
        self.fail_keys = set(fail_keys or ())
        self.process_values: dict[str, Any] = {
            "layer_height": "0.2",
            "initial_layer_print_height": "0.2",
            "wall_loops": "3",
            "top_shell_layers": "4",
            "bottom_shell_layers": "4",
            "sparse_infill_density": "15%",
            "sparse_infill_pattern": "gyroid",
            "enable_support": "0",
            "support_type": "normal(auto)",
            "brim_type": "no_brim",
            "wall_generator": "arachne",
            "outer_wall_speed": "120",
            "inner_wall_speed": "150",
            "sparse_infill_speed": "180",
            "default_acceleration": "3000",
        }
        self.printer_values: dict[str, Any] = {
            "printer_model": "Bambu Lab X1C",
            "gcode_flavor": "marlin2",
            "nozzle_diameter": "0.4",
            "curr_bed_type": "Textured PEI Plate",
            "retraction_length": "0.8",
            "z_hop_types": "Auto Lift",
            "machine_start_gcode": escape_orca_string("G28 ; home all\nG1 Z5 F3000\nM109 S[nozzle_temperature_initial_layer]"),
            "machine_end_gcode": escape_orca_string("M104 S0 ; nozzle off\nM140 S0 ; bed off\nG28 X Y"),
            "layer_change_gcode": escape_orca_string(";LAYER:[layer_num]"),
        }
        self.filament_slots: dict[int, dict[str, Any]] = {
            1: {
                "filament_type": "PLA",
                "filament_vendor": "Bambu",
                "nozzle_temperature": "215",
                "nozzle_temperature_initial_layer": "220",
                "hot_plate_temp": "55",
                "textured_plate_temp": "55",
                "filament_flow_ratio": "0.98",
                "filament_max_volumetric_speed": "21",
                "enable_pressure_advance": "1",
                "pressure_advance": "0.02",
                "fan_max_speed": "100",
                "fan_min_speed": "80",
                "close_fan_the_first_x_layers": "1",
                "slow_down_for_layer_cooling": "1",
                "filament_start_gcode": escape_orca_strings_single("; PLA Slot 1 start\nM900 K0.02 ; PA"),
                "filament_end_gcode": escape_orca_strings_single("; PLA Slot 1 end"),
            },
            2: {
                "filament_type": "PETG",
                "filament_vendor": "eSUN",
                "nozzle_temperature": "245",
                "nozzle_temperature_initial_layer": "250",
                "hot_plate_temp": "75",
                "textured_plate_temp": "75",
                "filament_flow_ratio": "0.95",
                "filament_max_volumetric_speed": "14",
                "enable_pressure_advance": "1",
                "pressure_advance": "0.035",
                "fan_max_speed": "60",
                "fan_min_speed": "30",
                "close_fan_the_first_x_layers": "2",
                "slow_down_for_layer_cooling": "1",
                "filament_start_gcode": escape_orca_strings_single("; PETG Slot 2 start\nM900 K0.035 ; PA"),
                "filament_end_gcode": escape_orca_strings_single("; PETG Slot 2 end"),
            },
            3: {
                "filament_type": "PLA",
                "filament_vendor": "Sunlu",
                "nozzle_temperature": "210",
                "nozzle_temperature_initial_layer": "215",
                "hot_plate_temp": "60",
                "textured_plate_temp": "60",
                "filament_flow_ratio": "0.97",
                "filament_max_volumetric_speed": "18",
                "enable_pressure_advance": "0",
                "pressure_advance": "0.025",
                "fan_max_speed": "100",
                "fan_min_speed": "70",
                "close_fan_the_first_x_layers": "1",
                "slow_down_for_layer_cooling": "1",
                "filament_start_gcode": escape_orca_strings_single("; Slot 3 start\nM900 K0.025"),
                "filament_end_gcode": escape_orca_strings_single("; Slot 3 end"),
            },
            4: {
                "filament_type": "TPU",
                "filament_vendor": "Generic",
                "nozzle_temperature": "225",
                "nozzle_temperature_initial_layer": "230",
                "hot_plate_temp": "40",
                "textured_plate_temp": "40",
                "filament_flow_ratio": "1.02",
                "filament_max_volumetric_speed": "3.5",
                "enable_pressure_advance": "0",
                "pressure_advance": "0",
                "fan_max_speed": "80",
                "fan_min_speed": "50",
                "close_fan_the_first_x_layers": "1",
                "slow_down_for_layer_cooling": "1",
                "filament_start_gcode": "",
                "filament_end_gcode": "",
            },
        }
        self.filament_names = ["Bambu PLA Basic", "eSUN PETG Black", "Sunlu PLA Matte", "Generic TPU 95A"]

        self.process_editor = FakePresetEditor({0: self.process_values}, fail_keys=self.fail_keys)
        self.printer_editor = FakePresetEditor({0: self.printer_values}, fail_keys=self.fail_keys)
        self.filament_editor = FakePresetEditor(self.filament_slots, fail_keys=self.fail_keys)

        self.notifications: list[tuple[Any, ...]] = []
        self.orca = self._build_orca_module()

    def _build_orca_module(self) -> types.SimpleNamespace:
        env = self

        class _Bundle:
            def current_printer_preset(self) -> FakePresetObj:
                return FakePresetObj("Bambu Lab X1C 0.4 nozzle", env.printer_values)

            def current_process_preset(self) -> FakePresetObj:
                return FakePresetObj("0.20mm Standard @BBL X1C", env.process_values)

            def current_filament_preset_names(self) -> list[str]:
                return list(env.filament_names)

            def current_filament_presets(self) -> list[FakePresetObj]:
                return [
                    FakePresetObj(env.filament_names[i - 1], env.filament_slots[i])
                    for i in sorted(env.filament_slots)
                ]

            def full_config_value(self, key: str) -> Any:
                if key in env.process_values:
                    return env.process_values[key]
                if key in env.printer_values:
                    return env.printer_values[key]
                if key in env.filament_slots[1]:
                    return env.filament_slots[1][key]
                return None

        bundle = _Bundle()
        preset_ns = types.SimpleNamespace(
            process=self.process_editor,
            printer=self.printer_editor,
            filament=self.filament_editor,
        )
        ui_ns = types.SimpleNamespace(
            NotificationLevel=types.SimpleNamespace(Warning=5, Info=1),
            push_notification=lambda *args: env.notifications.append(args),
        )
        host_ns = types.SimpleNamespace(
            preset_bundle=lambda: bundle,
            preset=preset_ns,
            ui=ui_ns,
            app_info=lambda: {"version": "2.5.2", "build": "test", "language": "en_US", "mode": "dark"},
            selected_printer=lambda: {"model_id": "X1C", "connection": "lan", "online": True, "connected": True},
        )
        return types.SimpleNamespace(host=host_ns)


class RecordingView:
    def __init__(self, open_state: bool = True) -> None:
        self.messages: list[dict[str, Any]] = []
        self._open = open_state

    def is_open(self) -> bool:
        return self._open

    def post_message(self, payload: dict[str, Any]) -> None:
        if not self._open:
            raise RuntimeError("View is closed")
        self.messages.append(payload)


def _wait_until(predicate, timeout: float = 4.0, interval: float = 0.02) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return bool(predicate())


# ============================================================================
# 1. Cross-Layer IPC, Locale & Import Contract Audit
# ============================================================================

class TestCrossLayerContracts(unittest.TestCase):
    def test_every_frontend_send_action_handled_in_controller(self) -> None:
        ui_dir = SRC_DIR / "orca_ai_assistant" / "ui"
        app_js = (ui_dir / "app.js").read_text(encoding="utf-8")
        tpl_html = (ui_dir / "template.html").read_text(encoding="utf-8")
        ctrl_py = (SRC_DIR / "orca_ai_assistant" / "controller" / "controller.py").read_text(encoding="utf-8")

        js_actions = set(re.findall(r'sendAction\(\s*["\']([^"\']+)["\']', app_js))
        html_actions = set(re.findall(r'sendAction\(\s*["\']([^"\']+)["\']', tpl_html))
        all_ui_actions = js_actions | html_actions

        py_actions = set(re.findall(r'action\s*==\s*["\']([^"\']+)["\']', ctrl_py))
        for m in re.finditer(r"action\s+in\s*\(([^)]+)\)", ctrl_py):
            py_actions.update(re.findall(r'["\']([^"\']+)["\']', m.group(1)))

        missing = sorted(all_ui_actions - py_actions)
        self.assertEqual(missing, [], f"UI actions missing in controller.py: {missing}")

        # Verify critical payload field names exist on both sides
        required_fields = [
            "allow_gcode",
            "include_gcode",
            "request_id",
            "chat_id",
            "card_id",
            "record_id",
            "snap_id",
            "stage",
            "measurements",
            "slot",
            "symptom_id",
            "ask_ai",
            "key_source",
            "compact_context",
        ]
        for field in required_fields:
            self.assertIn(field, app_js, f"Expected payload field '{field}' in app.js")
            self.assertIn(field, ctrl_py, f"Expected payload field '{field}' in controller.py")

    def test_every_controller_emitted_type_handled_in_frontend(self) -> None:
        app_js = (SRC_DIR / "orca_ai_assistant" / "ui" / "app.js").read_text(encoding="utf-8")
        ctrl_py = (SRC_DIR / "orca_ai_assistant" / "controller" / "controller.py").read_text(encoding="utf-8")

        py_types = set(re.findall(r'"type"\s*:\s*"([^"]+)"', ctrl_py))
        js_types = set(re.findall(r'msg\.type\s*===\s*"([^"]+)"', app_js))

        self.assertEqual(sorted(py_types - js_types), [], "Controller emitted types missing in app.js")
        self.assertEqual(sorted(js_types - py_types), [], "Frontend handles unknown types not emitted by controller")

    def test_locales_valid_parity_and_all_ui_keys_present(self) -> None:
        loc_dir = SRC_DIR / "orca_ai_assistant" / "assets" / "locales"
        locales: dict[str, dict[str, str]] = {}
        for code in ("ru", "uk", "en"):
            data = json.loads((loc_dir / f"{code}.json").read_text(encoding="utf-8"))
            self.assertIsInstance(data, dict)
            self.assertGreater(len(data), 250)
            locales[code] = data

        self.assertEqual(set(locales["en"]), set(locales["ru"]))
        self.assertEqual(set(locales["en"]), set(locales["uk"]))

        ui_dir = SRC_DIR / "orca_ai_assistant" / "ui"
        html = (ui_dir / "template.html").read_text(encoding="utf-8")
        app_js = (ui_dir / "app.js").read_text(encoding="utf-8")
        md_js = (ui_dir / "markdown.js").read_text(encoding="utf-8")

        used_keys: set[str] = set()
        used_keys.update(re.findall(r'data-i18n(?:-(?:placeholder|title))?="([^"]+)"', html))
        for k in re.findall(r'\bt\(\s*["\']([^"\']+)["\']', app_js):
            if not k.endswith("_"):
                used_keys.add(k)
        used_keys.update(re.findall(r'_mdLabel\(\s*["\']([^"\']+)["\']', md_js))
        used_keys.update(re.findall(r'i18n:\s*["\']([^"\']+)["\']', app_js))
        used_keys.update(re.findall(r'descKey:\s*["\']([^"\']+)["\']', app_js))
        for defect in DEFECT_CATALOG:
            used_keys.add(f"def_name_{defect['id']}")
            used_keys.add(f"def_desc_{defect['id']}")

        for code in ("ru", "uk", "en"):
            missing = sorted(used_keys - set(locales[code]))
            self.assertEqual(missing, [], f"Missing i18n keys in {code}.json: {missing}")

    def test_icon_svg_and_cross_module_imports(self) -> None:
        svg_text = load_asset("assets/icon.svg")
        root = ET.fromstring(svg_text)
        self.assertTrue(root.tag.endswith("svg"))

        pkg_root = SRC_DIR / "orca_ai_assistant"
        for py_file in sorted(pkg_root.rglob("*.py")):
            if "__pycache__" in py_file.parts:
                continue
            ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))

        # Verify all submodules import cleanly
        import importlib

        for mod_name in (
            "orca_ai_assistant",
            "orca_ai_assistant.core",
            "orca_ai_assistant.core.constants",
            "orca_ai_assistant.core.storage",
            "orca_ai_assistant.providers",
            "orca_ai_assistant.providers.registry",
            "orca_ai_assistant.providers.client",
            "orca_ai_assistant.orca_bridge",
            "orca_ai_assistant.orca_bridge.enums",
            "orca_ai_assistant.orca_bridge.gcode_codec",
            "orca_ai_assistant.orca_bridge.presets",
            "orca_ai_assistant.orca_bridge.geometry",
            "orca_ai_assistant.orca_bridge.preflight",
            "orca_ai_assistant.orca_bridge.gcode_analyzer",
            "orca_ai_assistant.orca_bridge.prompts",
            "orca_ai_assistant.controller",
            "orca_ai_assistant.controller.settings_parser",
            "orca_ai_assistant.controller.controller",
        ):
            mod = importlib.import_module(mod_name)
            self.assertIsNotNone(mod)


# ============================================================================
# 2. User Bug #1 — Custom G-code Access, Codec, Safety Linter & Gate
# ============================================================================

class TestCustomGcodeBug1(unittest.TestCase):
    def test_costring_and_costrings_roundtrip_and_semicolon_quoting(self) -> None:
        raw_printer = 'G28 ; home axes\nM117 "Printing"\n; literal backslash \\n check\nG1 Z5 F3000'
        encoded_str = escape_orca_string(raw_printer)
        self.assertNotIn("\n", encoded_str)
        self.assertIn("\\n", encoded_str)
        self.assertIn("\\\\n", encoded_str)
        self.assertEqual(unescape_orca_string(encoded_str), raw_printer)

        # coStrings MUST wrap in double quotes so OrcaSlicer never splits on G-code ';' comments!
        raw_filament = '; filament start; keep semicolon\nM900 K0.03 ; PA\nM106 S0'
        encoded_vec = escape_orca_strings_single(raw_filament)
        self.assertTrue(encoded_vec.startswith('"') and encoded_vec.endswith('"'))
        self.assertEqual(unescape_orca_strings_single(encoded_vec), raw_filament)

        # Ensure key metadata distinguishes coString vs coStrings
        self.assertFalse(CUSTOM_GCODE_KEYS["machine_start_gcode"]["is_vector"])
        self.assertTrue(CUSTOM_GCODE_KEYS["filament_start_gcode"]["is_vector"])
        self.assertTrue(CUSTOM_GCODE_KEYS["filament_end_gcode"]["is_vector"])

    def test_static_gcode_safety_linter_and_unified_diff(self) -> None:
        # Empty wipe -> danger
        empty_w = lint_custom_gcode("machine_start_gcode", "   \n  ", lang="en", old_text="G28")
        self.assertTrue(any(w["level"] == "danger" for w in empty_w))

        # Motion before G28 -> danger
        crash_w = lint_custom_gcode("machine_start_gcode", "G1 X50 Y50 F3000\nG28", lang="en")
        self.assertTrue(any(w["level"] == "danger" and "BEFORE" in w["text"] for w in crash_w))

        # Missing G28 -> danger
        no_home_w = lint_custom_gcode("machine_start_gcode", "M104 S210\nM140 S60", lang="en")
        self.assertTrue(any(w["level"] == "danger" and "G28" in w["text"] for w in no_home_w))

        # Safe start G-code -> 0 warnings
        safe_start = lint_custom_gcode("machine_start_gcode", "G28 ; home\nG1 Z5 F3000\nM109 S215", lang="en")
        self.assertEqual(safe_start, [])

        # End G-code missing heaters off -> danger (nozzle) + warn (bed)
        unsafe_end = lint_custom_gcode("machine_end_gcode", "G1 Z100 F3000\nM84", lang="en")
        levels = {w["level"] for w in unsafe_end}
        self.assertIn("danger", levels)
        self.assertIn("warn", levels)

        # Safe end G-code -> 0 warnings
        safe_end = lint_custom_gcode("machine_end_gcode", "M104 S0\nM140 S0\nG28 X Y", lang="en")
        self.assertEqual(safe_end, [])

        # Extreme temperatures -> danger for both nozzle >320 and bed >130
        hot_w = lint_custom_gcode("machine_start_gcode", "G28\nM109 S360\nM190 S150", lang="en")
        danger_texts = [w["text"] for w in hot_w if w["level"] == "danger"]
        self.assertTrue(any("360" in t for t in danger_texts))
        self.assertTrue(any("150" in t for t in danger_texts))

        # Unbalanced OrcaSlicer brackets -> warn
        br_w = lint_custom_gcode("layer_change_gcode", ";LAYER:[layer_num\n{if layer_num > 1", lang="en")
        self.assertEqual(len(br_w), 2)
        self.assertTrue(all(w["level"] == "warn" for w in br_w))

        # Unified diff
        diff = make_unified_diff("G28\nG1 Z5", "G28\nG29\nG1 Z5", label="machine_start_gcode")
        self.assertIn("--- machine_start_gcode (current)", diff)
        self.assertIn("+++ machine_start_gcode (proposed)", diff)
        self.assertIn("+G29", diff)
        self.assertEqual(make_unified_diff("G28", "G28"), "")

    def test_gcode_read_parse_and_allow_gcode_safety_gate(self) -> None:
        env = FakeOrcaEnvironment()
        with tempfile.TemporaryDirectory() as td, \
             mock.patch("orca_ai_assistant.orca_bridge.presets.orca", env.orca), \
             mock.patch("orca_ai_assistant.controller.controller.orca", env.orca):
            presets = inspect_slicer_presets("en", include_gcode=True)
            self.assertIn("G28 ; home all\nG1 Z5 F3000", presets["custom_gcode"]["machine_start_gcode"])
            self.assertIn("M104 S0", presets["custom_gcode"]["machine_end_gcode"])
            self.assertIn(";LAYER:[layer_num]", presets["custom_gcode"]["layer_change_gcode"])
            self.assertIn("M900 K0.035 ; PA", presets["filament_slots"][1]["start_gcode"])

            # Parse block containing multiline raw newline & trailing comma in custom G-code
            ai_reply = (
                "Here is the updated start G-code:\n"
                "```orca-settings\n"
                "[\n"
                '  {"category": "printer", "key": "machine_start_gcode", '
                '"value": "G28 ; home\nG29 ; bed mesh\nG1 Z5 F3000", "reason": "Add bed mesh"},\n'
                '  {"category": "filament", "slot": 2, "key": "filament_start_gcode", '
                '"value": "; PETG S2\nM900 K0.04 ; tuned", "reason": "Tune PA"},\n'
                "]\n"
                "```"
            )
            parsed = extract_suggested_settings(ai_reply, presets, lang="en")
            self.assertEqual(parsed["parse_error"], "")
            self.assertEqual(parsed["suggestions"], [])
            self.assertEqual(len(parsed["gcode_changes"]), 2)
            self.assertIn("+G29 ; bed mesh", parsed["gcode_changes"][0]["diff"])
            self.assertEqual(parsed["gcode_changes"][1]["slot"], 2)

            # Controller allow_gcode gate
            ctrl = AssistantController(storage=StorageManager(td))
            view = RecordingView()
            ctrl.register_page(view)

            # 1) Blocked when allow_gcode=False
            ctrl.handle_message_on_ui(
                {
                    "action": "apply_settings",
                    "changes": parsed["gcode_changes"],
                    "allow_gcode": False,
                    "card_id": "gc_0",
                },
                source_view=view,
            )
            self.assertTrue(_wait_until(lambda: any(m.get("type") == "settings_applied" for m in view.messages)))
            blocked = [m for m in view.messages if m.get("type") == "settings_applied"][-1]
            self.assertFalse(blocked["ok"])
            self.assertTrue(blocked.get("gcode_confirmation_required"))
            self.assertNotIn("G29", unescape_orca_string(env.printer_values["machine_start_gcode"]))

            # 2) Allowed when allow_gcode=True
            view.messages.clear()
            ctrl.handle_message_on_ui(
                {
                    "action": "apply_settings",
                    "changes": parsed["gcode_changes"],
                    "allow_gcode": True,
                    "card_id": "gc_0",
                },
                source_view=view,
            )
            self.assertTrue(_wait_until(lambda: any(m.get("type") == "settings_applied" for m in view.messages)))
            applied_evt = [m for m in view.messages if m.get("type") == "settings_applied"][-1]
            self.assertTrue(applied_evt["ok"])
            self.assertEqual(applied_evt["card_id"], "gc_0")
            self.assertTrue(applied_evt["record_id"])
            self.assertIn("G29 ; bed mesh", unescape_orca_string(env.printer_values["machine_start_gcode"]))
            # Verify coStrings slot 2 was quoted with ";" intact!
            raw_slot2_wire = env.filament_slots[2]["filament_start_gcode"]
            self.assertTrue(raw_slot2_wire.startswith('"') and raw_slot2_wire.endswith('"'))
            self.assertEqual(unescape_orca_strings_single(raw_slot2_wire), "; PETG S2\nM900 K0.04 ; tuned")


# ============================================================================
# 3. User Bug #2 — Dock Panel UX & View Isolation
# ============================================================================

class TestDockPanelBug2(unittest.TestCase):
    def test_load_ui_html_dock_vs_page_and_no_placeholders(self) -> None:
        dock_html = load_ui_html("dock")
        page_html = load_ui_html("page")

        self.assertIn('data-view="dock"', dock_html)
        self.assertIn('data-view="page"', page_html)

        for placeholder in (
            "__VIEW_MODE__",
            "__INLINE_CSS__",
            "__INLINE_LOCALES__",
            "__INLINE_MARKDOWN_JS__",
            "__INLINE_APP_JS__",
        ):
            self.assertNotIn(placeholder, dock_html)
            self.assertNotIn(placeholder, page_html)

        # Dock controls present
        self.assertIn('id="btnDockNewChat"', dock_html)
        self.assertIn('onclick="createNewChat()"', dock_html)
        self.assertIn('id="btnDockHistory"', dock_html)
        self.assertIn('id="historyDrawer"', dock_html)
        self.assertIn('id="drawerSessionList"', dock_html)

        # CSS hides redundant Dock button and desktop chrome in dock mode
        self.assertRegex(dock_html, r'html\[data-view="dock"\][^{]*#btnOpenDock[^{]*\{\s*display:\s*none\s*!important;')
        self.assertIn('html[data-view="dock"] .dock-header { display: flex; }', dock_html)
        self.assertIn('html[data-view="dock"] .settings-stacked-list { display: flex; }', dock_html)

    def test_tab_and_dock_init_isolation_and_dead_view_pruning(self) -> None:
        with tempfile.TemporaryDirectory() as td, \
             mock.patch("orca_ai_assistant.controller.controller.inspect_plate_geometry", return_value={"has_model": False, "objects": [], "warnings": []}), \
             mock.patch("orca_ai_assistant.controller.controller.inspect_slicer_presets", return_value={"groups": {}, "flat_values": {}, "filament_slots": [], "custom_gcode": {}}):
            ctrl = AssistantController(storage=StorageManager(td))
            page_view = RecordingView(open_state=True)
            dock_view = RecordingView(open_state=True)
            dead_view = RecordingView(open_state=False)

            ctrl.register_page(page_view)
            ctrl.register_page(dead_view)
            ctrl._dock_panel = dock_view

            # Dock sends init -> ONLY dock receives full_state (page stream is never wiped!)
            ctrl.handle_message_on_ui({"action": "init"}, source_view=dock_view)
            self.assertEqual(len(dock_view.messages), 1)
            self.assertEqual(dock_view.messages[0]["type"], "full_state")
            self.assertEqual(len(page_view.messages), 0)

            # save_settings broadcasts to all open views and prunes dead views
            ctrl.handle_message_on_ui({"action": "save_settings", "settings": {"compact_context": False}}, source_view=dock_view)
            self.assertEqual(len(page_view.messages), 1)
            self.assertEqual(page_view.messages[0]["type"], "settings_updated")
            self.assertNotIn(dead_view, ctrl._page_views)


# ============================================================================
# 4. User Bug #3 — Enum Normalization, Batch Fallback & Undo
# ============================================================================

class TestEnumValidationAndUndoBug3(unittest.TestCase):
    def test_enum_normalization_category_and_rejection(self) -> None:
        self.assertGreaterEqual(len(ENUM_VALID_VALUES), 24)
        self.assertEqual(FLAT_SETTING_INFO["slow_down_for_layer_cooling"]["category"], "filament")
        self.assertEqual(normalize_setting_category("slow_down_for_layer_cooling", "process"), "filament")

        val, note, err = normalize_and_validate_setting("sparse_infill_pattern", "cross_hatch")
        self.assertEqual(val, "crosshatch")
        self.assertIsNotNone(note)
        self.assertIsNone(err)

        val, note, err = normalize_and_validate_setting("support_type", "tree")
        self.assertEqual(val, "tree(auto)")
        self.assertIsNone(err)

        val, note, err = normalize_and_validate_setting("support_type", "normal")
        self.assertEqual(val, "normal(auto)")
        self.assertIsNone(err)

        val, _, err = normalize_and_validate_setting("z_hop_types", "auto_lift")
        self.assertEqual(val, "Auto Lift")
        self.assertIsNone(err)

        val, _, err = normalize_and_validate_setting("sparse_infill_density", "25")
        self.assertEqual(val, "25%")
        self.assertIsNone(err)

        val, _, err = normalize_and_validate_setting("fan_max_speed", "85%")
        self.assertEqual(val, "85")
        self.assertIsNone(err)

        val, _, err = normalize_and_validate_setting("enable_support", "true")
        self.assertEqual(val, "1")
        self.assertIsNone(err)

        # Unknown enum rejected with valid list
        _, _, err = normalize_and_validate_setting("sparse_infill_pattern", "magical_unicorn_pattern")
        self.assertIsNotNone(err)
        self.assertIn("crosshatch", err or "")

        # Deprecated key rejected
        _, _, err = normalize_and_validate_setting("overhang_speed_classic", "1")
        self.assertIsNotNone(err)
        self.assertIn("enable_overhang_speed", err or "")

    def test_batch_rollback_per_key_fallback_and_undo_apply(self) -> None:
        # Force OrcaSlicer commit() to reject 'wall_loops' while accepting other process keys
        env = FakeOrcaEnvironment(fail_keys={"wall_loops"})
        with tempfile.TemporaryDirectory() as td, \
             mock.patch("orca_ai_assistant.orca_bridge.presets.orca", env.orca), \
             mock.patch("orca_ai_assistant.controller.controller.orca", env.orca):
            res = apply_settings_to_orcaslicer(
                [
                    {"category": "process", "key": "sparse_infill_pattern", "value": "cross_hatch"},
                    {"category": "process", "key": "support_type", "value": "tree"},
                    {"category": "process", "key": "wall_loops", "value": "4"},
                ],
                lang="en",
            )
            # Valid keys committed via per-key fallback; bad key reported in errors
            self.assertFalse(res["ok"])
            applied_keys = {a["key"] for a in res["applied"]}
            self.assertEqual(applied_keys, {"sparse_infill_pattern", "support_type"})
            self.assertEqual(env.process_values["sparse_infill_pattern"], "crosshatch")
            self.assertEqual(env.process_values["support_type"], "tree(auto)")
            self.assertEqual(env.process_values["wall_loops"], "3")  # unchanged
            self.assertTrue(any("wall_loops" in e for e in res["errors"]))
            self.assertEqual(len(res["rollback_changes"]), 2)

            # Now test full controller apply + undo_apply + snapshot save/restore
            env.fail_keys.clear()
            env.process_editor._fail_keys.clear()
            ctrl = AssistantController(storage=StorageManager(td))
            view = RecordingView()
            ctrl.register_page(view)

            # Save snapshot before changes
            ctrl.handle_message_on_ui({"action": "save_snapshot", "name": "Baseline"}, source_view=view)
            snaps = ctrl.storage.get_snapshots()
            self.assertEqual(len(snaps), 1)
            snap_id = snaps[0]["id"]

            # Apply change
            view.messages.clear()
            ctrl.handle_message_on_ui(
                {
                    "action": "apply_settings",
                    "changes": [{"category": "process", "key": "layer_height", "value": "0.12"}],
                    "card_id": "sug_0",
                },
                source_view=view,
            )
            self.assertTrue(_wait_until(lambda: any(m.get("type") == "settings_applied" for m in view.messages)))
            self.assertEqual(env.process_values["layer_height"], "0.12")
            rec_id = [m for m in view.messages if m.get("type") == "settings_applied"][-1]["record_id"]
            self.assertTrue(rec_id)

            # Undo by record_id -> restores 0.2
            view.messages.clear()
            ctrl.handle_message_on_ui({"action": "undo_apply", "record_id": rec_id}, source_view=view)
            self.assertTrue(_wait_until(lambda: any(m.get("type") == "settings_applied" and m.get("undone") for m in view.messages)))
            self.assertEqual(env.process_values["layer_height"], "0.2")

            # Mutate then restore snapshot -> restores Baseline
            env.process_values["layer_height"] = "0.28"
            view.messages.clear()
            ctrl.handle_message_on_ui({"action": "restore_snapshot", "snap_id": snap_id}, source_view=view)
            self.assertTrue(_wait_until(lambda: any(m.get("type") == "settings_applied" for m in view.messages)))
            self.assertEqual(env.process_values["layer_height"], "0.2")

            # Delete snapshot
            ctrl.handle_message_on_ui({"action": "delete_snapshot", "snap_id": snap_id}, source_view=view)
            self.assertEqual(ctrl.storage.get_snapshots(), [])


# ============================================================================
# 5. P0 Critical Fixes (Busy Lock, Stream Isolation, CancelToken, Fast Clicks, AMS, Capability Names)
# ============================================================================

class TestP0CriticalFixes(unittest.TestCase):
    def test_zero_geometry_scans_on_fast_ui_clicks(self) -> None:
        with tempfile.TemporaryDirectory() as td, \
             mock.patch("orca_ai_assistant.controller.controller.inspect_plate_geometry") as mock_geo, \
             mock.patch("orca_ai_assistant.controller.controller.inspect_slicer_presets", return_value={"groups": {}, "flat_values": {}, "filament_slots": [], "custom_gcode": {}}):
            ctrl = AssistantController(storage=StorageManager(td))
            view = RecordingView()
            ctrl.register_page(view)

            fast_actions = [
                {"action": "save_settings", "settings": {"compact_context": True}},
                {"action": "new_chat", "title": "Chat 2"},
                {"action": "rename_chat", "chat_id": ctrl.storage.get_chats()["active_id"], "title": "Renamed"},
                {"action": "select_chat", "chat_id": ctrl.storage.get_chats()["sessions"][0]["id"]},
                {"action": "clear_chat"},
                {"action": "delete_chat", "chat_id": ctrl.storage.get_chats()["sessions"][0]["id"]},
                {"action": "stop_generation"},
                {"action": "calc_calibration", "stage": "flow_rate", "slot": 1, "measurements": {"old_flow": 0.98, "modifier": 5}},
                {"action": "save_snapshot", "name": "FastSnap"},
            ]
            for msg in fast_actions:
                ctrl.handle_message_on_ui(msg, source_view=view)

            self.assertEqual(mock_geo.call_count, 0, "Fast UI clicks must NEVER trigger inspect_plate_geometry()")

    def test_active_request_id_busy_lock_and_midstream_chat_switch_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as td, \
             mock.patch("orca_ai_assistant.controller.controller.inspect_plate_geometry", return_value={"has_model": False, "objects": [], "warnings": []}), \
             mock.patch("orca_ai_assistant.controller.controller.inspect_slicer_presets", return_value={"groups": {}, "flat_values": {}, "filament_slots": [], "custom_gcode": {}}):
            storage = StorageManager(td)
            storage.update_settings({"provider": "openai", "model": "gpt-5.2", "api_keys": {"openai": "sk-test"}})
            chat_a = storage.get_chats()["active_id"]
            chat_b, _ = storage.create_chat("Chat B")
            # Switch back to Chat A before sending
            chats = storage.get_chats()
            chats["active_id"] = chat_a
            storage.save_chats(chats)

            ctrl = AssistantController(storage=storage)
            view = RecordingView()
            ctrl.register_page(view)

            stream_started = threading.Event()
            allow_finish = threading.Event()

            def fake_completion(**kwargs: Any) -> dict[str, Any]:
                on_chunk = kwargs.get("on_chunk")
                if callable(on_chunk):
                    on_chunk("Partial chunk for A")
                stream_started.set()
                allow_finish.wait(timeout=3.0)
                return {
                    "ok": True,
                    "reply": "Final reply strictly for Chat A",
                    "reasoning": "",
                    "model": "gpt-5.2",
                    "usage": {"input_tokens": 120, "output_tokens": 45},
                }

            with mock.patch("orca_ai_assistant.controller.controller.send_chat_completion", side_effect=fake_completion):
                ctrl.handle_message_on_ui(
                    {"action": "send_chat", "text": "Hello A", "chat_id": chat_a, "request_id": "req_A1", "attach_context": False},
                    source_view=view,
                )
                self.assertTrue(stream_started.wait(timeout=2.0))

                # Initial chats_updated MUST carry active_request_id == "req_A1" (P0 #1 busy lock!)
                first_upd = [m for m in view.messages if m.get("type") == "chats_updated"][0]
                self.assertEqual(first_upd["active_request_id"], "req_A1")

                # Stream chunk MUST carry request_id & chat_id == chat_a
                chunks = [m for m in view.messages if m.get("type") == "stream_chunk"]
                self.assertTrue(chunks)
                self.assertEqual(chunks[0]["request_id"], "req_A1")
                self.assertEqual(chunks[0]["chat_id"], chat_a)

                # User switches to Chat B MID-STREAM!
                ctrl.handle_message_on_ui({"action": "select_chat", "chat_id": chat_b}, source_view=view)
                switch_upd = [m for m in view.messages if m.get("type") == "chats_updated"][-1]
                self.assertEqual(switch_upd["chats"]["active_id"], chat_b)
                self.assertEqual(switch_upd["active_request_id"], "")

                # Allow Chat A stream to finish
                allow_finish.set()
                self.assertTrue(
                    _wait_until(
                        lambda: any(
                            s["id"] == chat_a and len(s["messages"]) == 2
                            for s in storage.get_chats()["sessions"]
                        )
                    )
                )

                final_chats = storage.get_chats()
                sess_a = next(s for s in final_chats["sessions"] if s["id"] == chat_a)
                sess_b = next(s for s in final_chats["sessions"] if s["id"] == chat_b)
                self.assertEqual(final_chats["active_id"], chat_b)
                self.assertEqual(len(sess_b["messages"]), 0, "Chat B must NOT be polluted by Chat A's reply!")
                self.assertEqual(sess_a["messages"][-1]["content"], "Final reply strictly for Chat A")

    def test_cancel_token_aborts_live_sse_socket(self) -> None:
        streaming_ready = threading.Event()
        release_server = threading.Event()

        class SlowSSEHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                pass

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                if length:
                    self.rfile.read(length)
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                chunk = json.dumps({"choices": [{"delta": {"content": "Hello "}}]})
                try:
                    self.wfile.write(f"data: {chunk}\n\n".encode("utf-8"))
                    self.wfile.flush()
                    streaming_ready.set()
                    # Block server socket until test ends (would hang 10s without socket shutdown)
                    release_server.wait(timeout=10.0)
                except OSError:
                    pass

        class ThreadedHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
            daemon_threads = True

        server = ThreadedHTTPServer(("127.0.0.1", 0), SlowSSEHandler)
        port = server.server_address[1]
        srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
        srv_thread.start()

        try:
            token = CancelToken()
            result_box: dict[str, Any] = {}
            received_chunks: list[str] = []

            def run_req() -> None:
                result_box["res"] = send_chat_completion(
                    provider="custom",
                    base_url=f"http://127.0.0.1:{port}/v1",
                    api_key="test-key",
                    model_id="test-model",
                    messages=[{"role": "user", "content": "Hi"}],
                    system_prompt="System",
                    on_chunk=lambda t: received_chunks.append(t),
                    cancel_token=token,
                    timeout=10.0,
                )

            t0 = time.monotonic()
            worker = threading.Thread(target=run_req, daemon=True)
            worker.start()
            self.assertTrue(streaming_ready.wait(timeout=3.0))
            time.sleep(0.05)
            cancel_start = time.monotonic()
            token.cancel()
            worker.join(timeout=2.5)
            abort_elapsed = time.monotonic() - cancel_start

            self.assertFalse(worker.is_alive(), "Worker thread must exit promptly upon CancelToken.cancel()")
            self.assertLess(abort_elapsed, 2.0)
            self.assertTrue(result_box.get("res", {}).get("cancelled"))
        finally:
            release_server.set()
            server.shutdown()
            server.server_close()

    def test_multi_slot_ams_read_parse_and_apply(self) -> None:
        env = FakeOrcaEnvironment()
        with mock.patch("orca_ai_assistant.orca_bridge.presets.orca", env.orca):
            presets = inspect_slicer_presets("en", include_gcode=True)
            self.assertEqual(len(presets["filament_slots"]), 4)
            self.assertEqual(presets["filament_slots"][0]["type"], "PLA")
            self.assertEqual(presets["filament_slots"][1]["type"], "PETG")
            self.assertEqual(presets["filament_slots"][2]["nozzle_temp"], "210")
            self.assertEqual(presets["filament_slots"][3]["type"], "TPU")

            # Live read targets slot 3 specifically
            self.assertEqual(read_live_setting_value("nozzle_temperature", "filament", slot=3), "210")
            self.assertEqual(read_live_setting_value("nozzle_temperature", "filament", slot=2), "245")

            # Parser preserves slot=3 and resolves slot 3's current value (210, NOT slot 1's 215!)
            reply = '```orca-settings\n[{"category": "filament", "slot": 3, "key": "nozzle_temperature", "value": "205", "reason": "Cooler Slot 3"}]\n```'
            parsed = extract_suggested_settings(reply, presets, lang="en")
            self.assertEqual(len(parsed["suggestions"]), 1)
            sug = parsed["suggestions"][0]
            self.assertEqual(sug["slot"], 3)
            self.assertEqual(sug["current_value"], "210")

            # Apply commits strictly to slot 3 via begin_update(3)
            res = apply_settings_to_orcaslicer(parsed["suggestions"], lang="en")
            self.assertTrue(res["ok"])
            self.assertIn(3, env.filament_editor.begin_calls)
            self.assertEqual(env.filament_slots[3]["nozzle_temperature"], "205")
            self.assertEqual(env.filament_slots[1]["nozzle_temperature"], "215")  # Slot 1 untouched

    def test_stable_capability_names_independent_of_language(self) -> None:
        # Execute isolated import with mocked orca module and verify stable names across RU/UK/EN
        script = r"""
import sys, types, pathlib
sys.path.insert(0, r"%s")

registered_caps = []
requested_perms = []

class FakeBase:
    pass
class FakePagesBase:
    pass
class FakeScriptBase:
    pass
class FakePipelineBase:
    pass

orca_mod = types.ModuleType("orca")
orca_mod.base = FakeBase
orca_mod.plugin = lambda cls: cls
orca_mod.request_permissions = lambda **kw: requested_perms.append(kw)
orca_mod.register_capability = lambda cls: registered_caps.append(cls)
orca_mod.ExecutionResult = types.SimpleNamespace(success=lambda msg="": ("ok", msg))
orca_mod.pages = types.SimpleNamespace(PagesPluginCapabilityBase=FakePagesBase)
orca_mod.script = types.SimpleNamespace(ScriptPluginCapabilityBase=FakeScriptBase)
orca_mod.slicing = types.SimpleNamespace(
    SlicingPipelineCapabilityBase=FakePipelineBase,
    Step=types.SimpleNamespace(psGCodePostProcess=7),
)
orca_mod.host = types.SimpleNamespace(
    app_info=lambda: {"language": "ru_RU"},
)
sys.modules["orca"] = orca_mod
sys.modules["orca.host"] = orca_mod.host

import orca_ai_assistant as pkg
plugin = pkg.OrcaAIAssistantPlugin()
plugin.register_capabilities()
names = [cls().get_name() for cls in registered_caps]
assert names == ["Orca AI Assistant", "Orca AI: Dock Panel", "Orca AI: G-code Audit"], names
assert requested_perms and requested_perms[0]["threading"] is True
assert len(requested_perms[0]["network_http"]) == 13
fs_grants = requested_perms[0].get("fs_read") or []
assert len(fs_grants) == 1, fs_grants
import pathlib as _pl, os as _os
gp = _pl.Path(fs_grants[0])
assert gp.name == "*" and gp.parent.name == "orcaslicer_model" and gp.parent.is_absolute(), fs_grants
print("STABLE_CAPS_OK")
""" % str(SRC_DIR)
        with tempfile.TemporaryDirectory() as td:
            # Redirect all user-data roots so the subprocess can never touch real OrcaSlicer data
            env = dict(os.environ, APPDATA=td, XDG_CONFIG_HOME=td, HOME=td, USERPROFILE=td)
            proc = subprocess.run([sys.executable, "-B", "-c", script], capture_output=True, text=True, env=env, check=False)
        self.assertEqual(proc.returncode, 0, f"stderr: {proc.stderr}\nstdout: {proc.stdout}")
        self.assertIn("STABLE_CAPS_OK", proc.stdout)


# ============================================================================
# 6. P1/P2 Fixes (Markdown, Temp=0.0, Real Data Migration, NumPy Geometry,
#    Pre-Flight, Streaming G-code/3MF, Calibration, Slash Cmds, Anthropic/HTTP)
# ============================================================================

class TestP1P2Features(unittest.TestCase):
    @unittest.skipUnless(HAS_NODE, "node runtime not available")
    def test_markdown_js_code_fences_tables_streaming_and_xss(self) -> None:
        md_js_path = SRC_DIR / "orca_ai_assistant" / "ui" / "markdown.js"
        node_script = f"""
const fs = require("fs");
const vm = require("vm");
const code = fs.readFileSync({json.dumps(str(md_js_path))}, "utf8");
const ctx = {{ window: {{ t: (k) => k }} }};
vm.createContext(ctx);
vm.runInContext(code, ctx);

// 1. Code fence with # comment and blank lines must NOT render <h1> or break fence
const r1 = ctx.renderMarkdown("```python\\n# heading inside code\\n\\nx = 1\\n```");
if (r1.includes("<h1>")) throw new Error("Code fence '#' leaked into <h1>: " + r1);
if (!r1.includes("# heading inside code\\n\\nx = 1")) throw new Error("Blank line broken in code fence: " + r1);

// 2. GFM table
const r2 = ctx.renderMarkdown("| Param | Value |\\n| :--- | ---: |\\n| Layer | 0.2 |\\n| Walls | 3 |");
if (!r2.includes("<table") || !r2.includes("text-align:right") || !r2.includes("0.2")) {{
  throw new Error("GFM table failed: " + r2);
}}

// 3. Unclosed streaming orca-settings block hidden behind preparing badge
const r3 = ctx.renderMarkdown("Adjusting now:\\n```orca-settings\\n[{{\\"key\\": \\"layer_height\\"");
if (r3.includes("layer_height") || !r3.includes("md-preparing-badge")) {{
  throw new Error("Unclosed orca-settings not hidden: " + r3);
}}

// 4. XSS escaping and javascript: link neutralization
const r4 = ctx.renderMarkdown("<script>alert('xss')</script> [click](javascript:alert(1)) [ok](https://example.com)");
if (r4.includes("<script>") || r4.includes("javascript:alert")) {{
  if (r4.includes('<a href="javascript:')) throw new Error("XSS href allowed: " + r4);
  if (r4.includes("<script>")) throw new Error("XSS script tag allowed: " + r4);
}}
if (!r4.includes("&lt;script&gt;") || !r4.includes('href="https://example.com"')) {{
  throw new Error("Escaping or safe link failed: " + r4);
}}
console.log("MARKDOWN_JS_OK");
"""
        proc = subprocess.run(["node", "-e", node_script], capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 0, f"stderr: {proc.stderr}\nstdout: {proc.stdout}")
        self.assertIn("MARKDOWN_JS_OK", proc.stdout)

    def test_temperature_zero_preservation_storage_and_http(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            sm = StorageManager(td)
            updated = sm.update_settings({"temperature": 0.0})
            self.assertEqual(updated["temperature"], 0.0)
            sm2 = StorageManager(td)
            self.assertEqual(sm2.get_settings()["temperature"], 0.0)

        # Verify send_chat_completion transmits temperature: 0.0 over HTTP (not coerced to 0.3)
        captured_bodies: list[dict[str, Any]] = []

        class CaptureHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                pass

            def do_POST(self) -> None:
                raw = self.rfile.read(int(self.headers.get("Content-Length", "0"))).decode("utf-8")
                captured_bodies.append(json.loads(raw))
                resp = json.dumps({
                    "choices": [{"message": {"content": "Deterministic reply"}}],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 5},
                }).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(resp)))
                self.end_headers()
                self.wfile.write(resp)

        server = http.server.HTTPServer(("127.0.0.1", 0), CaptureHandler)
        port = server.server_address[1]
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        try:
            res = send_chat_completion(
                provider="custom",
                base_url=f"http://127.0.0.1:{port}/v1",
                api_key="test",
                model_id="llama-3.3-70b",
                messages=[{"role": "user", "content": "test"}],
                system_prompt="sys",
                temperature=0.0,
            )
            self.assertTrue(res["ok"])
            self.assertEqual(captured_bodies[0]["temperature"], 0.0)
        finally:
            server.shutdown()
            server.server_close()

    def test_storage_atomic_write_and_v2_to_v4_migration_on_temp_copy(self) -> None:
        # 1) Always test deterministic v2 -> v4 migration + .bak + retired model migration + temp=0.0
        with tempfile.TemporaryDirectory() as td_syn:
            syn_dir = Path(td_syn)
            v2_settings = {
                "schema_version": 2,
                "language": "ru",
                "provider": "anthropic",
                "model": "claude-sonnet-4-20250514",
                "temperature": 0.0,
                "api_keys": {"anthropic": "sk-ant-user-kept"},
                "favorite_models": [
                    {"provider": "anthropic", "model": "claude-sonnet-4-20250514", "label": "Old Sonnet"},
                    {"provider": "custom", "model": "my-local-model", "label": "My Custom"},
                ],
            }
            (syn_dir / "settings.json").write_text(json.dumps(v2_settings), encoding="utf-8")
            (syn_dir / "chats.json").write_text(
                json.dumps({"active_id": "chat_1", "sessions": [{"id": "chat_1", "title": "Old", "messages": []}]}),
                encoding="utf-8",
            )
            sm_syn = StorageManager(syn_dir)
            mig_syn = sm_syn.get_settings()
            self.assertTrue((syn_dir / "settings.json.bak").is_file())
            self.assertEqual(mig_syn["schema_version"], 4)
            self.assertEqual(mig_syn["temperature"], 0.0)
            self.assertEqual(mig_syn["api_keys"]["anthropic"], "sk-ant-user-kept")
            self.assertNotIn(mig_syn["model"], RETIRED_MODEL_MIGRATIONS)
            self.assertTrue(any(f.get("model") == "my-local-model" for f in mig_syn["favorite_models"]))
            self.assertEqual(list(syn_dir.glob("*.tmp")), [])

        # 2) Also test on a TEMP COPY of the user's real OrcaSlicer plugin_data (strictly READ-ONLY on originals!)
        real_dir = Path(r"C:\Users\Admin\AppData\Roaming\OrcaSlicer\orca_plugins\plugin_data\orca-ai-assistant")
        real_settings = real_dir / "settings.json"
        real_chats = real_dir / "chats.json"
        if real_settings.is_file():
            orig_settings_bytes = real_settings.read_bytes()
            orig_chats_bytes = real_chats.read_bytes() if real_chats.is_file() else None
            with tempfile.TemporaryDirectory() as td_real:
                tmp_dir = Path(td_real)
                shutil.copy2(real_settings, tmp_dir / "settings.json")
                if real_chats.is_file():
                    shutil.copy2(real_chats, tmp_dir / "chats.json")

                pre_data = json.loads((tmp_dir / "settings.json").read_text(encoding="utf-8"))
                pre_version = int(pre_data.get("schema_version") or 1)
                pre_api_keys = dict(pre_data.get("api_keys") or {})

                sm_real = StorageManager(tmp_dir)
                migrated = sm_real.get_settings()

                if pre_version < 4:
                    self.assertTrue((tmp_dir / "settings.json.bak").is_file())
                self.assertEqual(migrated["schema_version"], 4)
                for k, v in pre_api_keys.items():
                    if v:
                        self.assertEqual(migrated["api_keys"].get(k), v)
                self.assertNotIn(migrated["model"], RETIRED_MODEL_MIGRATIONS)
                for fav in migrated["favorite_models"]:
                    self.assertNotIn(fav.get("model"), RETIRED_MODEL_MIGRATIONS)
                self.assertEqual(list(tmp_dir.glob("*.tmp")), [])
                self.assertGreaterEqual(len(sm_real.get_chats()["sessions"]), 1)

            # Confirm originals were NEVER modified
            self.assertEqual(real_settings.read_bytes(), orig_settings_bytes)
            if orig_chats_bytes is not None:
                self.assertEqual(real_chats.read_bytes(), orig_chats_bytes)

    @unittest.skipUnless(HAS_NUMPY, "numpy not available")
    def test_numpy_3d_geometry_all_four_fixes(self) -> None:
        np = geometry_mod.np

        # Unit cube [0, 10]^3 with outward CCW normals (12 triangles)
        verts = np.array(
            [
                [0, 0, 0], [10, 0, 0], [10, 10, 0], [0, 10, 0],
                [0, 0, 10], [10, 0, 10], [10, 10, 10], [0, 10, 10],
            ],
            dtype=np.float64,
        )
        tris = np.array(
            [
                # Bottom (z=0, normal -Z)
                [0, 2, 1], [0, 3, 2],
                # Top (z=10, normal +Z)
                [4, 5, 6], [4, 6, 7],
                # Front (y=0, normal -Y)
                [0, 1, 5], [0, 5, 4],
                # Back (y=10, normal +Y)
                [2, 3, 7], [2, 7, 6],
                # Left (x=0, normal -X)
                [0, 4, 7], [0, 7, 3],
                # Right (x=10, normal +X)
                [1, 2, 6], [1, 6, 5],
            ],
            dtype=np.int32,
        )

        # (a) Mirrored mesh (det < 0): bed contact and overhangs must match normal cube!
        normal_geo = geometry_mod.analyze_object_meshes_numpy([
            {"vertices": verts, "triangles": tris, "matrix": np.eye(4), "raw_volume_mm3": 1000.0}
        ])
        mirror_mat = np.diag([-1.0, 1.0, 1.0, 1.0])
        mirrored_geo = geometry_mod.analyze_object_meshes_numpy([
            {"vertices": verts, "triangles": tris, "matrix": mirror_mat, "raw_volume_mm3": 1000.0}
        ])
        self.assertIsNotNone(normal_geo)
        self.assertIsNotNone(mirrored_geo)
        assert normal_geo is not None and mirrored_geo is not None
        self.assertAlmostEqual(normal_geo["bed_contact_mm2"], 100.0, places=1)
        self.assertAlmostEqual(mirrored_geo["bed_contact_mm2"], 100.0, places=1)
        self.assertAlmostEqual(mirrored_geo["overhang_45_mm2"], 0.0, places=1)

        # (b) Global object z_min: upper floating volume at Z=[20..30] must NOT count as bed contact,
        #     its bottom face (100 mm^2) MUST count as critical >60 overhang!
        upper_mat = np.eye(4)
        upper_mat[2, 3] = 20.0
        stacked_geo = geometry_mod.analyze_object_meshes_numpy([
            {"vertices": verts, "triangles": tris, "matrix": np.eye(4), "raw_volume_mm3": 1000.0},
            {"vertices": verts, "triangles": tris, "matrix": upper_mat, "raw_volume_mm3": 1000.0},
        ])
        assert stacked_geo is not None
        self.assertAlmostEqual(stacked_geo["bed_contact_mm2"], 100.0, places=1)
        self.assertAlmostEqual(stacked_geo["overhang_60_mm2"], 100.0, places=1)
        self.assertAlmostEqual(stacked_geo["size_z"], 30.0, places=1)

        # (c) Union bounding box across offset volumes: [0..10] and [20..30] => size_x == 30.0
        offset_mat = np.eye(4)
        offset_mat[0, 3] = 20.0
        union_geo = geometry_mod.analyze_object_meshes_numpy([
            {"vertices": verts, "triangles": tris, "matrix": np.eye(4), "raw_volume_mm3": 1000.0},
            {"vertices": verts, "triangles": tris, "matrix": offset_mat, "raw_volume_mm3": 1000.0},
        ])
        assert union_geo is not None
        self.assertAlmostEqual(union_geo["size_x"], 30.0, places=1)

        # (d) Scaled volume: 2x2x2 scale (det=8) => 8.0 cm^3 (not 1.0 cm^3)
        scale_mat = np.diag([2.0, 2.0, 2.0, 1.0])
        scaled_geo = geometry_mod.analyze_object_meshes_numpy([
            {"vertices": verts, "triangles": tris, "matrix": scale_mat, "raw_volume_mm3": 1000.0}
        ])
        assert scaled_geo is not None
        self.assertAlmostEqual(scaled_geo["volume_cm3"], 8.0, places=2)

    def test_preflight_scorecard_clean_and_rules(self) -> None:
        clean_plate = {
            "has_model": True,
            "total_overhang_45_mm2": 0.0,
            "total_overhang_60_mm2": 0.0,
            "objects": [{
                "name": "Bracket",
                "is_manifold": True,
                "mesh_errors": 0,
                "bed_contact_mm2": 900.0,
                "size_z": 20.0,
                "height_to_base_ratio": 0.6,
            }],
        }
        clean_presets = {
            "flat_values": {
                "brim_type": "no_brim",
                "sparse_infill_pattern": "gyroid",
                "enable_support": "0",
                "curr_bed_type": "Textured PEI Plate",
                "nozzle_diameter": "0.4",
                "layer_height": "0.2",
                "outer_wall_line_width": "0.42",
                "inner_wall_line_width": "0.45",
                "outer_wall_speed": "100",
                "inner_wall_speed": "120",
                "sparse_infill_speed": "150",
                "wall_generator": "arachne",
                "wall_loops": "3",
                "top_shell_layers": "4",
            },
            "filament_slots": [{
                "slot": 1,
                "type": "PLA",
                "nozzle_temp": "210",
                "bed_temp": "60",
                "max_volumetric_speed": "20",
                "fan_max": "100",
                "close_fan_first_layers": "1",
            }],
            "custom_gcode": {
                "machine_start_gcode": "G28\nG1 Z5",
                "machine_end_gcode": "M104 S0\nM140 S0",
            },
        }
        clean_res = run_preflight_checks(clean_plate, clean_presets, lang="en")
        self.assertEqual(clean_res["score"], 100)
        self.assertEqual(clean_res["status"], "ok")

        # Trigger multiple critical & warn rules simultaneously
        risky_plate = {
            "has_model": True,
            "total_overhang_45_mm2": 200.0,
            "total_overhang_60_mm2": 120.0,
            "objects": [{
                "name": "Tower",
                "is_manifold": False,
                "mesh_errors": 4,
                "bed_contact_mm2": 50.0,
                "size_z": 80.0,
                "height_to_base_ratio": 4.2,
            }],
        }
        risky_presets = {
            "flat_values": {
                "brim_type": "no_brim",
                "sparse_infill_pattern": "grid",
                "enable_support": "0",
                "curr_bed_type": "Cool Plate",
                "nozzle_diameter": "0.4",
                "layer_height": "0.36",
                "outer_wall_line_width": "0.45",
                "inner_wall_line_width": "0.45",
                "outer_wall_speed": "250",
                "inner_wall_speed": "250",
                "sparse_infill_speed": "300",
                "wall_generator": "classic",
                "detect_thin_wall": "0",
                "wall_loops": "1",
                "top_shell_layers": "2",
            },
            "filament_slots": [
                {"slot": 1, "type": "PLA", "nozzle_temp": "210", "bed_temp": "80", "max_volumetric_speed": "12", "fan_max": "40", "close_fan_first_layers": "5"},
                {"slot": 2, "type": "ABS", "nozzle_temp": "260", "bed_temp": "100", "max_volumetric_speed": "15", "fan_max": "20", "close_fan_first_layers": "2"},
            ],
            "custom_gcode": {
                "machine_start_gcode": "G1 X10 Y10 F3000\nG28",
                "machine_end_gcode": "M84",
            },
        }
        risky_slice = {"ok": True, "total_filament_g": 100.0, "flush_g": 35.0, "tower_g": 15.0}
        risky_res = run_preflight_checks(risky_plate, risky_presets, last_slice=risky_slice, lang="en")
        ids = {c["id"] for c in risky_res["checks"]}
        self.assertEqual(risky_res["status"], "danger")
        self.assertLess(risky_res["score"], 40)
        for expected_id in (
            "non_manifold_mesh",
            "small_bed_contact_no_brim",
            "tall_narrow_stability",
            "critical_overhangs_no_support",
            "ams_material_clash",
            "cool_plate_mismatch_s2",
            "pla_bed_too_hot_s1",
            "volumetric_flow_exceeded",
            "thin_walls_classic",
            "layer_height_vs_nozzle",
            "high_flush_purge_waste",
            "pla_cooling_disabled_too_long_s1",
            "pla_low_fan_s1",
            "single_wall_loop",
        ):
            self.assertIn(expected_id, ids)

    def test_gcode_and_3mf_streaming_analyzer_and_slice_delta(self) -> None:
        gcode_v1 = "\n".join([
            "; generated by OrcaSlicer 2.5.2",
            "; total layer number: 120",
            "M140 S100",
            "M140 S60",
            "M104 S220",
            "M104 S95",
            "; CHANGE_LAYER",
            "G1 Z0.2 F1200",
            "T0",
            "G1 Z24.4 F1200",
            "T1",
            "M600",
            "; filament used [g] = 42.5, 17.5",
            "; total filament used [g] = 60.0",
            "; flushed filament [g] = 12.0",
            "; wipe tower filament [g] = 6.0",
            "; estimated printing time (normal mode) = 2h 30m 0s",
        ])
        gcode_v2 = gcode_v1.replace("2h 30m 0s", "2h 0m 0s").replace("60.0", "52.0").replace("12.0", "6.0")

        s1 = summarize_gcode_text(gcode_v1, "part_v1.gcode")
        self.assertTrue(s1["ok"])
        self.assertEqual(s1["layer_count"], 120)
        self.assertEqual(s1["max_z"], 24.4)
        self.assertEqual(s1["estimated_time_sec"], 9000)
        self.assertEqual(s1["total_filament_g"], 60.0)
        self.assertEqual(s1["filament_used_g_per_slot"], [42.5, 17.5])
        self.assertEqual(s1["waste_g"], 18.0)
        self.assertEqual(s1["waste_pct"], 30.0)
        self.assertTrue(s1["has_m600_pause"])
        # Verify numeric float sorting (60 before 100; 95 before 220)
        self.assertEqual(s1["m140_temps"], ["60", "100"])
        self.assertEqual(s1["m104_temps"], ["95", "220"])

        # Test .gcode and .gcode.3mf streaming from disk
        with tempfile.TemporaryDirectory() as td:
            gp = Path(td) / "part_v2.gcode"
            gp.write_text(gcode_v2, encoding="utf-8")
            s2 = summarize_gcode_file(gp)
            self.assertTrue(s2["ok"])
            self.assertEqual(s2["estimated_time_sec"], 7200)

            tmf = Path(td) / "plate.gcode.3mf"
            with zipfile.ZipFile(tmf, "w") as zf:
                zf.writestr("Metadata/plate_1.gcode", gcode_v2)
            s3 = summarize_gcode_file(tmf)
            self.assertTrue(s3["ok"])
            self.assertEqual(s3["embedded_gcode_files"], ["Metadata/plate_1.gcode"])
            self.assertEqual(s3["total_filament_g"], 52.0)

        delta = compute_slice_delta(s1, s2)
        assert delta is not None
        self.assertEqual(delta["time_delta_sec"], -1800)
        self.assertEqual(delta["time_delta_str"], "-30m")
        self.assertEqual(delta["grams_delta"], -8.0)
        self.assertEqual(delta["waste_delta_g"], -6.0)

    def test_calibration_formulas_all_five_stages(self) -> None:
        r1 = calculate_calibration_values("temp_tower", {"best_temp": 205, "initial_layer_offset": 5}, slot=2, lang="en")
        self.assertEqual(r1["values"]["nozzle_temperature"], 205)
        self.assertEqual(r1["values"]["nozzle_temperature_initial_layer"], 210)
        self.assertEqual(r1["changes"][0]["slot"], 2)

        r2 = calculate_calibration_values("max_volumetric_speed", {"start": 5, "height": 20, "step": 0.5, "safety_margin_pct": 15}, slot=1, lang="en")
        self.assertAlmostEqual(r2["values"]["raw_max_volumetric_speed"], 15.0)
        self.assertAlmostEqual(r2["values"]["filament_max_volumetric_speed"], 12.75)

        r3 = calculate_calibration_values("pressure_advance", {"start": 0, "height": 15, "step": 0.002}, slot=3, lang="en")
        self.assertAlmostEqual(r3["values"]["pressure_advance"], 0.03)
        self.assertEqual(r3["changes"][1]["slot"], 3)

        r4 = calculate_calibration_values("flow_rate", {"old_flow": 0.98, "modifier": -5}, slot=1, lang="en")
        self.assertAlmostEqual(r4["values"]["filament_flow_ratio"], 0.931)

        r5 = calculate_calibration_values("retraction", {"start": 0.2, "height": 6, "step": 0.1}, slot=1, lang="en")
        self.assertAlmostEqual(r5["values"]["retraction_length"], 0.8)
        self.assertEqual(r5["changes"][0]["category"], "printer")

    def test_slash_commands_zero_llm_calls(self) -> None:
        env = FakeOrcaEnvironment()
        with tempfile.TemporaryDirectory() as td, \
             mock.patch("orca_ai_assistant.orca_bridge.presets.orca", env.orca), \
             mock.patch("orca_ai_assistant.controller.controller.orca", env.orca), \
             mock.patch("orca_ai_assistant.controller.controller.inspect_plate_geometry", return_value={"has_model": False, "objects": [], "warnings": []}), \
             mock.patch("orca_ai_assistant.controller.controller.get_plugin_storage_dir", return_value=Path(tempfile.gettempdir())), \
             mock.patch("orca_ai_assistant.controller.controller.send_chat_completion") as mock_llm:
            ctrl = AssistantController(storage=StorageManager(td))
            view = RecordingView()
            ctrl.register_page(view)

            for cmd in ("/context", "/gcode", "/debug"):
                ctrl.handle_message_on_ui({"action": "send_chat", "text": cmd}, source_view=view)

            sessions = ctrl.storage.get_chats()["sessions"]
            msgs = sessions[0]["messages"]
            self.assertEqual(len(msgs), 6)  # 3 user + 3 local assistant replies
            self.assertIn("ORCASLICER", msgs[1]["content"].upper())
            self.assertIn("machine_start_gcode", msgs[3]["content"])
            self.assertIn(PLUGIN_VERSION, msgs[5]["content"])

            # /undo with empty history responds locally without LLM
            ctrl.handle_message_on_ui({"action": "send_chat", "text": "/undo"}, source_view=view)
            self.assertTrue(_wait_until(lambda: len(ctrl.storage.get_chats()["sessions"][0]["messages"]) == 8))

            # /clear clears messages
            ctrl.handle_message_on_ui({"action": "send_chat", "text": "/clear"}, source_view=view)
            self.assertEqual(ctrl.storage.get_chats()["sessions"][0]["messages"], [])
            self.assertEqual(mock_llm.call_count, 0)

    def test_anthropic_sanitizer_multipass_400_retry_and_per_model_key_isolation(self) -> None:
        # 1. Anthropic role sanitizer: strip leading assistant + merge consecutive roles + attach image
        sanitized = _sanitize_anthropic_messages(
            [
                {"role": "assistant", "content": "Stray greeting"},
                {"role": "user", "content": "First question"},
                {"role": "user", "content": "Follow-up detail"},
                {"role": "assistant", "content": "Answer 1"},
                {"role": "assistant", "content": "Answer 2"},
                {"role": "user", "content": "See photo"},
            ],
            image_attachment={"mime": "image/jpeg", "base64": "AAAA"},
        )
        self.assertEqual([m["role"] for m in sanitized], ["user", "assistant", "user"])
        self.assertIn("First question", sanitized[0]["content"])
        self.assertIn("Follow-up detail", sanitized[0]["content"])
        self.assertIn("Answer 1", sanitized[1]["content"])
        self.assertIn("Answer 2", sanitized[1]["content"])
        self.assertIsInstance(sanitized[2]["content"], list)
        self.assertEqual(sanitized[2]["content"][0]["type"], "image")

        # 2. Multi-pass HTTP 400 retry (3 distinct passes -> 4 HTTP requests -> 200 OK)
        seen_bodies: list[dict[str, Any]] = []

        class Retry400Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                pass

            def do_POST(self) -> None:
                raw = self.rfile.read(int(self.headers.get("Content-Length", "0"))).decode("utf-8")
                body = json.loads(raw)
                seen_bodies.append(body)
                if "stream_options" in body:
                    self._send_json(400, {"error": {"message": "Extra field stream_options rejected"}})
                    return
                if "reasoning_effort" in body:
                    self._send_json(400, {"error": {"message": "Parameter reasoning_effort rejected"}})
                    return
                if "max_tokens" in body:
                    self._send_json(400, {"error": {"message": "Use max_completion_tokens instead of max_tokens"}})
                    return
                self._send_json(200, {
                    "choices": [{"message": {"content": "Recovered after 3 passes"}}],
                    "usage": {"prompt_tokens": 22, "completion_tokens": 11},
                })

            def _send_json(self, code: int, obj: dict[str, Any]) -> None:
                data = json.dumps(obj).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        server = http.server.HTTPServer(("127.0.0.1", 0), Retry400Handler)
        port = server.server_address[1]
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        try:
            res = send_chat_completion(
                provider="openrouter",
                base_url=f"http://127.0.0.1:{port}/v1",
                api_key="sk-test",
                model_id="openai/gpt-5.2",
                messages=[{"role": "user", "content": "hi"}],
                system_prompt="sys",
                reasoning_effort="low",
                on_chunk=lambda _: None,
            )
            self.assertTrue(res["ok"], f"Expected retry recovery, got: {res}")
            self.assertEqual(res["reply"], "Recovered after 3 passes")
            self.assertEqual(len(seen_bodies), 4)
            self.assertIn("max_completion_tokens", seen_bodies[-1])
        finally:
            server.shutdown()
            server.server_close()

        # 2b. Anthropic SSE streaming with thinking_delta + text_delta + usage
        class AnthropicSSEHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                pass

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                if length:
                    self.rfile.read(length)
                events = [
                    {"type": "message_start", "message": {"usage": {"input_tokens": 140}}},
                    {"type": "content_block_delta", "delta": {"type": "thinking_delta", "thinking": "Checking overhang angle..."}},
                    {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "Enable tree(auto) supports."}},
                    {"type": "message_delta", "usage": {"output_tokens": 35}},
                    {"type": "message_stop"},
                ]
                payload = "".join(f"data: {json.dumps(ev)}\n\n" for ev in events).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        anth_srv = http.server.HTTPServer(("127.0.0.1", 0), AnthropicSSEHandler)
        anth_port = anth_srv.server_address[1]
        t_anth = threading.Thread(target=anth_srv.serve_forever, daemon=True)
        t_anth.start()
        try:
            got_chunks: list[str] = []
            got_thinking: list[str] = []
            anth_res = send_chat_completion(
                provider="anthropic",
                base_url=f"http://127.0.0.1:{anth_port}/v1",
                api_key="sk-ant-test",
                model_id="claude-sonnet-5-5",
                messages=[{"role": "assistant", "content": "ignored"}, {"role": "user", "content": "audit"}],
                system_prompt="sys",
                on_chunk=lambda s: got_chunks.append(s),
                on_thinking=lambda s: got_thinking.append(s),
            )
            self.assertTrue(anth_res["ok"])
            self.assertEqual(anth_res["reply"], "Enable tree(auto) supports.")
            self.assertEqual(anth_res["reasoning"], "Checking overhang angle...")
            self.assertEqual(anth_res["usage"], {"input_tokens": 140, "output_tokens": 35})
            self.assertTrue(got_chunks)
            self.assertTrue(got_thinking)
        finally:
            anth_srv.shutdown()
            anth_srv.server_close()

        # 3. fetch_models MUST NOT overwrite api_keys[provider] with a per-model key (P1 #16)
        with tempfile.TemporaryDirectory() as td:
            sm = StorageManager(td)
            sm.update_settings({
                "provider": "openai",
                "model": "gpt-5.2",
                "api_keys": {"openai": "sk-provider-original"},
                "model_api_keys": {"openai::gpt-5.2": "sk-model-secret"},
            })
            ctrl = AssistantController(storage=sm)
            view = RecordingView()
            ctrl.register_page(view)

            with mock.patch(
                "orca_ai_assistant.controller.controller.fetch_provider_models",
                return_value={"ok": True, "models": [{"id": "gpt-5.2", "name": "GPT-5.2"}], "count": 1},
            ):
                ctrl.handle_message_on_ui(
                    {
                        "action": "fetch_models",
                        "provider": "openai",
                        "model": "gpt-5.2",
                        "api_key": "sk-model-secret",
                        "key_source": "model",
                    },
                    source_view=view,
                )
                self.assertTrue(_wait_until(lambda: any(m.get("type") == "models_loaded" for m in view.messages)))
                self.assertEqual(sm.get_settings()["api_keys"]["openai"], "sk-provider-original")

        # 4. Registry check: Mistral added + non-chat filter
        self.assertIn("mistral", PROVIDER_PRESETS)
        self.assertFalse(is_chat_model("text-embedding-3-large"))
        self.assertFalse(is_chat_model("whisper-1"))
        self.assertTrue(is_chat_model("claude-opus-5-5"))

    def test_anthropic_adaptive_thinking_headroom_recovery_and_400_strip(self) -> None:
        recorded_bodies: list[dict[str, Any]] = []

        class ThinkingHandler(http.server.BaseHTTPRequestHandler):
            mode = "sse_omitted_then_recover"

            def log_message(self, format: str, *args: Any) -> None:
                pass

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length) if length else b"{}"
                body = json.loads(raw.decode("utf-8"))
                recorded_bodies.append(body)
                call_idx = len(recorded_bodies)

                if ThinkingHandler.mode == "sse_omitted_then_recover":
                    if call_idx == 1:
                        events = [
                            {"type": "message_start", "message": {"usage": {"input_tokens": 500}}},
                            {"type": "content_block_start", "index": 0, "content_block": {"type": "thinking", "thinking": ""}},
                            {"type": "content_block_delta", "index": 0, "delta": {"type": "signature_delta", "signature": "sig_abc"}},
                            {"type": "content_block_stop", "index": 0},
                            {"type": "message_delta", "delta": {"stop_reason": "max_tokens"}, "usage": {"output_tokens": 8192}},
                            {"type": "message_stop"},
                        ]
                        payload = "".join(f"data: {json.dumps(ev)}\n\n" for ev in events).encode("utf-8")
                        self.send_response(200)
                        self.send_header("Content-Type", "text/event-stream")
                        self.send_header("Content-Length", str(len(payload)))
                        self.end_headers()
                        self.wfile.write(payload)
                        return
                    resp = {
                        "id": "msg_rec_1",
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "text", "text": "Recovered SSE answer"}],
                        "usage": {"input_tokens": 500, "output_tokens": 25},
                    }
                elif ThinkingHandler.mode == "nonstream_omitted_then_recover":
                    if call_idx == 1:
                        resp = {
                            "id": "msg_empty_think",
                            "type": "message",
                            "role": "assistant",
                            "stop_reason": "max_tokens",
                            "content": [{"type": "thinking", "thinking": "", "signature": "sig_only"}],
                            "usage": {"input_tokens": 400, "output_tokens": 8192},
                        }
                    else:
                        resp = {
                            "id": "msg_rec_2",
                            "type": "message",
                            "role": "assistant",
                            "content": [{"type": "text", "text": "Recovered non-stream answer"}],
                            "usage": {"input_tokens": 400, "output_tokens": 30},
                        }
                else:  # reject_400_then_ok
                    if call_idx == 1 and ("output_config" in body or "thinking" in body):
                        err = {"error": {"message": "Extra inputs are not permitted: output_config, thinking"}}
                        raw_err = json.dumps(err).encode("utf-8")
                        self.send_response(400)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(raw_err)))
                        self.end_headers()
                        self.wfile.write(raw_err)
                        return
                    resp = {
                        "id": "msg_ok_400",
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "text", "text": "Fallback OK after 400 strip"}],
                        "usage": {"input_tokens": 100, "output_tokens": 15},
                    }

                raw_out = json.dumps(resp).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw_out)))
                self.end_headers()
                self.wfile.write(raw_out)

        srv = http.server.HTTPServer(("127.0.0.1", 0), ThinkingHandler)
        port = srv.server_address[1]
        thr = threading.Thread(target=srv.serve_forever, daemon=True)
        thr.start()
        try:
            # A. SSE omitted thinking -> output_config.effort=low, max_tokens>=8192 -> recovers with thinking disabled + 16384
            ThinkingHandler.mode = "sse_omitted_then_recover"
            recorded_bodies.clear()
            res_sse = send_chat_completion(
                provider="anthropic",
                base_url=f"http://127.0.0.1:{port}/v1",
                api_key="sk-ant-test",
                model_id="claude-opus-5-5",
                messages=[{"role": "user", "content": "audit 49 parts"}],
                system_prompt="sys",
                max_tokens=4096,
                reasoning_effort="low",
                on_chunk=lambda _t: None,
            )
            self.assertTrue(res_sse["ok"], res_sse)
            self.assertEqual(res_sse["reply"], "Recovered SSE answer")
            self.assertEqual(len(recorded_bodies), 2)
            self.assertEqual(recorded_bodies[0].get("output_config"), {"effort": "low"})
            self.assertGreaterEqual(recorded_bodies[0]["max_tokens"], 8192)
            self.assertEqual(recorded_bodies[1].get("thinking"), {"type": "disabled"})
            self.assertNotIn("output_config", recorded_bodies[1])
            self.assertGreaterEqual(recorded_bodies[1]["max_tokens"], 16384)

            # B. Non-stream omitted thinking -> recovers cleanly
            ThinkingHandler.mode = "nonstream_omitted_then_recover"
            recorded_bodies.clear()
            res_ns = send_chat_completion(
                provider="anthropic",
                base_url=f"http://127.0.0.1:{port}/v1",
                api_key="sk-ant-test",
                model_id="claude-opus-5-5",
                messages=[{"role": "user", "content": "audit"}],
                system_prompt="sys",
                max_tokens=4096,
                reasoning_effort="medium",
            )
            self.assertTrue(res_ns["ok"], res_ns)
            self.assertEqual(res_ns["reply"], "Recovered non-stream answer")
            self.assertEqual(recorded_bodies[0].get("output_config"), {"effort": "medium"})
            self.assertGreaterEqual(recorded_bodies[0]["max_tokens"], 16384)
            self.assertEqual(recorded_bodies[1].get("thinking"), {"type": "disabled"})

            # C. effort="none" sends thinking.disabled; HTTP 400 rejecting thinking/output_config strips and succeeds
            ThinkingHandler.mode = "reject_400_then_ok"
            recorded_bodies.clear()
            res_400 = send_chat_completion(
                provider="anthropic",
                base_url=f"http://127.0.0.1:{port}/v1",
                api_key="sk-ant-test",
                model_id="claude-opus-5-5",
                messages=[{"role": "user", "content": "hello"}],
                system_prompt="sys",
                max_tokens=4096,
                reasoning_effort="none",
            )
            self.assertTrue(res_400["ok"], res_400)
            self.assertEqual(res_400["reply"], "Fallback OK after 400 strip")
            self.assertEqual(recorded_bodies[0].get("thinking"), {"type": "disabled"})
            self.assertNotIn("thinking", recorded_bodies[1])
            self.assertNotIn("output_config", recorded_bodies[1])
        finally:
            srv.shutdown()
            srv.server_close()

    def test_lifecycle_gcode_export_updates_slice_delta_and_notifications(self) -> None:
        env = FakeOrcaEnvironment()
        with tempfile.TemporaryDirectory() as td, \
             mock.patch("orca_ai_assistant.orca_bridge.presets.orca", env.orca), \
             mock.patch("orca_ai_assistant.controller.controller.orca", env.orca):
            ctrl = AssistantController(storage=StorageManager(td))
            view = RecordingView()
            ctrl.register_page(view)
            # Trigger a Pre-Flight danger so native notification fires on slice
            ctrl._last_plate_snapshot = {
                "has_model": True,
                "total_overhang_45_mm2": 0.0,
                "total_overhang_60_mm2": 0.0,
                "objects": [{"name": "Broken", "is_manifold": False, "mesh_errors": 3, "bed_contact_mm2": 500.0, "size_z": 10.0, "height_to_base_ratio": 0.5}],
                "warnings": [],
            }
            ctrl._last_presets_snapshot = inspect_slicer_presets("en", include_gcode=True)

            gcode_path = Path(td) / "exported.gcode"
            gcode_path.write_text(
                "; total layer number: 50\n; total filament used [g] = 40.0\n; estimated printing time (normal mode) = 1h 10m 0s\nG1 Z10.0\n",
                encoding="utf-8",
            )
            evt = types.SimpleNamespace(name="GCodeExportFinished")
            ctx = types.SimpleNamespace(code="Ok", msg=str(gcode_path))
            ctrl.handle_lifecycle_event(evt, ctx)

            self.assertTrue(_wait_until(lambda: any(m.get("type") == "context_updated" and m.get("last_slice") for m in view.messages)))
            upd = [m for m in view.messages if m.get("type") == "context_updated"][-1]
            self.assertEqual(upd["last_slice"]["layer_count"], 50)
            self.assertEqual(upd["last_slice"]["total_filament_g"], 40.0)
            self.assertEqual(upd["preflight"]["status"], "danger")
            self.assertEqual(len(env.notifications), 1)

    def test_gcode_export_fs_read_denial_backoff(self) -> None:
        env = FakeOrcaEnvironment()
        with tempfile.TemporaryDirectory() as td, \
             mock.patch("orca_ai_assistant.controller.controller.orca", env.orca):
            ctrl = AssistantController(storage=StorageManager(td))
            evt = types.SimpleNamespace(name="GCodeExportFinished")
            ctx = types.SimpleNamespace(code="Ok", msg=str(Path(td) / "denied.gcode"))

            with mock.patch("orca_ai_assistant.controller.controller.summarize_gcode_file", side_effect=PermissionError("denied")):
                ctrl._worker_on_gcode_exported(ctx.msg, auto_audit=False)
                self.assertTrue(ctrl._gcode_fs_read_denied)

            # Subsequent GCodeExportFinished events must short-circuit without calling handle_sliced_gcode_file
            with mock.patch.object(ctrl, "handle_sliced_gcode_file") as mock_handle:
                ctrl.handle_lifecycle_event(evt, ctx)
                mock_handle.assert_not_called()

            # Error dict mentioning permission/audit denial also latches backoff
            ctrl._gcode_fs_read_denied = False
            with mock.patch(
                "orca_ai_assistant.controller.controller.summarize_gcode_file",
                return_value={"ok": False, "error": "Audit permission denied for file"},
            ):
                ctrl._worker_on_gcode_exported(ctx.msg, auto_audit=False)
                self.assertTrue(ctrl._gcode_fs_read_denied)

    def test_multiplate_active_plate_filtering_and_fallback(self) -> None:
        env = FakeOrcaEnvironment()
        env.printer_values["printable_area"] = "0x0,256x0,256x256,0x256"

        def _make_plate_obj(name: str, cx: float, cy: float, slot: int) -> Any:
            vol = types.SimpleNamespace(
                is_modifier=lambda: False,
                is_negative_volume=lambda: False,
                is_support_enforcer=lambda: False,
                is_support_blocker=lambda: False,
                is_model_part=lambda: True,
                extruder_id=lambda: slot,
                mesh_errors_count=lambda: 0,
                is_fdm_support_painted=lambda: False,
                is_seam_painted=lambda: False,
                mesh=lambda: None,
            )
            bb = types.SimpleNamespace(
                min=types.SimpleNamespace(x=cx - 10.0, y=cy - 10.0, z=0.0),
                max=types.SimpleNamespace(x=cx + 10.0, y=cy + 10.0, z=20.0),
                size=lambda: types.SimpleNamespace(x=20.0, y=20.0, z=20.0),
            )
            inst = types.SimpleNamespace(
                bounding_box=lambda: bb,
                matrix=lambda: [[1, 0, 0, cx], [0, 1, 0, cy], [0, 0, 1, 0], [0, 0, 0, 1]],
                is_printable=lambda: True,
            )
            return types.SimpleNamespace(
                name=name,
                instances=lambda: [inst],
                volumes=lambda: [vol],
                raw_mesh_bounding_box=lambda: bb,
            )

        # OrcaSlicer 5-plate layout: stride = 256 * 1.2 = 307.2, cols = 3
        stride = 256.0 * 1.2
        plate_objs = [
            _make_plate_obj("Plate1_Part", 128.0 + 0 * stride, 128.0 - 0 * stride, 1),
            _make_plate_obj("Plate2_Part", 128.0 + 1 * stride, 128.0 - 0 * stride, 2),
            _make_plate_obj("Plate3_Silk", 128.0 + 2 * stride, 128.0 - 0 * stride, 5),
            _make_plate_obj("Plate4_Part", 128.0 + 0 * stride, 128.0 - 1 * stride, 3),
            _make_plate_obj("Plate5_Part", 128.0 + 1 * stride, 128.0 - 1 * stride, 4),
        ]
        active_plate = {"idx": 0}
        model_mock = types.SimpleNamespace(
            current_plate_index=lambda: active_plate["idx"],
            material_count=lambda: 0,
            is_mm_painted=lambda: False,
            is_fuzzy_skin_painted=lambda: False,
            objects=lambda: plate_objs,
        )
        env.orca.host.model = lambda: model_mock

        with mock.patch("orca_ai_assistant.orca_bridge.geometry.orca", env.orca):
            res0 = geometry_mod.inspect_plate_geometry("en")
            self.assertTrue(res0["has_model"])
            self.assertTrue(res0["active_plate_filtered"])
            self.assertEqual(res0["project_object_count"], 5)
            self.assertEqual([o["name"] for o in res0["objects"]], ["Plate1_Part"])

            active_plate["idx"] = 2
            res2 = geometry_mod.inspect_plate_geometry("en")
            self.assertTrue(res2["has_model"])
            self.assertEqual([o["name"] for o in res2["objects"]], ["Plate3_Silk"])
            self.assertEqual(res2["objects"][0]["extruder_ids"], [5])

            active_plate["idx"] = 3
            res3 = geometry_mod.inspect_plate_geometry("en")
            self.assertEqual([o["name"] for o in res3["objects"]], ["Plate4_Part"])

            active_plate["idx"] = 5
            res5 = geometry_mod.inspect_plate_geometry("en")
            self.assertFalse(res5["has_model"])
            self.assertEqual(res5["object_count"], 0)
            self.assertEqual(res5["project_object_count"], 5)

            # Fallback when printable_area is missing
            del env.printer_values["printable_area"]
            active_plate["idx"] = 2
            res_fb = geometry_mod.inspect_plate_geometry("en")
            self.assertFalse(res_fb["active_plate_filtered"])
            self.assertEqual(res_fb["object_count"], 5)

    def test_preflight_multi_extruder_values_active_slots_and_auto_brim(self) -> None:
        base_presets = {
            "flat_values": {
                "brim_type": "auto_brim",
                "sparse_infill_pattern": "crosshatch",
                "enable_support": "1",
                "curr_bed_type": "Textured PEI Plate",
                "nozzle_diameter": "0.4",
                "layer_height": "0.2",
                "outer_wall_line_width": "0.42",
                "inner_wall_line_width": "0.45",
                "outer_wall_speed": "150,150,150",
                "inner_wall_speed": "120",
                "sparse_infill_speed": "120",
                "wall_generator": "arachne",
                "wall_loops": "3",
                "top_shell_layers": "5",
            },
            "filament_slots": [
                {"slot": 1, "type": "PLA", "nozzle_temp": "220,220", "bed_temp": "60", "max_volumetric_speed": "21,40", "fan_max": "100,100", "close_fan_first_layers": "1"},
                {"slot": 3, "type": "PETG", "nozzle_temp": "250,250", "bed_temp": "70", "max_volumetric_speed": "16,16", "fan_max": "60,60", "close_fan_first_layers": "3"},
                {"slot": 5, "type": "PLA", "nozzle_temp": "230,230", "bed_temp": "55", "max_volumetric_speed": "12,12", "fan_max": "100,100", "close_fan_first_layers": "1"},
            ],
            "custom_gcode": {},
        }

        # Single-slot plate (Slot 5 only) with tiny contact + auto_brim:
        # Must NOT trigger ams_material_clash (unused Slot 3 PETG ignored),
        # MUST trigger volumetric_flow_exceeded against Slot 5 limit (12 vs 0.45*0.2*150=13.5 > 12*1.05=12.6),
        # and MUST trigger tiny_bed_contact_auto_brim.
        silk_plate = {
            "has_model": True,
            "is_mm_painted": False,
            "total_overhang_45_mm2": 0.0,
            "total_overhang_60_mm2": 0.0,
            "objects": [{
                "name": "TinyThumb",
                "is_manifold": True,
                "mesh_errors": 0,
                "bed_contact_mm2": 8.1,
                "size_z": 20.1,
                "height_to_base_ratio": 1.6,
                "extruder_ids": [5],
            }],
        }
        res_single = run_preflight_checks(silk_plate, base_presets, lang="en")
        ids_single = {c["id"] for c in res_single["checks"]}
        self.assertNotIn("ams_material_clash", ids_single)
        self.assertIn("volumetric_flow_exceeded", ids_single)
        self.assertIn("tiny_bed_contact_auto_brim", ids_single)
        brim_chk = next(c for c in res_single["checks"] if c["id"] == "tiny_bed_contact_auto_brim")
        self.assertEqual(brim_chk["fix"][0]["value"], "outer_only")

        # Multi-slot plate using BOTH Slot 3 (PETG) and Slot 5 (PLA):
        # MUST trigger ams_material_clash with real parsed temperatures (250/70°C) and (230/55°C), not 0°C!
        mixed_plate = {
            "has_model": True,
            "is_mm_painted": False,
            "total_overhang_45_mm2": 0.0,
            "total_overhang_60_mm2": 0.0,
            "objects": [
                {"name": "Body", "is_manifold": True, "mesh_errors": 0, "bed_contact_mm2": 500.0, "size_z": 40.0, "height_to_base_ratio": 1.0, "extruder_ids": [3]},
                {"name": "Joint", "is_manifold": True, "mesh_errors": 0, "bed_contact_mm2": 200.0, "size_z": 20.0, "height_to_base_ratio": 0.8, "extruder_ids": [5]},
            ],
        }
        res_mixed = run_preflight_checks(mixed_plate, base_presets, lang="en")
        clash = next((c for c in res_mixed["checks"] if c["id"] == "ams_material_clash"), None)
        self.assertIsNotNone(clash)
        assert clash is not None
        self.assertIn("250/70°C", clash["detail"])
        self.assertIn("230/55°C", clash["detail"])

    def test_gcode_max_z_ignores_end_gcode_park_and_plate_selected_resets_baseline(self) -> None:
        # Case 1: max_z_height comment present, end G-code parks Z95.9 -> must report 32.0
        gcode_with_header = "\n".join([
            "; total layer number: 159",
            "; max_z_height: 32.00",
            "; CHANGE_LAYER",
            "; Z_HEIGHT: 31.8",
            "G1 Z31.8 F1200",
            ";======== P2S end gcode ==========",
            "G1 Z95.9 F3000 ; park bed/head",
        ])
        s1 = summarize_gcode_text(gcode_with_header, "plate3.gcode")
        self.assertEqual(s1["max_z"], 32.0)

        # Case 2: No max_z_height comment, end G-code marker followed by G1 Z120.0 -> must report 24.4
        gcode_no_header = "\n".join([
            "G1 Z0.2 F1200",
            "G1 Z24.4 F1200",
            "; machine_end_gcode",
            "G1 Z120.0 F3000",
        ])
        s2 = summarize_gcode_text(gcode_no_header, "nohdr.gcode")
        self.assertEqual(s2["max_z"], 24.4)

        # Case 3: PlateSelected lifecycle resets _baseline_slice and _slice_delta
        env = FakeOrcaEnvironment()
        with tempfile.TemporaryDirectory() as td, \
             mock.patch("orca_ai_assistant.orca_bridge.presets.orca", env.orca), \
             mock.patch("orca_ai_assistant.controller.controller.orca", env.orca):
            ctrl = AssistantController(storage=StorageManager(td))
            ctrl._baseline_slice = {"ok": True, "estimated_time_sec": 3600}
            ctrl._slice_delta = {"time_delta_sec": -600}
            ctrl.handle_lifecycle_event(types.SimpleNamespace(name="PlateSelected"), types.SimpleNamespace(code="Ok"))
            self.assertIsNone(ctrl._baseline_slice)
            self.assertIsNone(ctrl._slice_delta)

    @unittest.skipUnless(HAS_NUMPY, "numpy not available")
    def test_hybrid_orthographic_renderer_and_mcp_image_content(self) -> None:
        import base64
        import struct
        import zlib
        from orca_ai_assistant.mcp.server import OrcaMCPServer
        from orca_ai_assistant.orca_bridge.mesh_renderer import render_meshes_orthographic_png

        np = geometry_mod.np
        verts = np.array(
            [
                [0, 0, 0], [20, 0, 0], [20, 20, 0], [0, 20, 0],
                [0, 0, 20], [20, 0, 20], [20, 20, 20], [0, 20, 20],
            ],
            dtype=np.float64,
        )
        tris = np.array(
            [
                [0, 2, 1], [0, 3, 2],
                [4, 5, 6], [4, 6, 7],
                [0, 1, 5], [0, 5, 4],
                [2, 3, 7], [2, 7, 6],
                [0, 4, 7], [0, 7, 3],
                [1, 2, 6], [1, 6, 5],
            ],
            dtype=np.int32,
        )
        res = render_meshes_orthographic_png(
            [[{"vertices": verts, "triangles": tris, "matrix": np.eye(4)}]],
            views=("top", "front", "bottom"),
            panel_size=240,
        )
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["width"], 240 * 3 + 4)
        self.assertEqual(res["height"], 255)  # 240 px panel + 15 px legend row
        png_raw = base64.b64decode(res["png_b64"])
        self.assertTrue(png_raw.startswith(b"\x89PNG\r\n\x1a\n"))
        w, h = struct.unpack("!II", png_raw[16:24])
        self.assertEqual((w, h), (724, 255))

        # Decode IDAT scanlines to verify low-poly box interior pixels are filled (not 12 dots!)
        idat_pos = png_raw.index(b"IDAT")
        idat_len = struct.unpack("!I", png_raw[idat_pos - 4 : idat_pos])[0]
        raw_img = zlib.decompress(png_raw[idat_pos + 4 : idat_pos + 4 + idat_len])
        stride = 1 + w * 3
        arr = np.frombuffer(raw_img, dtype=np.uint8).reshape(h, stride)[:, 1:].reshape(h, w, 3)

        top_panel = arr[:, :240]
        bottom_panel = arr[:, 484:724]
        green_px = int(np.sum((top_panel[:, :, 0] == 16) & (top_panel[:, :, 1] == 185) & (top_panel[:, :, 2] == 129)))
        cyan_px = int(np.sum((bottom_panel[:, :, 0] == 14) & (bottom_panel[:, :, 1] == 165) & (bottom_panel[:, :, 2] == 233)))
        self.assertGreater(green_px, 10000)
        self.assertGreater(cyan_px, 10000)

        # Verify MCP render_plate_preview returns ImageContent without leaking png_b64 into the text block
        env = FakeOrcaEnvironment()
        vol_mock = types.SimpleNamespace(
            is_modifier=lambda: False,
            is_negative_volume=lambda: False,
            is_support_enforcer=lambda: False,
            is_support_blocker=lambda: False,
            is_model_part=lambda: True,
            extruder_id=lambda: 1,
            mesh_errors_count=lambda: 0,
            is_fdm_support_painted=lambda: False,
            is_seam_painted=lambda: False,
            matrix=lambda: np.eye(4),
            mesh=lambda: types.SimpleNamespace(
                volume=lambda: 8000.0,
                triangle_count=lambda: 12,
                is_manifold=lambda: True,
                vertices=lambda: verts,
                triangles=lambda: tris,
            ),
        )
        bb_mock = types.SimpleNamespace(
            min=types.SimpleNamespace(x=0.0, y=0.0, z=0.0),
            max=types.SimpleNamespace(x=20.0, y=20.0, z=20.0),
            size=lambda: types.SimpleNamespace(x=20.0, y=20.0, z=20.0),
        )
        inst_mock = types.SimpleNamespace(bounding_box=lambda: bb_mock, matrix=lambda: np.eye(4), is_printable=lambda: True)
        obj_mock = types.SimpleNamespace(name="TestBox.stl", instances=lambda: [inst_mock], volumes=lambda: [vol_mock], raw_mesh_bounding_box=lambda: bb_mock)
        env.orca.host.model = lambda: types.SimpleNamespace(
            current_plate_index=lambda: 0,
            material_count=lambda: 1,
            is_mm_painted=lambda: False,
            is_fuzzy_skin_painted=lambda: False,
            objects=lambda: [obj_mock],
        )
        with (
            mock.patch("orca_ai_assistant.orca_bridge.presets.orca", env.orca),
            mock.patch("orca_ai_assistant.orca_bridge.geometry.orca", env.orca),
            mock.patch("orca_ai_assistant.controller.controller.orca", env.orca),
            tempfile.TemporaryDirectory() as td,
        ):
            ctrl = AssistantController(storage=StorageManager(td))
            srv = OrcaMCPServer(ctrl, host="127.0.0.1", port=0)
            rpc_res = srv.handle_jsonrpc({
                "jsonrpc": "2.0",
                "id": 99,
                "method": "tools/call",
                "params": {"name": "render_plate_preview", "arguments": {"views": ["top", "bottom"], "panel_size": 160}},
            })
            assert rpc_res is not None
            tool_out = rpc_res["result"]
            self.assertFalse(tool_out["isError"])
            self.assertEqual(len(tool_out["content"]), 2)
            self.assertEqual(tool_out["content"][1]["type"], "image")
            self.assertEqual(tool_out["content"][1]["mimeType"], "image/png")
            self.assertNotIn("png_b64", tool_out["content"][0]["text"])
            self.assertNotIn("_mcp_extra_content", tool_out["content"][0]["text"])
            self.assertNotIn("png_b64", tool_out["content"][0]["text"])

    @unittest.skipUnless(HAS_NUMPY, "numpy not available")
    def test_orientation_detector_tilted_and_orthogonal_without_organic_false_positives(self) -> None:
        import math
        np = geometry_mod.np

        def _box_mesh(x0: float, y0: float, z0: float, x1: float, y1: float, z1: float) -> tuple[Any, Any]:
            v = np.array([
                [x0, y0, z0], [x1, y0, z0], [x1, y1, z0], [x0, y1, z0],
                [x0, y0, z1], [x1, y0, z1], [x1, y1, z1], [x0, y1, z1],
            ], dtype=np.float64)
            t = np.array([
                [0, 2, 1], [0, 3, 2],
                [4, 5, 6], [4, 6, 7],
                [0, 1, 5], [0, 5, 4],
                [2, 3, 7], [2, 7, 6],
                [0, 4, 7], [0, 7, 3],
                [1, 2, 6], [1, 6, 5],
            ], dtype=np.int32)
            return v, t

        # A) Flat 30x30x10 slab tilted 35 deg around X -> tilted_planar_face
        sv, st = _box_mesh(-15, -15, 0, 15, 15, 10)
        ang = math.radians(35.0)
        rot_x = np.array([
            [1.0, 0.0, 0.0, 0.0],
            [0.0, math.cos(ang), -math.sin(ang), 0.0],
            [0.0, math.sin(ang), math.cos(ang), 10.0],
            [0.0, 0.0, 0.0, 1.0],
        ], dtype=np.float64)
        tilted_items = [{"vertices": sv, "triangles": st, "matrix": rot_x, "raw_volume_mm3": None}]
        geo_t = geometry_mod.analyze_object_meshes_numpy(tilted_items)
        assert geo_t is not None
        hint_t = geometry_mod.detect_orientation_issues(
            tilted_items, geo_t["bed_contact_mm2"], geo_t["overhang_60_mm2"], geo_t["total_surface_mm2"],
            obj_name="TiltedSlab.stl", lang="en",
        )
        self.assertIsNotNone(hint_t)
        assert hint_t is not None
        self.assertEqual(hint_t["kind"], "tilted_planar_face")
        self.assertGreaterEqual(hint_t["tilt_deg"], 30.0)
        self.assertLessEqual(hint_t["tilt_deg"], 40.0)

        # B) Sideways T-bracket: narrow 4x40 stem on bed + huge 40x40x4 overhanging flange at Z=20..24
        stem_v, stem_t = _box_mesh(0, 0, 0, 4, 40, 24)
        flange_v, flange_t = _box_mesh(4, 0, 20, 44, 40, 24)
        bracket_items = [
            {"vertices": stem_v, "triangles": stem_t, "matrix": np.eye(4), "raw_volume_mm3": None},
            {"vertices": flange_v, "triangles": flange_t, "matrix": np.eye(4), "raw_volume_mm3": None},
        ]
        geo_b = geometry_mod.analyze_object_meshes_numpy(bracket_items)
        assert geo_b is not None
        hint_b = geometry_mod.detect_orientation_issues(
            bracket_items, geo_b["bed_contact_mm2"], geo_b["overhang_60_mm2"], geo_b["total_surface_mm2"],
            obj_name="Bracket.stl", support_painted=True, lang="en",
        )
        self.assertIsNotNone(hint_b)
        assert hint_b is not None
        self.assertEqual(hint_b["kind"], "better_orthogonal_orientation")
        self.assertTrue(hint_b["painted_warning"])
        self.assertLess(hint_b["projected_overhang_60_mm2"], hint_b["current_overhang_60_mm2"] / 3.0)

        # C) Pure organic UV sphere (no large planar faces) -> NO false positive
        lats, lons = 18, 28
        sph_verts = []
        sph_tris = []
        for i in range(lats + 1):
            theta = math.pi * i / lats
            for j in range(lons):
                phi = 2.0 * math.pi * j / lons
                sph_verts.append([
                    20.0 * math.sin(theta) * math.cos(phi),
                    20.0 * math.sin(theta) * math.sin(phi),
                    20.0 * math.cos(theta) + 20.0,
                ])
        for i in range(lats):
            for j in range(lons):
                jn = (j + 1) % lons
                a = i * lons + j
                b = i * lons + jn
                c = (i + 1) * lons + j
                d = (i + 1) * lons + jn
                if i != 0:
                    sph_tris.append([a, c, b])
                if i != lats - 1:
                    sph_tris.append([b, c, d])
        sph_items = [{"vertices": np.array(sph_verts), "triangles": np.array(sph_tris), "matrix": np.eye(4), "raw_volume_mm3": None}]
        geo_s = geometry_mod.analyze_object_meshes_numpy(sph_items)
        assert geo_s is not None
        hint_s = geometry_mod.detect_orientation_issues(
            sph_items, geo_s["bed_contact_mm2"], geo_s["overhang_60_mm2"], geo_s["total_surface_mm2"],
            obj_name="OrganicHead.stl", lang="en",
        )
        self.assertIsNone(hint_s)

    def test_gcode_physics_audit_orca25_bambu_and_multiplate_3mf(self) -> None:
        lines = [
            "; generated by OrcaSlicer 2.5.3",
            "; total layer number: 5",
            "; max_z_height: 1.00",
            "; estimated printing time (normal mode) = 0h 12m 0s",
            "; filament used [g] = 15.0",
            "M83",
            "T1000",  # Bambu special tool code -> must be ignored as filament change
            "; CHANGE_LAYER",
            "G1 Z0.2 F1200",
            ";LAYER_CHANGE",
            "G1 Z0.4 F1200",
            "; CHANGE_LAYER",
            "; LAYER_HEIGHT: 0.2",
            "; LINE_WIDTH: 0.42",
            "G1 Z0.6 F1200",
            "; FEATURE: Outer wall",
            "G1 X10 Y10 E1.0 F3000",   # 50 mm/s
            "G1 X30 Y10 E1.0 F3000",   # 50 mm/s (seg_len=20 >= 5)
            "; FEATURE: Overhang wall",
            "G1 X30 Y30 E1.0 F600",    # 10 mm/s -> excluded from outer wall variance!
            "; CHANGE_LAYER",
            "G1 Z0.8 F1200",
            "; FEATURE: Outer wall",
            "G1 X10 Y30 E1.0 F9000",   # 150 mm/s (3x variance!)
            "G1 X10 Y10 E1.0 F9000",   # 150 mm/s
            "G2 X20 Y40 I5 J5 E0.8 F9000",  # Arc G2 -> excluded from linear MVS flow calc
            "; CHANGE_LAYER",
            "G1 Z1.0 F1200",
            "; FEATURE: Inner wall",
        ]
        # Inject 26 grouped retractions within ~5 mm of positive E (wipe-retract sequence = 1 retract)
        for i in range(26):
            x_base = 10.0 + (i % 5) * 2.0
            lines.append(f"G1 X{x_base:.1f} Y10 E-0.4 F2400")
            lines.append(f"G1 X{x_base + 0.5:.1f} Y10 E-0.4 F2400")  # second step of same retract
            lines.append(f"G1 X{x_base + 1.0:.1f} Y10 E0.15 F1800")   # 26 * 0.15 = 3.9 mm < 10 mm window
        lines.extend([
            "G10",  # firmware retraction
            "G11",
            ";======== P2S end gcode ==========",
            "G1 Z120.0 F3000",
            "; CONFIG_BLOCK_START",
            "; use_volumetric_e = 0",
            "; filament_diameter = 1.75",
        ])
        s = summarize_gcode_text("\n".join(lines), "orca25_bambu.gcode")
        self.assertTrue(s["ok"])
        self.assertEqual(s["max_z"], 1.0)
        self.assertEqual(s["filament_changes"], 0)
        phys = s["physics"]
        self.assertGreaterEqual(phys["retraction_peak_per_10mm"], 25)
        self.assertGreaterEqual(phys["outer_wall_speed_ratio"], 2.2)
        self.assertAlmostEqual(phys["peak_mvs_p99_mm3_s"], 0.42 * 0.2 * 150.0, places=1)

        # Pre-Flight triggers outer_wall_speed_variance ONLY when Silk PLA is active
        silk_presets = {
            "flat_values": {"brim_type": "outer_only", "sparse_infill_pattern": "gyroid", "enable_support": "1", "curr_bed_type": "Textured PEI Plate", "nozzle_diameter": "0.4", "layer_height": "0.2", "wall_generator": "arachne", "wall_loops": "3", "top_shell_layers": "4"},
            "filament_slots": [{"slot": 5, "name": "SUNLU PLA SILK", "type": "PLA", "nozzle_temp": "230", "bed_temp": "60", "max_volumetric_speed": "12", "fan_max": "100", "close_fan_first_layers": "1"}],
            "custom_gcode": {},
        }
        plain_presets = {
            **silk_presets,
            "filament_slots": [{"slot": 1, "name": "SUNLU PLA BASIC", "type": "PLA", "nozzle_temp": "220", "bed_temp": "60", "max_volumetric_speed": "20", "fan_max": "100", "close_fan_first_layers": "1"}],
        }
        plate_s = {"has_model": True, "total_overhang_45_mm2": 0.0, "total_overhang_60_mm2": 0.0, "objects": [{"name": "Part", "is_manifold": True, "mesh_errors": 0, "bed_contact_mm2": 500.0, "size_z": 20.0, "height_to_base_ratio": 1.0, "extruder_ids": [5]}]}
        pf_silk = run_preflight_checks(plate_s, silk_presets, last_slice=s, lang="en")
        pf_silk_ids = {c["id"] for c in pf_silk["checks"]}
        self.assertIn("high_retraction_density", pf_silk_ids)
        self.assertIn("outer_wall_speed_variance", pf_silk_ids)

        plate_p = {"has_model": True, "total_overhang_45_mm2": 0.0, "total_overhang_60_mm2": 0.0, "objects": [{"name": "Part", "is_manifold": True, "mesh_errors": 0, "bed_contact_mm2": 500.0, "size_z": 20.0, "height_to_base_ratio": 1.0, "extruder_ids": [1]}]}
        pf_plain = run_preflight_checks(plate_p, plain_presets, last_slice=s, lang="en")
        self.assertNotIn("outer_wall_speed_variance", {c["id"] for c in pf_plain["checks"]})

        # Multi-plate .gcode.3mf boundary resets in_end_gcode
        with tempfile.TemporaryDirectory() as td:
            tmf = Path(td) / "multi.gcode.3mf"
            with zipfile.ZipFile(tmf, "w") as zf:
                zf.writestr("Metadata/plate_1.gcode", "G1 Z10.0 F1200\n; machine_end_gcode\nG1 Z150.0 F3000\n")
                zf.writestr("Metadata/plate_2.gcode", "G1 Z22.5 F1200\n; machine_end_gcode\nG1 Z160.0 F3000\n")
            sm = summarize_gcode_file(tmf)
            self.assertEqual(sm["max_z"], 22.5)

    def test_hardware_limits_guard_reject_warn_force_and_undo_bypass(self) -> None:
        env = FakeOrcaEnvironment()
        env.printer_values.update({
            "machine_max_speed_x": "250,150",
            "machine_max_speed_y": "250,150",
            "machine_max_acceleration_x": "5000,3000",
            "machine_max_acceleration_y": "5000,3000",
        })
        env.filament_slots[1].update({
            "nozzle_temperature_range_low": "190",
            "nozzle_temperature_range_high": "230",
        })
        with (
            mock.patch("orca_ai_assistant.orca_bridge.presets.orca", env.orca),
            mock.patch("orca_ai_assistant.orca_bridge.geometry.orca", env.orca),
            mock.patch("orca_ai_assistant.controller.controller.orca", env.orca),
            tempfile.TemporaryDirectory() as td,
        ):
            ctrl = AssistantController(storage=StorageManager(td))

            # 1) Protected key blocked + speed exceeding 250 mm/s applied WITHOUT silent clamping + warning
            res1 = ctrl.apply_changes_sync(
                [
                    {"key": "machine_max_speed_x", "value": "999", "category": "printer"},
                    {"key": "outer_wall_speed", "value": "400", "category": "process"},
                ],
                source="mcp",
            )
            self.assertEqual(env.printer_values["machine_max_speed_x"], "250,150")
            self.assertTrue(any("machine_max_speed_x" in e for e in res1["errors"]))
            self.assertEqual(env.process_values["outer_wall_speed"], "400")
            self.assertTrue(any("250" in w for w in res1["warnings"]))

            # 2) Extreme nozzle/bed temperatures rejected without force=True
            res2 = ctrl.apply_changes_sync(
                [
                    {"key": "nozzle_temperature", "value": "400", "category": "filament", "slot": 1},
                    {"key": "textured_plate_temp", "value": "150", "category": "filament", "slot": 1},
                ],
                source="mcp",
            )
            self.assertFalse(res2["ok"])
            self.assertEqual(len(res2["errors"]), 2)
            self.assertEqual(env.filament_slots[1]["nozzle_temperature"], "215")

            # 3) force=True permits protected key override (preserving 2-element vector cardinality)
            res3 = ctrl.apply_changes_sync(
                [{"key": "machine_max_speed_x", "value": "350", "category": "printer"}],
                source="mcp",
                force=True,
            )
            self.assertTrue(res3["ok"])
            self.assertEqual(env.printer_values["machine_max_speed_x"], "350,350")

            # 4) Undo bypasses hardware limit guards cleanly
            undo_res = ctrl.undo_apply_sync(res3["record_id"])
            self.assertTrue(undo_res["ok"])
            self.assertEqual(env.printer_values["machine_max_speed_x"], "250,150")

            # 5) Snapshot save/restore bypasses hardware limit guards cleanly
            env.process_values["outer_wall_speed"] = "420"
            snaps = ctrl.save_snapshot_sync("HighSpeedSnap")
            snap_id = snaps[0]["id"]
            env.process_values["outer_wall_speed"] = "120"
            rest = ctrl.restore_snapshot_sync(snap_id)
            self.assertTrue(rest["ok"])
            self.assertEqual(env.process_values["outer_wall_speed"], "420")


# ============================================================================
# 6B. Built-in Local MCP Server (Streamable HTTP JSON-RPC 2.0)
# ============================================================================

class TestBuiltInMCPServer(unittest.TestCase):
    def _http_call(
        self,
        port: int,
        method: str,
        path: str,
        body: Any = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, str], str]:
        import http.client

        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            hdrs = dict(headers or {})
            raw_body: bytes | None = None
            if body is not None:
                if isinstance(body, (dict, list)):
                    raw_body = json.dumps(body).encode("utf-8")
                    hdrs.setdefault("Content-Type", "application/json")
                elif isinstance(body, bytes):
                    raw_body = body
                else:
                    raw_body = str(body).encode("utf-8")
            conn.request(method, path, body=raw_body, headers=hdrs)
            resp = conn.getresponse()
            data = resp.read().decode("utf-8", errors="replace")
            resp_headers = {k.lower(): v for k, v in resp.getheaders()}
            return resp.status, resp_headers, data
        finally:
            conn.close()

    def test_mcp_http_protocol_security_and_live_tools(self) -> None:
        from orca_ai_assistant.mcp.server import OrcaMCPServer

        env = FakeOrcaEnvironment()
        with (
            mock.patch("orca_ai_assistant.orca_bridge.presets.orca", env.orca),
            mock.patch("orca_ai_assistant.orca_bridge.geometry.orca", env.orca),
            mock.patch("orca_ai_assistant.controller.controller.orca", env.orca),
            tempfile.TemporaryDirectory() as td,
        ):
            storage = StorageManager(storage_dir=td)
            token = storage.ensure_mcp_token()
            storage.update_settings({
                "mcp_enabled": True,
                "mcp_require_auth": True,
                "mcp_allow_write": True,
                "mcp_allow_gcode_write": True,
            })
            ctrl = AssistantController(storage=storage)
            srv = OrcaMCPServer(ctrl, host="127.0.0.1", port=0)
            self.assertTrue(srv.start(), srv.last_error)
            try:
                port = srv.actual_port
                self.assertGreater(port, 0)

                # 1. /health succeeds without leaking token
                st, _, body = self._http_call(port, "GET", "/health")
                self.assertEqual(st, 200)
                health = json.loads(body)
                self.assertTrue(health["ok"])
                self.assertEqual(health["version"], PLUGIN_VERSION)
                self.assertNotIn(token, body)

                # 2. DNS rebinding Host & Origin checks -> 403
                st, _, _ = self._http_call(
                    port,
                    "POST",
                    "/mcp",
                    body={"jsonrpc": "2.0", "id": 1, "method": "ping"},
                    headers={"Host": "evil.example:18765", "Authorization": f"Bearer {token}"},
                )
                self.assertEqual(st, 403)

                st, _, _ = self._http_call(
                    port,
                    "POST",
                    "/mcp",
                    body={"jsonrpc": "2.0", "id": 1, "method": "ping"},
                    headers={"Origin": "https://evil.example", "Authorization": f"Bearer {token}"},
                )
                self.assertEqual(st, 403)

                # 3. Missing / wrong Bearer token -> 401
                st, _, _ = self._http_call(
                    port,
                    "POST",
                    "/mcp",
                    body={"jsonrpc": "2.0", "id": 1, "method": "ping"},
                )
                self.assertEqual(st, 401)

                st, _, _ = self._http_call(
                    port,
                    "POST",
                    "/mcp",
                    body={"jsonrpc": "2.0", "id": 1, "method": "ping"},
                    headers={"Authorization": "Bearer wrong_token"},
                )
                self.assertEqual(st, 401)

                auth = {"Authorization": f"Bearer {token}"}

                # 4. initialize + notifications/initialized + ping
                st, hdrs, body = self._http_call(
                    port,
                    "POST",
                    "/mcp",
                    body={
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "initialize",
                        "params": {"protocolVersion": "2025-03-26", "clientInfo": {"name": "test-client", "version": "1.0"}},
                    },
                    headers=auth,
                )
                self.assertEqual(st, 200)
                self.assertIn("mcp-session-id", hdrs)
                init_res = json.loads(body)["result"]
                self.assertEqual(init_res["protocolVersion"], "2025-03-26")
                self.assertEqual(init_res["serverInfo"]["version"], PLUGIN_VERSION)

                st, _, body = self._http_call(
                    port,
                    "POST",
                    "/mcp",
                    body={"jsonrpc": "2.0", "method": "notifications/initialized"},
                    headers=auth,
                )
                self.assertEqual(st, 202)
                self.assertEqual(body, "")

                st, _, _ = self._http_call(port, "GET", "/mcp", headers=auth)
                self.assertEqual(st, 405)

                # 5. tools/list has all 13 tools & resources/list has 4 resources
                st, _, body = self._http_call(
                    port, "POST", "/mcp", body={"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, headers=auth
                )
                self.assertEqual(st, 200)
                tools = {t["name"] for t in json.loads(body)["result"]["tools"]}
                self.assertEqual(len(tools), 13)
                self.assertIn("render_plate_preview", tools)
                self.assertIn("render_slice_preview", tools)
                self.assertIn("apply_settings", tools)
                self.assertIn("set_custom_gcode", tools)
                self.assertIn("undo_last_apply", tools)

                st, _, body = self._http_call(
                    port, "POST", "/mcp", body={"jsonrpc": "2.0", "id": 3, "method": "resources/list"}, headers=auth
                )
                self.assertEqual(st, 200)
                res_uris = {r["uri"] for r in json.loads(body)["result"]["resources"]}
                self.assertEqual(
                    res_uris,
                    {"orca://scene/context", "orca://presets/current", "orca://preflight/scorecard", "orca://gcode/last_slice"},
                )

                # 6. Read setting & resource
                st, _, body = self._http_call(
                    port,
                    "POST",
                    "/mcp",
                    body={
                        "jsonrpc": "2.0",
                        "id": 4,
                        "method": "tools/call",
                        "params": {"name": "get_setting", "arguments": {"keys": ["layer_height", "nozzle_temperature"], "slot": 2}},
                    },
                    headers=auth,
                )
                self.assertEqual(st, 200)
                get_res = json.loads(json.loads(body)["result"]["content"][0]["text"])
                self.assertTrue(get_res["ok"])
                self.assertEqual(get_res["values"]["layer_height"], "0.2")
                self.assertEqual(get_res["values"]["nozzle_temperature"], "245")

                st, _, body = self._http_call(
                    port,
                    "POST",
                    "/mcp",
                    body={"jsonrpc": "2.0", "id": 5, "method": "resources/read", "params": {"uri": "orca://scene/context"}},
                    headers=auth,
                )
                self.assertEqual(st, 200)
                ctx_text = json.loads(body)["result"]["contents"][0]["text"]
                self.assertIn("Bambu Lab X1C", ctx_text)

                # 7. apply_settings + native notification + undo_last_apply
                notif_before = len(env.notifications)
                st, _, body = self._http_call(
                    port,
                    "POST",
                    "/mcp",
                    body={
                        "jsonrpc": "2.0",
                        "id": 6,
                        "method": "tools/call",
                        "params": {
                            "name": "apply_settings",
                            "arguments": {"changes": [{"key": "sparse_infill_pattern", "value": "cross_hatch"}]},
                        },
                    },
                    headers=auth,
                )
                self.assertEqual(st, 200)
                app_res = json.loads(json.loads(body)["result"]["content"][0]["text"])
                self.assertTrue(app_res["ok"], app_res)
                self.assertEqual(env.process_values["sparse_infill_pattern"], "crosshatch")
                self.assertGreater(len(env.notifications), notif_before)

                # Reject custom G-code inside apply_settings
                st, _, body = self._http_call(
                    port,
                    "POST",
                    "/mcp",
                    body={
                        "jsonrpc": "2.0",
                        "id": 7,
                        "method": "tools/call",
                        "params": {
                            "name": "apply_settings",
                            "arguments": {"changes": [{"key": "machine_end_gcode", "value": "M104 S0"}]},
                        },
                    },
                    headers=auth,
                )
                self.assertTrue(json.loads(body)["result"]["isError"])

                # undo_last_apply restores gyroid
                st, _, body = self._http_call(
                    port,
                    "POST",
                    "/mcp",
                    body={"jsonrpc": "2.0", "id": 8, "method": "tools/call", "params": {"name": "undo_last_apply", "arguments": {}}},
                    headers=auth,
                )
                self.assertTrue(json.loads(json.loads(body)["result"]["content"][0]["text"])["ok"])
                self.assertEqual(env.process_values["sparse_infill_pattern"], "gyroid")

                # 8. set_custom_gcode blocks danger without force, applies safe G-code with diff
                st, _, body = self._http_call(
                    port,
                    "POST",
                    "/mcp",
                    body={
                        "jsonrpc": "2.0",
                        "id": 9,
                        "method": "tools/call",
                        "params": {"name": "set_custom_gcode", "arguments": {"key": "machine_end_gcode", "gcode": ""}},
                    },
                    headers=auth,
                )
                gc_err = json.loads(body)["result"]
                self.assertTrue(gc_err["isError"])
                self.assertTrue(json.loads(gc_err["content"][0]["text"])["blocked_by_linter"])

                st, _, body = self._http_call(
                    port,
                    "POST",
                    "/mcp",
                    body={
                        "jsonrpc": "2.0",
                        "id": 10,
                        "method": "tools/call",
                        "params": {
                            "name": "set_custom_gcode",
                            "arguments": {"key": "machine_end_gcode", "gcode": "M104 S0\nM140 S0\nM84"},
                        },
                    },
                    headers=auth,
                )
                gc_ok = json.loads(json.loads(body)["result"]["content"][0]["text"])
                self.assertTrue(gc_ok["ok"], gc_ok)
                self.assertIn("+M84", gc_ok["diff"])

                # 9. manage_snapshots save/list/restore/delete + show_notification
                st, _, body = self._http_call(
                    port,
                    "POST",
                    "/mcp",
                    body={"jsonrpc": "2.0", "id": 11, "method": "tools/call", "params": {"name": "manage_snapshots", "arguments": {"action": "save", "name": "MCP Snap"}}},
                    headers=auth,
                )
                snap_id = json.loads(json.loads(body)["result"]["content"][0]["text"])["snapshots"][0]["id"]
                self.assertTrue(snap_id)

                st, _, body = self._http_call(
                    port,
                    "POST",
                    "/mcp",
                    body={"jsonrpc": "2.0", "id": 12, "method": "tools/call", "params": {"name": "show_notification", "arguments": {"message": "MCP hello", "level": "info"}}},
                    headers=auth,
                )
                self.assertTrue(json.loads(json.loads(body)["result"]["content"][0]["text"])["displayed_native"])

                # 10. Read-only & G-code write toggles enforce permissions
                storage.update_settings({"mcp_allow_gcode_write": False})
                st, _, body = self._http_call(
                    port,
                    "POST",
                    "/mcp",
                    body={"jsonrpc": "2.0", "id": 13, "method": "tools/call", "params": {"name": "set_custom_gcode", "arguments": {"key": "machine_end_gcode", "gcode": "M104 S0\nM140 S0"}}},
                    headers=auth,
                )
                self.assertTrue(json.loads(body)["result"]["isError"])

                storage.update_settings({"mcp_allow_write": False})
                st, _, body = self._http_call(
                    port,
                    "POST",
                    "/mcp",
                    body={"jsonrpc": "2.0", "id": 14, "method": "tools/call", "params": {"name": "apply_settings", "arguments": {"changes": [{"key": "wall_loops", "value": "4"}]}}},
                    headers=auth,
                )
                self.assertTrue(json.loads(body)["result"]["isError"])
            finally:
                srv.stop()
                self.assertFalse(srv.is_running)

    def test_controller_mcp_lifecycle_and_token_regeneration(self) -> None:
        import socket

        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.bind(("127.0.0.1", 0))
            free_port = int(probe.getsockname()[1])

        with tempfile.TemporaryDirectory() as td:
            storage = StorageManager(storage_dir=td)
            ctrl = AssistantController(storage=storage)
            view = RecordingView()
            ctrl.register_page(view)
            try:
                status0 = ctrl.sync_mcp_server(emit_update=False)
                self.assertFalse(status0["running"])

                ctrl.handle_message_on_ui({
                    "action": "save_settings",
                    "settings": {"mcp_enabled": True, "mcp_port": free_port},
                }, source_view=view)
                st_after_save = ctrl.get_mcp_status()
                self.assertTrue(st_after_save["enabled"])
                self.assertTrue(st_after_save["running"])
                self.assertEqual(st_after_save["port"], free_port)
                self.assertTrue(st_after_save["token"].startswith("orca_mcp_"))

                old_tok = st_after_save["token"]
                ctrl.handle_message_on_ui({"action": "mcp_regenerate_token"}, source_view=view)
                new_tok = ctrl.get_mcp_status()["token"]
                self.assertNotEqual(old_tok, new_tok)
                self.assertTrue(any(m.get("type") == "mcp_status_updated" for m in view.messages))
            finally:
                ctrl.shutdown_mcp_server()

    @unittest.skipUnless(HAS_NUMPY, "NumPy required for MCP slice preview test")
    def test_mcp_render_slice_preview_and_process_global_server_handoff(self) -> None:
        import base64
        from orca_ai_assistant.mcp.server import OrcaMCPServer

        env = FakeOrcaEnvironment()
        with (
            mock.patch("orca_ai_assistant.orca_bridge.presets.orca", env.orca),
            mock.patch("orca_ai_assistant.orca_bridge.geometry.orca", env.orca),
            mock.patch("orca_ai_assistant.controller.controller.orca", env.orca),
            tempfile.TemporaryDirectory() as td,
        ):
            storage = StorageManager(storage_dir=td)
            tok = storage.ensure_mcp_token()
            storage.update_settings({"mcp_enabled": True, "mcp_require_auth": True})
            ctrl = AssistantController(storage=storage)

            gp = Path(td) / "cat_slice.gcode"
            gp.write_text(
                "; CONFIG_BLOCK_START\n; machine_end_gcode = M104 S0\n; CONFIG_BLOCK_END\n"
                "M83\n; CHANGE_LAYER\n; Z_HEIGHT: 0.2\n; FEATURE: Support\nG0 X10 Y10 Z0.2\nG1 X20 Y10 E0.4 F3000\n"
                "; FEATURE: Outer wall\nG0 X30 Y10 Z0.2\nG1 X50 Y10 E0.8 F5000\n",
                encoding="utf-8",
            )
            ctrl._worker_on_gcode_exported(str(gp), auto_audit=False)

            srv1 = OrcaMCPServer(ctrl, host="127.0.0.1", port=0)
            self.assertTrue(srv1.start(), srv1.last_error)
            port1 = srv1.actual_port
            try:
                auth = {"Authorization": f"Bearer {tok}"}
                st, _, body = self._http_call(
                    port1,
                    "POST",
                    "/mcp",
                    body={
                        "jsonrpc": "2.0",
                        "id": 91,
                        "method": "tools/call",
                        "params": {"name": "render_slice_preview", "arguments": {"panel_size": 128}},
                    },
                    headers=auth,
                )
                self.assertEqual(st, 200)
                rpc_res = json.loads(body)["result"]
                self.assertFalse(rpc_res["isError"])
                img_blocks = [c for c in rpc_res["content"] if c.get("type") == "image"]
                self.assertEqual(len(img_blocks), 1)
                self.assertEqual(img_blocks[0]["mimeType"], "image/png")
                self.assertTrue(base64.b64decode(img_blocks[0]["data"]).startswith(b"\x89PNG\r\n\x1a\n"))

                # Starting a second OrcaMCPServer on the same port must cleanly stop srv1 first
                srv2 = OrcaMCPServer(ctrl, host="127.0.0.1", port=port1)
                self.assertTrue(srv2.start(), srv2.last_error)
                self.assertFalse(srv1.is_running)
                self.assertTrue(srv2.is_running)
                srv2.stop()
            finally:
                srv1.stop()

    @unittest.skipUnless(HAS_NUMPY, "NumPy required for MCP security test")
    def test_mcp_security_gcode_path_batch_limit_and_allow_force(self) -> None:
        from orca_ai_assistant.mcp.server import OrcaMCPServer

        env = FakeOrcaEnvironment()
        with (
            mock.patch("orca_ai_assistant.orca_bridge.presets.orca", env.orca),
            mock.patch("orca_ai_assistant.orca_bridge.geometry.orca", env.orca),
            mock.patch("orca_ai_assistant.controller.controller.orca", env.orca),
            tempfile.TemporaryDirectory() as td,
        ):
            storage = StorageManager(storage_dir=td)
            tok = storage.ensure_mcp_token()
            storage.update_settings({
                "mcp_enabled": True,
                "mcp_require_auth": True,
                "mcp_allow_write": True,
                "mcp_allow_gcode_write": True,
                "mcp_allow_force": False,
            })
            ctrl = AssistantController(storage=storage)
            srv = OrcaMCPServer(ctrl, host="127.0.0.1", port=0)
            self.assertTrue(srv.start(), srv.last_error)
            port = srv.actual_port
            try:
                auth = {"Authorization": f"Bearer {tok}"}

                # 1. UNC path and non-G-code extension rejected
                st, _, body = self._http_call(
                    port,
                    "POST",
                    "/mcp",
                    body={
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "tools/call",
                        "params": {"name": "render_slice_preview", "arguments": {"gcode_path": r"\\evil-host\share\x.gcode"}},
                    },
                    headers=auth,
                )
                self.assertEqual(st, 200)
                self.assertTrue(json.loads(body)["result"]["isError"])

                txt_file = Path(td) / "test.txt"
                txt_file.write_text("; dummy\n", encoding="utf-8")
                st, _, body = self._http_call(
                    port,
                    "POST",
                    "/mcp",
                    body={
                        "jsonrpc": "2.0",
                        "id": 2,
                        "method": "tools/call",
                        "params": {"name": "render_slice_preview", "arguments": {"gcode_path": str(txt_file)}},
                    },
                    headers=auth,
                )
                self.assertEqual(st, 200)
                self.assertTrue(json.loads(body)["result"]["isError"])

                # 2. JSON-RPC batch > 16 rejected with HTTP 400
                big_batch = [{"jsonrpc": "2.0", "id": i, "method": "ping"} for i in range(17)]
                st, _, _ = self._http_call(port, "POST", "/mcp", body=big_batch, headers=auth)
                self.assertEqual(st, 400)

                # 3. force=true blocked when mcp_allow_force=False
                st, _, body = self._http_call(
                    port,
                    "POST",
                    "/mcp",
                    body={
                        "jsonrpc": "2.0",
                        "id": 3,
                        "method": "tools/call",
                        "params": {
                            "name": "apply_settings",
                            "arguments": {"changes": [{"key": "wall_loops", "value": "4"}], "force": True},
                        },
                    },
                    headers=auth,
                )
                self.assertTrue(json.loads(body)["result"]["isError"])

                st, _, body = self._http_call(
                    port,
                    "POST",
                    "/mcp",
                    body={
                        "jsonrpc": "2.0",
                        "id": 4,
                        "method": "tools/call",
                        "params": {
                            "name": "set_custom_gcode",
                            "arguments": {"key": "machine_end_gcode", "gcode": "", "force": True},
                        },
                    },
                    headers=auth,
                )
                self.assertTrue(json.loads(body)["result"]["isError"])

                # 4. Enabling mcp_allow_force permits force=True
                storage.update_settings({"mcp_allow_force": True})
                st, _, body = self._http_call(
                    port,
                    "POST",
                    "/mcp",
                    body={
                        "jsonrpc": "2.0",
                        "id": 5,
                        "method": "tools/call",
                        "params": {
                            "name": "apply_settings",
                            "arguments": {"changes": [{"key": "wall_loops", "value": "4"}], "force": True},
                        },
                    },
                    headers=auth,
                )
                self.assertFalse(json.loads(body)["result"]["isError"], body)

                st, _, body = self._http_call(
                    port,
                    "POST",
                    "/mcp",
                    body={
                        "jsonrpc": "2.0",
                        "id": 6,
                        "method": "tools/call",
                        "params": {
                            "name": "set_custom_gcode",
                            "arguments": {"key": "machine_end_gcode", "gcode": "G92 E0", "force": True},
                        },
                    },
                    headers=auth,
                )
                self.assertFalse(json.loads(body)["result"]["isError"], body)
            finally:
                srv.stop()


# ============================================================================
# 7. Final Single-File Bundle Gates
# ============================================================================

class TestSingleFileBundle(unittest.TestCase):
    def test_bundle_up_to_date_and_isolated_import_smoke(self) -> None:
        bundle_path = REPO_ROOT / "orca_ai_assistant_any.py"
        self.assertTrue(bundle_path.is_file(), "Root orca_ai_assistant_any.py must exist")

        chk = subprocess.run(
            [sys.executable, "-B", str(REPO_ROOT / "scripts" / "build_singlefile.py"), "--check"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(chk.returncode, 0, f"--check failed:\n{chk.stderr}\n{chk.stdout}")

        with tempfile.TemporaryDirectory() as td:
            smoke_code = f"""
import importlib.util, pathlib, sys, types

registered_caps = []
requested_perms = []

class FakeBase: pass
class FakePagesBase: pass
class FakeScriptBase: pass
class FakePipelineBase: pass

orca_mod = types.ModuleType("orca")
orca_mod.base = FakeBase
orca_mod.plugin = lambda cls: cls
orca_mod.request_permissions = lambda **kw: requested_perms.append(kw)
orca_mod.register_capability = lambda cls: registered_caps.append(cls)
orca_mod.ExecutionResult = types.SimpleNamespace(success=lambda msg="": ("ok", msg))
orca_mod.pages = types.SimpleNamespace(PagesPluginCapabilityBase=FakePagesBase)
orca_mod.script = types.SimpleNamespace(ScriptPluginCapabilityBase=FakeScriptBase)
orca_mod.slicing = types.SimpleNamespace(
    SlicingPipelineCapabilityBase=FakePipelineBase,
    Step=types.SimpleNamespace(psGCodePostProcess=7),
)
orca_mod.host = types.SimpleNamespace(
    app_info=lambda: {{"version": "2.5.2", "language": "en_US"}},
    plugin=types.SimpleNamespace(storage=lambda: r"{td}"),
)
sys.modules["orca"] = orca_mod
sys.modules["orca.host"] = orca_mod.host

spec = importlib.util.spec_from_file_location("orca_ai_assistant_any", r"{bundle_path}")
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)

assert mod.PLUGIN_VERSION == "{PLUGIN_VERSION}"
import orca_ai_assistant.mcp.server as mcp_srv
assert hasattr(mcp_srv, "OrcaMCPServer")
plugin = mod.OrcaAIAssistantPlugin()
plugin.register_capabilities()
assert len(registered_caps) == 3, len(registered_caps)
assert requested_perms and "network_socket" in requested_perms[0], requested_perms

page = registered_caps[0]()
dock_script = registered_caps[1]()
auditor = registered_caps[2]()
assert page.get_name() == "Orca AI Assistant"
assert dock_script.get_name() == "Orca AI: Dock Panel"
assert auditor.get_name() == "Orca AI: G-code Audit"

page_html = page.get_ui()
dock_html = mod.load_ui_html("dock")
assert 'data-view="page"' in page_html
assert 'data-view="dock"' in dock_html
assert "__INLINE_" not in page_html and "__INLINE_" not in dock_html

stale_icon = pathlib.Path(r"{td}") / "icon.svg"
stale_icon.write_text("<svg>old</svg>", encoding="utf-8")

icon_path = pathlib.Path(page.get_icon())
icon_content = icon_path.read_text(encoding="utf-8")
assert icon_path.is_file() and "<svg" in icon_content
assert "linearGradient" in icon_content and "brass" in icon_content
mtime_first = icon_path.stat().st_mtime_ns
icon_path_2 = pathlib.Path(page.get_icon())
assert icon_path_2 == icon_path
assert icon_path_2.stat().st_mtime_ns == mtime_first
print("ISOLATED_BUNDLE_SMOKE_OK")
"""
            isolated_env = dict(os.environ)
            isolated_env["APPDATA"] = td
            isolated_env["XDG_CONFIG_HOME"] = td
            isolated_env["HOME"] = td
            isolated_env["USERPROFILE"] = td
            proc = subprocess.run(
                [sys.executable, "-I", "-B", "-c", smoke_code],
                capture_output=True,
                text=True,
                env=isolated_env,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, f"Isolated bundle import failed:\n{proc.stderr}\n{proc.stdout}")
            self.assertIn("ISOLATED_BUNDLE_SMOKE_OK", proc.stdout)

    def test_dynamic_slicer_language_sync_and_localized_config_ui(self) -> None:
        from orca_ai_assistant import render_config_ui_html

        # 1. render_config_ui_html localizes all visible controls for RU / UK / EN
        html_ru = render_config_ui_html("ru")
        self.assertIn('<html lang="ru">', html_ru)
        self.assertIn("Уведомления Pre-Flight о критических ошибках", html_ru)
        self.assertIn("Автоматический ИИ-аудит G-code после каждой нарезки", html_ru)
        self.assertIn("Сохранить", html_ru)
        self.assertIn('"Сохранено"', html_ru)

        html_uk = render_config_ui_html("uk")
        self.assertIn('<html lang="uk">', html_uk)
        self.assertIn("Сповіщення Pre-Flight про критичні помилки", html_uk)
        self.assertIn("Автоматичний ШІ-аудит G-code після кожного нарізання", html_uk)
        self.assertIn("Зберегти", html_uk)
        self.assertIn('"Збережено"', html_uk)

        html_en = render_config_ui_html("en")
        self.assertIn('<html lang="en">', html_en)
        self.assertIn("Pre-Flight warning notifications", html_en)
        self.assertIn("Automatic AI G-code audit on slice", html_en)
        self.assertIn(">Save<", html_en)
        self.assertIn('"Saved"', html_en)

        # 2. normalize_and_validate_setting honors lang while keeping EN default
        _, _, err_ru = normalize_and_validate_setting("sparse_infill_pattern", "unknown_pat", lang="ru")
        self.assertIn("Недопустимое значение", err_ru or "")
        _, _, err_uk = normalize_and_validate_setting("sparse_infill_pattern", "unknown_pat", lang="uk")
        self.assertIn("Неприпустиме значення", err_uk or "")

        # 3. StorageManager follow_slicer_language + controller change_language("auto")
        with tempfile.TemporaryDirectory() as td, \
                mock.patch("orca_ai_assistant.core.storage._get_orca_app_info_safe", return_value={"language": "ru_RU"}), \
                mock.patch("orca_ai_assistant.controller.controller._safe_app_info", return_value={"language": "uk_UA"}):
            st = StorageManager(storage_dir=td)
            self.assertEqual(st.get_lang(), "ru")
            self.assertTrue(st.get_settings().get("follow_slicer_language"))

            # Dynamic sync when slicer language changes to Ukrainian
            self.assertEqual(st.sync_slicer_language({"language": "uk_UA"}), "uk")
            self.assertEqual(st.get_lang(), "uk")

            # Manual override pauses auto-follow
            ctrl = AssistantController(storage=st)
            view = RecordingView()
            ctrl.register_page(view)
            ctrl.handle_message_on_ui({"action": "change_language", "language": "en"}, source_view=view)
            self.assertEqual(st.get_lang(), "en")
            self.assertFalse(st.get_settings().get("follow_slicer_language"))
            self.assertEqual(st.sync_slicer_language({"language": "ru_RU"}), "en")

            # Switching back to "auto" re-enables slicer language sync
            ctrl.handle_message_on_ui({"action": "change_language", "language": "auto"}, source_view=view)
            self.assertTrue(st.get_settings().get("follow_slicer_language"))
            self.assertEqual(st.get_lang(), "uk")

        # 4. Isolated subprocess check: get_config_ui() follows app_info language while get_name() stays stable
        script = r"""
import sys, types
sys.path.insert(0, r"%s")

registered = []
class FakeBase: pass
class FakePagesBase: pass
class FakeScriptBase: pass
class FakePipelineBase: pass

orca_mod = types.ModuleType("orca")
orca_mod.base = FakeBase
orca_mod.plugin = lambda cls: cls
orca_mod.request_permissions = lambda **kw: None
orca_mod.register_capability = lambda cls: registered.append(cls)
orca_mod.ExecutionResult = types.SimpleNamespace(success=lambda msg="": ("ok", msg))
orca_mod.pages = types.SimpleNamespace(PagesPluginCapabilityBase=FakePagesBase)
orca_mod.script = types.SimpleNamespace(ScriptPluginCapabilityBase=FakeScriptBase)
orca_mod.slicing = types.SimpleNamespace(SlicingPipelineCapabilityBase=FakePipelineBase, Step=types.SimpleNamespace(psGCodePostProcess=7))
orca_mod.host = types.SimpleNamespace(app_info=lambda: {"language": "ru_RU"})
sys.modules["orca"] = orca_mod
sys.modules["orca.host"] = orca_mod.host

import orca_ai_assistant as pkg
pkg.OrcaAIAssistantPlugin().register_capabilities()
page = registered[0]()
dock = registered[1]()
assert page.get_name() == "Orca AI Assistant"
cfg_html = page.get_config_ui()
assert "Уведомления Pre-Flight о критических ошибках" in cfg_html
assert "Сохранить" in cfg_html
res = dock.execute()
assert "открыта" in res[1]
print("DYNAMIC_SLICER_I18N_OK")
""" % str(SRC_DIR)
        with tempfile.TemporaryDirectory() as td:
            env_vars = dict(os.environ, APPDATA=td, XDG_CONFIG_HOME=td, HOME=td, USERPROFILE=td)
            proc = subprocess.run([sys.executable, "-B", "-c", script], capture_output=True, text=True, env=env_vars, check=False)
        self.assertEqual(proc.returncode, 0, f"stderr: {proc.stderr}\nstdout: {proc.stdout}")
        self.assertIn("DYNAMIC_SLICER_I18N_OK", proc.stdout)

    def test_gcode_analyzer_top_config_block_and_organic_flow(self) -> None:
        gcode = """\
; generated by OrcaSlicer 2.5.3
; estimated printing time (normal mode) = 1h 5m 10s
; thumbnail begin 64x64 20
; iVBORw0KGgoAAAANSUhEUgAAAA==
; thumbnail end
; CONFIG_BLOCK_START
; machine_end_gcode = "M104 S0\\nG1 Z200 F600\\n"
; use_volumetric_e = 0
; filament_diameter = 1.75
; CONFIG_BLOCK_END
; EXECUTABLE_BLOCK_START
M83
M104 S220
; CHANGE_LAYER
; Z_HEIGHT: 0.20
; LINE_WIDTH: 0.42
; LAYER_HEIGHT: 0.20
; FEATURE: Outer wall
G1 X10 Y10 Z0.20 F6000
G1 X12.5 Y10 E0.10
G1 E-.6 F2100
; CHANGE_LAYER
; Z_HEIGHT: 0.40
; FEATURE: Outer wall
G1 X12.5 Y10 Z0.40 F6000
G1 E0.6 F2100
G1 X15.0 Y10 E0.10 F6000
G1 X17.5 Y10 E0.10 F6000
G1 E-.6 F2100
; EXECUTABLE_BLOCK_END
; machine_end_gcode
G1 Z220 F600
"""
        res = summarize_gcode_text(gcode, "top_cfg.gcode", include_render_data=True)
        self.assertTrue(res["ok"])
        phys = res["physics"]
        self.assertEqual(phys["total_retractions"], 2)
        self.assertGreater(phys["peak_mvs_p99_mm3_s"], 0.0)
        self.assertFalse(phys["use_volumetric_e"])
        self.assertEqual(phys["filament_diameter_mm"], 1.75)
        self.assertEqual(res["max_z"], 0.4)
        # Ensure thumbnail base64 and config keys did not pollute header_comments
        joined_head = "\n".join(res["header_comments"])
        self.assertNotIn("iVBORw0KGgo", joined_head)
        self.assertNotIn("machine_end_gcode =", joined_head)
        rdata = res.get("_render_data")
        self.assertIsNotNone(rdata)
        self.assertEqual(len(rdata["plates"]), 1)

    @unittest.skipUnless(HAS_NUMPY, "NumPy required for renderer tests")
    def test_slice_renderer_views_arcs_seams_overhangs_and_back_orientation(self) -> None:
        import base64
        from orca_ai_assistant.orca_bridge.mesh_renderer import (
            SUPPORTED_VIEWS,
            render_meshes_orthographic_png,
        )
        from orca_ai_assistant.orca_bridge.slice_renderer import render_slice_preview

        # 1. Verify mesh_renderer supports all 5 views including asymmetric 'back' vs 'front'
        self.assertIn("back", SUPPORTED_VIEWS)
        # Asymmetric L-shape box mesh so front and back projections mirror X properly
        verts = geometry_mod.np.array([
            [0, 0, 0], [30, 0, 0], [30, 10, 0], [0, 10, 0],
            [0, 0, 20], [30, 0, 20], [30, 10, 20], [0, 10, 20],
        ], dtype=float)
        tris = geometry_mod.np.array([
            [0, 2, 1], [0, 3, 2],
            [4, 5, 6], [4, 6, 7],
            [0, 1, 5], [0, 5, 4],
            [2, 3, 7], [2, 7, 6],
            [1, 2, 6], [1, 6, 5],
            [3, 0, 4], [3, 4, 7],
        ], dtype=int)
        m_res = render_meshes_orthographic_png([[{"vertices": verts, "triangles": tris}]], views=["front", "back"], panel_size=128)
        self.assertTrue(m_res["ok"])
        self.assertEqual(m_res["views"], ["front", "back"])

        # 2. Multi-plate .gcode.3mf + arcs + supports + seams
        plate1_gcode = """\
M83
; CHANGE_LAYER
; Z_HEIGHT: 0.2
; FEATURE: Brim
G0 X90 Y90 Z0.2 F9000
G1 X110 Y90 E0.5 F3000
; FEATURE: Support
G0 X80 Y80 Z0.2
G1 X85 Y85 E0.2 F4000
; CHANGE_LAYER
; Z_HEIGHT: 0.4
; FEATURE: Support interface
G0 X80 Y80 Z0.4
G1 X85 Y85 E0.2 F3000
; FEATURE: Outer wall
G0 X100 Y90 Z0.4
G2 X100 Y90 I-10 J0 E1.2 F5000
; FEATURE: Overhang wall
G1 X105 Y95 E0.3 F1800
"""
        plate2_gcode = """\
M83
; CHANGE_LAYER
; Z_HEIGHT: 0.2
; FEATURE: Outer wall
G0 X50 Y50 Z0.2
G1 X60 Y50 E0.4 F4000
"""
        with tempfile.TemporaryDirectory() as td:
            p3mf = Path(td) / "multi.gcode.3mf"
            with zipfile.ZipFile(p3mf, "w") as zf:
                zf.writestr("Metadata/plate_1.gcode", plate1_gcode)
                zf.writestr("Metadata/plate_2.gcode", plate2_gcode)
            summary = summarize_gcode_file(p3mf, include_render_data=True)
            self.assertTrue(summary["ok"])
            rdata = summary["_render_data"]
            self.assertEqual(len(rdata["plates"]), 2)

            rendered = render_slice_preview(rdata, plate_index=0, views=["front", "side", "back", "bottom"], panel_size=128)
            self.assertTrue(rendered["ok"], rendered.get("error"))
            self.assertEqual(rendered["views"], ["front", "side", "back", "bottom"])
            self.assertGreater(rendered["segment_count"], 5)
            self.assertGreaterEqual(rendered["seam_count"], 1)
            raw_png = base64.b64decode(rendered["png_b64"])
            self.assertTrue(raw_png.startswith(b"\x89PNG\r\n\x1a\n"))

            rendered_p2 = render_slice_preview(rdata, plate_index=1, views=["top"], panel_size=128)
            self.assertTrue(rendered_p2["ok"])
            self.assertEqual(rendered_p2["plate_index"], 1)

    def test_vision_fallback_strips_image_and_legend_first_on_400_and_404(self) -> None:
        import base64
        import io
        import urllib.error
        sample_img = {"base64": base64.b64encode(b"fake_png_bytes").decode("ascii"), "mime": "image/png"}
        legend = "[VISUAL LEGEND: orange=walls]"

        # Case 1: Anthropic HTTP 400 rejecting image must drop image + visual_legend BEFORE touching output_config
        anth_calls: list[dict[str, Any]] = []

        def fake_anth_urlopen(req, timeout=None, context=None):
            payload = json.loads(req.data.decode("utf-8"))
            anth_calls.append(payload)
            if len(anth_calls) == 1:
                raise urllib.error.HTTPError(
                    req.full_url,
                    400,
                    "Bad Request",
                    {},
                    io.BytesIO(b'{"error":{"message":"This model does not support image input"}}'),
                )
            resp_obj = {"content": [{"type": "text", "text": "Text fallback reply"}], "usage": {"input_tokens": 10, "output_tokens": 5}}
            mock_resp = mock.MagicMock()
            mock_resp.headers = {"Content-Type": "application/json"}
            mock_resp.read.return_value = json.dumps(resp_obj).encode("utf-8")
            return mock_resp

        with mock.patch("orca_ai_assistant.providers.client.urllib.request.urlopen", side_effect=fake_anth_urlopen):
            res = send_chat_completion(
                provider="anthropic",
                base_url="https://api.anthropic.com/v1",
                api_key="sk-test",
                model_id="claude-opus-5-5",
                messages=[{"role": "user", "content": "Analyze"}],
                system_prompt="BASE SYS",
                image_attachment=sample_img,
                visual_legend=legend,
                reasoning_effort="low",
            )
        self.assertTrue(res["ok"], res)
        self.assertTrue(res["image_dropped"])
        self.assertEqual(len(anth_calls), 2)
        self.assertIn("VISUAL LEGEND", json.dumps(anth_calls[0]["system"]))
        self.assertNotIn("VISUAL LEGEND", json.dumps(anth_calls[1]["system"]))
        self.assertIn("output_config", anth_calls[1])
        self.assertEqual([b["type"] for b in anth_calls[1]["messages"][0]["content"]], ["text"])

        # Case 2: OpenRouter HTTP 404 ("No endpoints found that support image input")
        or_calls: list[dict[str, Any]] = []

        def fake_or_urlopen(req, timeout=None, context=None):
            payload = json.loads(req.data.decode("utf-8"))
            or_calls.append(payload)
            if len(or_calls) == 1:
                raise urllib.error.HTTPError(
                    req.full_url,
                    404,
                    "Not Found",
                    {},
                    io.BytesIO(b'{"error":{"message":"No endpoints found that support image input"}}'),
                )
            resp_obj = {"choices": [{"message": {"content": "OpenRouter text fallback"}}], "usage": {"prompt_tokens": 8, "completion_tokens": 4}}
            mock_resp = mock.MagicMock()
            mock_resp.headers = {"Content-Type": "application/json"}
            mock_resp.read.return_value = json.dumps(resp_obj).encode("utf-8")
            return mock_resp

        with mock.patch("orca_ai_assistant.providers.client.urllib.request.urlopen", side_effect=fake_or_urlopen):
            res2 = send_chat_completion(
                provider="openrouter",
                base_url="https://openrouter.ai/api/v1",
                api_key="sk-or-test",
                model_id="deepseek/deepseek-chat",
                messages=[{"role": "user", "content": "Analyze"}],
                system_prompt="BASE SYS",
                image_attachment=sample_img,
                visual_legend=legend,
            )
        self.assertTrue(res2["ok"], res2)
        self.assertTrue(res2["image_dropped"])
        self.assertEqual(len(or_calls), 2)
        sys_msg_retry = or_calls[1]["messages"][0]["content"]
        self.assertNotIn("VISUAL LEGEND", sys_msg_retry)
        user_msg_retry = or_calls[1]["messages"][1]["content"]
        self.assertIsInstance(user_msg_retry, str)

    def test_ams_multicolor_filament_end_gcode_does_not_truncate_metrics(self) -> None:
        gcode = """\
M83
; CHANGE_LAYER
; Z_HEIGHT: 0.20
; LINE_WIDTH: 0.42
; LAYER_HEIGHT: 0.20
; FEATURE: Outer wall
G0 X10 Y10 Z0.20 F6000
G1 X30 Y10 E0.6 F4000
G1 E-0.8 F2100
; filament end gcode
G1 E-5 F1200
T1
; CHANGE_LAYER
; Z_HEIGHT: 0.40
; LINE_WIDTH: 0.42
; LAYER_HEIGHT: 0.20
; FEATURE: Outer wall
G0 X10 Y10 Z0.40 F6000
G1 X30 Y10 E0.6 F5400
G1 E-0.8 F2100
G1 X50 Y10 E0.6 F5400
G1 E-0.8 F2100
"""
        res = summarize_gcode_text(gcode, "ams_multi.gcode", include_render_data=True)
        self.assertTrue(res["ok"])
        phys = res["physics"]
        # 1 retraction before T1 filament change + 2 retractions after T1 (G1 E-5 merges into the first retract sequence)
        self.assertEqual(phys["total_retractions"], 3)
        self.assertAlmostEqual(res["max_z"], 0.4, places=2)
        self.assertGreater(phys["peak_mvs_p99_mm3_s"], 0.0)
        plates = res["_render_data"]["plates"]
        self.assertEqual(len(plates), 1)
        self.assertGreaterEqual(len(plates[0]["segments"]), 3)

    def test_3mf_natural_plate_sorting_plate2_before_plate10(self) -> None:
        p2 = "M83\n; CHANGE_LAYER\n; Z_HEIGHT: 0.2\n; FEATURE: Outer wall\nG1 X10 Y10 Z0.2 E0.3 F3000\n"
        p10 = "M83\n; CHANGE_LAYER\n; Z_HEIGHT: 0.4\n; FEATURE: Outer wall\nG1 X40 Y40 Z0.4 E0.3 F3000\n"
        with tempfile.TemporaryDirectory() as td:
            p3mf = Path(td) / "ten_plates.gcode.3mf"
            with zipfile.ZipFile(p3mf, "w") as zf:
                zf.writestr("Metadata/plate_10.gcode", p10)
                zf.writestr("Metadata/plate_2.gcode", p2)
                zf.writestr("Metadata/plate_1.gcode", p2)
            res = summarize_gcode_file(p3mf, include_render_data=True)
            self.assertTrue(res["ok"], res.get("error"))
            self.assertEqual(
                res["embedded_gcode_files"],
                ["Metadata/plate_1.gcode", "Metadata/plate_2.gcode", "Metadata/plate_10.gcode"],
            )

    @unittest.skipUnless(HAS_NUMPY, "NumPy required for Z-bucket renderer test")
    def test_z_bucket_tall_layers_preserve_upper_walls_without_gaps(self) -> None:
        import base64
        from orca_ai_assistant.orca_bridge.slice_renderer import render_slice_preview

        lines = ["M83"]
        for i in range(600):
            z = round((i + 1) * 0.2, 2)
            lines.append("; CHANGE_LAYER")
            lines.append(f"; Z_HEIGHT: {z}")
            lines.append("; FEATURE: Outer wall")
            lines.append(f"G0 X10 Y10 Z{z} F9000")
            lines.append("G1 X40 Y10 E1.0 F4000")
            # Middle band 100..450 has dense overhangs that used to exhaust non-critical stride budget
            if 100 <= i <= 450:
                lines.append("; FEATURE: Overhang wall")
                lines.append("G1 X40 Y40 E0.8 F2000")
        res = summarize_gcode_text("\n".join(lines), "tall_600.gcode", include_render_data=True)
        self.assertTrue(res["ok"])
        rdata = res["_render_data"]
        plate0 = rdata["plates"][0]
        self.assertEqual(plate0["layer_count"], 600)
        self.assertGreaterEqual(plate0["kept_layers"], 250)
        # Upper ear/head Z > 100mm (layers 500..600) must still have frequent Z samples (< 1.0mm gaps)
        segs = plate0["segments"]
        upper_z = sorted({float(s[2]) for s in segs if float(s[2]) >= 100.0})
        self.assertGreater(len(upper_z), 30)
        max_gap = max(upper_z[k + 1] - upper_z[k] for k in range(len(upper_z) - 1))
        self.assertLess(max_gap, 1.0)

        rendered = render_slice_preview(rdata, plate_index=0, views=["front", "side"], panel_size=240)
        self.assertTrue(rendered["ok"], rendered.get("error"))
        self.assertTrue(base64.b64decode(rendered["png_b64"]).startswith(b"\x89PNG\r\n\x1a\n"))

    def test_openai_max_completion_tokens_preserves_reasoning_effort(self) -> None:
        import io
        import urllib.error

        # 1. Direct OpenAI + gpt-5.2 sends max_completion_tokens upfront without losing reasoning_effort
        direct_calls: list[dict[str, Any]] = []

        def fake_direct_urlopen(req, timeout=None, context=None):
            direct_calls.append(json.loads(req.data.decode("utf-8")))
            mock_resp = mock.MagicMock()
            mock_resp.headers = {"Content-Type": "application/json"}
            mock_resp.read.return_value = json.dumps({
                "choices": [{"message": {"content": "Direct reply"}}],
                "usage": {"prompt_tokens": 5, "completion_tokens": 2},
            }).encode("utf-8")
            return mock_resp

        with mock.patch("orca_ai_assistant.providers.client.urllib.request.urlopen", side_effect=fake_direct_urlopen):
            res_direct = send_chat_completion(
                provider="openai",
                base_url="https://api.openai.com/v1",
                api_key="sk-test",
                model_id="gpt-5.2",
                messages=[{"role": "user", "content": "Hi"}],
                system_prompt="Sys",
                reasoning_effort="medium",
            )
        self.assertTrue(res_direct["ok"])
        self.assertIn("max_completion_tokens", direct_calls[0])
        self.assertNotIn("max_tokens", direct_calls[0])
        self.assertEqual(direct_calls[0].get("reasoning_effort"), "medium")

        # 2. Custom proxy sending max_tokens on o3 receives 400 Unsupported max_tokens -> renames without dropping reasoning_effort
        retry_calls: list[dict[str, Any]] = []

        def fake_retry_urlopen(req, timeout=None, context=None):
            payload = json.loads(req.data.decode("utf-8"))
            retry_calls.append(payload)
            if len(retry_calls) == 1:
                raise urllib.error.HTTPError(
                    req.full_url,
                    400,
                    "Bad Request",
                    {},
                    io.BytesIO(
                        b'{"error":{"message":"Unsupported parameter: \'max_tokens\' is not supported with this model. Use \'max_completion_tokens\' instead."}}'
                    ),
                )
            mock_resp = mock.MagicMock()
            mock_resp.headers = {"Content-Type": "application/json"}
            mock_resp.read.return_value = json.dumps({
                "choices": [{"message": {"content": "Retry reply"}}],
                "usage": {"prompt_tokens": 5, "completion_tokens": 2},
            }).encode("utf-8")
            return mock_resp

        with mock.patch("orca_ai_assistant.providers.client.urllib.request.urlopen", side_effect=fake_retry_urlopen):
            res_retry = send_chat_completion(
                provider="custom",
                base_url="https://proxy.example/v1",
                api_key="sk-test",
                model_id="o3",
                messages=[{"role": "user", "content": "Hi"}],
                system_prompt="Sys",
                reasoning_effort="high",
            )
        self.assertTrue(res_retry["ok"], res_retry)
        self.assertEqual(len(retry_calls), 2)
        self.assertNotIn("max_tokens", retry_calls[1])
        self.assertIn("max_completion_tokens", retry_calls[1])
        self.assertEqual(retry_calls[1].get("reasoning_effort"), "high")

    def test_vector_cardinality_preservation_and_validation(self) -> None:
        from orca_ai_assistant.orca_bridge.presets import _pick_bed_temp_for_plate

        env = FakeOrcaEnvironment()
        # Simulate Bambu Lab P2S 5-slot AMS where Slots 2 & 4 share PETG preset with 2-element vectors
        petg_shared = {
            "filament_type": "PETG",
            "filament_vendor": "SUNLU",
            "nozzle_temperature": "250,250",
            "nozzle_temperature_initial_layer": "255,245",
            "hot_plate_temp": "70",
            "textured_plate_temp": "70",
            "cool_plate_temp": "0,0",
            "eng_plate_temp": "70",
            "filament_flow_ratio": "0.96,0.96",
            "filament_max_volumetric_speed": [21, 40],
            "enable_pressure_advance": "1,1",
            "pressure_advance": "0.038,0.038",
            "fan_min_speed": "30,30",
            "fan_max_speed": "60,60",
            "overhang_fan_threshold": "25%",
            "additional_cooling_fan_speed": "0",
            "close_fan_the_first_x_layers": "3",
            "slow_down_for_layer_cooling": "1",
        }
        s1 = dict(env.filament_slots[1])
        s3 = dict(env.filament_slots[3])
        env.filament_slots.clear()
        env.filament_slots.update({
            1: s1,
            2: dict(petg_shared),
            3: s3,
            4: dict(petg_shared),
            5: {
                "filament_type": "PLA",
                "filament_vendor": "SUNLU",
                "nozzle_temperature": "230,230",
                "nozzle_temperature_initial_layer": "230,230",
                "hot_plate_temp": "55",
                "textured_plate_temp": "55",
                "cool_plate_temp": "35",
                "eng_plate_temp": "55",
                "filament_flow_ratio": "0.98,0.98",
                "filament_max_volumetric_speed": "12,12",
                "enable_pressure_advance": "1,1",
                "pressure_advance": "0,0",
                "fan_min_speed": "100,100",
                "fan_max_speed": "100,100",
                "close_fan_the_first_x_layers": "1",
                "slow_down_for_layer_cooling": "1",
            },
        })
        env.filament_names = [
            "SUNLU PLA BASIC GEN2",
            "SUNLU PETG BASIC GEN2",
            "SUNLU PLA BASIC GEN2",
            "SUNLU PETG BASIC GEN2",
            "SUNLU PLA PLUS SILK",
        ]
        env.printer_values["printable_area"] = "0x0,256x0,256x256,0x256"

        # 1. Category auto-resolution & enum/bool/percent/int_percent vector normalization
        self.assertEqual(normalize_setting_category("additional_cooling_fan_speed"), "filament")
        self.assertEqual(normalize_setting_category("overhang_fan_threshold"), "filament")

        v_fan, _, err_fan = normalize_and_validate_setting("fan_max_speed", "60%,60%", "filament", "en")
        self.assertIsNone(err_fan)
        self.assertEqual(v_fan, "60,60")

        _, _, err_fan_bad = normalize_and_validate_setting("fan_max_speed", "60,150", "filament", "en")
        self.assertIsNotNone(err_fan_bad)

        v_pct, _, err_pct = normalize_and_validate_setting("infill_wall_overlap", "10,10", "process", "en")
        self.assertIsNone(err_pct)
        self.assertEqual(v_pct, "10%,10%")

        v_bool, _, err_bool = normalize_and_validate_setting("enable_pressure_advance", "true, false", "filament", "en")
        self.assertIsNone(err_bool)
        self.assertEqual(v_bool, "1,0")

        self.assertEqual(_pick_bed_temp_for_plate("Unknown Plate", "70", "", "", "0,0"), "70")

        with mock.patch("orca_ai_assistant.orca_bridge.presets.orca", env.orca):
            # 2. Reading slot=2 / slot=4 never splits single-preset comma/list values by slot index
            self.assertEqual(read_live_setting_value("filament_max_volumetric_speed", "filament", slot=2), "21,40")
            self.assertEqual(read_live_setting_value("nozzle_temperature", "filament", slot=4), "250,250")

            # 3. Scalar write ("240") expands to "240,240" and records full "250,250" rollback
            res_scalar = apply_settings_to_orcaslicer(
                [
                    {"category": "filament", "slot": 4, "key": "nozzle_temperature", "value": "240"},
                    {"category": "filament", "slot": 4, "key": "enable_pressure_advance", "value": "1"},
                ],
                lang="en",
            )
            self.assertTrue(res_scalar["ok"], res_scalar)
            self.assertEqual(env.filament_slots[4]["nozzle_temperature"], "240,240")
            self.assertEqual(env.filament_slots[4]["enable_pressure_advance"], "1,1")
            self.assertEqual(res_scalar["applied"][0]["value"], "240,240")
            self.assertEqual(res_scalar["rollback_changes"][0]["value"], "250,250")
            self.assertEqual(res_scalar["rollback_changes"][1]["value"], "1,1")

            # 4. Undo of vector rollback values ("250,250", "1,1") succeeds cleanly
            res_undo = apply_settings_to_orcaslicer(res_scalar["rollback_changes"], lang="en", enforce_limits=True, force=True)
            self.assertTrue(res_undo["ok"], res_undo)
            self.assertEqual(env.filament_slots[4]["nozzle_temperature"], "250,250")
            self.assertEqual(env.filament_slots[4]["enable_pressure_advance"], "1,1")

            # 5. Exact 2-element write passes through unchanged
            res_pair = apply_settings_to_orcaslicer(
                [{"category": "filament", "slot": 4, "key": "nozzle_temperature", "value": "240,245"}],
                lang="en",
            )
            self.assertTrue(res_pair["ok"], res_pair)
            self.assertEqual(env.filament_slots[4]["nozzle_temperature"], "240,245")

            # 6. Mismatched length (3 elements when preset expects 2) is rejected before tx.set()
            before_calls = len(env.filament_editor.begin_calls)
            res_bad_len = apply_settings_to_orcaslicer(
                [{"category": "filament", "slot": 4, "key": "nozzle_temperature", "value": "240,245,250"}],
                lang="en",
            )
            self.assertFalse(res_bad_len["ok"])
            self.assertEqual(len(env.filament_editor.begin_calls), before_calls)
            self.assertEqual(env.filament_slots[4]["nozzle_temperature"], "240,245")

            # 7. enforce_limits checks ALL vector elements (e.g. "240,500" and "nil,500")
            for bad_temp in ("240,500", "nil,500"):
                res_lim = apply_settings_to_orcaslicer(
                    [{"category": "filament", "slot": 4, "key": "nozzle_temperature", "value": bad_temp}],
                    lang="en",
                    enforce_limits=True,
                )
                self.assertFalse(res_lim["ok"])
                self.assertTrue(any("350" in e for e in res_lim["errors"]), res_lim["errors"])

            # 8. Non-vector comma key (printable_area) is NOT mangled or rejected as mismatched vector
            res_area = apply_settings_to_orcaslicer(
                [{"category": "printer", "key": "printable_area", "value": "0x0,300x0,300x300,0x300"}],
                lang="en",
            )
            self.assertTrue(res_area["ok"], res_area)
            self.assertEqual(env.printer_values["printable_area"], "0x0,300x0,300x300,0x300")

            # 9. Non-uniform vector ("21,40"): snapshot capture & restore preserves "21,40"; scalar warns
            snap = capture_full_preset_snapshot("en")
            slot2_mvs = [c for c in snap["changes"] if c.get("slot") == 2 and c.get("key") == "filament_max_volumetric_speed"]
            self.assertEqual(slot2_mvs[0]["value"], "21,40")

            res_mvs_scalar = apply_settings_to_orcaslicer(
                [{"category": "filament", "slot": 2, "key": "filament_max_volumetric_speed", "value": "18"}],
                lang="en",
            )
            self.assertTrue(res_mvs_scalar["ok"], res_mvs_scalar)
            self.assertEqual(env.filament_slots[2]["filament_max_volumetric_speed"], "18,18")
            self.assertTrue(any("21,40" in w for w in res_mvs_scalar["warnings"]), res_mvs_scalar["warnings"])

            res_restore = apply_settings_to_orcaslicer(res_mvs_scalar["rollback_changes"], lang="en", enforce_limits=True, force=True)
            self.assertTrue(res_restore["ok"], res_restore)
            self.assertEqual(env.filament_slots[2]["filament_max_volumetric_speed"], "21,40")


if __name__ == "__main__":
    unittest.main()
