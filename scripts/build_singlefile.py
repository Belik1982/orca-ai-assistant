#!/usr/bin/env python3
"""Deterministic single-file bundler for Orca AI Assistant.

Bundles all Python modules under ``src/orca_ai_assistant/`` and all static text
assets under ``assets/`` and ``ui/`` into a single self-contained
``orca_ai_assistant_any.py`` script with a PEP 723 metadata header suitable for
direct installation in OrcaSlicer 2.5+ and publication to OrcaCloud.

Usage:
    python scripts/build_singlefile.py
    python scripts/build_singlefile.py --check
    python scripts/build_singlefile.py --output path/to/out.py
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

PLUGIN_NAME = "orca-ai-assistant"
PLUGIN_DISPLAY_NAME = "Orca AI Assistant"
PLUGIN_VERSION = "3.3.0"
PLUGIN_AUTHOR = "Anton & Antigravity"
PLUGIN_DESCRIPTION = (
    "[EN] Multilingual (EN/UA/RU) AI co-pilot & built-in MCP server for OrcaSlicer 2.5+: "
    "3D geometry & overhang analysis, pure-NumPy PNG mesh & sliced support previews, orientation detector, "
    "zero-token Pre-Flight scorecard, G-code physics audit, multi-slot AMS, Custom G-code diff & linter, "
    "hardware-safe limits guard, 1-click apply with Undo & Snapshots, Defect/Calibration wizards, 13+ AI providers. "
    "• [UA] Багатомовний ШІ-помічник і локальний MCP-сервер для OrcaSlicer 2.5+: "
    "3D-аналіз геометрії й нависань, PNG-прев'ю мешів і нарізки з підтримками, детектор орієнтації, Pre-Flight перевірки, "
    "фізичний аудит G-code, AMS, diff і лінтер Custom G-code, захист лімітів принтера, Undo та знімки, "
    "майстри дефектів/калібрування, 13+ ШІ-провайдерів. "
    "• [RU] Мультиязычный ИИ-помощник и локальный MCP-сервер для OrcaSlicer 2.5+: "
    "3D-анализ геометрии и нависаний, PNG-превью мешей и нарезки с поддержками, детектор ориентации, Pre-Flight проверки, "
    "физический аудит G-code, AMS, diff и линтер Custom G-code, защита лимитов принтера, Undo и снимки, "
    "мастера дефектов/калибровки, 13+ ИИ-провайдеров."
)

ASSET_EXTENSIONS = {".svg", ".json", ".html", ".css", ".js"}
ASSET_ROOTS = ("assets", "ui")


def _normalize_newlines(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _collect_modules(pkg_dir: Path) -> dict[str, tuple[str, bool]]:
    """Collect all Python modules inside ``src/orca_ai_assistant`` deterministically."""
    modules: dict[str, tuple[str, bool]] = {}
    py_files = sorted(
        p for p in pkg_dir.rglob("*.py")
        if "__pycache__" not in p.parts
    )
    for py_path in py_files:
        rel = py_path.relative_to(pkg_dir)
        parts = list(rel.parts)
        is_package = parts[-1] == "__init__.py"
        if is_package:
            mod_parts = ["orca_ai_assistant", *parts[:-1]]
        else:
            mod_parts = ["orca_ai_assistant", *parts[:-1], rel.stem]
        mod_name = ".".join(mod_parts)
        source = _normalize_newlines(py_path.read_text(encoding="utf-8"))
        modules[mod_name] = (source, is_package)

    return dict(sorted(modules.items(), key=lambda kv: kv[0]))


def _collect_assets(pkg_dir: Path) -> dict[str, str]:
    """Collect all static text assets inside ``assets/`` and ``ui/`` deterministically."""
    assets: dict[str, str] = {}
    for sub in ASSET_ROOTS:
        root = pkg_dir / sub
        if not root.is_dir():
            continue
        files = sorted(
            p for p in root.rglob("*")
            if p.is_file() and p.suffix.lower() in ASSET_EXTENSIONS
        )
        for asset_path in files:
            rel_posix = asset_path.relative_to(pkg_dir).as_posix()
            assets[rel_posix] = _normalize_newlines(asset_path.read_text(encoding="utf-8"))

    return dict(sorted(assets.items(), key=lambda kv: kv[0]))


def _format_string_dict_entries(mapping: dict[str, str]) -> str:
    lines: list[str] = []
    for key, val in mapping.items():
        lines.append(f"    {key!r}: {val!r},")
    return "\n".join(lines)


def _format_module_dict_entries(modules: dict[str, tuple[str, bool]]) -> str:
    lines: list[str] = []
    for mod_name, (source, is_pkg) in modules.items():
        lines.append(f"    {mod_name!r}: ({source!r}, {is_pkg!r}),")
    return "\n".join(lines)


def build_bundle_source(repo_root: Path) -> str:
    """Generate the complete deterministic source for ``orca_ai_assistant_any.py``."""
    pkg_dir = repo_root / "src" / "orca_ai_assistant"
    if not pkg_dir.is_dir():
        raise FileNotFoundError(f"Package directory not found: {pkg_dir}")

    modules = _collect_modules(pkg_dir)
    assets = _collect_assets(pkg_dir)

    if "orca_ai_assistant" not in modules:
        raise FileNotFoundError(f"Missing package entry point: {pkg_dir / '__init__.py'}")

    module_entries = _format_module_dict_entries(modules)
    asset_entries = _format_string_dict_entries(assets)

    header = f'''# /// script
# name = "{PLUGIN_NAME}"
# version = "{PLUGIN_VERSION}"
# requires-python = ">=3.12"
# dependencies = []
#
# [tool.orcaslicer.plugin]
# name = "{PLUGIN_DISPLAY_NAME}"
# description = "{PLUGIN_DESCRIPTION}"
# author = "{PLUGIN_AUTHOR}"
# version = "{PLUGIN_VERSION}"
# ///

"""Auto-generated single-file bundle for Orca AI Assistant v{PLUGIN_VERSION}.

