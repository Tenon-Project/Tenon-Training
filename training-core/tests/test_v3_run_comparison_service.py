"""V3 Run 对比服务与可视化测试。

验证对比服务保持 Run 顺序、指标降采样与双向排名、指标/参数过滤、
非成员与跨项目拒绝、严格 actor 校验、有界输入前置校验、同 step
按 created_at 取最新与稳定平票、非有限值排除、宿主返回未请求
run_id 的 fail-closed，以及可视化构建（平行坐标/散点）、IDOR 与
非法维度拒绝、live 门面 JSON 契约、超管访问与 UUID 变体归一。
"""
from __future__ import annotations

from dataclasses import FrozenInstanceError
from datetime import datetime, timezone
from decimal import Decimal

import pytest

from src.plugin_sdk.data import CreateRecord, DataQuery
from src.plugin_sdk.testing import FakeHost


pytestmark = pytest.mark.unit


def _host() -> FakeHost:
    """构造声明 Run 对比相关 v3 模型的 FakeHost。

    Returns:
        已声明 Project、ProjectMember、TrackingRun 与三个 Tracking
        子模型（指标/参数/标签）的 FakeHost。
    """
    host = FakeHost(plugin_id="training-core").declare_model(
        "Project",
        fields={"id": "uuid", "owner_user_id": "int", "name": "str"},
        operations=("list", "create"),
        readable_fields=("owner_user_id", "name"),
        writable_fields=("owner_user_id", "name"),
        filters={"id": ("eq",), "owner_user_id": ("eq",)},
        ordering=("id",),
    ).declare_model(
        "ProjectMember",
        fields={"id": "uuid", "project_id": "str", "user_id": "int", "role": "str"},
        operations=("list", "create"),
        readable_fields=("project_id", "user_id", "role"),
        writable_fields=("project_id", "user_id", "role"),
        filters={"project_id": ("eq",), "user_id": ("eq",)},
        ordering=("id",),
    ).declare_model(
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
            "started_at",
            "ended_at",
        ),
        filters={"id": ("eq", "in"), "project_id": ("eq",)},
        ordering=("created_at", "id"),
    )
    for name, fields, filters, ordering in (
        (
            "TrackingMetricSample",
            {
                "id": "uuid",
                "project_id": "str",
                "run_id": "str",
                "name": "str",
                "step": "int",
                "value_decimal": "decimal",
                "wall_time": "datetime",
                "created_at": "datetime",
            },
            {
                "project_id": ("eq",),
                "run_id": ("in",),
                "name": ("in",),
                "value_decimal": ("is_null",),
            },
            ("run_id", "name", "step", "created_at", "id"),
        ),
        (
            "TrackingParam",
            {
                "id": "uuid",
                "project_id": "str",
                "run_id": "str",
                "key": "str",
                "value_text": "str",
            },
            {"project_id": ("eq",), "run_id": ("in",), "key": ("in",)},
            ("run_id", "key", "id"),
        ),
        (
            "TrackingTag",
            {
                "id": "uuid",
                "project_id": "str",
                "run_id": "str",
                "key": "str",
                "value_text": "str",
            },
            {"project_id": ("eq",), "run_id": ("in",)},
            ("run_id", "key", "id"),
        ),
    ):
        host.declare_model(
            name,
            fields=fields,
            operations=("list", "create"),
            readable_fields=tuple(field for field in fields if field != "id"),
            writable_fields=tuple(field for field in fields if field != "id"),
            filters=filters,
            ordering=ordering,
        )
    return host


def _create(host: FakeHost, repository: str, values: dict[str, object], *, key: str) -> str:
    """在指定仓储创建记录并返回其 ID 字符串。

    Args:
        host: FakeHost 实例。
        repository: 仓储名称。
        values: 记录字段值。
        key: 幂等键。

    Returns:
        创建出的记录 ID 字符串。
    """
    return str(host.context().data.repository(repository).create(
        CreateRecord(values),
        idempotency_key=key,
    ).key.id)


