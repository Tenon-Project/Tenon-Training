#!/usr/bin/env python3
"""在镜像构建期生成 VS Code Web 的简体中文 NLS 消息模块。"""
from __future__ import annotations

import json
from pathlib import Path
import sys


def _key_name(value: object) -> str:
    """从 NLS 元数据键项中取出键名。

    Args:
        value: 键名字符串，或含 key 字段的映射。

    Returns:
        解析出的键名。

    Raises:
        SystemExit: 值既不是字符串也不含字符串 key 字段时退出。
    """
    if isinstance(value, str):
        return value
    if isinstance(value, dict) and isinstance(value.get("key"), str):
        return value["key"]
    raise SystemExit("VS Code NLS metadata key is invalid")


def main() -> None:
    """按模块顺序把翻译回填为消息数组，写出浏览器可直接加载的 NLS 模块。

    命令行需给出元数据、翻译与输出三个路径。缺失的译文回退到英文默认文案；
    回填后的消息总数不足一万条时视为源文件不完整并退出。

    Raises:
        SystemExit: 参数个数不符、源文件不可读或结构非法、消息总量不足时退出。
    """
    if len(sys.argv) != 4:
        raise SystemExit("usage: build_zh_hans_nls.py METADATA TRANSLATIONS OUTPUT")
    metadata_path, translations_path, output_path = map(Path, sys.argv[1:])
    try:
        metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
        translations = json.loads(translations_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise SystemExit("VS Code NLS source is invalid") from error
    keys = metadata.get("keys") if isinstance(metadata, dict) else None
    messages = metadata.get("messages") if isinstance(metadata, dict) else None
    contents = translations.get("contents") if isinstance(translations, dict) else None
    if not isinstance(keys, dict) or not isinstance(messages, dict) or not isinstance(contents, dict):
        raise SystemExit("VS Code NLS source shape is invalid")

    resolved: list[str] = []
    for module, defaults in messages.items():
        module_keys = keys.get(module)
        localized = contents.get(module, {})
        if (
            not isinstance(module, str)
            or not isinstance(defaults, list)
            or not isinstance(module_keys, list)
            or len(module_keys) != len(defaults)
            or not isinstance(localized, dict)
        ):
            raise SystemExit("VS Code NLS module shape is invalid")
        for key, fallback in zip(module_keys, defaults, strict=True):
            if not isinstance(fallback, str):
                raise SystemExit("VS Code NLS fallback is invalid")
            value = localized.get(_key_name(key), fallback)
            if not isinstance(value, str):
                raise SystemExit("VS Code localized message is invalid")
            resolved.append(value)
    if len(resolved) < 10_000:
        raise SystemExit("VS Code NLS message set is unexpectedly incomplete")

    payload = json.dumps(resolved, ensure_ascii=False, separators=(",", ":"))
    output_path.write_text(
        'globalThis._VSCODE_NLS_LANGUAGE="zh-cn";'
        f"globalThis._VSCODE_NLS_MESSAGES={payload};\n",
        encoding="utf-8",
    )


if __name__ == "__main__":
    main()
