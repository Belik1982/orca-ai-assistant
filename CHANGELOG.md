# Changelog

## [3.3.4] - 2027-01-01
### Fixed
- **Presets (`presets.py`, `mcp/server.py`)**: unsaved changes of the active filament are compared with the saved preset (`selected_preset()`) and no longer come back empty; a missing saved preset is reported as `saved_preset_not_found`; reading a filament slot that does not exist is an error instead of silently returning Slot 1; the MCP call log shows the real process preset name.
- **Pre-flight (`preflight.py`)**: checks the first layer height against the nozzle diameter and nozzle/bed temperatures above the filament range or material limit; warns about a tiny bed contact (< 10 mm²) even with a brim; modifier and support filaments count as active slots; the top shell check respects `top_shell_thickness`.

### Added
- **Pre-flight (`preflight.py`, `geometry.py`)**: thin bottom shell, carbon/glass-filled filament on a brass or stainless nozzle, no common nozzle temperature range between filaments, ironing on models without flat tops, and lower regions hanging 0.3–3 mm above the bed (also in `get_scene_info` as `near_bed_islands`).
- **PNG previews (`mesh_renderer.py`, `slice_renderer.py`)**: color legend strip below the image.
- `filament_slots` include `slow_down_layer_time`, `additional_cooling_fan_speed`, `overhang_fan_speed`, `overhang_fan_threshold` and the recommended nozzle temperature range.

## [3.3.3] - 2026-12-24
### Fixed
- **Anthropic API spending (`providers/client.py`, `controller.py`)**: static prompt, scene context and chat history are now prompt-cached; cached tokens are counted in the usage meter; error messages and local slash-command output are no longer sent to the model; an exhausted credit balance and `stop_reason: refusal` no longer trigger a second request and get a clear message; "Instant" effort on models that cannot disable thinking uses `low` instead of the model default; replies cut by `max_tokens` are marked; the Thinking preview is no longer empty on current Claude models (which turns adaptive thinking on for Opus 4.7/4.8 at every effort except "Instant").
- **Preset write safety (`presets.py`, `controller.py`)**: the temperature guard now also covers calibration and pre-flight fixes, Supertack and Textured Cool plates, and non-numeric values (`450C`, `nan`); a vector is no longer written over a scalar preset; an unreadable slot is an error instead of silently becoming slot 1.
- **Undo and snapshots (`presets.py`)**: values missing from the plugin's enum lists and previously empty text fields are restored; snapshots include all catalog filament settings and empty G-code fields.
- **G-code linter (`gcode_codec.py`)**: heater shutoff is matched per line (`M104 S200` followed by `M106 S0` no longer passes); recognizes `M109 R`, `M104S450` and Klipper `TARGET=`; detects `G00`, `G1X..` and templated moves before homing; a relative Z lift before `G28` is allowed.
- **Pre-flight (`preflight.py`, `geometry.py`)**: bed temperature is read and fixed for the active plate type; exact 45-degree chamfers are no longer reported as overhangs.
- **MCP server (`mcp/server.py`)**: a rejected request no longer breaks the next one on the same connection; a non-ASCII token returns 401; a failed resource read returns a JSON-RPC error; protocol versions 2025-06-18 and 2025-11-25 are negotiated.

### Changed
- MCP tool results are one compact JSON text block (plus images). The duplicate `structuredContent` field is removed.
- Claude Opus 5.6 and Sonnet 5.6 added to the suggested models.

