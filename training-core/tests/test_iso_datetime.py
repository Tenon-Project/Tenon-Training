"""ISO 8601 时间解析测试，覆盖时区偏移、Zulu 后缀与系统时区兜底。"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import patch
from zoneinfo import ZoneInfo


def test_parse_iso_datetime_accepts_offset_and_zulu_timestamp_only():
    """带偏移量与 Zulu 后缀的时间戳被正确解析，纯日期与非法串返回 None。"""
    from backend.iso_datetime import parse_iso_datetime

    assert parse_iso_datetime("2026-07-14T09:30:00+08:00") == datetime(
        2026, 7, 14, 9, 30, tzinfo=timezone(timedelta(hours=8)),
    )
    assert parse_iso_datetime("2026-07-14T01:30:00Z") == datetime(
        2026, 7, 14, 1, 30, tzinfo=timezone.utc,
    )
    assert parse_iso_datetime("2026-07-14") is None
    assert parse_iso_datetime("not-a-datetime") is None


def test_parse_iso_datetime_interprets_naive_input_in_system_timezone():
    """无时区的输入按系统时区解释，而不是当作 UTC。"""
    from backend.iso_datetime import parse_iso_datetime

    with patch('src.plugin_sdk.time.system_time_zone', return_value=ZoneInfo('Asia/Shanghai')):
        parsed = parse_iso_datetime('2026-07-14T09:30:00')

    assert parsed == datetime(2026, 7, 14, 9, 30, tzinfo=ZoneInfo('Asia/Shanghai'))
