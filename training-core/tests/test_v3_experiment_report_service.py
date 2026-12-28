"""V3 实验报告服务测试。

验证报告创建的幂等重放、项目报告数量上限与超限回滚、成员读写与
删除的项目作用域（创建者/项目管理员可删）、actor 身份与伪造创建者
校验、live 门面幂等与响应契约、超管无成员资格放行，以及 UUID
格式变体归一化重放。
"""
from __future__ import annotations

from decimal import Decimal

import pytest

from src.plugin_sdk.data import CreateRecord
from src.plugin_sdk.testing import FakeHost


def _host() -> FakeHost:
    """构造声明实验报告相关 v3 模型的 FakeHost。

    Returns:
        已声明 ProjectDeletionIntent（按模型定义投影）、Project、
        Experiment、ProjectMember 与 ExperimentReport（含计数命名
        查询）的 FakeHost。
    """
    from backend.model_definitions import DATABASE_MODELS_BY_NAME

    intent = DATABASE_MODELS_BY_NAME["ProjectDeletionIntent"]
    access = intent["access"]
    return FakeHost(plugin_id="training-core").declare_model(
        "ProjectDeletionIntent",
        fields={key: value["type"] for key, value in intent["fields"].items()},
        operations=tuple(access["operations"]),
        readable_fields=tuple(access["readable_fields"]),
        writable_fields=tuple(access["writable_fields"]),
        filters={key: tuple(value) for key, value in access["filters"].items()},
        ordering=tuple(access["ordering"]),
        version_field=access["concurrency"]["version_field"],
        idempotency_field=access["concurrency"]["idempotency_field"],
    ).declare_model(
        "Project",
        fields={"id": "uuid", "owner_user_id": "int", "name": "str", "membership_version":"int"},
        operations=("list", "create", "get", "update"),
        readable_fields=("owner_user_id", "name", "membership_version"),
        writable_fields=("owner_user_id", "name", "membership_version"),
        filters={"id": ("eq",), "owner_user_id": ("eq",)},
        ordering=("id",),
    ).declare_model(
        "Experiment", fields={"id":"str","project_id":"str"},
        operations=("get",), readable_fields=("project_id",), writable_fields=(),
    ).declare_model(
        "ProjectMember",
        fields={"id": "uuid", "project_id": "str", "user_id": "int", "role": "str"},
        operations=("list", "create"),
        readable_fields=("project_id", "user_id", "role"),
        writable_fields=("project_id", "user_id", "role"),
        filters={"project_id": ("eq",), "user_id": ("eq",), "role": ("in",)},
        ordering=("id",),
    ).declare_model(
        "ExperimentReport",
        fields={
            "id": "uuid",
            "project_id": "str",
            "experiment_id": "str",
            "title": "str",
            "format": "str",
            "snapshot_json": "json",
            "object_key": "str",
            "size_bytes": "int",
            "created_by_user_id": "int",
            "created_at": "datetime",
            "updated_at": "datetime",
            "version": "int",
            "idempotency_key": "str",
        },
        operations=("list", "create", "delete"),
        readable_fields=(
            "project_id",
            "experiment_id",
            "title",
            "format",
            "snapshot_json",
            "object_key",
            "size_bytes",
            "created_by_user_id",
            "created_at",
            "updated_at",
            "version",
            "idempotency_key",
        ),
        writable_fields=(
            "project_id",
            "experiment_id",
            "title",
            "format",
            "snapshot_json",
            "object_key",
            "size_bytes",
            "created_by_user_id",
        ),
        filters={
            "id": ("eq",), "project_id": ("eq",),
            "experiment_id": ("eq",), "idempotency_key": ("eq",),
        },
        ordering=("created_at", "id"),
        scope="plugin",
        idempotency_field="idempotency_key",
        named_queries=(
            {
                "name": "reports_by_project_count",
                "result": "scalar",
                "filters": {"project_id": ("eq",)},
                "aggregate": "count",
                "field": "id",
            },
        ),
    )