## [3.3.2] - 2026-12-12
### Fixed
- **Preserved Multi-Element Preset Vector Cardinality & AMS Slot Alignment (`presets.py`)**: Fixed a critical bug on multi-variant/multi-extruder profiles (e.g., Bambu Lab P2S storing `"250,250"` or `"21,40"` per filament slot) where writing a 1-element scalar (`"240"`) could shift subsequent AMS slots inside OrcaSlicer's `CONFIG_BLOCK` (causing a downstream slot to inherit another slot's temperature/fan settings). Scalar writes now automatically expand to match the preset vector length, matching vectors pass through, mismatched lengths are rejected before `tx.commit()`, non-uniform vectors emit an expansion warning, duplicate keys in a batch are deduplicated, and a post-commit vector length check auto-reverts on drift.
- **Preset-Scoped Reads, Full Vector Snapshots & Bed Temp Fallback (`presets.py`)**: Stopped `read_live_setting_value()` from splitting single-preset comma values on `slot_idx`, updated `_extract_value_str()` to join full list/tuple vectors (`[21, 40]` -> `"21,40"`) so Preset Snapshots and Undo never drop secondary nozzle/extruder elements, marked `full_config_value` filament fallback rollback as ambiguous, and fixed `_pick_bed_temp_for_plate()` treating `"0,0"` as non-zero.
- **Category-Agnostic Vector Validation & Multi-Element Limits Guard (`enums.py`, `presets.py`)**: Enabled comma-separated vector validation in `normalize_and_validate_setting()` across all preset categories (`ENUM_VALID_VALUES`, `BOOL_KEYS`, `PERCENT_KEYS`, and `INT_PERCENT_KEYS` enforcing `0..100` per element), added `additional_cooling_fan_speed` and `overhang_fan_threshold` to `SLICER_SETTINGS_I18N`, and updated `enforce_limits` to check every numeric element in a vector (`_parse_all_floats()`).

## [3.3.1] - 2026-12-09
### Fixed
- **Eliminated Repeated Per-Slice `fs_read` Permission Popups (`__init__.py`, `controller.py`)**: Declared a one-time folder-level `fs_read` tree-grant (`.../orcaslicer_model/*`) in `orca.request_permissions(...)` using zero-I/O environment resolution (never triggering `tempfile` write probes), so users approve access once instead of on every slice, plus graceful session-level backoff if read permission is explicitly denied.

### Changed
- **Redesigned Plugin Icon (`assets/icon.svg`, `assets/logo_512.png`, `__init__.py`)**: Introduced the new **Nozzle + Layer + AI Spark** icon across OrcaSlicer's topbar (`icon.svg` NanoSVG-safe vector) and OrcaCloud / READMEs (`assets/logo_512.png`), and updated `_resolve_icon_path()` to refresh outdated cached `icon.svg` files in `plugin_data` upon upgrade without redundant writes.

## [3.3.0] - 2026-12-09
### Added
- **Pure-NumPy Sliced G-code & Support PNG Renderer (`slice_renderer.py`, MCP `render_slice_preview`, `back` view)**: Zero-dependency orthographic Z-buffered renderer (`front`, `side`, `back`, `bottom`, `top` views across both `slice_renderer.py` and `mesh_renderer.py`) visualizing exterior walls (orange), tree/normal supports (green), support interfaces (dark green), overhangs/bridges (blue), brim/skirt/prime tower (cyan), and seams (white), with 540 uniform Z-buckets, deterministic Z-buffer max-depth masking, PrusaSlicer feature mapping, and a single-entry file parse cache.
- **Visual Preview Attachment in Built-in AI Chat (`attach_visual_preview` / `chkAttachPreview`)**: Optional quick toggle (default off) attaches an `image/png` orthographic preview (sliced toolpath/supports if sliced, else live 3D plate meshes) with a localized visual legend and automatic HTTP 400/404 vision fallback that strips image + legend first and caches text-only models per session.
- **Lazy MCP Auto-Start & Reload Hardening (`__init__.py`, `mcp/server.py`)**: Starts the local MCP server in the background on OrcaSlicer startup when `mcp_enabled=True`, with Windows `SO_EXCLUSIVEADDRUSE`, process-global socket handoff, module-reload watchdog, and fast socket wakeup on restart.

### Fixed
- **Top `CONFIG_BLOCK` & AMS Multicolor G-code Parsing (`gcode_analyzer.py`)**: Prevented top-of-file `; machine_end_gcode = ...` comments from tripping `in_end_gcode`, removed `; filament end gcode` so AMS filament swaps never truncate retraction/MVS/render metrics mid-print, added natural numeric `.gcode.3mf` plate sorting (`plate_2` before `plate_10`), and reduced peak render-capture memory (~37 MB via compact typed `array` buffers).
- **OpenAI Reasoning Compatibility & Socket Cleanup (`providers/client.py`)**: Sends `max_completion_tokens` upfront for `openai` `o1`/`o3`/`o4`/`gpt-5`, preserves `reasoning_effort` when retrying `max_tokens -> max_completion_tokens` HTTP 400 errors, and closes `HTTPError` objects cleanly.

