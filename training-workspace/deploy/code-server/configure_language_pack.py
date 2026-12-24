#!/usr/bin/env python3
"""Register the bundled Chinese pack and the immutable control extension.

The workspace-control extension intentionally lives in VS Code's built-in
extension directory so a workspace user cannot replace its lifecycle IPC
implementation. VS Code resolves built-in-extension translations through
``languagepacks.json`` instead of that extension's own ``l10n`` directory.
The language pack is copied into the per-workspace volume, so its normal
post-install hook is not invoked; create the equivalent registry before the
extension host starts.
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
    pass


def _read_object(path: Path, description: str) -> dict[str, object]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise LanguagePackError(f"{description} is invalid") from error
    if not isinstance(value, dict):
        raise LanguagePackError(f"{description} is invalid")
    return value


def _atomic_json(path: Path, value: object) -> None:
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
    # VS Code validates the built-in extension cache against the translations
    # mapping, not the translated file contents. A content-addressed Tenon-only
    # path invalidates stale cached manifest titles without clearing user data.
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
    # NLS configuration also caches the translation map in clp/<hash>/tcf.json.
    # A package version alone does not reflect our injected immutable translation.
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
