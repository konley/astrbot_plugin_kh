"""Smoke tests verifying plugin structure, config schema, metadata, and imports."""

from __future__ import annotations

import json
from pathlib import Path

import yaml

PLUGIN_DIR = Path(__file__).resolve().parents[1]


def test_metadata_and_schema_valid() -> None:
    meta = yaml.safe_load((PLUGIN_DIR / "metadata.yaml").read_text(encoding="utf-8"))
    for key in ("name", "desc", "version", "author", "repo", "astrbot_version", "support_platforms"):
        assert meta.get(key), f"missing metadata key: {key}"
    assert meta["name"] == "astrbot_plugin_kh"
    assert meta["support_platforms"] == ["aiocqhttp"]

    schema = json.loads((PLUGIN_DIR / "_conf_schema.json").read_text(encoding="utf-8"))
    assert isinstance(schema, dict)
    allowed_types = {
        "int", "float", "bool", "string", "text", "list", "file", "dict", "object", "template_list"
    }
    for k, v in schema.items():
        assert isinstance(v, dict), f"schema item {k} must be dict"
        assert v["type"] in allowed_types, f"unsupported type for {k}: {v['type']}"
        assert "choices" not in v, f"use options instead of choices in {k}"
    assert schema["command_prefix"]["default"] == "/"
    assert schema["group_blacklist"]["default"] == []
    assert schema["message_stats_retain_text"]["default"] is False
    assert schema["poke_enabled"]["default"] is False


def test_required_assets_and_licenses_present() -> None:
    for rel in (
        "LICENSE",
        "logo.png",
        "README.md",
        "requirements.txt",
        "pages/dashboard/index.html",
        "pages/dashboard/style.css",
        "pages/dashboard/script.js",
        "resources/fonts/NotoColorEmoji.LICENSE",
        "resources/fonts/NotoSansCJK.LICENSE",
        "resources/fonts/Roboto.LICENSE",
    ):
        assert (PLUGIN_DIR / rel).is_file(), f"missing asset: {rel}"
    assert not (PLUGIN_DIR / "resources/louvre").exists()
    readme = (PLUGIN_DIR / "README.md").read_text(encoding="utf-8")
    assert "yhArcadia/kh-plugin" in readme
    assert "渔火Arcadia" in readme


def test_no_utf8_bom_on_code_files() -> None:
    for ext in ("*.py", "*.json", "*.yaml", "*.yml"):
        for path in PLUGIN_DIR.rglob(ext):
            raw = path.read_bytes()
            assert not raw.startswith(b"\xef\xbb\xbf"), f"BOM found in {path}"
