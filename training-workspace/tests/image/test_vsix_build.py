from __future__ import annotations
from src.tests.plugin_modules import plugin_paths_for

import hashlib
import json
import subprocess
import sys
import zipfile
from pathlib import Path
from xml.etree import ElementTree


EXTENSION = plugin_paths_for(__file__).root / "extension"


def test_vsix_builder_is_deterministic_and_contains_only_runtime_files(tmp_path):
    first = tmp_path / "first.vsix"
    second = tmp_path / "second.vsix"
    command = [sys.executable, str(EXTENSION / "build_vsix.py"), str(EXTENSION)]

    subprocess.run([*command, str(first)], check=True)
    subprocess.run([*command, str(second)], check=True)

    assert hashlib.sha256(first.read_bytes()).digest() == hashlib.sha256(second.read_bytes()).digest()
    with zipfile.ZipFile(first) as archive:
        assert set(archive.namelist()) == {
            "[Content_Types].xml",
            "extension.vsixmanifest",
            "extension/package.json",
            "extension/dist/extension.js", "extension/dist/trainingConsole.js",
            "extension/dist/trainingSubmissionAttempt.js", "extension/dist/trainingSse.js",
            "extension/media/training-console.js", "extension/media/training-console.css",
            "extension/media/workspace-control.svg",
            "extension/media/training-log-terminal.js", "extension/media/training-log-terminal.css",
            "extension/media/vendor/xterm-5.5.0.js", "extension/media/vendor/xterm-5.5.0.css",
            "extension/media/vendor/xterm-5.5.0.LICENSE.txt", "extension/media/vendor/xterm-addon-fit-0.10.0.js",
            "extension/media/vendor/xterm-addon-fit-0.10.0.LICENSE.txt", "extension/media/vendor/manifest.json",
            "extension/package.nls.json", "extension/package.nls.zh-cn.json", "extension/package.nls.zh-hans.json",
            "extension/l10n/bundle.l10n.json", "extension/l10n/bundle.l10n.zh-cn.json", "extension/l10n/bundle.l10n.zh-hans.json",
        }
        assert all("node_modules" not in name and "src/" not in name for name in archive.namelist())
        package = json.loads(archive.read("extension/package.json"))
        version = package["version"]
        lock = json.loads((EXTENSION / "package-lock.json").read_text())
        assert lock["version"] == lock["packages"][""]["version"] == version
        identity = ElementTree.fromstring(archive.read("extension.vsixmanifest")).find(
            ".//{http://schemas.microsoft.com/developer/vsx-schema/2011}Identity"
        )
        assert identity is not None and identity.attrib["Version"] == version
        assert f"const EXTENSION_VERSION = '{version}';" in archive.read("extension/dist/extension.js").decode()
        dockerfile = (EXTENSION.parent / "deploy/code-server/Dockerfile").read_text()
        assert f"tenon-workspace-control-{version}.vsix" in dockerfile
        for name in archive.namelist():
            if name.startswith("extension/"):
                assert archive.read(name) == (EXTENSION / name.removeprefix("extension/")).read_bytes()

        vendor = json.loads(archive.read("extension/media/vendor/manifest.json"))
        assert {(p["package"], p["version"]) for p in vendor} == {("@xterm/xterm", "5.5.0"), ("@xterm/addon-fit", "0.10.0")}
        for package in vendor:
            for name, digest in package["sha256"].items():
                assert hashlib.sha256(archive.read("extension/media/vendor/" + name)).hexdigest() == digest
