"""Job 遥测 SSE 票据端点（权限/IDOR/未知字段/UUID 规范化）与事件推送测试。"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

pytestmark = pytest.mark.unit

_TRAINING_CORE_ROOT = Path(__file__).resolve().parents[2]
if str(_TRAINING_CORE_ROOT) not in sys.path:
    sys.path.insert(0, str(_TRAINING_CORE_ROOT))

from backend.api.jobs import get_job_telemetry_stream_ticket  # noqa: E402
from backend.dtos import ActorContext  # noqa: E402
from backend.exceptions import IDORError, ValidationError  # noqa: E402
from backend.services import job_telemetry_stream  # noqa: E402


@pytest.fixture(autouse=True)
def _current_backend_modules():
    """Use the same runtime module namespace after fixture-level backend rebinding."""
    import importlib
    global get_job_telemetry_stream_ticket, ActorContext, IDORError, ValidationError, job_telemetry_stream
    jobs = importlib.import_module("backend.api.jobs")
    job_telemetry_stream = importlib.import_module("backend.services.job_telemetry_stream")
    get_job_telemetry_stream_ticket = jobs.get_job_telemetry_stream_ticket
    ActorContext = job_telemetry_stream._assert_actor_authorized.__globals__["ActorContext"]
    IDORError = job_telemetry_stream.IDORError
    ValidationError = job_telemetry_stream.ValidationError
    yield


class _FakeRequest:
    def __init__(self, *, user_id=1, is_superuser=False, anonymous=False, body=b"{}", query=None):
        principal = SimpleNamespace(
            user_id=0 if anonymous else user_id,
            username="" if anonymous else f"u{user_id}",
            is_superuser=False if anonymous else is_superuser,
            is_anonymous=anonymous,
        )
        self.context = SimpleNamespace(principal=principal)
        self.jwt_payload = None
        self.body = body
        self.data = json.loads(body)
        self.GET = dict(query or {})
        self.META = {}


class _FakePlugin:
    def __init__(self):
        self.opened: list[tuple[str, dict]] = []
        self.pushed: list[tuple[str, str, dict]] = []
        self.tickets: list[tuple[str, dict]] = []
        self.ctx = SimpleNamespace(data=object())

    def host_open_realtime_stream(self, stream_id: str, **kwargs):
        self.opened.append((stream_id, kwargs))

    def host_issue_stream_subscription_ticket(self, stream_id: str, actor: dict):
        self.tickets.append((stream_id, actor))
        return SimpleNamespace(
            url=f"/api/plugins/training-core/streams/{stream_id}/sse?ws_ticket=tok-1",
            expires_at=9_999_999_999,
        )

    def host_push_realtime_event(self, stream_id: str, event_type: str, data: dict):
        self.pushed.append((stream_id, event_type, data))


def _patch_job_and_member(
    monkeypatch,
    *,
    plugin,
    is_member: bool,
    stored_job_id: str = "11111111-1111-4111-8111-111111111111",
):
    job = SimpleNamespace(id=stored_job_id, project_id="proj-1", submitted_by_user_id=7)
    monkeypatch.setattr(job_telemetry_stream, "_plugin", lambda: plugin)
    monkeypatch.setattr(
        job_telemetry_stream.JobQueryRepository,
        "get",
        lambda self, job_id: job if str(job_id).replace("-", "") == stored_job_id.replace("-", "") else None,
    )

    def _require_member(self, project_id, *, user_id):
        if not is_member:
            raise PermissionError("not a member")

    monkeypatch.setattr(job_telemetry_stream.ProjectAccessRepository, "require_member", _require_member)
    return job


def test_telemetry_ticket_rejects_anonymous_and_non_member_idor(monkeypatch):
    plugin = _FakePlugin()
    job = _patch_job_and_member(monkeypatch, plugin=plugin, is_member=False)

    # Anonymous and unverified service actor calls raise IDORError
    with pytest.raises(IDORError):
        job_telemetry_stream.issue_job_telemetry_stream_ticket(ActorContext(user_id=0), job.id)
    with pytest.raises(IDORError):
        job_telemetry_stream.issue_job_telemetry_stream_ticket(
            ActorContext(user_id=0, service_caller_plugin_id="forged-plugin"),
            job.id,
        )

    # Unauthenticated HTTP request returns 401
    unauth_resp = get_job_telemetry_stream_ticket(_FakeRequest(anonymous=True), job.id)
    assert unauth_resp.status_code == 401

    # Non-member HTTP request returns 403
    idor_resp = get_job_telemetry_stream_ticket(_FakeRequest(user_id=99), job.id)
    assert idor_resp.status_code == 403
    assert plugin.tickets == []


def test_telemetry_ticket_missing_job_and_superuser_bypass(monkeypatch):
    plugin = _FakePlugin()
    job = _patch_job_and_member(monkeypatch, plugin=plugin, is_member=False)

    missing_resp = get_job_telemetry_stream_ticket(
        _FakeRequest(user_id=1, is_superuser=True),
        "22222222-2222-4222-8222-222222222222",
    )
    assert missing_resp.status_code == 404

    su_resp = get_job_telemetry_stream_ticket(_FakeRequest(user_id=1, is_superuser=True), job.id)
    assert su_resp.status_code == 200
    assert len(plugin.tickets) == 1


def test_telemetry_ticket_allows_project_member_canonicalizes_uuid_and_rejects_unknown_fields(monkeypatch):
    plugin = _FakePlugin()
    # SQLite stores 32-char hex without hyphens; stream_id must normalize to hyphenated UUID
    _patch_job_and_member(
        monkeypatch,
        plugin=plugin,
        is_member=True,
        stored_job_id="11111111111141118111111111111111",
    )
    hyphenated = "11111111-1111-4111-8111-111111111111"

    bad_body_resp = get_job_telemetry_stream_ticket(
        _FakeRequest(user_id=7, body=json.dumps({"unexpected": 1}).encode()),
        hyphenated,
    )
    assert bad_body_resp.status_code == 400

    bad_query_resp = get_job_telemetry_stream_ticket(
        _FakeRequest(user_id=7, query={"extra": "1"}),
        hyphenated,
    )
    assert bad_query_resp.status_code == 400

    ok_resp = get_job_telemetry_stream_ticket(_FakeRequest(user_id=7), hyphenated)
    assert ok_resp.status_code == 200
    payload = json.loads(ok_resp.content.decode("utf-8"))
    data = payload.get("data", payload)
    assert data["stream_id"] == f"jobs/{hyphenated}/telemetry"
    assert "/sse?ws_ticket=tok-1" in data["url"]
    assert plugin.opened[0][1]["shared"] is True
    assert plugin.opened[0][1]["transport"] == "sse"


def test_publish_job_telemetry_update_canonicalizes_uuid_and_validates_kind(monkeypatch):
    plugin = _FakePlugin()
    monkeypatch.setattr(job_telemetry_stream, "_plugin", lambda: plugin)

    with pytest.raises(ValidationError):
        job_telemetry_stream.publish_job_telemetry_update(
            "11111111-1111-4111-8111-111111111111",
            kind="invalid",  # type: ignore[arg-type]
        )

    job_telemetry_stream.publish_job_telemetry_update(
        "11111111111141118111111111111111",
        owner_user_id=7,
        kind="resource",
        ts_ms=1700000000000,
    )
    assert len(plugin.pushed) == 1
    stream_id, event_type, data = plugin.pushed[0]
    assert stream_id == "jobs/11111111-1111-4111-8111-111111111111/telemetry"
    assert event_type == "training.telemetry.updated"
    assert data == {
        "job_id": "11111111-1111-4111-8111-111111111111",
        "kind": "resource",
        "ts_ms": 1700000000000,
    }


def test_publish_outbox_job_telemetry_maps_state_timeline_and_artifacts(monkeypatch):
    plugin = _FakePlugin()
    monkeypatch.setattr(job_telemetry_stream, "_plugin", lambda: plugin)
    job_id = "11111111-1111-4111-8111-111111111111"

    job_telemetry_stream.publish_outbox_job_telemetry(
        "training.job.state_changed",
        {"job_id": job_id, "actor_user_id": 5},
        aggregate_id=job_id,
    )
    job_telemetry_stream.publish_outbox_job_telemetry(
        "training.observed.scheduler.job.completed",
        {"job_id": job_id},
        aggregate_id=job_id,
    )
    job_telemetry_stream.publish_outbox_job_telemetry(
        "training.artifact.registered",
        {"job_id": job_id, "artifact_id": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"},
        aggregate_id="aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
    )
    job_telemetry_stream.publish_outbox_job_telemetry(
        "training.checkpoint.marked",
        {"job_id": job_id, "checkpoint_id": "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"},
        aggregate_id="bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb",
    )
    job_telemetry_stream.publish_outbox_job_telemetry(
        "training.model.version.registered",
        {"job_id": job_id, "model_version_id": "cccccccc-cccc-4ccc-8ccc-cccccccccccc"},
        aggregate_id="cccccccc-cccc-4ccc-8ccc-cccccccccccc",
    )
    job_telemetry_stream.publish_outbox_job_telemetry(
        "training.job.diagnosis.updated",
        {"job_id": job_id},
        aggregate_id=job_id,
    )
    job_telemetry_stream.publish_outbox_job_telemetry(
        "training.evaluation.registered",
        {"job_id": job_id, "evaluation_id": "eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee"},
        aggregate_id="eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee",
    )
    # Non-job artifact event without payload.job_id must not use aggregate_id
    job_telemetry_stream.publish_outbox_job_telemetry(
        "training.artifact.registered",
        {"artifact_id": "dddddddd-dddd-4ddd-8ddd-dddddddddddd"},
        aggregate_id="dddddddd-dddd-4ddd-8ddd-dddddddddddd",
    )
    # Unrelated event ignored
    job_telemetry_stream.publish_outbox_job_telemetry(
        "training.project.created",
        {"project_id": "proj-1"},
        aggregate_id="proj-1",
    )

    pushed_kinds = [(stream_id, data["kind"]) for stream_id, _ev, data in plugin.pushed]
    assert pushed_kinds == [
        (f"jobs/{job_id}/telemetry", "state"),
        (f"jobs/{job_id}/telemetry", "timeline"),
        (f"jobs/{job_id}/telemetry", "timeline"),
        (f"jobs/{job_id}/telemetry", "artifact"),
        (f"jobs/{job_id}/telemetry", "artifact"),
        (f"jobs/{job_id}/telemetry", "timeline"),
        (f"jobs/{job_id}/telemetry", "artifact"),
        (f"jobs/{job_id}/telemetry", "timeline"),
        (f"jobs/{job_id}/telemetry", "artifact"),
    ]

def test_ordinary_technical_events_do_not_trigger_main_state_refresh_but_failures_remain(monkeypatch):
    plugin = _FakePlugin()
    monkeypatch.setattr(job_telemetry_stream,"_plugin",lambda:plugin)
    job_id="11111111-1111-4111-8111-111111111111"
    for kind in ("training.job.reliable_log.committed","training.job.guarded_artifact.write_intent","training.job.guarded_platform_log.write_intent"):
        job_telemetry_stream.publish_outbox_job_telemetry(kind,{"job_id":job_id},aggregate_id=job_id)
    assert plugin.pushed==[]
    job_telemetry_stream.publish_outbox_job_telemetry("training.job.guarded_artifact.write_intent",{"job_id":job_id},aggregate_id=job_id,failure_count=1)
    assert [data["kind"] for _,_,data in plugin.pushed]==["state","timeline"]
