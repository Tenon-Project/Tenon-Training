#!/usr/bin/env python3
"""构建 code-server 扩展的 .vsix 打包文件（确定性 zip）。"""

from __future__ import annotations

import json
import sys
import zipfile
from pathlib import Path
from xml.sax.saxutils import escape


def _entry(name: str, content: bytes) -> tuple[zipfile.ZipInfo, bytes]:
    """构造可复现的 zip 条目（固定时间戳与权限位）。"""
    info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
    info.compress_type = zipfile.ZIP_DEFLATED
    info.external_attr = 0o100644 << 16
    info.create_system = 3
    return info, content


def build(extension_root: Path, output: Path) -> None:
    """校验扩展身份并打包 package.json、运行时与资源为 .vsix。"""
    root = extension_root.resolve(strict=True)
    package_path = root / "package.json"
    runtime_path = root / "dist/extension.js"
    package_raw = package_path.read_bytes()
    runtime_raw = runtime_path.read_bytes()
    package = json.loads(package_raw.decode("utf-8"))
    identity = {
        "id": str(package["name"]),
        "version": str(package["version"]),
        "publisher": str(package["publisher"]),
        "display": str(package["displayName"]),
        "description": str(package["description"]),
        "engine": str(package["engines"]["vscode"]),
    }
    if any(not value or len(value) > 512 for value in identity.values()):
        raise ValueError("extension package identity is invalid")
    manifest = f'''<?xml version="1.0" encoding="utf-8"?>
<PackageManifest Version="2.0.0" xmlns="http://schemas.microsoft.com/developer/vsx-schema/2011">
  <Metadata>
    <Identity Language="en-US" Id="{escape(identity['id'])}" Version="{escape(identity['version'])}" Publisher="{escape(identity['publisher'])}" />
    <DisplayName>{escape(identity['display'])}</DisplayName>
    <Description xml:space="preserve">{escape(identity['description'])}</Description>
    <Tags>workspace,code-server,training</Tags>
    <Categories>Other</Categories>
    <Properties>
      <Property Id="Microsoft.VisualStudio.Code.Engine" Value="{escape(identity['engine'])}" />
    </Properties>
  </Metadata>
  <Installation><InstallationTarget Id="Microsoft.VisualStudio.Code" /></Installation>
  <Dependencies />
  <Assets>
    <Asset Type="Microsoft.VisualStudio.Code.Manifest" Path="extension/package.json" Addressable="true" />
  </Assets>
</PackageManifest>
'''.encode("utf-8")
    content_types = b'''<?xml version="1.0" encoding="utf-8"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
  <Default Extension="json" ContentType="application/json" />
  <Default Extension="js" ContentType="application/javascript" />
  <Default Extension="css" ContentType="text/css" />
  <Default Extension="txt" ContentType="text/plain" />
  <Default Extension="svg" ContentType="image/svg+xml" />
  <Default Extension="vsixmanifest" ContentType="text/xml" />
</Types>
'''
    output.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(output, "w") as archive:
        for name, content in (
            ("[Content_Types].xml", content_types),
            ("extension.vsixmanifest", manifest),
            ("extension/package.json", package_raw),
            ("extension/dist/extension.js", runtime_raw),
            *(
                (f"extension/{entry}", (root / entry).read_bytes())
                for entry in (
                    "dist/trainingConsole.js", "dist/trainingSubmissionAttempt.js", "dist/trainingSse.js", "media/training-console.js",
                    "media/training-console.css", "media/workspace-control.svg",
                    "media/training-log-terminal.js", "media/training-log-terminal.css",
                    "media/vendor/xterm-5.5.0.js", "media/vendor/xterm-5.5.0.css", "media/vendor/xterm-5.5.0.LICENSE.txt",
                    "media/vendor/xterm-addon-fit-0.10.0.js", "media/vendor/xterm-addon-fit-0.10.0.LICENSE.txt", "media/vendor/manifest.json",
                    "package.nls.json", "package.nls.zh-cn.json", "package.nls.zh-hans.json",
                    "l10n/bundle.l10n.json", "l10n/bundle.l10n.zh-cn.json", "l10n/bundle.l10n.zh-hans.json",
                )
            ),
        ):
            info, raw = _entry(name, content)
            archive.writestr(info, raw)


def main(argv: list[str]) -> int:
    """CLI 入口：校验参数并执行打包。"""
    if len(argv) != 3:
        raise SystemExit("usage: build_vsix.py EXTENSION_ROOT OUTPUT.vsix")
    build(Path(argv[1]), Path(argv[2]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
