"""上传进度查询的读取字段与访问边界。"""
from types import SimpleNamespace

import pytest

from backend.dtos import ActorContext
from backend.exceptions import IDORError
from backend.services import dataset_upload_operations as operations


pytestmark = pytest.mark.unit


@pytest.fixture
def progress(monkeypatch):
    """记录 SDK 实际请求的字段，只按投影交付数据。"""
    files = [{"path": f"images/{i}.png", "sha256": f"{i:064x}", "size_bytes": 512,
              "content_type": "image/png"} for i in range(12_005)]
    fields = {"id": "op", "project_id": "p", "dataset_id": "d", "actor_user_id": 1,
              "phase": "prepare", "state": "running", "processed_files": 1024,
              "total_files": 12_005, "request_json": {"files": files},
              "result_json": files[:1024], "error_message": "", "row_version": 1}
    calls = []

    def get(*, key, select):
        calls.append(tuple(select))
        return SimpleNamespace(key=SimpleNamespace(id="op"), fields={name: fields.get(name) for name in select})

    monkeypatch.setattr(operations.ds, "_require_upload_dataset", lambda *_, **__: None)
    monkeypatch.setattr(operations, "_repo", lambda *_: SimpleNamespace(get=get))
    return fields, calls


def read():
    return operations.read(ActorContext(user_id=1), project_id="p", dataset_id="d", operation_id="op")


def test_running_progress_selects_neither_manifest_nor_result(progress):
    fields, calls = progress
    assert read() == {"operation_id": "op", "state": "running", "processed_files": 1024,
                      "total_files": 12005, "result": None, "error_message": ""}
    assert len(calls) == 1
    assert "request_json" not in calls[0] and "result_json" not in calls[0]
    assert "total_files" in calls[0]


@pytest.mark.parametrize("field,value", [("project_id", "other"), ("dataset_id", "other"),
                                         ("actor_user_id", 2), ("phase", "pack_index")])
def test_denial_does_not_read_manifest_or_terminal_ticket(progress, field, value):
    fields, calls = progress
    fields.update({"state": "completed", field: value})
    with pytest.raises(IDORError):
        read()
    assert len(calls) == 1 and "request_json" not in calls[0] and "result_json" not in calls[0]


def test_legacy_progress_reads_request_only_and_terminal_ticket_retained(progress):
    fields, calls = progress
    fields["total_files"] = None
    assert read()["total_files"] == 12_005
    assert "request_json" in calls[-1] and "result_json" not in calls[-1]
    fields["state"] = "completed"
    ticket = {"transport": "packed-v1", "files": fields["request_json"]["files"]}
    fields["result_json"] = ticket
    assert read()["result"] == ticket
    assert read()["total_files"] == 12_005


def test_old_row_completed_between_status_and_manifest_queries(progress):
    """兼容读取旧行期间恰好完成时，最终完整结果不可丢失。"""
    fields, calls = progress
    fields["total_files"] = None
    repository = operations._repo()
    original_get = repository.get

    def get(*, key, select):
        if "request_json" in select:
            fields["state"] = "completed"
            fields["result_json"] = {"manifest_object_key": "manifest.json"}
        return original_get(key=key, select=select)

    repository.get = get
    # _repo fixture returns a fresh wrapper per call, retain this one for the interleaving.
    from unittest.mock import patch
    with patch.object(operations, "_repo", return_value=repository):
        result = read()
    assert result["state"] == "completed" and result["result"] == {"manifest_object_key": "manifest.json"}
    assert result["total_files"] == 12005 and len(calls) == 3


def test_total_files_migration_is_additive_and_matches_declarations(tmp_path):
    """旧行保留 NULL；生成器只添加字段，不更改已有模型或字段。"""
    import ast
    import copy
    import shutil
    from pathlib import Path
    from src.apps.plugin.core.database import normalize_database_models
    from src.apps.plugin.core.migrations import build_model_migration_operations, generate_plugin_model_migration
    from backend.model_definitions import DATABASE_MODELS
    from backend.scheduler.model_definitions import SCHEDULER_DATABASE_MODELS

    directory = Path(__file__).resolve().parents[1] / "backend" / "plugin_migrations"
    before = next(directory.glob("0084_auto_*.py"))
    after = next(directory.glob("0085_auto_*.py"))

    def assignments(path):
        return {item.targets[0].id: ast.literal_eval(item.value) for item in ast.parse(path.read_text()).body
                if isinstance(item, ast.Assign) and isinstance(item.targets[0], ast.Name)}

    previous = assignments(before)["PLUGIN_MODEL_STATE"]
    migration = assignments(after)
    expected = copy.deepcopy(previous)
    model = next(item for item in expected if item["name"] == "DatasetUploadOperation")
    model["fields"]["total_files"] = {"type": "int", "null": True}
    model["access"]["readable_fields"].insert(model["access"]["readable_fields"].index("processed_files") + 1, "total_files")
    model["access"]["writable_fields"].insert(model["access"]["writable_fields"].index("processed_files") + 1, "total_files")
    assert migration["DEPENDENCIES"] == [before.stem]
    assert migration["OPERATIONS"] == [{"operation": "add_field", "model": "DatasetUploadOperation", "field": "total_files"}]
    assert migration["PLUGIN_MODEL_STATE"] == expected
    assert build_model_migration_operations(previous, expected) == migration["OPERATIONS"]
    current = DATABASE_MODELS + SCHEDULER_DATABASE_MODELS
    assert sorted(normalize_database_models(expected), key=lambda item: item["name"]) == sorted(
        normalize_database_models(current), key=lambda item: item["name"])
    target = tmp_path / "backend" / "plugin_migrations"
    target.mkdir(parents=True)
    shutil.copy2(after, target / after.name)
    assert generate_plugin_model_migration("training-core", tmp_path, current) == ""
