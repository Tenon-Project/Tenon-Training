from __future__ import annotations
from src.tests.plugin_modules import plugin_paths_for

import hashlib
import subprocess
import sys
import zipfile
from pathlib import Path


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
            "extension/dist/trainingSubmissionAttempt.js",
            "extension/media/training-console.js", "extension/media/training-console.css",
            "extension/media/workspace-control.svg",
            "extension/package.nls.json", "extension/package.nls.zh-cn.json", "extension/package.nls.zh-hans.json",
            "extension/l10n/bundle.l10n.json", "extension/l10n/bundle.l10n.zh-cn.json", "extension/l10n/bundle.l10n.zh-hans.json",
        }
        assert all("node_modules" not in name and "src/" not in name for name in archive.namelist())