def _project(host: FakeHost, *, owner: int) -> str:
    """创建项目并返回其 ID 字符串。

    Args:
        host: FakeHost 实例。
        owner: 项目所有者用户 ID。

    Returns:
        项目 ID 字符串。
    """
    return _create(host, "Project", {"owner_user_id": owner, "name": f"project-{owner}"}, key=f"project-{owner}")


def _member(host: FakeHost, *, project_id: str, user_id: int) -> None:
    """在项目下创建 developer 角色成员记录。

    Args:
        host: FakeHost 实例。
        project_id: 所属项目 ID。
        user_id: 成员用户 ID。
    """
    _create(
        host,
        "ProjectMember",
        {"project_id": project_id, "user_id": user_id, "role": "developer"},
        key=f"member-{project_id}-{user_id}",
    )


def _run(host: FakeHost, *, project_id: str, name: str, key: str) -> str:
    """创建 finished 状态的 TrackingRun 并返回其 ID。

    Args:
        host: FakeHost 实例。
        project_id: 所属项目 ID。
        name: Run 名称。
        key: 幂等键。

    Returns:
        Run ID 字符串。
    """
    return _create(
        host,
        "TrackingRun",
        {
            "project_id": project_id,
            "experiment_id": "experiment-a",
            "job_id": "",
            "attempt_id": "",
            "name": name,
            "status": "finished",
            "source": "sdk",
            "framework": "pytorch",
            "started_at": datetime(2026, 7, 15, 1, 0, tzinfo=timezone.utc),
            "ended_at": datetime(2026, 7, 15, 2, 0, tzinfo=timezone.utc),
        },
        key=key,
    )


def _metric(
    host: FakeHost,
    *,
    project_id: str,
    run_id: str,
    name: str,
    step: int,
    value: str,
    created_at: datetime | None = None,
    key_suffix: str = "",
) -> None:
    """创建一条指标样本（可选显式 created_at 与幂等键后缀）。

    Args:
        host: FakeHost 实例。
        project_id: 所属项目 ID。
        run_id: 所属 Run ID。
        name: 指标名称。
        step: 步号。
        value: 十进制值字符串。
        created_at: 可选的创建时间。
        key_suffix: 幂等键后缀，用于区分同键记录。
    """
    values = {
        "project_id": project_id,
        "run_id": run_id,
        "name": name,
        "step": step,
        "value_decimal": Decimal(value),
        "wall_time": datetime(2026, 7, 15, 1, step % 60, tzinfo=timezone.utc),
    }
    if created_at is not None:
        values["created_at"] = created_at
    _create(
        host,
        "TrackingMetricSample",
        values,
        key=f"metric-{project_id}-{run_id}-{name}-{step}-{key_suffix}",
    )


def test_v3_run_comparison_service_preserves_run_order_downsamples_and_ranks_both_directions():
    """验证对比保持请求 Run 顺序、指标降采样保留首末点、双向排名与参数标签对齐。"""
    from backend.services.v3_run_comparison import RunComparisonV3Service

    host = _host()
    project_id = _project(host, owner=7)
    first = _run(host, project_id=project_id, name="第一轮", key="run-first")
    second = _run(host, project_id=project_id, name="第二轮", key="run-second")
    for step in range(21):
        _metric(host, project_id=project_id, run_id=first, name="loss", step=step, value=str(1 - step / 100))
    _metric(host, project_id=project_id, run_id=second, name="loss", step=20, value="0.90")
    _metric(host, project_id=project_id, run_id=first, name="准确率", step=20, value="0.80")
    _metric(host, project_id=project_id, run_id=second, name="准确率", step=20, value="0.95")
    _create(
        host,
        "TrackingParam",
        {"project_id": project_id, "run_id": first, "key": "备注", "value_text": "中文参数"},
        key="param-first",
    )
    _create(
        host,
        "TrackingTag",
        {"project_id": project_id, "run_id": second, "key": "环境", "value_text": "生产"},
        key="tag-second",
    )

    result = RunComparisonV3Service(host.context().data).compare(
        actor_user_id=7,
        project_id=project_id,
        run_ids=(second, first, second),
        metric_names=("loss", "准确率"),
        param_keys=("备注",),
        max_points=10,
    )

    assert tuple(run.id for run in result.runs) == (second, first)
    assert result.runs[0].name == "第二轮"
    metrics = {metric.name: metric for metric in result.metrics}
    first_loss = next(series for series in metrics["loss"].per_run if series.run_id == first)
    assert len(first_loss.points) == 10
    assert (first_loss.points[0].step, first_loss.points[-1].step) == (0, 20)
    assert first_loss.raw_points == 21
    assert first_loss.downsampled is True
    rankings = {ranking.name: ranking for ranking in result.rankings}
    assert rankings["loss"].direction == "minimize"
    assert rankings["loss"].best_run_id == first
    assert rankings["准确率"].direction == "maximize"
    assert rankings["准确率"].best_run_id == second
    assert result.params[0].key == "备注"
    assert tuple((item.run_id, item.value) for item in result.params[0].values) == (
        (second, ""),
        (first, "中文参数"),
    )
    assert result.tags[0].values[0].run_id == second
    assert result.tags[0].values[0].value == "生产"
    with pytest.raises(FrozenInstanceError):
        result.runs[0].name = "changed"
    with pytest.raises(TypeError):
        result.metrics[0] = result.metrics[0]
    assert all(operation.startswith("data:") for operation, _args, _kwargs in host.gateway.calls)