def _project(host: FakeHost, *, owner_user_id: int) -> str:
    """创建项目并附带一个对应的 Experiment 行。

    Args:
        host: FakeHost 实例。
        owner_user_id: 项目所有者用户 ID。

    Returns:
        项目 ID 字符串（关联实验 ID 为 experiment-<项目ID>）。
    """
    record = host.context().data.repository("Project").create(
        CreateRecord({"owner_user_id": owner_user_id, "name": "project", "membership_version":1}),
        idempotency_key=f"project-{owner_user_id}",
    )
    project_id=str(record.key.id)
    host.gateway.declared_v3_models["Experiment"].rows.append({"id":f"experiment-{project_id}","project_id":project_id})
    return project_id


def _member(host: FakeHost, *, project_id: str, user_id: int, role: str = "developer") -> None:
    """在项目下创建成员记录。

    Args:
        host: FakeHost 实例。
        project_id: 所属项目 ID。
        user_id: 成员用户 ID。
        role: 成员角色，缺省 developer。
    """
    host.context().data.repository("ProjectMember").create(
        CreateRecord({"project_id": project_id, "user_id": user_id, "role": role}),
        idempotency_key=f"member-{project_id}-{user_id}",
    )


def _draft(project_id: str, *, created_by_user_id: int, title: str = "report"):
    """构造实验报告草稿。

    Args:
        project_id: 所属项目 ID。
        created_by_user_id: 报告创建者用户 ID。
        title: 报告标题，缺省 report。

    Returns:
        含 markdown 快照的 ExperimentReportDraft。
    """
    from backend.repositories.experiment_reports import ExperimentReportDraft

    return ExperimentReportDraft(
        project_id=project_id,
        experiment_id=f"experiment-{project_id}",
        title=title,
        snapshot={"markdown": f"# {title}"},
        created_by_user_id=created_by_user_id,
    )


def test_v3_experiment_report_service_creates_and_replays_idempotently():
    """验证报告创建幂等：同幂等键重放返回同一记录且标记非新建。"""
    from backend.repositories.experiment_reports import ExperimentReportRecord
    from backend.services.v3_experiment_reports import ExperimentReportV3Service

    host = _host()
    project_id = _project(host, owner_user_id=7)
    service = ExperimentReportV3Service(host.context().data)

    created = service.create(
        actor_user_id=7,
        draft=_draft(project_id, created_by_user_id=7),
        idempotency_key="report-a",
    )
    replayed = service.create(
        actor_user_id=7,
        draft=_draft(project_id, created_by_user_id=7),
        idempotency_key="report-a",
    )

    assert isinstance(created, ExperimentReportRecord)
    assert created.created is True
    assert replayed.id == created.id
    assert replayed.created is False


def test_v3_experiment_report_service_preserves_replay_at_the_project_limit_and_rolls_back_overflow():
    """验证达到项目报告上限时重放仍成功，超限创建回滚不产生新行。"""
    from backend.repositories.experiment_reports import ExperimentReportRepository
    from backend.services.v3_experiment_reports import ExperimentReportV3Service

    host = _host()
    project_id = _project(host, owner_user_id=7)
    service = ExperimentReportV3Service(host.context().data)
    repository = ExperimentReportRepository(host.context().data)
    first_draft = _draft(project_id, created_by_user_id=7, title="report-0")
    first = repository.create(first_draft, idempotency_key="report-0")
    for index in range(1, 500):
        repository.create(
            _draft(project_id, created_by_user_id=7, title=f"report-{index}"),
            idempotency_key=f"report-{index}",
        )

    replayed = service.create(actor_user_id=7, draft=first_draft, idempotency_key="report-0")
    with pytest.raises(ValueError, match="实验报告数量已达上限"):
        service.create(
            actor_user_id=7,
            draft=_draft(project_id, created_by_user_id=7, title="over-limit"),
            idempotency_key="over-limit",
        )

    assert replayed.id == first.id
    assert replayed.created is False
    assert repository.count_for_project(project_id) == 500