### Security
- **MCP Hardening (`mcp/server.py`, `constants.py`, `storage.py`)**: Rejects UNC/device paths and non-G-code extensions in `render_slice_preview(gcode_path=...)`, enforces 250 MB raw / 400 MB uncompressed ZIP caps, adds user-controlled `mcp_allow_force` toggle (default `False` so LLM clients cannot self-authorize `force=true`), adds 30 s handler socket timeout, caps JSON-RPC batches at 16, and serializes tool execution with `_dispatch_lock`.

## [3.2.2] - 2026-12-06
### Added
- **Dynamic OrcaSlicer Language Sync (`follow_slicer_language`, `StorageManager.sync_slicer_language()`)**: Automatically follows OrcaSlicer's UI language (`orca.host.app_info()["language"]`), with a **`🌐 Auto (OrcaSlicer language)`** option in all language selectors (Tab, Dock, Settings) alongside manual `RU / UA / EN` overrides.
- **Dynamically Localized Native Config UI & Dock Script (`render_config_ui_html`)**: OrcaSlicer's **Plugins → Settings** micro-page now renders in the active language (`RU / UK / EN`, including explicit token-cost notice for Auto AI G-code Audit and localized `Save`/`Saved` controls), and `OrcaAIDockScript.execute()` returns a localized result while keeping capability `get_name()` stable.
- **Localized Setting Validation & Normalization (`enums.py`, `presets.py`)**: All enum/boolean/percentage normalization notes and validation errors now localize across `RU / UK / EN`.

## [3.2.1] - 2026-12-06
### Changed
- Updated `[tool.orcaslicer.plugin]` `description` (and `pyproject.toml`) to reflect all `v3.2.0` features in a compact multilingual (`EN / UA / RU`) single-line format compatible with OrcaSlicer's PEP 723 metadata parser.
- Added Ukrainian (`README.uk.md`) and Russian (`README.ru.md`) documentation with a top language switcher bar across all three READMEs.

## [3.2.0] - 2026-12-06
### Added
- **Pure-NumPy Hybrid Orthographic PNG Preview (`mesh_renderer.py`, MCP `render_plate_preview`)**: Zero-dependency hybrid rasterizer (vectorized z-buffered centroid splat for high-poly organic meshes + exact barycentric rasterization for low-poly CAD faces) returning MCP `ImageContent` with Top / Front / Side / Bottom views and color-coded overhangs/bed contact.
- **Thread-Safe Host Mesh Snapshot (`geometry.py`)**: Added `_ORCA_HOST_LOCK` + `snapshot_active_plate_meshes()` so C++ `orca.host` reads/copies are serialized while heavy NumPy math and rendering run outside the lock.
- **Orientation Detector (`geometry.py`, `preflight.py`, `prompts.py`)**: Detects tilted planar faces (`5–55°`) and large avoidable `>60°` orthogonal overhangs (filtering out pure organic meshes to avoid false positives) with `painted_warning` alerts.
- **G-code Physics Audit (`gcode_analyzer.py`, `preflight.py`)**: Stream-analyzes OrcaSlicer 2.5 comments (`; CHANGE_LAYER`, `;LAYER_CHANGE`, `; FEATURE:`, `; LINE_WIDTH:`, `; LAYER_HEIGHT:`) with per-plate `.gcode.3mf` resets, Bambu `T1000`/`T255` filtering, grouped retraction density per 10 mm, `Outer wall` speed variance (excluding `Overhang wall`, alerting on Silk PLA), and p99 linear volumetric flow.
- **Hardware-Safe Limits Guard (`presets.py`, `controller.py`, `mcp/server.py`)**: Reads live `machine_max_speed_*`, `machine_max_acceleration_*`, and slot `nozzle_temperature_range_*` before batch commit; rejects `machine_max_*` writes and extreme temps (`>350°C` nozzle / `>130°C` bed) unless `force=true`, warns on speed/accel excess without silent clamping, and bypasses guards on Undo and Snapshot Restore.

