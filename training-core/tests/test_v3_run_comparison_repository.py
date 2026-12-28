"""V3 Run 对比读取仓储测试。

验证指标/参数/标签按固定查询读取过滤冻结记录、子行项目作用域
强制（跨项目子行不可见）、有界分页与 page_size/总行数/UTF-8 字节
预算拒绝、可检测分页漂移 fail-closed，以及仓储仅使用声明的 SDK
数据面（无 Django import、无反射与 ORM 调用）。
"""
from __future__ import annotations

import ast
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

import pytest

from src.plugin_sdk.data import CreateRecord, DataFilter, DataQuery, DataSort
from src.plugin_sdk.testing import FakeHost


pytestmark = pytest.mark.unit


def _host() -> FakeHost:
    """构造声明 Tracking 指标/参数/标签模型的 FakeHost。

    Returns:
        已声明 TrackingMetricSample、TrackingParam 与 TrackingTag
        三个模型（含 run_id/name/key 过滤）的 FakeHost。
    """
    host = FakeHost(plugin_id="training-core")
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
    record = host.context().data.repository(repository).create(
        CreateRecord(values),
        idempotency_key=key,
    )
    return str(record.key.id)


def test_v3_run_comparison_repository_reads_filtered_frozen_records_with_fixed_queries():
    """验证按固定查询读取过滤后的冻结记录：空值过滤、中文名保留、不可变与固定排序。"""
    from backend.repositories.run_comparison_reads import RunComparisonReadRepository

    host = _host()
    wall_time = datetime(2026, 7, 15, 1, 2, 3, tzinfo=timezone.utc)
    _create(
        host,
        "TrackingMetricSample",
        {
            "project_id": "project-a",
            "run_id": "run-a",
            "name": "准确率",
            "step": 2,
            "value_decimal": Decimal("0.875"),
            "wall_time": wall_time,
        },
        key="metric-a",
    )
    _create(
        host,
        "TrackingMetricSample",
        {
            "project_id": "project-a",
            "run_id": "run-a",
            "name": "ignored",
            "step": 1,
            "value_decimal": None,
            "wall_time": wall_time,
        },
        key="metric-null",
    )
    _create(
        host,
        "TrackingParam",
        {"project_id": "project-a", "run_id": "run-a", "key": "备注", "value_text": "中文值"},
        key="param-a",
    )
    _create(
        host,
        "TrackingTag",
        {"project_id": "project-a", "run_id": "run-a", "key": "环境", "value_text": "生产"},
        key="tag-a",
    )

    repository = RunComparisonReadRepository(host.context().data)
    metrics = repository.list_metric_samples(
        "project-a",
        ("run-a",),
        metric_names=("准确率",),
    )
    params = repository.list_params("project-a", ("run-a",), param_keys=("备注",))
    tags = repository.list_tags("project-a", ("run-a",))

    assert tuple((row.run_id, row.name, row.step, row.value, row.wall_time) for row in metrics) == (
        ("run-a", "准确率", 2, "0.875", wall_time.isoformat()),
    )
    assert metrics[0].id
    assert metrics[0].created_at
    assert tuple((row.key, row.value) for row in params) == (("备注", "中文值"),)
    assert tuple((row.key, row.value) for row in tags) == (("环境", "生产"),)
    with pytest.raises((AttributeError, TypeError)):
        metrics[0].value = "changed"
    with pytest.raises(TypeError):
        metrics[0] = metrics[0]

    queries = {
        operation.split(":")[1]: args[0]
        for operation, args, _kwargs in host.gateway.calls
        if operation.endswith(":list")
    }
    assert queries["TrackingMetricSample"] == DataQuery(
        filters=(
            DataFilter("project_id", "eq", "project-a"),
            DataFilter("run_id", "in", ("run-a",)),
            DataFilter("value_decimal", "is_null", False),
            DataFilter("name", "in", ("准确率",)),
        ),
        ordering=(
            DataSort("run_id", "asc"),
            DataSort("name", "asc"),
            DataSort("step", "asc"),
            DataSort("created_at", "asc"),
            DataSort("id", "asc"),
        ),
        page=1,
        page_size=500,
    )
    assert queries["TrackingParam"].filters == (
        DataFilter("project_id", "eq", "project-a"),
        DataFilter("run_id", "in", ("run-a",)),
        DataFilter("key", "in", ("备注",)),
    )
    assert queries["TrackingTag"].filters == (
        DataFilter("project_id", "eq", "project-a"),
        DataFilter("run_id", "in", ("run-a",)),
    )


def test_v3_run_comparison_repository_enforces_child_project_scope_even_for_owned_run_id():
    """验证即使 run_id 相同，挂在其他项目下的子行也不可见。"""
    from backend.repositories.run_comparison_reads import RunComparisonReadRepository

    host = _host()
    for repository, values in (
        (
            "TrackingMetricSample",
            {
                "run_id": "run-a",
                "name": "loss",
                "step": 1,
                "value_decimal": Decimal("9"),
                "wall_time": None,
            },
        ),
        ("TrackingParam", {"run_id": "run-a", "key": "secret", "value_text": "foreign"}),
        ("TrackingTag", {"run_id": "run-a", "key": "secret", "value_text": "foreign"}),
    ):
        _create(host, repository, {"project_id": "project-b", **values}, key=f"foreign-{repository}")

    repository = RunComparisonReadRepository(host.context().data)

    assert repository.list_metric_samples("project-a", ("run-a",)) == ()
    assert repository.list_params("project-a", ("run-a",)) == ()
    assert repository.list_tags("project-a", ("run-a",)) == ()