def test_v3_experiment_report_service_scopes_member_reads_and_deletes_to_the_project():
    """验证成员读写删除限定项目作用域，删除仅限创建者或项目管理员。"""
    from backend.repositories.experiment_reports import ExperimentReportPage, ExperimentReportRecord
    from backend.services.v3_experiment_reports import ExperimentReportV3Service

    host = _host()
    project_a = _project(host, owner_user_id=7)
    project_b = _project(host, owner_user_id=9)
    _member(host, project_id=project_a, user_id=8)
    _member(host, project_id=project_a, user_id=10, role="admin")
    service = ExperimentReportV3Service(host.context().data)
    report_a = service.create(
        actor_user_id=7,
        draft=_draft(project_a, created_by_user_id=7, title="report-a"),
        idempotency_key="report-a",
    )
    report_b = service.create(
        actor_user_id=9,
        draft=_draft(project_b, created_by_user_id=9, title="report-b"),
        idempotency_key="report-b",
    )
    report_by_developer = service.create(
        actor_user_id=8,
        draft=_draft(project_a, created_by_user_id=8, title="report-by-developer"),
        idempotency_key="report-by-developer",
    )
    report_for_admin = service.create(
        actor_user_id=7,
        draft=_draft(project_a, created_by_user_id=7, title="report-for-admin"),
        idempotency_key="report-for-admin",
    )
    report_for_creator = service.create(
        actor_user_id=8,
        draft=_draft(project_a, created_by_user_id=8, title="report-for-creator"),
        idempotency_key="report-for-creator",
    )

    page = service.list_for_project(actor_user_id=8, project_id=project_a)

    assert isinstance(page, ExperimentReportPage)
    assert {record.id for record in page.records} == {
        report_a.id,
        report_by_developer.id,
        report_for_admin.id,
        report_for_creator.id,
    }
    assert isinstance(service.get_for_project(actor_user_id=8, project_id=project_a, report_id=report_a.id), ExperimentReportRecord)
    assert service.get_for_project(actor_user_id=8, project_id=project_a, report_id=report_b.id) is None
    assert service.delete(actor_user_id=8, project_id=project_a, report_id=report_b.id) is False
    with pytest.raises(PermissionError, match="仅报告创建者或项目管理员可删除"):
        service.delete(actor_user_id=8, project_id=project_a, report_id=report_a.id)
    assert service.delete(actor_user_id=10, project_id=project_a, report_id=report_for_admin.id) is True
    assert service.delete(actor_user_id=7, project_id=project_a, report_id=report_by_developer.id) is True
    assert service.delete(actor_user_id=8, project_id=project_a, report_id=report_for_creator.id) is True
    assert service.delete(actor_user_id=7, project_id=project_a, report_id=report_a.id) is True
    assert service.delete(actor_user_id=8, project_id=project_a, report_id=report_a.id) is False
    with pytest.raises(PermissionError, match="不是项目成员"):
        service.get_for_project(actor_user_id=8, project_id=project_b, report_id=report_b.id)


def test_v3_experiment_report_service_rejects_invalid_actor_forged_creator_and_non_members():
    """验证非法 actor_user_id、伪造创建者与跨项目非成员均被拒绝。"""
    from backend.services.v3_experiment_reports import ExperimentReportV3Service

    host = _host()
    project_id = _project(host, owner_user_id=7)
    service = ExperimentReportV3Service(host.context().data)

    for invalid_actor in (
        True,
        0,
        -1,
        7.0,
        Decimal("7"),
        "7.0",
        "7e0",
        "+7",
        " 7 ",
        "not-a-user",
    ):
        with pytest.raises(ValueError, match="actor_user_id"):
            service.create(
                actor_user_id=invalid_actor,
                draft=_draft(project_id, created_by_user_id=7),
                idempotency_key=f"invalid-{invalid_actor}",
            )
    with pytest.raises(PermissionError, match="created_by_user_id"):
        service.create(
            actor_user_id=7,
            draft=_draft(project_id, created_by_user_id=8),
            idempotency_key="forged-creator",
        )
    with pytest.raises(PermissionError, match="不是项目成员"):
        service.create(
            actor_user_id=8,
            draft=_draft(project_id, created_by_user_id=8),
            idempotency_key="non-member",
        )
    assert service.list_for_project(actor_user_id="7", project_id=project_id).records == ()
    with pytest.raises(PermissionError, match="不是项目成员"):
        service.list_for_project(actor_user_id=8, project_id=project_id)
    with pytest.raises(PermissionError, match="不是项目成员"):
        service.get_for_project(actor_user_id=8, project_id=project_id, report_id="report-a")
    with pytest.raises(PermissionError, match="不是项目成员"):
        service.delete(actor_user_id=8, project_id=project_id, report_id="report-a")
    with pytest.raises(ValueError, match="actor_user_id"):
        service.list_for_project(actor_user_id=False, project_id=project_id)
    with pytest.raises(ValueError, match="actor_user_id"):
        service.get_for_project(actor_user_id=0, project_id=project_id, report_id="report-a")
    with pytest.raises(ValueError, match="actor_user_id"):
        service.delete(actor_user_id=-1, project_id=project_id, report_id="report-a")