## [3.1.1] - 2026-12-06
### Fixed
- **Active-Plate Filtering (`geometry.py`)**: Filtered `orca.host.model().objects()` instances by active `current_plate_index()` using `PartPlateList` layout math (`1.2 * bed_size` stride from `printable_area`) with safe fallback when bed bounds or transforms are unavailable, plus `project_object_count` and `active_plate_filtered` metadata.
- **Pre-Flight Comma-Separated Vector Parsing (`preflight.py`)**: Updated `_to_float` to extract the first numeric token from comma/semicolon-separated multi-extruder config strings (`"220,220"`, `"150,150,150"`, `"21,40"`, `"100,100"`) instead of failing to `0.0`.
- **Active-Plate AMS Slot Scoping & `auto_brim` Tiny Contact Warning (`preflight.py`)**: Scoped AMS material clash, thermal, volumetric flow, and PLA cooling rules to filament slots actually used on the active plate (when `extruder_ids` are present and not multi-material painted), and added `tiny_bed_contact_auto_brim` warning (`< 30 mm²` at `size_z > 10 mm`) recommending `outer_only`.
- **G-code `max_z` Parking Fix & `PlateSelected` Baseline Reset (`gcode_analyzer.py`, `controller.py`)**: Prevented end G-code Z parking moves (`G1 Z...` after `;======== ... end gcode` / `; EXECUTABLE_BLOCK_END` / `; machine_end_gcode`) from inflating `max_z`, and cleared `_baseline_slice` / `_slice_delta` when switching plates (`PlateSelected`).

## [3.0.1] - 2026-11-25
### Fixed
- **Anthropic Adaptive Thinking (`claude-opus-5-5` / 5.x / 4.7+)**: Passed `output_config.effort` (or `thinking: {"type": "disabled"}` for `"none"` mode), ensured automatic `max_tokens` headroom (8192 for `low`, 16384 for `medium`/`high`/`auto`) so hidden reasoning no longer exhausts a 4096-token budget, stripped rejected `output_config`/`thinking` cleanly on HTTP 400, and added automatic recovery retry when Anthropic returns an omitted-thinking-only / `max_tokens` response with empty text.