def test_v3_run_comparison_repository_paginates_in_bounded_pages_and_rejects_page_size_over_500():
    """验证超量指标分页读取有界翻页且 page_size 超 500 被拒绝。"""
    from backend.repositories.run_comparison_reads import RunComparisonReadRepository

    host = _host()
    for step in range(505):
        _create(
            host,
            "TrackingMetricSample",
            {
                "project_id": "project-a",
                "run_id": "run-a",
                "name": "loss",
                "step": step,
                "value_decimal": Decimal(step),
                "wall_time": None,
            },
            key=f"metric-{step}",
        )
    repository = RunComparisonReadRepository(host.context().data)

    records = repository.list_metric_samples("project-a", ("run-a",))

    assert len(records) == 505
    metric_queries = [
        args[0]
        for operation, args, _kwargs in host.gateway.calls
        if operation == "data:TrackingMetricSample:list"
    ]
    assert [query.page for query in metric_queries] == [1, 2]
    assert all(query.page_size <= 500 for query in metric_queries)
    with pytest.raises(ValueError, match="page_size"):
        repository.list_metric_samples("project-a", ("run-a",), page_size=501)


def test_v3_run_comparison_repository_rejects_total_rows_over_the_fixed_quota():
    """验证参数总行数超过固定上限 1000 时 fail-closed 拒绝。"""
    from backend.repositories.run_comparison_reads import RunComparisonReadRepository

    host = _host()
    for index in range(1001):
        _create(
            host,
            "TrackingParam",
            {
                "project_id": "project-a",
                "run_id": "run-a",
                "key": f"key-{index:04d}",
                "value_text": str(index),
            },
            key=f"param-{index}",
        )

    with pytest.raises(ValueError, match="参数记录行数超过上限 1000"):
        RunComparisonReadRepository(host.context().data).list_params("project-a", ("run-a",))


def test_v3_run_comparison_repository_enforces_parameter_utf8_value_and_request_budgets():
    """验证参数值单条 UTF-8 字节与请求累计字节预算的拒绝。"""
    from backend.repositories.run_comparison_reads import RunComparisonReadRepository

    host = _host()
    _create(
        host,
        "TrackingParam",
        {"project_id": "project-a", "run_id": "run-a", "key": "中文", "value_text": "界" * 100},
        key="param-chinese",
    )
    repository = RunComparisonReadRepository(host.context().data)
    assert repository.list_params("project-a", ("run-a",))[0].value == "界" * 100

    _create(
        host,
        "TrackingParam",
        {
            "project_id": "project-a",
            "run_id": "run-a",
            "key": "too-large",
            "value_text": "界" * 21_846,
        },
        key="param-too-large",
    )
    with pytest.raises(ValueError, match="参数值 UTF-8 字节数超过上限 65536"):
        repository.list_params("project-a", ("run-a",))

    total_host = _host()
    for index in range(11):
        _create(
            total_host,
            "TrackingParam",
            {
                "project_id": "project-a",
                "run_id": "run-a",
                "key": f"large-{index}",
                "value_text": "x" * 50_000,
            },
            key=f"param-large-{index}",
        )
    with pytest.raises(ValueError, match="参数值累计 UTF-8 字节数超过上限 524288"):
        RunComparisonReadRepository(total_host.context().data).list_params("project-a", ("run-a",))


def test_v3_run_comparison_repository_fails_closed_on_detectable_same_total_page_turnover():
    """验证可检测的分页漂移（产生重复主键）时 fail-closed 拒绝。"""
    from backend.repositories.run_comparison_reads import RunComparisonReadRepository

    host = _host()
    for step in range(4):
        _create(
            host,
            "TrackingMetricSample",
            {
                "project_id": "project-a",
                "run_id": "run-a",
                "name": "loss",
                "step": step,
                "value_decimal": Decimal(step),
                "wall_time": None,
            },
            key=f"turnover-{step}",
        )
    original_call_data = host.gateway.call_data
    changed = False

    def call_data(repository: str, operation: str, request: object):
        nonlocal changed
        response = original_call_data(repository, operation, request)
        if (
            not changed
            and repository == "TrackingMetricSample"
            and operation == "list"
            and isinstance(request, DataQuery)
            and request.page == 1
        ):
            changed = True
            rows = host.gateway.declared_v3_models["TrackingMetricSample"].rows
            last = max(rows, key=lambda row: int(row["step"]))
            last["step"] = 0
            last["created_at"] = datetime(2020, 1, 1, tzinfo=timezone.utc)
        return response

    host.gateway.call_data = call_data

    # 普通 offset page 没有 snapshot/cursor；这里仅能拒绝产生重复主键的可检测漂移。
    # 不产生重复/倒序锚点的 same-total turnover 仍需由宿主快照契约解决。
    with pytest.raises(RuntimeError, match="分页包含重复记录"):
        RunComparisonReadRepository(host.context().data).list_metric_samples(
            "project-a",
            ("run-a",),
            page_size=2,
        )


def test_v3_run_comparison_repository_uses_only_the_declared_sdk_data_surface():
    """验证仓储源码仅使用声明的 SDK 数据面：无 django 导入、无反射与 ORM 调用。"""
    source_path = Path(__file__).resolve().parents[1] / "backend" / "repositories" / "run_comparison_reads.py"
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    imports = {
        alias.name
        for node in ast.walk(tree)
        if isinstance(node, (ast.Import, ast.ImportFrom))
        for alias in node.names
    }
    calls = {
        node.func.id
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
    }

    assert not {name for name in imports if name.startswith("django")}
    assert not {"getattr", "setattr", "hasattr", "get_model", "get_database"} & calls
    assert "objects" not in {node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)}
