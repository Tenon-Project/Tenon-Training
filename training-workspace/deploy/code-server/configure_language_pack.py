#!/usr/bin/env python3
"""注册内置的简体中文语言包与不可变的工作区控制扩展翻译。

工作区控制扩展有意放在 VS Code 的内置扩展目录中，使工作区用户无法替换其生命
周期 IPC 实现。VS Code 通过 ``languagepacks.json`` 解析内置扩展的翻译，而不是
该扩展自身的 ``l10n`` 目录。语言包被复制到每个工作区的卷中，因此不会触发它常
规的安装后钩子；必须在扩展宿主启动前创建等价的注册表。
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
from pathlib import Path


_LANGUAGE_ID = "zh-cn"
_LANGUAGE_PACK_ID = "ms-ceintl.vscode-language-pack-zh-hans"
_CONTROL_EXTENSION_ID = "tenon.tenon-workspace-control"


class LanguagePackError(RuntimeError):
    """语言包注册过程中的前置条件不满足时抛出。"""

    pass


def _read_object(path: Path, description: str) -> dict[str, object]:
    """读取一个必须是 JSON 对象的文件。

    Args:
        path: 文件路径。
        description: 用于错误信息定位的来源描述。

    Returns:
        解析出的对象字典。

    Raises:
        LanguagePackError: 文件不可读、内容不是合法 JSON 或顶层不是对象时抛出。
    """
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise LanguagePackError(f"{description} is invalid") from error
    if not isinstance(value, dict):
        raise LanguagePackError(f"{description} is invalid")
    return value


def _atomic_json(path: Path, value: object) -> None:
    """以同目录临时文件加替换的方式原子写出 JSON 文档。

    Args:
        path: 目标文件路径。
        value: 待写出的文档内容。
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(prefix=".languagepacks.", dir=path.parent)
    try:
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(value, handle, ensure_ascii=False, separators=(",", ":"))
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary_name, path)
    finally:
        try:
            os.unlink(temporary_name)
        except FileNotFoundError:
            pass


def configure(*, user_data_dir: Path, language_pack_dir: Path, control_extension_dir: Path) -> None:
    """校验语言包与控制扩展翻译，并写出 languagepacks.json 注册表。

    先从语言包清单中取出简体中文的翻译映射，再为工作区控制扩展生成一份按内容
    寻址的不可变翻译文件并登记进去；注册表条目的哈希同时纳入注入的翻译内容，
    使 VS Code 缓存随翻译变化而失效。

    Args:
        user_data_dir: 用户数据目录，注册表写在其下的 languagepacks.json。
        language_pack_dir: 简体中文语言包目录，须是绝对路径。
        control_extension_dir: 工作区控制扩展目录，须是绝对路径。

    Raises:
        LanguagePackError: 路径不是绝对路径、清单或翻译文件缺失或非法、翻译
            条目越出语言包目录，或缺少 VS Code 核心翻译时抛出。
    """
    if not language_pack_dir.is_absolute() or not control_extension_dir.is_absolute():
        raise LanguagePackError("language pack paths must be absolute")
    manifest = _read_object(language_pack_dir / "package.json", "language pack manifest")
    version = manifest.get("version")
    contributes = manifest.get("contributes")
    if not isinstance(version, str) or not version or not isinstance(contributes, dict):
        raise LanguagePackError("language pack manifest is invalid")
    localizations = contributes.get("localizations")
    if not isinstance(localizations, list):
        raise LanguagePackError("language pack manifest is invalid")
    localization = next(
        (item for item in localizations if isinstance(item, dict) and item.get("languageId") == _LANGUAGE_ID),
        None,
    )
    if not isinstance(localization, dict) or not isinstance(localization.get("translations"), list):
        raise LanguagePackError("Chinese language pack localization is missing")

    translations: dict[str, str] = {}
    for entry in localization["translations"]:
        if not isinstance(entry, dict):
            raise LanguagePackError("language pack translation is invalid")
        extension_id, relative_path = entry.get("id"), entry.get("path")
        if not isinstance(extension_id, str) or not isinstance(relative_path, str):
            raise LanguagePackError("language pack translation is invalid")
        candidate = (language_pack_dir / relative_path).resolve()
        if language_pack_dir not in candidate.parents or not candidate.is_file():
            raise LanguagePackError("language pack translation is unavailable")
        translations[extension_id] = str(candidate)
    if "vscode" not in translations:
        raise LanguagePackError("Chinese core translation is unavailable")

    bundle = _read_object(control_extension_dir / "l10n" / "bundle.l10n.zh-cn.json", "workspace control translation")
    if not bundle or not all(isinstance(key, str) and isinstance(value, str) for key, value in bundle.items()):
        raise LanguagePackError("workspace control translation is invalid")
    package = _read_object(control_extension_dir / "package.nls.zh-cn.json", "workspace control manifest translation")
    default_package = _read_object(control_extension_dir / "package.nls.json", "workspace control default manifest translation")
    if (not package or package.keys() != default_package.keys()
            or not all(isinstance(key, str) and isinstance(value, str) and value for key, value in package.items())):
        raise LanguagePackError("workspace control manifest translation is invalid")
    payload = {"contents": {"package": package, "bundle": bundle}}
    # VS Code 校验内置扩展缓存时比对的是翻译映射，而不是翻译文件的实际内容。
    # 用内容寻址的 Tenon 专属路径，即可在不清理用户数据的前提下让缓存中标题
    # 过期失效。
    content_hash = hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
    custom_translation = language_pack_dir / "translations" / "extensions" / f"{_CONTROL_EXTENSION_ID}.{content_hash}.i18n.json"
    _atomic_json(custom_translation, payload)
    translations[_CONTROL_EXTENSION_ID] = str(custom_translation)

    languagepacks_path = user_data_dir / "languagepacks.json"
    existing: dict[str, object] = {}
    if languagepacks_path.exists():
        try:
            existing = _read_object(languagepacks_path, "language pack registry")
        except LanguagePackError:
            existing = {}
    digest = hashlib.md5(usedforsecurity=False)
    digest.update(_LANGUAGE_PACK_ID.encode("utf-8"))
    digest.update(version.encode("utf-8"))
    # NLS 配置还会把翻译映射缓存到 clp/<hash>/tcf.json。仅靠包版本号无法反映
    # 我们注入的不可变翻译，因此把翻译内容哈希一并纳入注册表哈希。
    digest.update(b"\0tenon-control-translation\0")
    digest.update(content_hash.encode("ascii"))
    existing[_LANGUAGE_ID] = {
        "hash": digest.hexdigest(),
        "extensions": [{"extensionIdentifier": {"id": _LANGUAGE_PACK_ID}, "version": version}],
        "translations": translations,
        "label": localization.get("localizedLanguageName") or localization.get("languageName") or "简体中文",
    }
    _atomic_json(languagepacks_path, existing)


def main() -> None:
    """命令行入口：按三个目录参数执行语言包注册。

    Raises:
        SystemExit: 参数个数不符，或注册前置条件不满足时退出。
    """
    if len(sys.argv) != 4:
        raise SystemExit("usage: configure_language_pack.py USER_DATA_DIR LANGUAGE_PACK_DIR CONTROL_EXTENSION_DIR")
    try:
        configure(
            user_data_dir=Path(sys.argv[1]),
            language_pack_dir=Path(sys.argv[2]),
            control_extension_dir=Path(sys.argv[3]),
        )
    except LanguagePackError as error:
        raise SystemExit(str(error)) from error


if __name__ == "__main__":
    main()
