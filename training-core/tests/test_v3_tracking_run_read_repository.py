"""TrackingRun 读取仓储的项目边界测试。

覆盖跨项目 run 标识的拒绝、UUID 书写变体的归一匹配，以及列表与详情查询的项目隔离。
"""

from __future__ import annotations

import pytest

from src.plugin_sdk.data import CreateRecord
from src.plugin_sdk.testing import FakeHost


def _tracking_run_host() -> FakeHost:
    """构造声明了 TrackingRun 模型的门禁宿主。"""
    return FakeHost(plugin_id="training-core").declare_model(
        "TrackingRun",
        fields={
            "id": "uuid",
            "project_id": "str",
            "experiment_id": "str",
            "job_id": "str",
            "attempt_id": "str",
            "name": "str",
            "status": "str",
            "source": "str",
            "framework": "str",
            "started_at": "datetime",
            "ended_at": "datetime",
            "created_at": "datetime",
            "updated_at": "datetime",
        },
        operations=("list", "create"),
        readable_fields=(
            "project_id",
            "experiment_id",
            "job_id",
            "attempt_id",
            "name",
            "status",
            "source",
            "framework",
            "started_at",
            "ended_at",
            "created_at",
            "updated_at",
        ),
        writable_fields=(
            "project_id",
            "experiment_id",
            "job_id",
            "attempt_id",
            "name",
            "status",
            "source",
            "framework",
        ),
        filters={"id": ("eq", "in"), "project_id": ("eq",)},
        ordering=("created_at", "id"),
    )


def test_v3_tracking_run_read_repository_rejects_cross_project_run_ids():
    """验证按项目取 run 时，外项目的标识被拒绝而本项目标识可正常读出。"""
    from backend.repositories import TrackingRunReadRepository

    host = _tracking_run_host()
    runs = host.context().data.repository("TrackingRun")
    owned = runs.create(
        CreateRecord({
            "project_id": "project-a",
            "experiment_id": "experiment-a",
            "job_id": "",
            "attempt_id": "",
            "name": "owned",
            "status": "running",
            "source": "sdk",
            "framework": "pytorch",
        }),
        idempotency_key="owned-run",
    )
    foreign = runs.create(
        CreateRecord({
            "project_id": "project-b",
            "experiment_id": "experiment-b",
            "job_id": "",
            "attempt_id": "",
            "name": "foreign",
            "status": "finished",
            "source": "runner",
            "framework": "tensorflow",
        }),
        idempotency_key="foreign-run",
    )

    repository = TrackingRunReadRepository(host.context().data)

    records = repository.require_for_project("project-a", (owned.key.id,))
    assert [record.name for record in records] == ["owned"]
    with pytest.raises(PermissionError, match="不属于当前项目"):
        repository.require_for_project("project-a", (foreign.key.id,))


def test_v3_tracking_run_read_repository_accepts_uuid_format_variants():
    """无连字符/大写形式的 run_id 应归一后匹配，不得误判为不属于当前项目。"""
    from backend.repositories import TrackingRunReadRepository

    host = _tracking_run_host()
    runs = host.context().data.repository("TrackingRun")
    owned = runs.create(
        CreateRecord({
            "project_id": "project-a",
            "experiment_id": "experiment-a",
            "job_id": "",
            "attempt_id": "",
            "name": "owned",
            "status": "finished",
            "source": "sdk",
            "framework": "pytorch",
        }),
        idempotency_key="variant-owned",
    )
    foreign = runs.create(
        CreateRecord({
            "project_id": "project-b",
            "experiment_id": "experiment-b",
            "job_id": "",
            "attempt_id": "",
            "name": "foreign",
            "status": "finished",
            "source": "sdk",
            "framework": "pytorch",
        }),
        idempotency_key="variant-foreign",
    )

    repository = TrackingRunReadRepository(host.context().data)
    canonical_id = str(owned.key.id)
    assert "-" in canonical_id  # FakeHost 以规范形式（带连字符）返回 UUID 主键

    for variant in (canonical_id.replace("-", ""), canonical_id.upper()):
        records = repository.require_for_project("project-a", (variant,))
        assert [record.name for record in records] == ["owned"]
        assert repository.get_for_project("project-a", variant).id == canonical_id

    # 归一化不得放宽项目边界：外项目 run 与不存在的 run 仍须拒绝
    with pytest.raises(PermissionError, match="不属于当前项目"):
        repository.require_for_project("project-a", (str(foreign.key.id).replace("-", ""),))
    missing = "11111111-2222-4333-8444-555555555555"
    with pytest.raises(PermissionError, match="不属于当前项目"):
        repository.require_for_project("project-a", (missing.replace("-", ""),))


def test_v3_tracking_run_read_repository_scopes_list_and_detail_to_project():
    """验证列表与详情查询都限定在当前项目内，跨项目标识返回空。"""
    from backend.repositories.tracking_run_reads import TrackingRunReadRepository

    host = _tracking_run_host()
    runs = host.context().data.repository("TrackingRun")
    first = runs.create(
        CreateRecord({
            "project_id": "project-a",
            "experiment_id": "experiment-a",
            "job_id": "job-a",
            "attempt_id": "attempt-a",
            "name": "first",
            "status": "running",
            "source": "sdk",
            "framework": "pytorch",
        }),
        idempotency_key="first-run",
    )
    runs.create(
        CreateRecord({
            "project_id": "project-a",
            "experiment_id": "experiment-a",
            "job_id": "",
            "attempt_id": "",
            "name": "second",
            "status": "finished",
            "source": "runner",
            "framework": "tensorflow",
        }),
        idempotency_key="second-run",
    )

    repository = TrackingRunReadRepository(host.context().data)

    page = repository.list_for_project("project-a")
    assert page.total == 2
    assert {record.name for record in page.records} == {"first", "second"}
    assert repository.get_for_project("project-a", first.key.id).job_id == "job-a"
    assert repository.get_for_project("project-b", first.key.id) is None
