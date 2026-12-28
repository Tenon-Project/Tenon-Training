"""校验运行时活动状态入参的最小化契约：未知字段、越界计数与非法取值一律拒绝。"""

from __future__ import annotations

import pytest


def _status(**overrides):
    """构造一份全零基线的活动状态字典，并按关键字覆盖指定字段。

    Args:
        **overrides: 需要覆盖基线值的字段名与取值。

    Returns:
        dict: 合并覆盖项后的活动状态字典。
    """
    value = {
        "dirty_state": "clean",
        "unsaved_file_count": 0,
        "git_change_count": 0,
        "active_terminal_count": 0,
        "active_task_count": 0,
        "debug_active": False,
    }
    value.update(overrides)
    return value


@pytest.mark.parametrize(
    "value",
    (
        _status(file_names=["secret.env"]),
        _status(unsaved_file_count=-1),
        _status(git_change_count=1_000_001),
        _status(dirty_state="clean", git_change_count=1),
        _status(dirty_state="dirty"),
        _status(debug_active="yes"),
        _status(dirty_state="modified"),
    ),
)
def test_runtime_activity_status_rejects_content_unknown_fields_and_invalid_counts(value):
    """验证附带文件名字段、负计数、超限变更数、状态与计数矛盾及非布尔标记均被拒。"""
    from backend.exceptions import WorkspaceValidationError
    from backend.services.runtime_events import _activity_status

    with pytest.raises(WorkspaceValidationError):
        _activity_status(value)


def test_runtime_activity_status_accepts_only_minimized_counts_and_booleans():
    """验证仅含最小化计数与布尔标记的合法状态原样通过校验。"""
    from backend.services.runtime_events import _activity_status

    value = _status(
        dirty_state="dirty",
        unsaved_file_count=2,
        git_change_count=4,
        active_terminal_count=1,
        active_task_count=3,
        debug_active=True,
    )

    assert _activity_status(value) == value
