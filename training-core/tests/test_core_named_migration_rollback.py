import runpy
from pathlib import Path

import pytest

from src.tests.plugin.migration_contract import assert_named_migration_rollback


@pytest.mark.django_db(transaction=True)
def test_core_fields_keep_database_defaults_for_previous_image(tmp_path):
    root = Path(__file__).resolve().parents[1]
    models = runpy.run_path(str(root / "backend" / "model_definitions.py"))["DATABASE_MODELS"]
    fields = {
        "DatasetImportJob": ("dataset_name", "version_label", "result_status", "dismissed", "card_cancelled"),
        "DatasetExternalImportLease": ("bootstrap_main",),
    }
    assert_named_migration_rollback(root, models, fields, 76, tmp_path)
