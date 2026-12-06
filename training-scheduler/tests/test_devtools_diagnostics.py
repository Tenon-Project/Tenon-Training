"""调度插件开发诊断输出的领域契约测试。"""
from __future__ import annotations

import pytest

from src.apps.plugin.services import devtools_service


@pytest.mark.django_db(transaction=True)
def test_diagnostics_exposes_declared_model_foreign_keys() -> None:
    """开发诊断必须展示调度模型声明的外键关系。"""
    from src.apps.plugin.models import Plugin

    Plugin.objects.create(
        name="training-scheduler-scan",
        version="1.0.0",
        manifest={},
        directory_name="training-scheduler",
    )

    diagnostics = devtools_service.plugin_diagnostics("training-scheduler-scan")
    allocation = next(
        item
        for item in diagnostics["registry"]["database_models"]
        if item["name"] == "GpuAllocation"
    )

    assert any(
        relation["field"] == "gpu_device" and relation["to"] == "GpuDevice"
        for relation in allocation["foreign_keys"]
    )