## [3.0.0] - 2026-11-25
### Added
- **Modular Package Architecture & Deterministic Single-File Bundler**: Refactored the codebase into `src/orca_ai_assistant/` (`core/`, `providers/`, `orca_bridge/`, `controller/`, `assets/`, `ui/`) with `pyproject.toml`, `scripts/build_singlefile.py` (`--check` verified), and `.github/workflows/ci.yml`.
- **Dedicated Compact Dock Panel (`data-view="dock"`)**: Added a sleek 1-row Dock header with always-visible **➕ New Chat**, **☰ Chat History slide-over drawer** (switch/rename/delete/clear), compact model pill + inline model/key drawer, live Pre-Flight score badge, and stacked vertical setting cards for narrow 460×740 viewports.
- **Zero-Token Pre-Flight Scorecard & Before/After Slice Tracker**: Added a deterministic local FDM rule engine (15+ rules, 0–100 score, 1-click fixes & Ask AI) plus automatic `GCodeExportFinished` lifecycle capture streaming `.gcode` / `.gcode.3mf` files for print time, total/per-slot grams, flush/tower waste, verified Before → After deltas, and optional native OrcaSlicer warning notifications.
- **Printer & Filament Custom G-code Access + Safety Diff Gate**: Exposed all 16 OrcaSlicer custom G-code keys (`machine_start_gcode`, `machine_end_gcode`, `layer_change_gcode`, per-slot `filament_start_gcode` / `filament_end_gcode`, etc.) with exact `coString` / `coStrings` C-escaping (preventing `;` comment splitting), an on-demand `📜 Start/End G-code` toggle + auto-detection, read-only Inspector G-code Viewer, and a mandatory **Unified Diff + Static Safety Linter confirmation card** (`G28`, `M104 S0` / `M140 S0`, temperature bounds, empty wipe, unbalanced `[...]`).
- **Multi-Slot AMS / MMU Support**: Reads all loaded filament slots (`Slot 1..N`), displays AMS overview & material/temp clash warnings, preserves `slot` in `orca-settings` cards with `Slot N` badges, and commits directly to the targeted slot.
- **1-Click `↩ Undo`, Apply History & Named Preset Snapshots**: Captures live pre-apply rollback values before every `tx.commit()`, persists apply history (`apply_history.json`) for 1-click Undo, and adds named Preset Snapshots (`snapshots.json`, up to 30) with Save / Restore / Delete.
- **Interactive Wizards (Defect Troubleshooter & Calibration Co-Pilot)**: Added a 12-defect visual wizard with `Ctrl+V` paste / drag-and-drop & `<canvas>` photo downscaling (≤1600 px JPEG), plus a 5-stage Calibration Co-Pilot (Temp Tower, Max Volumetric Speed with 15% safety margin, Pressure Advance, Flow Rate, Retraction) with Calibration Mode Trap guidance.
- **Stop/Cancel Generation, Thinking Preview & Local Slash Commands**: Added thread-safe `CancelToken` with immediate socket close (`⏹ Stop` button), collapsible `🧠 Thinking` streaming preview, and zero-token local commands (`/context`, `/gcode`, `/undo`, `/debug`, `/clear`).
- **Mistral Provider, Usage Meter & Native OrcaSlicer Polish**: Added `mistral` provider preset, monthly/total token usage tracking (`usage.json`), OrcaSlicer light/dark live theme sync (`data-orca-theme`), `app_info()["language"]` auto-detection, and native `get_config_ui()` toggles.

### Fixed
- **Enum Validation & All-or-Nothing Rollback**: Verified all 24 OrcaSlicer 2.5.2 enum lists (`cross_hatch` → `crosshatch`, `support_type` → `normal(auto)`/`tree(auto)`, `z_hop_types` → `Auto Lift`, etc.), fixed `slow_down_for_layer_cooling` category from `process` to `filament`, and added pre-commit validation + per-key fallback commit so one invalid key never rolls back valid settings.
- **Concurrent Stream / Cross-Chat Corruption**: Scoped streaming by `request_id` and captured `target_chat_id`, preserved `active_request_id` in `chats_updated` so the Stop/busy lock stays intact, and wrote replies via `append_message(target_chat_id, ...)` instead of `append_message_to_active`.
- **UI Thread Freeze on Unrelated Clicks**: Removed synchronous NumPy mesh scanning from fast UI actions (`save_settings`, `select_chat`, `new_chat`, `delete_chat`, `rename_chat`, `fetch_models`, `stop_generation`, `save_snapshot`).
- **Tab + Dock Sync & Dead View Cleanup**: `init`/`ready` sends `full_state` only to the requesting view (never wiping an active stream in the other view), broadcasts settings/chat updates to all open views, and prunes closed views cleanly.
- **Stable Capability Names & Atomic Storage**: Kept capability `get_name()` stable across UI languages (fixing `.install_state.json` persistence), implemented atomic `.tmp` + `fsync` + `os.replace` writes with v1/v2/v3 → v4 `.bak` migration, retired-model migration inside `favorite_models`, and `temperature = 0` preservation.
- **3D Geometry, Markdown, Anthropic & Per-Model Key Fixes**: Fixed mirrored mesh normal inversion (`det(rot) < 0`), global object `z_min` bed contact, union bounding box, and scaled volume; replaced Markdown parser with a code-fence-first GFM renderer (tables, nested/ordered lists, streaming-safe `orca-settings` hiding, Copy buttons); fixed Anthropic role-alternation HTTP 400 and multi-pass 400/429/503 retries; stopped `fetch_models` from leaking per-model keys into `api_keys[provider]`; stopped `get_icon()` from rewriting SVG on every call; switched `OrcaAIGcodeAuditor` to streaming disk reads.

