"""CVAT 具名迁移的回滚契约测试。"""

from pathlib import Path

import pytest
import yaml

from src.tests.plugin.migration_contract import assert_named_migration_rollback


@pytest.mark.django_db(transaction=True)
def test_cvat_fields_keep_database_defaults_for_previous_image(tmp_path):
    """验证新增字段保留数据库默认值，可回滚到旧镜像。"""
    root = Path(__file__).resolve().parents[1]
    models = yaml.safe_load((root / "plugin.yaml").read_text())["database_models"]
    fields = {"CvatImportRun": ("dismissed", "card_cancelled", "bootstrap_main")}
    assert_named_migration_rollback(root, models, fields, 11, tmp_path)
