from __future__ import annotations

import pytest


def _status(**overrides):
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
    from backend.exceptions import WorkspaceValidationError
    from backend.services.runtime_events import _activity_status

    with pytest.raises(WorkspaceValidationError):
        _activity_status(value)


def test_runtime_activity_status_accepts_only_minimized_counts_and_booleans():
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
