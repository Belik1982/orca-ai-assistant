"""Regression tests for the v3.3.3 fixes (Anthropic client, MCP transport, limits guard)."""

from __future__ import annotations

import http.client
import http.server
import json
import tempfile
import threading
import unittest
from typing import Any
from unittest import mock

from orca_ai_assistant.controller.controller import AssistantController
from orca_ai_assistant.core.storage import StorageManager
from orca_ai_assistant.mcp.server import OrcaMCPServer
from orca_ai_assistant.orca_bridge import presets
from orca_ai_assistant.orca_bridge.enums import bed_temp_key
from orca_ai_assistant.orca_bridge.gcode_codec import lint_custom_gcode
from orca_ai_assistant.providers.client import send_chat_completion
from test_orca_ai_assistant_v3 import FakeOrcaEnvironment

CREDIT_MSG = (
    "Your credit balance is too low to access the Anthropic API. "
    "Please go to Plans & Billing to upgrade or purchase credits."
)


class _FakeAnthropic(http.server.BaseHTTPRequestHandler):
    mode = "ok"
    bodies: list[dict[str, Any]] = []

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        pass

    def _reply(self, code: int, payload: bytes, ctype: str = "application/json") -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _error(self, code: int, message: str) -> None:
        self._reply(code, json.dumps({"error": {"type": "invalid_request_error", "message": message}}).encode())

    def do_POST(self) -> None:  # noqa: N802
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        type(self).bodies.append(body)
        if self.mode == "credit":
            return self._error(400, CREDIT_MSG)
        if self.mode == "no_disabled" and (body.get("thinking") or {}).get("type") == "disabled":
            return self._error(400, 'thinking: type "disabled" is not supported for this model.')
        stop = {"refusal": "refusal", "truncated": "max_tokens"}.get(self.mode, "end_turn")
        events: list[dict[str, Any]] = [
            {"type": "message_start", "message": {"usage": {
                "input_tokens": 5, "cache_read_input_tokens": 4000, "cache_creation_input_tokens": 100,
            }}},
        ]
        if self.mode != "refusal":
            events.append({"type": "content_block_delta", "delta": {"type": "text_delta", "text": "answer"}})
        events.append({"type": "message_delta", "delta": {"stop_reason": stop}, "usage": {"output_tokens": 3}})
        return self._reply(200, "".join(f"data: {json.dumps(e)}\n\n" for e in events).encode(), "text/event-stream")


class AnthropicClientTests(unittest.TestCase):
    def setUp(self) -> None:
        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _FakeAnthropic)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)

    def _send(self, mode: str, effort: str = "low", **kw: Any) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        _FakeAnthropic.mode = mode
        _FakeAnthropic.bodies = []
        res = send_chat_completion(
            provider="anthropic",
            base_url=f"http://127.0.0.1:{self.srv.server_port}/v1",
            api_key="k",
            model_id="claude-opus-5-6",
            messages=kw.pop("messages", [{"role": "user", "content": "hi"}]),
            system_prompt="STATIC",
            reasoning_effort=effort,
            lang="en",
            on_chunk=lambda _t: None,
            **kw,
        )
        return res, _FakeAnthropic.bodies

    def test_effort_none_falls_back_to_low_not_model_default(self) -> None:
        res, bodies = self._send("no_disabled", "none")
        self.assertTrue(res["ok"], res)
        self.assertNotIn("thinking", bodies[1])
        self.assertEqual(bodies[1]["output_config"], {"effort": "low"})

    def test_thinking_summary_is_requested(self) -> None:
        _, bodies = self._send("ok", "medium")
        self.assertEqual(bodies[0]["thinking"], {"type": "adaptive", "display": "summarized"})

    def test_credit_exhausted_is_not_retried_and_has_hint(self) -> None:
        res, bodies = self._send("credit")
        self.assertFalse(res["ok"])
        self.assertEqual(len(bodies), 1)
        self.assertIn("platform.claude.com", res["error"])

    def test_refusal_is_reported_without_second_paid_call(self) -> None:
        res, bodies = self._send("refusal")
        self.assertFalse(res["ok"])
        self.assertEqual(len(bodies), 1)
        self.assertIn("declined", res["error"])

    def test_truncated_reply_is_flagged(self) -> None:
        self.assertTrue(self._send("truncated")[0]["truncated"])
        self.assertFalse(self._send("ok")[0]["truncated"])

    def test_prompt_cache_breakpoints_and_cached_tokens_counted(self) -> None:
        msgs = [
            {"role": "user", "content": "q1"},
            {"role": "assistant", "content": "a1"},
            {"role": "user", "content": "q2"},
        ]
        res, bodies = self._send("ok", messages=msgs, system_context="CONTEXT")
        cache = {"type": "ephemeral"}
        self.assertEqual(bodies[0]["system"], [
            {"type": "text", "text": "STATIC", "cache_control": cache},
            {"type": "text", "text": "CONTEXT", "cache_control": cache},
        ])
        self.assertEqual(bodies[0]["messages"][-1]["content"], [{"type": "text", "text": "q2", "cache_control": cache}])
        self.assertEqual(bodies[0]["messages"][0]["content"], "q1")
        self.assertEqual(res["usage"]["input_tokens"], 4105)