DO NOT EDIT THIS FILE DIRECTLY.
Edit the modular sources under ``src/orca_ai_assistant/`` and rebuild with:
    python scripts/build_singlefile.py
"""

from __future__ import annotations

import importlib.abc
import importlib.machinery
import sys
from pathlib import Path
from typing import Any

_BUNDLED_MODULES: dict[str, tuple[str, bool]] = {{
{module_entries}
}}

_BUNDLED_ASSETS: dict[str, str] = {{
{asset_entries}
}}


class _BundledPackageImporter(importlib.abc.MetaPathFinder, importlib.abc.InspectLoader):
    """In-memory virtual package loader preserving exact module names and stack traces."""

    _BUNDLE_FILE: str = __file__
    _BUNDLE_DIR: Path = Path(__file__).resolve().parent

    def find_spec(
        self,
        fullname: str,
        path: Any = None,
        target: Any = None,
    ) -> importlib.machinery.ModuleSpec | None:
        if fullname == "orca_ai_assistant._bundled_assets":
            pkg = sys.modules.get("orca_ai_assistant")
            if pkg is None or getattr(pkg, "__loader__", None) is self:
                return importlib.machinery.ModuleSpec(fullname, self, is_package=False)
            return None

        entry = _BUNDLED_MODULES.get(fullname)
        if entry is None:
            return None

        _source, is_pkg = entry
        spec = importlib.machinery.ModuleSpec(
            fullname,
            self,
            origin=self.get_filename(fullname),
            is_package=is_pkg,
        )
        if is_pkg:
            spec.submodule_search_locations = [str(self._BUNDLE_DIR / fullname.replace(".", "/"))]
        return spec

    def is_package(self, fullname: str) -> bool:
        if fullname == "orca_ai_assistant._bundled_assets":
            return False
        entry = _BUNDLED_MODULES.get(fullname)
        if entry is None:
            raise ImportError(fullname)
        return entry[1]

    def get_filename(self, fullname: str) -> str:
        rel = fullname.replace(".", "/")
        if fullname != "orca_ai_assistant._bundled_assets":
            entry = _BUNDLED_MODULES.get(fullname)
            if entry is not None and entry[1]:
                return str(self._BUNDLE_DIR / rel / "__init__.py")
        return str(self._BUNDLE_DIR / f"{{rel}}.py")

    def get_source(self, fullname: str) -> str:
        if fullname == "orca_ai_assistant._bundled_assets":
            return ""
        entry = _BUNDLED_MODULES.get(fullname)
        if entry is None:
            raise ImportError(fullname)
        return entry[0]

    def create_module(self, spec: importlib.machinery.ModuleSpec) -> Any:
        return None

    def exec_module(self, module: Any) -> None:
        fullname = module.__name__
        if fullname == "orca_ai_assistant._bundled_assets":
            module.ASSETS = _BUNDLED_ASSETS
            module.BUNDLE_FILE = self._BUNDLE_FILE
            return

        source = self.get_source(fullname)
        filename = self.get_filename(fullname)
        module.__file__ = filename
        code = compile(source, filename, "exec")
        exec(code, module.__dict__)
        if fullname == "orca_ai_assistant":
            module._BUNDLED_ASSETS = _BUNDLED_ASSETS
            module._BUNDLE_FILE = self._BUNDLE_FILE


def _install_bundled_importer() -> _BundledPackageImporter:
    sys.meta_path[:] = [
        f for f in sys.meta_path
        if type(f).__name__ != "_BundledPackageImporter"
    ]
    importer = _BundledPackageImporter()
    sys.meta_path.append(importer)
    return importer


_IMPORTER = _install_bundled_importer()

from orca_ai_assistant import (  # noqa: E402
    OrcaAIAssistantPage,
    OrcaAIAssistantPlugin,
    OrcaAIDockScript,
    OrcaAIGcodeAuditor,
    PLUGIN_ID,
    PLUGIN_VERSION,
    get_controller,
    load_asset,
    load_ui_html,
)

__all__ = [
    "OrcaAIAssistantPage",
    "OrcaAIAssistantPlugin",
    "OrcaAIDockScript",
    "OrcaAIGcodeAuditor",
    "PLUGIN_ID",
    "PLUGIN_VERSION",
    "get_controller",
    "load_asset",
    "load_ui_html",
]
'''
    return _normalize_newlines(header)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build Orca AI Assistant single-file bundle.")
    parser.add_argument(
        "--check",
        action="store_true",
        help="Verify that the existing output file matches the generated bundle byte-for-byte.",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Target output file path (defaults to <repo_root>/orca_ai_assistant_any.py).",
    )
    args = parser.parse_args(argv)

    repo_root = Path(__file__).resolve().parent.parent
    out_path = (args.output or (repo_root / "orca_ai_assistant_any.py")).resolve()

    bundle_source = build_bundle_source(repo_root)

    if args.check:
        if not out_path.is_file():
            print(f"[FAIL] Bundle file does not exist: {out_path}", file=sys.stderr)
            return 1
        existing = _normalize_newlines(out_path.read_text(encoding="utf-8"))
        if existing != bundle_source:
            print(
                f"[FAIL] {out_path.name} is out of date with src/orca_ai_assistant/. "
                "Run `python scripts/build_singlefile.py` to rebuild.",
                file=sys.stderr,
            )
            return 1
        print(f"[OK] {out_path.name} is up to date ({len(bundle_source.encode('utf-8'))} bytes).")
        return 0

    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", encoding="utf-8", newline="\n") as fh:
        fh.write(bundle_source)

    print(
        f"[OK] Built {out_path.name} ({len(bundle_source.encode('utf-8'))} bytes) "
        f"from {repo_root / 'src' / 'orca_ai_assistant'}."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
