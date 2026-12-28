from pathlib import Path
import os
import subprocess

from src.tests.plugin_modules import REPOSITORY_ROOT


DEPLOY = REPOSITORY_ROOT / "src/plugins/training/training-workspace/deploy/code-server"


def test_terminal_locale_is_utf8_in_pinned_runtime_and_legacy_entrypoint():
    dockerfile = (DEPLOY / "Dockerfile").read_text(encoding="utf-8")
    entrypoint = (DEPLOY / "entrypoint.sh").read_text(encoding="utf-8")

    assert "ENV LANG=C.UTF-8" in dockerfile
    assert "locale.setlocale(locale.LC_CTYPE, 'C.UTF-8')" in dockerfile
    assert "locale.nl_langinfo(locale.CODESET) == 'UTF-8'" in dockerfile
    # Both preview and normal execution must inherit the fallback, including
    # environment images that install this hook over an older curated base.
    setup = entrypoint.split("workspace_dir=", 1)[0]
    assert 'export LANG="${LANG:-C.UTF-8}"' in setup
    assert "LC_ALL=" not in setup

    for configured, expected in ((None, "C.UTF-8"), ("", "C.UTF-8"), ("fr_FR.UTF-8", "fr_FR.UTF-8")):
        env = os.environ.copy()
        if configured is None:
            env.pop("LANG", None)
        else:
            env["LANG"] = configured
        result = subprocess.run(
            ["sh", "-c", setup + "printf '%s' \"$LANG\""],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        assert result.stdout == expected
