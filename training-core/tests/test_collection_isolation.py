"""训练核心测试夹具不得污染主仓测试包的导入路径。"""

from __future__ import annotations
from src.tests.plugin_modules import REPOSITORY_ROOT

import os
from pathlib import Path
import subprocess
import sys




def test_plugin_test_paths_do_not_shadow_root_test_package() -> None:
    """验证插件测试路径不会遮蔽主仓测试包，同名测试模块可并行收集。"""
    environment = os.environ.copy()
    environment.update({
        "DEBUG": "True",
        "SKIP_READY_DB_ACCESS": "1",
        "DJANGO_SETTINGS_MODULE": "Tenon.settings",
    })
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "--collect-only",
            "-q",
            "src/tests/unit/scripts/test_check_architecture.py",
            # 合并后 core 主测试与调度器子包各有一个同名测试模块；两者与主仓
            # 测试包同时收集时不得互相遮蔽。
            "src/plugins/training/training-core/tests/scheduler/test_v3_dynamic_attribute_boundary.py",
            "src/plugins/training/training-core/tests/test_v3_dynamic_attribute_boundary.py",
        ],
        cwd=REPOSITORY_ROOT,
        env=environment,
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert result.returncode == 0, result.stderr