def test_v3_run_comparison_service_applies_metric_and_param_filters():
    """验证按指定指标名与参数键过滤对比结果。"""
    from backend.services.v3_run_comparison import RunComparisonV3Service

    host = _host()
    project_id = _project(host, owner=7)
    run_id = _run(host, project_id=project_id, name="run", key="run-a")
    _metric(host, project_id=project_id, run_id=run_id, name="loss", step=1, value="1.5")
    _metric(host, project_id=project_id, run_id=run_id, name="accuracy", step=1, value="0.5")
    for key, value in (("lr", "0.01"), ("batch", "16")):
        _create(
            host,
            "TrackingParam",
            {"project_id": project_id, "run_id": run_id, "key": key, "value_text": value},
            key=f"param-{key}",
        )

    result = RunComparisonV3Service(host.context().data).compare(
        actor_user_id="7",
        project_id=project_id,
        run_ids=(run_id,),
        metric_names=("accuracy",),
        param_keys=("batch",),
        max_points=20,
    )

    assert tuple(metric.name for metric in result.metrics) == ("accuracy",)
    assert tuple(param.key for param in result.params) == ("batch",)


def test_v3_run_comparison_service_rejects_non_member_cross_project_runs_and_scoped_children():
    """验证非成员、跨项目 Run 与伪造项目归属子行均被拒绝或不泄漏。"""
    from backend.services.v3_run_comparison import RunComparisonV3Service

    host = _host()
    project_a = _project(host, owner=7)
    project_b = _project(host, owner=9)
    run_a = _run(host, project_id=project_a, name="owned", key="run-a")
    run_b = _run(host, project_id=project_b, name="foreign", key="run-b")
    _create(
        host,
        "TrackingMetricSample",
        {
            "project_id": project_b,
            "run_id": run_a,
            "name": "loss",
            "step": 1,
            "value_decimal": Decimal("999"),
            "wall_time": None,
        },
        key="forged-child-project",
    )
    service = RunComparisonV3Service(host.context().data)

    with pytest.raises(PermissionError, match="不是项目成员"):
        service.compare(actor_user_id=8, project_id=project_a, run_ids=(run_a,))
    with pytest.raises(PermissionError, match="不属于当前项目"):
        service.compare(actor_user_id=7, project_id=project_a, run_ids=(run_b,))
    assert service.compare(actor_user_id=7, project_id=project_a, run_ids=(run_a,)).metrics == ()


@pytest.mark.parametrize(
    "actor",
    (True, False, 0, -1, 7.0, Decimal("7"), " 7 ", "+7", "7.0", "user"),
)
def test_v3_run_comparison_service_requires_strict_actor(actor: object):
    """验证严格 actor_user_id 校验：bool/0/负数/浮点/Decimal/空白字符串均拒绝。"""
    from backend.services.v3_run_comparison import RunComparisonV3Service

    host = _host()
    project_id = _project(host, owner=7)
    run_id = _run(host, project_id=project_id, name="run", key="run-a")

    with pytest.raises(ValueError, match="actor_user_id"):
        RunComparisonV3Service(host.context().data).compare(
            actor_user_id=actor,
            project_id=project_id,
            run_ids=(run_id,),
        )