class ControllerTests(unittest.TestCase):
    def test_errors_and_local_commands_are_not_sent_to_model(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            st = StorageManager(storage_dir=td)
            ctrl = AssistantController(storage=st)
            cid, _ = st.create_chat("t")
            st.append_message(cid, "user", "/context")
            st.append_message(cid, "assistant", "HUGE DUMP", extra={"model": "local"})
            st.append_message(cid, "user", "real question")
            st.append_message(cid, "assistant", "❌ HTTP 500", extra={"is_error": True})
            with mock.patch(
                "orca_ai_assistant.controller.controller.send_chat_completion",
                return_value={"ok": True, "reply": "r", "truncated": True, "usage": {}},
            ) as send:
                ctrl._worker_send_chat({"text": "again", "chat_id": cid, "attach_context": False}, {}, {}, {}, "r1")
            self.assertEqual([m["content"] for m in send.call_args.kwargs["messages"]], ["real question", "again"])
            session = next(s for s in st.get_chats()["sessions"] if s["id"] == cid)
            self.assertIn("max_tokens", session["messages"][-1]["content"])

    def test_limits_guard_covers_calibration_and_preflight(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ctrl = AssistantController(storage=StorageManager(storage_dir=td))
            for source, expected in (("calibration", True), ("preflight", True), ("chat", True), ("snapshot:x", False)):
                with mock.patch(
                    "orca_ai_assistant.controller.controller.apply_settings_to_orcaslicer", return_value={"ok": False}
                ) as apply:
                    ctrl.apply_changes_sync([{"key": "nozzle_temperature", "value": "500"}], source=source)
                self.assertEqual(apply.call_args.kwargs["enforce_limits"], expected, source)


class McpTransportTests(unittest.TestCase):
    def setUp(self) -> None:
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        st = StorageManager(storage_dir=td.name)
        self.token = st.ensure_mcp_token()
        self.srv = OrcaMCPServer(AssistantController(storage=st), port=0)
        self.assertTrue(self.srv.start(), self.srv.last_error)
        self.addCleanup(self.srv.stop)

    def _conn(self) -> http.client.HTTPConnection:
        conn = http.client.HTTPConnection("127.0.0.1", self.srv.actual_port, timeout=5)
        self.addCleanup(conn.close)
        return conn

    def _post(self, conn: http.client.HTTPConnection, token: str, method: str = "ping", params: Any = None) -> tuple[int, Any]:
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}})
        conn.request("POST", "/mcp", body, {"Authorization": f"Bearer {token}"})
        resp = conn.getresponse()
        return resp.status, json.loads(resp.read())

    def test_rejected_request_does_not_corrupt_next_one(self) -> None:
        conn = self._conn()
        self.assertEqual(self._post(conn, "wrong")[0], 401)
        self.assertEqual(self._post(conn, self.token)[0], 200)

    def test_non_ascii_token_gets_401(self) -> None:
        self.assertEqual(self._post(self._conn(), "t\u00e9st")[0], 401)

    def test_resource_failure_returns_jsonrpc_error(self) -> None:
        with mock.patch("orca_ai_assistant.mcp.server.build_context_markdown", side_effect=ValueError("boom")):
            status, payload = self._post(self._conn(), self.token, "resources/read", {"uri": "orca://scene/context"})
        self.assertEqual(status, 200)
        self.assertEqual(payload["error"]["code"], -32603)

    def test_negotiates_current_protocol_versions(self) -> None:
        for ver in ("2025-11-25", "2025-06-18", "2025-03-26"):
            _, payload = self._post(self._conn(), self.token, "initialize", {"protocolVersion": ver})
            self.assertEqual(payload["result"]["protocolVersion"], ver)

    def test_tool_result_is_single_compact_text_block(self) -> None:
        _, payload = self._post(self._conn(), self.token, "tools/call", {"name": "manage_snapshots", "arguments": {"action": "list"}})
        self.assertEqual(list(payload["result"]), ["content", "isError"])
        self.assertNotIn("\n", payload["result"]["content"][0]["text"])


