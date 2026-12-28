"""校验 Workspace 可观测性门禁脚本的契约检查与发布就绪判定。

按文件路径动态加载 ``scripts/check_observability.py``，确认其对当前仓库返回
零违规、契约报告标记通过，但因缺少目标池冷启动/热恢复分位与 Git 镜像缓存
命中样本而判定尚不具备 R48 发布条件。
"""

from __future__ import annotations
from src.tests.plugin_modules import REPOSITORY_ROOT, plugin_paths_for

import importlib.util
from pathlib import Path


def test_workspace_runtime_instrumentation_contract_has_real_production_callers():
    """验证可观测性门禁对当前仓库无违规，且缺发布证据时明确判定未就绪。"""
    module_path = (
        plugin_paths_for(__file__).root
        / "scripts"
        / "check_observability.py"
    )
    spec = importlib.util.spec_from_file_location(
        "training_workspace_observability_gate",
        module_path,
    )
    if spec is None or spec.loader is None:
        raise RuntimeError("could not load Workspace observability gate")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    repository_root = REPOSITORY_ROOT

    assert module.check(repository_root) == []
    report = module.contract_report(repository_root)
    assert report["contract_ok"] is True
    assert report["r48_release_ready"] is False
    assert report["missing_release_evidence"] == [
        "target_pool_cold_start_p50_p95",
        "target_pool_hot_restore_p50_p95",
        "git_mirror_cache_hit_samples",
    ]