def test_v3_run_comparison_service_validates_bounded_inputs_before_data_reads():
    """验证有界输入（Run/指标/参数数量与 max_points）在数据读取前校验拒绝。"""
    from backend.services.v3_run_comparison import RunComparisonV3Service

    host = _host()
    service = RunComparisonV3Service(host.context().data)

    invalid_cases = (
        ({"run_ids": ()}, "run_ids"),
        ({"run_ids": tuple(f"run-{index}" for index in range(13))}, "run_ids"),
        ({"run_ids": ("run-a",), "metric_names": ("",)}, "metric_names"),
        ({"run_ids": ("run-a",), "metric_names": tuple(f"m-{index}" for index in range(31))}, "metric_names"),
        ({"run_ids": ("run-a",), "param_keys": ("x" * 161,)}, "param_keys"),
        ({"run_ids": ("run-a",), "param_keys": tuple(f"p-{index}" for index in range(51))}, "param_keys"),
        ({"run_ids": ("run-a",), "max_points": 9}, "max_points"),
        ({"run_ids": ("run-a",), "max_points": 201}, "max_points"),
    )
    for changes, error in invalid_cases:
        with pytest.raises((TypeError, ValueError), match=error):
            service.compare(actor_user_id=7, project_id="project-a", **changes)

    assert not [call for call in host.gateway.calls if call[0].endswith(":list")]


def test_v3_run_comparison_service_uses_created_at_then_id_for_same_step_latest_and_stable_ties():
    """验证同 step 取 created_at 最新样本，排名平票按顺序稳定。"""
    from backend.services.v3_run_comparison import RunComparisonV3Service

    host = _host()
    project_id = _project(host, owner=7)
    first = _run(host, project_id=project_id, name="first", key="run-first")
    second = _run(host, project_id=project_id, name="second", key="run-second")
    early = datetime(2026, 7, 15, 1, 0, tzinfo=timezone.utc)
    late = datetime(2026, 7, 15, 2, 0, tzinfo=timezone.utc)
    _metric(
        host,
        project_id=project_id,
        run_id=first,
        name="accuracy",
        step=7,
        value="0.8",
        created_at=late,
        key_suffix="late-created-first",
    )
    _metric(
        host,
        project_id=project_id,
        run_id=first,
        name="accuracy",
        step=7,
        value="0.7",
        created_at=early,
        key_suffix="early-created-second",
    )
    _metric(host, project_id=project_id, run_id=second, name="accuracy", step=7, value="0.8")

    result = RunComparisonV3Service(host.context().data).compare(
        actor_user_id=7,
        project_id=project_id,
        run_ids=(second, first),
    )

    metric = result.metrics[0]
    first_series = next(series for series in metric.per_run if series.run_id == first)
    assert tuple(point.value for point in first_series.points) == ("0.7", "0.8")
    ranking = result.rankings[0]
    assert tuple(item.run_id for item in ranking.items) == (second, first)
    assert ranking.best_run_id == second


def test_v3_run_comparison_service_omits_non_finite_latest_values_from_rankings():
    """验证最新值为 NaN/Infinity 的 Run 从排名中排除。"""
    from backend.services.v3_run_comparison import RunComparisonV3Service

    host = _host()
    project_id = _project(host, owner=7)
    finite = _run(host, project_id=project_id, name="finite", key="run-finite")
    non_finite = _run(host, project_id=project_id, name="non-finite", key="run-non-finite")
    _metric(host, project_id=project_id, run_id=finite, name="accuracy", step=1, value="0.9")
    _metric(host, project_id=project_id, run_id=non_finite, name="accuracy", step=1, value="NaN")
    _metric(host, project_id=project_id, run_id=finite, name="loss", step=1, value="0.1")
    _metric(host, project_id=project_id, run_id=non_finite, name="loss", step=1, value="Infinity")

    rankings = {
        ranking.name: ranking
        for ranking in RunComparisonV3Service(host.context().data).compare(
            actor_user_id=7,
            project_id=project_id,
            run_ids=(non_finite, finite),
        ).rankings
    }

    assert tuple(item.run_id for item in rankings["accuracy"].items) == (finite,)
    assert tuple(item.run_id for item in rankings["loss"].items) == (finite,)


