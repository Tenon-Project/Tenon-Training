"""调度器子包开发诊断输出的领域契约测试（原 training-scheduler，2026-12 并入 training-core）。"""
from __future__ import annotations

import pytest

from src.apps.plugin.services import devtools_service


@pytest.mark.django_db(transaction=True)
def test_diagnostics_exposes_declared_model_foreign_keys() -> None:
    """开发诊断必须展示调度模型声明的外键关系。"""
    from src.apps.plugin.models import Plugin

    Plugin.objects.create(
        name="training-core-scan",
        version="1.0.0",
        manifest={},
        directory_name="training-core",
    )

    diagnostics = devtools_service.plugin_diagnostics("training-core-scan")
    allocation = next(
        item
        for item in diagnostics["registry"]["database_models"]
        if item["name"] == "GpuAllocation"
    )

    assert any(
        relation["field"] == "gpu_device" and relation["to"] == "GpuDevice"
        for relation in allocation["foreign_keys"]
    )
