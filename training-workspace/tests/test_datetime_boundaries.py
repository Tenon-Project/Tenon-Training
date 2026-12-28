from datetime import datetime, timezone
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest


def test_workspace_datetime_boundaries_interpret_naive_values_in_system_timezone():
    """验证工作区服务中无时区时间值按系统时区解释并转换为 UTC"""
    from backend.exceptions import WorkspaceProtocolError
    from backend.services import access, capability, image_rollout, lifecycle, runtime_events

    naive = datetime(2025, 1, 1, 8, 0)
    expected_utc = datetime(2025, 1, 1, 0, 0, tzinfo=timezone.utc)
    with patch("src.plugin_sdk.time.system_time_zone", return_value=ZoneInfo("Asia/Shanghai")):
        assert lifecycle._utc_aware(naive) == expected_utc
        assert access._utc_aware(naive) == expected_utc
        assert image_rollout._utc_aware(naive) == expected_utc
        with pytest.raises(WorkspaceProtocolError, match="expiry"):
            capability._aware("2025-01-01T08:00:00", "expiry")
        assert capability._aware("2025-01-01T08:00:00+08:00", "expiry") == expected_utc
        assert runtime_events._lease_instant("2025-01-01T08:00:00") == expected_utc
        assert runtime_events._comparison_clock(naive) == expected_utc
