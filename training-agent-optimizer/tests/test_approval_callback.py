"""Tests for approval callback replay of gated agent writes."""

from unittest.mock import MagicMock


def test_approval_callback_replays_approved_submit(monkeypatch):
    from backend.services import approval_callback as cb

    plugin = MagicMock()
    requests = (
        {
            "approval_id": "appr-1",
            "subject_type": "training.submit_job",
            "pending_context": {
                "operation": "training.submit_job",
                "args": {"project_id": "proj-1", "name": "job"},
                "actor_context": {"user_id": 1},
            },
        },
    )
    calls = []

    monkeypatch.setattr(cb, "get_plugin", lambda plugin_id: plugin)
    monkeypatch.setattr(cb.approval_service, "list_approved_unresumed", lambda **kwargs: requests)
    monkeypatch.setattr(cb.approval_service, "mark_resumed", lambda approval_id: calls.append(approval_id) or True)
    monkeypatch.setattr(cb, "execute_approved_operation", lambda *args: {"success": True, "job": {"id": "job-1"}})

    result = cb.approval_callback_handler({"limit": 5})

    assert result["success"] is True
    assert result["processed"] == 1
    assert result["replayed"] == 1
    assert calls == ["appr-1"]


def test_approval_callback_does_not_mark_failed_replay(monkeypatch):
    from backend.services import approval_callback as cb

    request = {
        "approval_id": "appr-2",
        "subject_type": "training.kill_job",
        "pending_context": {
            "operation": "training.kill_job",
            "args": {"job_id": "job-missing"},
            "actor_context": {"user_id": 1},
        },
    }

    monkeypatch.setattr(cb, "get_plugin", lambda plugin_id: MagicMock())
    monkeypatch.setattr(cb.approval_service, "list_approved_unresumed", lambda **kwargs: (request,))
    monkeypatch.setattr(cb.approval_service, "mark_resumed", lambda approval_id: (_ for _ in ()).throw(AssertionError("must not mark")))
    monkeypatch.setattr(cb, "execute_approved_operation", lambda *args: {"success": False, "error": "job_not_found"})

    result = cb.approval_callback_handler({})

    assert result["success"] is False
    assert result["failed"] == 1
    assert result["details"][0]["error"] == "job_not_found"


def test_approval_callback_skips_already_resumed_race(monkeypatch):
    from backend.services import approval_callback as cb

    request = {
        "approval_id": "appr-3",
        "subject_type": "training.submit_job",
        "pending_context": {
            "operation": "training.submit_job",
            "args": {"project_id": "proj-1", "name": "job"},
            "actor_context": {"user_id": 1},
        },
    }

    monkeypatch.setattr(cb, "get_plugin", lambda plugin_id: MagicMock())
    monkeypatch.setattr(cb.approval_service, "list_approved_unresumed", lambda **kwargs: (request,))
    monkeypatch.setattr(cb.approval_service, "mark_resumed", lambda approval_id: False)
    monkeypatch.setattr(cb, "execute_approved_operation", lambda *args: {"success": True})

    result = cb.approval_callback_handler({})

    assert result["success"] is True
    assert result["replayed"] == 0
    assert result["skipped"] == 1
    assert result["details"][0]["error"] == "already_resumed_or_unavailable"


def test_approval_callback_returns_plugin_unavailable(monkeypatch):
    from backend.services import approval_callback as cb

    monkeypatch.setattr(cb, "get_plugin", lambda plugin_id: (_ for _ in ()).throw(RuntimeError("missing")))

    result = cb.approval_callback_handler({})

    assert result["success"] is False
    assert result["error"] == "plugin_unavailable"