## [2.3.1] - 2026-11-17
### Fixed
- Fixed Anthropic SSE streaming (`Accept: text/event-stream`, `content_block_start`/`content_block_delta` parsing, and in-stream `error` event handling).
- Added automatic fallback to a non-streaming POST (`stream: false`) if any provider returns an empty SSE stream.

## [2.3.0] - 2026-11-17
### Added
- **Real-time SSE Streaming (`stream: true`)**: AI replies now stream token-by-token into the chat bubble (supports OpenAI-compatible APIs including Gemini, OpenRouter, DeepSeek, Groq, Ollama, and Anthropic SSE), with automatic fallback to standard JSON if a proxy does not support SSE.
- **Fast Gemini / Thinking Speed Selector (`reasoning_effort`)**: Added a quick speed/thinking selector (`Instant / none`, `Fast / low`, `Balanced / medium`, `Deep / high`, `Auto`) right below the chat input. Defaulting to `low` drastically cuts Gemini 2.5/3.x response latency by limiting hidden thinking tokens, with automatic HTTP 400 fallback for models that do not use `reasoning_effort`.

## [2.2.3] - 2026-11-16
### Fixed
- Fixed GitHub Actions OrcaCloud publish workflow (`curl --form-string` for `metadata` JSON so semicolons/special chars in release notes do not break multipart encoding).

## [2.2.2] - 2026-11-16
### Added
- Localized OrcaSlicer top tab name, Dock Panel script name, and G-code Audit capability name (`Orca AI Assistant`, `Orca AI: Dock Panel`, `Orca AI: G-code Audit` in English; localized equivalents in Ukrainian and Russian).
- Automatic default language detection from OS locale (`en` by default for international users, `uk` / `ru` for matching locales).
- Unified international PEP 723 plugin name (`Orca AI Assistant`).

## [2.2.1] - 2026-11-16
### Fixed
- Fixed applying filament settings in OrcaSlicer (`orca.host.preset.filament.begin_update(slot_number)` requires a 1-based slot index, whereas `process` and `printer` take no arguments).
- Added automatic category resolution via `FLAT_SETTING_INFO` and category aliases so filament keys (e.g. `nozzle_temperature`, `hot_plate_temp`, `filament_flow_ratio`, `fan_max_speed`) are always routed to the `filament` preset editor even if an AI omits or mislabels `category`.
- Fixed transaction reporting so `applied` items are recorded only after `tx.commit()` succeeds.

## [2.2.0] - 2026-11-14
### Added
- Full multilingual support (**English**, **Ukrainian**, **Russian**) with an instant top-bar language switcher (`🇷🇺 RU` / `🇺🇦 UA` / `🇬🇧 EN`).
- Localized UI labels, 3D Inspector warnings, 70+ OrcaSlicer preset labels, quick action prompts, G-code audit prompts, and AI system instructions.
- OrcaCloud publishing readiness (`orca_ai_assistant_any.py` + GitHub Actions OIDC workflow).

## [2.1.0] - 2026-11-14
### Added
- Unified top control bar with inline API key drawer (`🔑 Enter API Key`) supporting both **provider-wide keys** and **per-model API keys**.
- Updated model lists for late 2026 (`claude-opus-5-5`, `claude-sonnet-5-5`, `claude-fable-5-2`, `claude-haiku-5-5`, `gpt-5.2`, `gemini-3.8-pro`, `gemini-3.8-flash`, `glm-4.6`, etc.).
- Automatic `HTTP 400` fallback retry when a model rejects `temperature` or requires `max_completion_tokens`.
### Fixed
- Replaced `<input list="datalist">` with a native `<select>` dropdown + separate custom model ID input so WebView2 always displays all models.

## [2.0.0] - 2026-11-13
### Added
- Initial release of Orca AI Assistant for OrcaSlicer 2.5+.
- 3D plate geometry & overhang analyzer (`numpy`), preset inspector, 1-click `orca-settings` application, dock panel, photo defect diagnostics, and G-code audit pipeline.
