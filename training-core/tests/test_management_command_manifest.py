"""管理命令与插件清单声明的一致性校验测试。"""
from __future__ import annotations

from pathlib import Path

import yaml


def test_management_command_files_match_manifest_exactly() -> None:
    """管理命令目录下实际存在的命令文件与 plugin.yaml 声明的管理命令完全对应。"""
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
