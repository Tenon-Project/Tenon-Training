"""时区处理辅助函数测试。

验证核心服务模块（timeline/outbox/dead-letter/auto_retry/reconciler 等）
只使用公共时区辅助函数而不引入 django.utils.timezone 私有时钟，且对
naive ISO 时间输入按系统默认时区解释为 aware UTC。
"""
from datetime import datetime, timezone as utc
from pathlib import Path
from types import SimpleNamespace

from django.test import override_settings
from django.utils import timezone


TIMELINE_SOURCE = (
    Path(__file__).parents[1] / "backend" / "services" / "timeline.py"
)
OUTBOX_SOURCE = (
    Path(__file__).parents[1] / "backend" / "services" / "outbox.py"
)
OUTBOX_DEAD_LETTER_SCANNER_SOURCE = (
    Path(__file__).parents[1]
    / "backend"
    / "services"
    / "outbox_dead_letter_scanner.py"
)
AUTO_RETRY_SOURCE = (
    Path(__file__).parents[1] / "backend" / "services" / "auto_retry.py"
)
RECONCILER_SOURCE = (
    Path(__file__).parents[1] / "backend" / "services" / "reconciler.py"
)


def test_timeline_uses_public_time_helpers_only():
    """验证 timeline 模块不直接导入 django timezone 与 dateparse 私有工具。"""
    source = TIMELINE_SOURCE.read_text(encoding="utf-8")

    assert "from django.utils import timezone" not in source
    assert "from django.utils.dateparse import parse_datetime" not in source


def test_outbox_uses_public_time_helpers_only():
    """验证 outbox 模块不直接导入 django timezone 私有工具。"""
    source = OUTBOX_SOURCE.read_text(encoding="utf-8")

    assert "from django.utils import timezone" not in source


def test_outbox_dead_letter_scanner_uses_public_time_helpers_only():
    """验证死信扫描器模块不直接导入 django timezone 私有工具。"""
    source = OUTBOX_DEAD_LETTER_SCANNER_SOURCE.read_text(encoding="utf-8")

    assert "from django.utils import timezone" not in source


def test_auto_retry_uses_public_time_helper_only():
    """验证 auto_retry 模块使用公共 system_now 而非 django timezone。"""
    source = AUTO_RETRY_SOURCE.read_text(encoding="utf-8")

    assert "from django.utils import timezone" not in source
    assert "from src.plugin_sdk.time import system_now" in source


def test_auto_retry_default_clock_uses_public_aware_helper(monkeypatch):
    """验证 auto_retry 默认时钟返回 aware 时间且重试到期计算使用同一时钟。"""
    from backend.services import auto_retry

    assert timezone.is_aware(auto_retry.system_now())

    fixed_now = datetime(2026, 7, 15, 9, 30, tzinfo=utc.utc)
    clock_calls = []

    def clock():
        clock_calls.append(fixed_now)
        return fixed_now

    monkeypatch.setattr(auto_retry, "system_now", clock)

    row = SimpleNamespace(
        backoff_seconds=0,
        retry_attempt=0,
        state_changed_at=None,
        finished_at=None,
        submitted_at=None,
    )
    assert auto_retry._retry_due_at(row) == fixed_now
    assert all(timezone.is_aware(value) for value in clock_calls)
    assert clock_calls == [fixed_now]


def test_reconciler_uses_public_time_helper_only():
    """验证 reconciler 模块使用公共 system_now 而非 django timezone。"""
    source = RECONCILER_SOURCE.read_text(encoding="utf-8")

    assert "from django.utils import timezone" not in source
    assert "from src.plugin_sdk.time import system_now" in source


def test_reconciler_handler_uses_one_public_aware_clock(monkeypatch):
    """验证对账处理器单次调用只读取一次公共 aware 时钟并透传给 reconcile。"""
    from backend.services import reconciler, workers_live_v3

    assert timezone.is_aware(reconciler.system_now())

    fixed_now = datetime(2026, 7, 15, 11, 45, tzinfo=utc.utc)
    clock_calls = []
    reconcile_calls = []

    def clock():
        clock_calls.append(fixed_now)
        return fixed_now

    class Service:
        def reconcile(self, payload, *, now):
            reconcile_calls.append((payload, now))
            return {"checked_count": 0}

    plugin = object()
    monkeypatch.setattr(workers_live_v3, "system_now", clock)
    monkeypatch.setattr(workers_live_v3, "reconciler_service_v3", lambda *_args, **_kwargs: Service())

    result = workers_live_v3.reconcile_job_states_handler_v3(plugin, {})

    assert result == {"checked_count": 0}
    assert clock_calls == [fixed_now]
    assert reconcile_calls == [({}, fixed_now)]


def test_tensorboard_wall_time_is_aware_utc():
    """验证 TensorBoard 墙钟时间转换结果为 UTC aware 时间。"""
    from backend.services import tensorboard_ingest

    value = tensorboard_ingest._wall_time_to_aware(1_700_000_000.0)

    assert timezone.is_aware(value)
    assert value.tzinfo == utc.utc


def test_tensorboard_session_clock_is_aware():
    """验证 TensorBoard 会话公共时钟返回 aware 时间。"""
    from src.plugin_sdk.time import system_now

    assert timezone.is_aware(system_now())


def test_pipeline_does_not_reintroduce_a_private_clock():
    """验证 pipeline 模块未重新引入私有 _now 时钟。"""
    from backend.services import pipeline

    assert "_now" not in pipeline.__dict__


def test_timeline_interprets_naive_iso_input_in_default_timezone():
    """验证 timeline 对 naive ISO 输入按系统默认时区解释为 aware。"""
    from backend.services import timeline

    value = timeline._datetime_from_item('2024-01-01T08:00:00')

    assert value == timezone.make_aware(
        datetime(2024, 1, 1, 8, 0),
        timezone.get_default_timezone(),
    )


def test_gpu_query_interprets_naive_iso_input_in_system_timezone():
    """验证 GPU 查询对 naive ISO 输入按系统时区解释为毫秒时间戳。"""
    from backend.services.job_query import _coerce_to_ms
    from src.plugin_sdk.time import ensure_aware_datetime

    expected = ensure_aware_datetime(datetime(2024, 7, 14, 12, 0))

    assert _coerce_to_ms("2024-07-14T12:00:00") == int(expected.timestamp() * 1000)


def test_tracking_interprets_naive_wall_time_in_system_timezone():
    """验证 tracking 对 naive wall_time 按系统时区解释为 aware 时间。"""
    from backend.services.tracking import _datetime_value
    from src.plugin_sdk.time import ensure_aware_datetime

    expected = ensure_aware_datetime(datetime(2024, 7, 14, 12, 0))

    assert _datetime_value("2024-07-14T12:00:00", "wall_time") == expected