def test_v3_run_comparison_service_fails_closed_when_host_returns_an_unrequested_run_id():
    """验证宿主返回未请求的 run_id 时服务 fail-closed 抛错。"""
    from src.plugin_sdk.data import PageDTO, RecordDTO, RecordKey

    from backend.services.v3_run_comparison import RunComparisonV3Service

    host = _host()
    project_id = _project(host, owner=7)
    run_id = _run(host, project_id=project_id, name="run", key="run-a")
    data = host.context().data

    class SpoofedMetricRepository:
        """返回未请求 run_id 的欺骗性指标仓储桩。"""

        def list(self, query: DataQuery) -> PageDTO:
            return PageDTO(
                records=(RecordDTO(
                    key=RecordKey("spoofed-metric"),
                    fields={
                        "project_id": project_id,
                        "run_id": "unrequested-run",
                        "name": "loss",
                        "step": 1,
                        "value_decimal": Decimal("1"),
                        "wall_time": None,
                        "created_at": datetime(2026, 7, 15, tzinfo=timezone.utc),
                    },
                ),),
                total=1,
                page=query.page,
                page_size=query.page_size,
            )

    class SpoofedData:
        """把指标仓储替换为欺骗桩的数据面代理。"""

        def repository(self, name: str):
            if name == "TrackingMetricSample":
                return SpoofedMetricRepository()
            return data.repository(name)

    with pytest.raises(RuntimeError, match="指标样本包含未请求的 run_id"):
        RunComparisonV3Service(SpoofedData()).compare(
            actor_user_id=7,
            project_id=project_id,
            run_ids=(run_id,),
        )


def test_v3_run_visualization_builds_last_best_and_live_scatter_shapes():
    """验证平行坐标 last/best 聚合与散点图的维度/坐标轴形状构建。"""
    from backend.dtos import ActorContext
    from backend.services.run_compare import build_parallel_coordinates, build_scatter_plot

    host = _host()
    project_id = _project(host, owner=7)
    first = _run(host, project_id=project_id, name="first", key="visual-first")
    second = _run(host, project_id=project_id, name="second", key="visual-second")
    for run_id, learning_rate, losses in (
        (first, "0.01", ("0.9", "0.5")),
        (second, "0.02", ("0.8", "0.4")),
    ):
        _create(
            host,
            "TrackingParam",
            {"project_id": project_id, "run_id": run_id, "key": "lr", "value_text": learning_rate},
            key=f"visual-param-{run_id}",
        )
        for step, value in enumerate(losses):
            _metric(
                host, project_id=project_id, run_id=run_id, name="loss",
                step=step, value=value, key_suffix="visual",
            )

    actor = ActorContext(user_id=7)
    last = build_parallel_coordinates(
        host.context().data, actor, project_id,
        run_ids=[first, second], metric_aggregation="last",
    )
    best = build_parallel_coordinates(
        host.context().data, actor, project_id,
        run_ids=[first, second], metric_aggregation="best",
    )
    scatter = build_scatter_plot(
        host.context().data, actor, project_id,
        run_ids=[first, second], x_axis="param.lr", y_axis="metric.loss",
    )

    assert [item["name"] for item in last["dimensions"]] == ["param.lr", "metric.loss"]
    assert last["points"][0]["values"]["metric.loss"] == "0.5"
    assert best["points"][0]["values"]["metric.loss"] == "0.5"
    assert scatter["x_axis"] == {"name": "param.lr", "kind": "param", "key": "lr"}
    assert scatter["points"][1]["x"] == "0.02"
    assert scatter["points"][1]["y"] == "0.4"