class GcodeLinterTests(unittest.TestCase):
    def _levels(self, key: str, text: str) -> list[str]:
        return [w["level"] for w in lint_custom_gcode(key, text, lang="en")]

    def test_heater_shutoff_is_matched_per_line(self) -> None:
        self.assertEqual(self._levels("machine_end_gcode", "M104 S200\nM106 S0\nM140 S0"), ["danger"])
        self.assertEqual(self._levels("machine_end_gcode", "M140 S60\nM104 S0"), ["warn"])
        for ok in ("M104 S0\nM140 S0", "M104 T0 S0\nM140 S0", "M104S0\nM190S0", "TURN_OFF_HEATERS"):
            self.assertEqual(self._levels("machine_end_gcode", ok), [], ok)

    def test_extreme_temperature_forms(self) -> None:
        for bad in (
            "M104 S450", "M104S450", "M109 R450", "M190 R180",
            "SET_HEATER_TEMPERATURE HEATER=extruder TARGET=450",
            "SET_HEATER_TEMPERATURE HEATER=heater_bed TARGET=200",
        ):
            self.assertEqual(self._levels("layer_change_gcode", bad), ["danger"], bad)
        for ok in ("M104 S220 ; was S450", "M106 S255", "M140 S100"):
            self.assertEqual(self._levels("layer_change_gcode", ok), [], ok)

    def test_motion_before_homing(self) -> None:
        for bad in (
            "G00 X100 Y100 Z0\nG28", "G1X100Y100Z0\nG28", "G1 X{print_bed_max[0]} Y0\nG28",
            "M117 Home axis\nG1 X10\nG28", "G91\nG1 X5 Z5\nG28", "G91\nG1 Z-5\nG28", "G90\nG1 Z5\nG28",
        ):
            self.assertEqual(self._levels("machine_start_gcode", bad), ["danger"], bad)
        for ok in ("G91\nG1 Z5 F600\nG90\nG28", "{if true} G28", "G28 X0 Y0\nG1 X5", "PRINT_START BED=60"):
            self.assertEqual(self._levels("machine_start_gcode", ok), [], ok)


class PresetWriteTests(unittest.TestCase):
    def setUp(self) -> None:
        self.env = FakeOrcaEnvironment()
        patcher = mock.patch.object(presets, "orca", self.env.orca)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _apply(self, key: str, value: str, category: str = "filament", slot: Any = 1, **kw: Any) -> dict[str, Any]:
        change = {"key": key, "value": value, "category": category, "slot": slot}
        return presets.apply_settings_to_orcaslicer([change], lang="en", **{"enforce_limits": True, **kw})

    def _undo(self, res: dict[str, Any]) -> dict[str, Any]:
        return presets.apply_settings_to_orcaslicer(res["rollback_changes"], lang="en", restoring=True)

    def test_unsafe_or_ambiguous_writes_are_rejected(self) -> None:
        before = dict(self.env.filament_slots[1])
        for key, value in (
            ("supertack_plate_temp", "200"), ("textured_cool_plate_temp_initial_layer", "200"),
            ("nozzle_temperature", "450C"), ("nozzle_temperature", "nan"), ("nozzle_temperature", ""),
            ("nozzle_temperature", "220,240"),
        ):
            self.assertFalse(self._apply(key, value)["ok"], (key, value))
        self.assertFalse(self._apply("nozzle_temperature", "245", slot="A2")["ok"])
        self.assertEqual(self.env.filament_slots[1], before)
        self.assertTrue(self._apply("nozzle_temperature", "225", slot="1")["ok"])

    def test_undo_restores_unlisted_enum_and_empty_text(self) -> None:
        self.env.printer_values["curr_bed_type"] = "Default Plate"
        self.assertTrue(self._undo(self._apply("curr_bed_type", "Cool Plate", "printer"))["ok"])
        self.assertEqual(self.env.printer_values["curr_bed_type"], "Default Plate")
        self.env.filament_slots[1]["filament_notes"] = ""
        self._undo(self._apply("filament_notes", "AI"))
        self.assertEqual(self.env.filament_slots[1]["filament_notes"], "")

    def test_snapshot_restores_every_catalog_filament_key_and_empty_gcode(self) -> None:
        slot = self.env.filament_slots[1]
        slot.update(hot_plate_temp_initial_layer="60", overhang_fan_speed="100")
        self.env.printer_values["layer_change_gcode"] = ""
        snap = presets.capture_full_preset_snapshot("en")
        self._apply("hot_plate_temp_initial_layer", "110")
        self._apply("overhang_fan_speed", "0")
        self._apply("layer_change_gcode", "M600", "printer")
        res = presets.apply_settings_to_orcaslicer(snap["changes"], lang="en", restoring=True)
        self.assertTrue(res["ok"], res["errors"])
        self.assertEqual((slot["hot_plate_temp_initial_layer"], slot["overhang_fan_speed"]), ("60", "100"))
        self.assertEqual(self.env.printer_values["layer_change_gcode"], "")

    def test_bed_temperature_key_follows_plate_type(self) -> None:
        for plate, key in (
            ("Supertack Plate", "supertack_plate_temp"), ("Textured Cool Plate", "textured_cool_plate_temp"),
            ("Textured PEI Plate", "textured_plate_temp"), ("Engineering Plate", "eng_plate_temp"),
            ("Cool Plate", "cool_plate_temp"), ("High Temp Plate", "hot_plate_temp"),
        ):
            self.assertEqual(bed_temp_key(plate), key)


if __name__ == "__main__":
    unittest.main()
