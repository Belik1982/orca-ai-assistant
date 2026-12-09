<img src="assets/logo_512.png" width="96" align="right" alt="Orca AI Assistant Logo" />

# 🤖 Orca AI Assistant

[![OrcaSlicer](https://img.shields.io/badge/OrcaSlicer-2.5%2B-0f968b?style=flat-square)](https://www.orcaslicer.com/)
[![Version](https://img.shields.io/badge/version-3.3.1-blue?style=flat-square)](https://github.com/Belik1982/orca-ai-assistant/releases)
[![Languages](https://img.shields.io/badge/languages-EN%20%7C%20UA%20%7C%20RU-brightgreen?style=flat-square)](#)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg?style=flat-square)](LICENSE)

🌐 **Languages:** **🇬🇧 English** | [🇺🇦 Українська](README.uk.md) | [🇷🇺 Русский](README.ru.md)

Interactive, **multilingual (English / Українська / Русский)** AI co-pilot and **built-in local MCP server** for **OrcaSlicer 2.5+** combining real-time **`numpy` 3D geometry & overhang analysis**, **pure-NumPy orthographic PNG mesh & sliced support previews**, a **low-noise orientation detector**, a zero-token **Pre-Flight Scorecard**, **G-code physics audit**, **multi-slot AMS awareness**, **Custom G-code diff & safety linting**, **hardware-safe limits guard & 1-click reversible preset apply with Undo & Snapshots**, **Defect & Calibration Wizards**, **13+ BYOK & local AI providers**, and direct control from external AI desktop clients (Antigravity, Cursor, Claude Code, Claude Desktop).

---

## ✨ What's New in v3.3.0 — Visual G-code & Support Previews, MCP Auto-Start & Hardening

- **🧩 Pure-NumPy Sliced Toolpath & Support PNG Preview (`render_slice_preview` MCP tool & Chat Preview toggle)**: Renders orthographic `Front / Side / Back / Bottom / Top` PNG views directly from sliced `.gcode` / `.gcode.3mf` toolpaths with color-coded outer walls (orange), tree/normal supports (green), support interfaces (dark green), overhangs/bridges (blue), brim/skirt (cyan), and seam points (white) — using 540 Z-buckets, deterministic max-depth masking, and single-entry parse caching.
- **👁️ Built-in AI Chat Visual Preview**: Optional **Attach visual preview** quick toggle (`chkAttachPreview`, off by default) attaches either the latest sliced toolpath preview or live 3D mesh preview with a localized legend and automatic text-only HTTP 400/404 vision fallback.
- **⚡ Lazy MCP Auto-Start & Reload Safety**: Starts the local MCP server on OrcaSlicer launch when enabled, cleanly handles Windows port handoff (`SO_EXCLUSIVEADDRUSE`), and enforces UNC/size/extension validation on `gcode_path`, JSON-RPC batch caps, handler timeouts, and a user-controlled `mcp_allow_force` gate.
- **🎨 AMS Multicolor, 3MF Plate Sorting & OpenAI Fixes**: Preserves metrics/renders across mid-print `; filament end gcode` swaps, sorts `plate_2` before `plate_10` naturally, reduces peak G-code render RAM to ~37 MB, and keeps `reasoning_effort` intact alongside `max_completion_tokens`.

---

## ✨ What's New in v3.2.0 — Visual Mesh Previews, Orientation & G-code Physics

- **🖼 Pure-NumPy Orthographic Plate Preview (`render_plate_preview` MCP tool)**: Renders `Top / Front / Side / Back / Bottom` PNG views directly from live active-plate meshes with color-coded bed contact (cyan), overhangs `>45°`/`>60°` (red/amber), and flat tops (green) via MCP `ImageContent` — no GUI screenshots required.
- **🧭 Low-Noise Orientation Detector**: Flags parts with tilted planar faces (`5–55°`) or major avoidable `>60°` overhangs (skipping pure organic figurines) with `Place on Face (F)` / `Auto-Orient` hints and painted-support warnings.
- **🔬 OrcaSlicer 2.5 G-code Physics Audit**: Tracks sliding-window retraction density, Silk PLA outer-wall speed variance (excluding `Overhang wall`), and linear `G1` p99 volumetric flow with multi-plate `.gcode.3mf` state resets.
- **🛡 Hardware-Safe Limits Guard**: Blocks unintended edits to `machine_max_*` keys and extreme temperatures (`>350°C` nozzle / `>130°C` bed) without `force=true`, warns when speeds/accels exceed printer profile limits without silently clamping, and never blocks Undo or Snapshot Restore.

---

## ✨ What's New in v3.1.0 — Built-in Local MCP Server

- **🔌 Zero-Dependency Streamable HTTP MCP Server (`http://127.0.0.1:18765/mcp`)**:
  - Enable in **Settings → Local MCP Server**, copy the ready-made JSON config snippet for **Antigravity (`serverUrl`)**, **Cursor / Claude Code (`url`)**, or **Claude Desktop (`npx mcp-remote`)**, and let external AI agents inspect and control your live OrcaSlicer session.
  - **13 MCP Tools**: `get_scene_info`, `render_plate_preview`, `render_slice_preview` (returns MCP `ImageContent` PNGs), `get_presets`, `get_setting`, `run_preflight_check`, `get_last_slice_report`, `apply_settings` (with hardware-limit guard & `mcp_allow_force` gate), `get_custom_gcode`, `set_custom_gcode`, `undo_last_apply`, `manage_snapshots`, `show_notification`.
  - **4 MCP Resources**: `orca://scene/context`, `orca://presets/current`, `orca://preflight/scorecard`, `orca://gcode/last_slice`.
  - **Security & Safety Guardrails**: Off by default, binds strictly to `127.0.0.1`, validates `Host`/`Origin` against DNS rebinding, requires a Bearer token (auto-generated & rotatable), supports **Read-Only** / **Allow Write** / **Allow Custom G-code Write** toggles, pushes native OrcaSlicer notifications on external writes, and records every change for **1-click `↩ Undo`**.

---

## ✨ Core Features (v3.0+)

- **🌐 Complete Multilingual UI & AI Responses (`EN` / `UA` / `RU`)**: Switch between **English**, **Ukrainian**, and **Russian** on the fly. Automatically detects OrcaSlicer's UI language (`orca.host.app_info()["language"]`) on first run and dynamically syncs with OrcaSlicer's light/dark theme (`data-orca-theme`).
- **📌 Dedicated Compact Dock Panel (`data-view="dock"`) & Full Page Tab**:
  - Compact 1-row Dock header with always-accessible **➕ New Chat**, **☰ Chat History slide-over drawer** (switch, rename, delete, clear), compact model pill + inline key drawer, and live Pre-Flight score badge — designed for 460×740 side-by-side slicing next to the 3D build plate.
  - Full-width Tab and Dock Panel stay synced in real time without wiping active streams.
- **🛡 Zero-Token Deterministic Pre-Flight Scorecard & Post-Slice Physics Tracker**:
  - Runs 18+ local FDM checks (<50 ms, 0 LLM tokens) covering non-manifold geometry, small first-layer bed contact (including `auto_brim` tiny-contact warnings), tall/narrow stability, `grid` infill nozzle-knock risk, critical overhangs (>45° / >60°), tilted/suboptimal orientation hints, active-plate multi-slot AMS material/temp clashes, bed/nozzle thermal envelopes, estimated peak volumetric flow vs. MVS, Classic thin walls, layer height vs. nozzle ratio, high flush/prime-tower waste, Silk PLA outer-wall speed variance, retraction density, and Start/End G-code safety.
  - Hooks into OrcaSlicer `GCodeExportFinished` to automatically stream-parse `.gcode` / `.gcode.3mf` files (with per-plate state reset, accurate `max_z` ignoring end-gcode parking, retraction peak/10 mm, `Outer wall` speed variance excluding `Overhang wall`, and p99 volumetric flow), compute verified **Before → After slice deltas** (reset cleanly on `PlateSelected`), and show optional native OrcaSlicer warning banners.
- **📜 Printer & Filament Custom G-code Access + Safety Diff Gate**:
  - Inspects and safely edits all 16 OrcaSlicer custom G-code blocks (`machine_start_gcode`, `machine_end_gcode`, `before_layer_change_gcode`, `layer_change_gcode`, `change_filament_gcode`, per-slot `filament_start_gcode` / `filament_end_gcode`, etc.) with exact `coString` / `coStrings` C-escaping (preventing `;` comment splitting).
  - Never silently overwrites G-code: renders a dedicated **Unified Diff + Static Safety Linter Card** (checks empty wipe, `G28` homing before motion, `M104 S0` / `M140 S0` cooldown, extreme temperatures, and unbalanced `[...]` placeholders) requiring explicit user confirmation.
- **⚡ Validated 1-Click Apply, Hardware-Safe Limits Guard, Multi-Slot AMS Targeting, `↩ Undo` & Preset Snapshots**:
  - Reads 90+ live parameters across **Process**, **Printer**, and **all loaded AMS/MMU Filament Slots (`Slot 1..N`)**, accurately parsing multi-extruder comma-separated strings.
  - Normalizes and validates OrcaSlicer 2.5.2 internal enums (`cross_hatch` → `crosshatch`, `normal(auto)` / `tree(auto)`, `Auto Lift`, booleans, percentages) before committing, with automatic per-key fallback if a batch commit fails.
  - **Hardware-Safe Limits Guard**: blocks edits to protected `machine_max_*` keys and extreme temperatures (`>350 °C` nozzle / `>130 °C` bed) without `force=true`, warns when speeds/accelerations exceed printer profile limits or filament temperature envelopes (without silently clamping values), and bypasses limits on Undo and Snapshot Restore.
  - Snapshots pre-apply values automatically for persistent **1-click `↩ Undo`** (across restarts) and lets you save/restore named **Preset Snapshots**.
- **📐 Thread-Safe 3D Geometry, Active-Plate Filtering, PNG Preview & Orientation Inspector (`numpy`)**:
  - Filters `orca.host.model()` objects to the active build plate (`current_plate_index()`) using `PartPlateList` stride math under a shared host lock (`snapshot_active_plate_meshes()`), measuring true union dimensions (`X × Y × Z`), scaled volume (`cm³`), triangle count, manifold status, per-part AMS `extruder_ids`, and object/modifier overrides.
  - Computes **first-layer bed contact area (`mm²`)** against the global object Z-min, height-to-base ratio, **overhang areas (>45° and >60°)** with proper mirroring (`det(rot) < 0`) normal correction, **orthographic PNG previews** (`Top / Front / Side / Bottom`), and **low-noise orientation hints** (`tilted_planar_face` & `better_orthogonal_orientation`).
- **🔧 Interactive Wizards (Defect Troubleshooter & Calibration Co-Pilot)**:
  - **Defect Wizard**: 12 common FDM defects + `Ctrl+V` clipboard photo paste / drag-and-drop with client-side `<canvas>` resizing (≤1600 px JPEG) + automatic cross-reference against live presets and last slice.
  - **Calibration Co-Pilot**: 5-stage workflow (**Temp Tower → Max Volumetric Speed → Pressure Advance → Flow Rate → Retraction**) with OrcaSlicer formulas, 15% MVS safety margin, Calibration Mode Trap reminder, target AMS Slot selector, and 1-click apply.
- **💬 Streaming, Thinking Preview, Stop/Cancel & Local Slash Commands**:
  - Token-by-token SSE streaming with collapsible `🧠 Thinking` preview, **`⏹ Stop`** abort button (immediate socket close via `CancelToken`), and request/chat-scoped streaming so switching chats mid-stream never corrupts history.
  - Zero-token local slash commands: `/context`, `/gcode`, `/undo`, `/debug`, `/clear`.
- **🔌 13+ AI Providers & Local Models (Zero Lock-In)**:
  - **Anthropic Claude**, **OpenAI**, **Google Gemini**, **OpenRouter**, **DeepSeek**, **Mistral**, **Zhipu GLM**, **Groq**, **Cerebras**, **xAI Grok**, local **Ollama** / **LM Studio**, and **Custom OpenAI/Anthropic-compatible endpoints**, with live model fetching, per-provider & per-model API keys, favorites, and a monthly/total token usage meter.

---

## 📦 Installation

### Option 1: Via OrcaCloud (Recommended)
1. Open **OrcaSlicer 2.5+** → **File → Plugins → Browse plugins** (or visit `cloud.orcaslicer.com`).
2. Search for **Orca AI Assistant**, click **Subscribe**, and enable it in OrcaSlicer's Plugins window.

### Option 2: Manual Local Installation
1. Download [`orca_ai_assistant_any.py`](orca_ai_assistant_any.py) from the [Latest Release](https://github.com/Belik1982/orca-ai-assistant/releases).
2. In OrcaSlicer, open **File → Plugins → Install local plugin** and select `orca_ai_assistant_any.py`.
3. Activate the plugin and grant network/threading permissions when prompted.

---

## 🚀 Quick Setup
1. Open the **Orca AI Assistant** tab or open the **Orca AI: Dock Panel** right next to the 3D build plate.
2. Select your preferred language (`🇷🇺 RU` / `🇺🇦 UA` / `🇬🇧 EN`).
3. Pick your **Provider** and **Model**, then enter your API key (provider-wide or per-model).
4. Load a 3D model onto the build plate, review the instant **🛡 Pre-Flight** scorecard, or run **🔍 Full Model & Settings Audit** in **💬 Chat**!

---

## 🏗 Project Architecture & Development

The plugin is developed as a clean modular Python 3.12 package (zero third-party runtime dependencies; optional `numpy` from OrcaSlicer) and bundled deterministically into the single-file `orca_ai_assistant_any.py` artifact for OrcaSlicer / OrcaCloud distribution:

```text
orca-ai-assistant/
├── pyproject.toml
├── scripts/
│   └── build_singlefile.py           # Deterministic bundler -> orca_ai_assistant_any.py
├── orca_ai_assistant_any.py          # Generated self-contained OrcaSlicer plugin
├── src/orca_ai_assistant/
│   ├── __init__.py                   # @orca.plugin entry point & stable capabilities
│   ├── core/                         # Constants, atomic storage, schema v1-v3->v4 migration
│   ├── providers/                    # 13+ provider registry, abortable SSE/HTTP client
│   ├── mcp/                          # Streamable HTTP MCP server (13 tools, 4 resources, ImageContent)
│   ├── orca_bridge/                  # Verified enums, G-code codec, presets + limits guard, numpy geometry
│   │                                 # & orientation detector, mesh/slice PNG renderers, Pre-Flight, G-code physics
│   ├── controller/                   # Multi-view controller, slash commands, resilient parser
│   ├── assets/                       # Static icon.svg + locales/{ru,uk,en}.json
│   └── ui/                           # template.html, styles.css, markdown.js, app.js
├── tests/                            # Automated unit & integration test suite
└── .github/workflows/
    ├── ci.yml                        # Tests, JS syntax check, bundle freshness & smoke-import
    └── publish-orcacloud.yml         # Verified bundle check + OIDC OrcaCloud release upload
```

### Build & Test Commands

```bash
# Rebuild the single-file plugin bundle from src/orca_ai_assistant/
python scripts/build_singlefile.py

# Verify the generated bundle matches src/ byte-for-byte
python scripts/build_singlefile.py --check
python -m py_compile orca_ai_assistant_any.py

# Run the automated test suite (pytest or stdlib unittest)
pytest
python -m unittest discover -s tests -v

# Syntax-check frontend JavaScript
node --check src/orca_ai_assistant/ui/markdown.js
node --check src/orca_ai_assistant/ui/app.js
```

---

## 🔗 Publishing to OrcaCloud via GitHub
This repository includes [`.github/workflows/publish-orcacloud.yml`](.github/workflows/publish-orcacloud.yml):
1. On [cloud.orcaslicer.com](https://cloud.orcaslicer.com), go to **Plugins → Shared Plugins → Edit plugin**.
2. Under **GitHub publishing**, connect `Belik1982/orca-ai-assistant`.
3. Create a GitHub Release with a semantic version tag (e.g. `v3.0.0`) — GitHub Actions verifies `scripts/build_singlefile.py --check` and automatically publishes `orca_ai_assistant_any.py` to OrcaCloud via OIDC.
