"""V3 实验读取仓储测试。

验证实验详情与列表读取均限定项目作用域：本项目两条可见，
跨项目实验详情返回 None 且不出现在列表中。
"""
from __future__ import annotations

from src.plugin_sdk.data import CreateRecord
from src.plugin_sdk.testing import FakeHost


def _experiment_host() -> FakeHost:
    """构造声明 Experiment 读取模型的 FakeHost。

    Returns:
        已声明 Experiment 模型（按 created_at 排序）的 FakeHost。
    """
    return FakeHost(plugin_id="training-core").declare_model(
        "Experiment",
        fields={
            "id": "uuid",
            "project_id": "str",
            "name": "str",
            "description": "str",
            "created_by_id": "int",
            "git_repo": "str",
            "git_commit_sha": "str",
            "created_at": "datetime",
            "updated_at": "datetime",
        },
        operations=("list", "create"),
        readable_fields=(
            "project_id",
            "name",
            "description",
            "created_by_id",
            "git_repo",
            "git_commit_sha",
            "created_at",
            "updated_at",
        ),
        writable_fields=(
            "project_id",
            "name",
            "description",
            "created_by_id",
            "git_repo",
            "git_commit_sha",
        ),
        filters={"id": ("eq",), "project_id": ("eq",)},
        ordering=("created_at", "id"),
    )


def test_v3_experiment_read_repository_keeps_detail_and_list_in_project_scope():
    """验证实验详情与列表保持项目作用域隔离，跨项目实验不可见。"""
    from backend.repositories.experiment_reads import ExperimentReadRepository

    host = _experiment_host()
    experiments = host.context().data.repository("Experiment")
    first = experiments.create(
        CreateRecord({
            "project_id": "project-a",
            "name": "first",
            "description": "",
            "created_by_id": 7,
            "git_repo": "",
            "git_commit_sha": "",
        }),
        idempotency_key="experiment-a-1",
    )
    experiments.create(
        CreateRecord({
            "project_id": "project-a",
            "name": "second",
            "description": "",
            "created_by_id": 7,
            "git_repo": "",
            "git_commit_sha": "",
        }),
        idempotency_key="experiment-a-2",
    )
    experiments.create(
        CreateRecord({
            "project_id": "project-b",
            "name": "other",
            "description": "",
            "created_by_id": 8,
            "git_repo": "",
            "git_commit_sha": "",
        }),
        idempotency_key="experiment-b-1",
    )

    repository = ExperimentReadRepository(host.context().data)
    page = repository.list_for_project("project-a")

    assert page.total == 2
    assert {record.name for record in page.records} == {"first", "second"}
    assert repository.get_for_project("project-a", first.key.id).name == "first"
    assert repository.get_for_project("project-b", first.key.id) is None