def test_v3_experiment_report_live_facade_is_idempotent_and_preserves_response_contract():
    """验证 live 门面幂等、响应契约（大小/快照）与幂等键冲突检测。"""
    from backend.dtos import ActorContext
    from backend.exceptions import NotFound, ValidationError
    from backend.services.experiment_reports import (
        delete_experiment_report,
        generate_experiment_report,
        get_experiment_report,
        list_experiment_reports,
    )

    host = _host()
    project_id = _project(host, owner_user_id=7)
    data = host.context().data
    actor = ActorContext(user_id=7)

    created = generate_experiment_report(
        data,
        actor,
        project_id,
        idempotency_key="live-report-a",
        title="Report A",
    )
    replayed = generate_experiment_report(
        data,
        actor,
        project_id,
        idempotency_key="live-report-a",
        title="Report A",
    )

    assert replayed["id"] == created["id"]
    assert created["snapshot"]["markdown"].startswith("# Report A")
    assert created["size_bytes"] == len(created["snapshot"]["markdown"].encode("utf-8"))
    assert [item["id"] for item in list_experiment_reports(data, actor, project_id)] == [created["id"]]
    assert get_experiment_report(data, actor, project_id, created["id"])["title"] == "Report A"
    with pytest.raises(ValidationError, match="Idempotency-Key 已被不同报告请求使用"):
        generate_experiment_report(
            data,
            actor,
            project_id,
            idempotency_key="live-report-a",
            title="Changed Report",
        )

    delete_experiment_report(data, actor, project_id, created["id"])
    with pytest.raises(NotFound):
        get_experiment_report(data, actor, project_id, created["id"])


def test_v3_experiment_report_live_facade_allows_authenticated_superuser_without_membership():
    """验证已认证超管无需项目成员资格即可生成报告。"""
    from backend.dtos import ActorContext
    from backend.services.experiment_reports import generate_experiment_report

    host = _host()
    project_id = _project(host, owner_user_id=7)

    result = generate_experiment_report(
        host.context().data,
        ActorContext(user_id=99, is_superuser=True),
        project_id,
        idempotency_key="superuser-report",
        title="Admin Report",
    )

    assert result["created_by_user_id"] == 99


def test_v3_experiment_report_live_facade_normalizes_uuid_format_for_idempotent_replay():
    """同一幂等键以无连字符/大写形式重放同一请求，应命中重放而非误判为不同请求。"""
    from backend.dtos import ActorContext
    from backend.exceptions import ValidationError
    from backend.services.experiment_reports import generate_experiment_report

    host = _host()
    project_id = _project(host, owner_user_id=7)
    data = host.context().data
    actor = ActorContext(user_id=7)

    created = generate_experiment_report(
        data,
        actor,
        project_id,
        idempotency_key="variant-report",
        title="Variant Report",
    )
    replayed = generate_experiment_report(
        data,
        actor,
        str(project_id).replace("-", ""),
        idempotency_key="variant-report",
        title="Variant Report",
    )

    assert replayed["id"] == created["id"]
    # 落库与响应统一使用规范形式
    assert created["project_id"] == project_id
    assert replayed["snapshot"]["request"]["project_id"] == project_id

    # 归一化不得掩盖真实差异：标题变化仍是“不同报告请求”
    with pytest.raises(ValidationError, match="Idempotency-Key 已被不同报告请求使用"):
        generate_experiment_report(
            data,
            actor,
            str(project_id).replace("-", "").upper(),
            idempotency_key="variant-report",
            title="Changed Variant",
        )
