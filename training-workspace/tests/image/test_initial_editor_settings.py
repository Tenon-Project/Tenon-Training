"""The runtime must establish first-use defaults before VS Code restores editors."""
from pathlib import Path
import json
import os
import stat
import subprocess
import sys

from src.tests.plugin_modules import REPOSITORY_ROOT

ENTRYPOINT = REPOSITORY_ROOT / "src/plugins/training/training-workspace/deploy/code-server/entrypoint.sh"


def _seed(profile: Path, preview: bool = False) -> None:
    source = ENTRYPOINT.read_text(encoding="utf-8")
    start = source.index("<<'PY_INITIAL_EDITOR'\n") + len("<<'PY_INITIAL_EDITOR'\n")
    end = source.index("\nPY_INITIAL_EDITOR\n", start)
    env = {"PATH": os.environ["PATH"], "SM_WORKSPACE_ENV_PREVIEW": "1" if preview else "0"}
    subprocess.run([sys.executable, "-I", "-", str(profile)], input=source[start:end],
                   text=True, check=True, env=env, capture_output=True)


def test_fresh_profile_defaults_to_no_builtin_welcome_before_workbench_starts(tmp_path):
    profile = tmp_path / "profile"; profile.mkdir()
    _seed(profile)
    settings = profile / "User" / "settings.json"
    assert json.loads(settings.read_text()) == {"workbench.startupEditor": "none"}
    assert stat.S_IMODE(settings.stat().st_mode) == 0o600
    assert ENTRYPOINT.read_text().index("<<'PY_INITIAL_EDITOR'") < ENTRYPOINT.read_text().index('exec code-server')


def test_existing_profile_preserves_explicit_jsonc_preference_byte_for_byte(tmp_path):
    profile = tmp_path / "profile"; (profile / "User").mkdir(parents=True)
    settings = profile / "User" / "settings.json"
    original = b'{\n // my preference\n "workbench.startupEditor": "welcomePage"\n}\n'
    settings.write_bytes(original)
    _seed(profile)
    assert settings.read_bytes() == original


def test_restored_workspace_state_without_user_settings_is_not_overridden(tmp_path):
    profile = tmp_path / "profile"
    (profile / "User" / "workspaceStorage" / "existing").mkdir(parents=True)
    _seed(profile)
    assert not (profile / "User" / "settings.json").exists()


def test_preview_does_not_create_a_personal_startup_preference(tmp_path):
    profile = tmp_path / "profile"; profile.mkdir()
    _seed(profile, preview=True)
    assert not (profile / "User" / "settings.json").exists()


def test_symlink_user_directory_is_not_followed(tmp_path):
    profile = tmp_path / "profile"; profile.mkdir()
    outside = tmp_path / "outside"; outside.mkdir()
    (profile / "User").symlink_to(outside, target_is_directory=True)
    _seed(profile)
    assert list(outside.iterdir()) == []
