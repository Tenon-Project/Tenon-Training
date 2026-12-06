from __future__ import annotations

from pathlib import Path

import yaml


def test_management_command_files_match_manifest_exactly() -> None:
    plugin_root = Path(__file__).resolve().parents[1]
    manifest = yaml.safe_load((plugin_root / "plugin.yaml").read_text(encoding="utf-8"))
    declared = {
        str(item["name"])
        for item in manifest.get("management_commands", ())
    }
    command_root = plugin_root / "backend" / "management" / "commands"
    actual = {
        path.stem
        for path in command_root.glob("*.py")
        if path.stem != "__init__"
    }

    assert actual == declared