def test_v3_run_visualization_rejects_idor_bad_dimensions_and_unbounded_runs():
    """验证可视化构建拒绝 IDOR、非法维度格式与 Run 数量越界。"""
    from backend.dtos import ActorContext
    from backend.exceptions import IDORError, ValidationError
    from backend.services.run_compare import build_parallel_coordinates, build_scatter_plot

    host = _host()
    project_id = _project(host, owner=7)
    first = _run(host, project_id=project_id, name="first", key="guard-first")
    second = _run(host, project_id=project_id, name="second", key="guard-second")
    data = host.context().data

    with pytest.raises(IDORError):
        build_parallel_coordinates(
            data, ActorContext(user_id=8), project_id, run_ids=[first, second],
        )
    with pytest.raises(ValidationError, match="维度格式非法"):
        build_scatter_plot(
            data, ActorContext(user_id=7), project_id,
            run_ids=[first, second], x_axis="lr", y_axis="metric.loss",
        )
    with pytest.raises(ValidationError, match="2 到 30"):
        build_parallel_coordinates(
            data, ActorContext(user_id=7), project_id, run_ids=[first],
        )


def test_v3_run_comparison_live_facade_keeps_json_contract_and_superuser_access():
    """验证 live 门面保持 JSON 响应契约且超管可跨成员资格访问。"""
    from backend.dtos import ActorContext
    from backend.services.run_compare import compare_runs

    host = _host()
    project_id = _project(host, owner=7)
    run_id = _run(host, project_id=project_id, name="run", key="facade-run")
    _metric(host, project_id=project_id, run_id=run_id, name="accuracy", step=1, value="0.8")

    result = compare_runs(
        host.context().data,
        ActorContext(user_id=99, is_superuser=True),
        project_id,
        run_ids=[run_id],
    )

    assert result["runs"][0]["id"] == run_id
    assert result["metrics"][0]["per_run"][0]["points"][0]["value"] == "0.8"
    assert result["rankings"]["accuracy"]["best_run_id"] == run_id


def test_v3_run_comparison_service_accepts_uuid_format_variants():
    """无连字符/大写形式的 run_id 应与规范形式产生完全相同的对比结果。"""
    from dataclasses import asdict

    from backend.services.v3_run_comparison import RunComparisonV3Service

    host = _host()
    project_id = _project(host, owner=7)
    first = _run(host, project_id=project_id, name="第一轮", key="variant-first")
    second = _run(host, project_id=project_id, name="第二轮", key="variant-second")
    _metric(host, project_id=project_id, run_id=first, name="loss", step=0, value="1.0")
    _metric(host, project_id=project_id, run_id=first, name="loss", step=5, value="0.5")
    _metric(host, project_id=project_id, run_id=second, name="loss", step=5, value="0.7")
    _create(
        host,
        "TrackingParam",
        {"project_id": project_id, "run_id": first, "key": "lr", "value_text": "0.01"},
        key="variant-param",
    )

    service = RunComparisonV3Service(host.context().data)
    canonical = service.compare(
        actor_user_id=7,
        project_id=project_id,
        run_ids=(first, second),
        param_keys=("lr",),
        max_points=10,
    )
    undashed = service.compare(
        actor_user_id=7,
        project_id=project_id,
        run_ids=(first.replace("-", ""), second.upper()),
        param_keys=("lr",),
        max_points=10,
    )

    assert asdict(undashed) == asdict(canonical)
    assert tuple(run.id for run in undashed.runs) == (first, second)


def test_v3_run_comparison_live_facade_rejects_cross_project_variant_ids():
    """UUID 格式归一不得放宽项目边界：外项目 run 的变体形式仍须拒绝。"""
    from backend.dtos import ActorContext
    from backend.exceptions import IDORError
    from backend.services.run_compare import compare_runs

    host = _host()
    project_id = _project(host, owner=7)
    other_project_id = _project(host, owner=8)
    foreign = _run(host, project_id=other_project_id, name="外项目", key="variant-foreign")

    with pytest.raises(IDORError, match="不属于当前项目"):
        compare_runs(
            host.context().data,
            ActorContext(user_id=7),
            project_id,
            run_ids=[foreign.replace("-", "")],
        )
