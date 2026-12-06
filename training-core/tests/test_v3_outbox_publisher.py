from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from src.plugin_sdk.data import CreateRecord, UpdateRecord
from src.plugin_sdk.testing import FakeHost
from src.plugin_sdk.testing.fake_host import FakeHostGateway


pytestmark = pytest.mark.unit
NOW = datetime(2026, 7, 17, 12, 0, tzinfo=timezone.utc)


class _ConfirmationFailureGateway(FakeHostGateway):
    fail_confirmation = False

    def call_data(self, repository: str, operation: str, request: object):
        if (
            self.fail_confirmation and repository == "JobOutboxEvent" and operation == "update"
            and isinstance(request.payload, UpdateRecord)
            and request.payload.changes.get("published") is True
        ):
            self.fail_confirmation = False
            raise RuntimeError("injected confirmation failure")
        return super().call_data(repository, operation, request)


def _host(gateway: FakeHostGateway | None = None) -> FakeHost:
    fields = {
        "id": "uuid", "aggregate_id": "uuid", "project_id": "uuid", "event_type": "str",
        "payload_json": "json", "published": "bool", "publish_claim_token": "str",
        "publish_claimed_at": "datetime", "published_at": "datetime", "failure_count": "int",
        "last_error": "str", "last_attempted_at": "datetime", "dead_lettered_at": "datetime",
        "created_at": "datetime", "version": "int", "idempotency_key": "str",
    }
    return FakeHost(plugin_id="training-core", gateway=gateway).declare_model(
        "JobOutboxEvent",
        fields=fields,
        operations=("get", "list", "create", "update"),
        readable_fields=tuple(field for field in fields if field not in {"id", "idempotency_key"}),
        writable_fields=(
            "aggregate_id", "project_id", "event_type", "payload_json", "published",
            "publish_claim_token", "publish_claimed_at", "published_at", "failure_count",
            "last_error", "last_attempted_at", "dead_lettered_at",
        ),
        filters={
            "published": ("eq",), "dead_lettered_at": ("is_null",),
            "publish_claim_token": ("eq",),
            "publish_claimed_at": ("is_null", "lt"),
        },
        ordering=("created_at", "id"),
        version_field="version", idempotency_field="idempotency_key",
        auto_now_add_fields=("created_at",),
    )


def _event(host: FakeHost, *, key: str = "event-1"):
    return host.context().data.repository("JobOutboxEvent").create(CreateRecord({
        "aggregate_id": "11111111-1111-1111-1111-111111111111",
        "project_id": "22222222-2222-2222-2222-222222222222",
        "event_type": "training.job.submitted", "payload_json": {"job_id": "job-1"},
        "published": False, "publish_claim_token": "", "publish_claimed_at": None,
        "published_at": None, "failure_count": 0, "last_error": "",
        "last_attempted_at": None, "dead_lettered_at": None,
    }), idempotency_key=key)


def _service(host: FakeHost, published: list, *, clock, consume=lambda _event: None):
    from backend.services.outbox_publisher_v3 import (
        OutboxPublisherDependencies,
        OutboxPublisherV3Service,
    )

    token_counter = iter(range(100))
    return OutboxPublisherV3Service(host.context().data, OutboxPublisherDependencies(
        publish=lambda event_type, payload: published.append((event_type, dict(payload))),
        consume=consume,
        now=clock,
        token=lambda event_id, version: f"{event_id}:{version}:{next(token_counter)}".encode().hex()[:64].ljust(64, "0"),
        audit_replay=lambda _actor, _event: None,
        monotonic=lambda: 1.0,
    ))


def test_v3_outbox_marks_published_only_after_external_publish() -> None:
    host = _host()
    _event(host)
    observed_claim_state = []
    published = []

    def publish(event_type, payload):
        row = host.gateway.declared_v3_models["JobOutboxEvent"].rows[0]
        observed_claim_state.append((row["published"], bool(row["publish_claim_token"])))
        published.append((event_type, dict(payload)))

    from backend.services.outbox_publisher_v3 import OutboxPublisherDependencies, OutboxPublisherV3Service
    service = OutboxPublisherV3Service(host.context().data, OutboxPublisherDependencies(
        publish=publish, consume=lambda _event: None, now=lambda: NOW,
        token=lambda _event_id, _version: "a" * 64, monotonic=lambda: 1.0,
        audit_replay=lambda _actor, _event: None,
    ))
    result = service.drain()

    assert result == {
        "processed_count": 1, "published_count": 1,
        "failed_count": 0, "dead_lettered_count": 0,
    }
    assert observed_claim_state == [(False, True)]
    row = host.gateway.declared_v3_models["JobOutboxEvent"].rows[0]
    assert row["published"] is True and row["publish_claim_token"] == ""


def test_v3_outbox_failure_releases_claim_and_dead_letters_at_limit() -> None:
    host = _host()
    _event(host)
    calls = []
    from backend.services.outbox_publisher_v3 import OutboxPublisherDependencies, OutboxPublisherV3Service
    service = OutboxPublisherV3Service(host.context().data, OutboxPublisherDependencies(
        publish=lambda _event_type, _payload: calls.append(1) or (_ for _ in ()).throw(RuntimeError("down")),
        consume=lambda _event: None, now=lambda: NOW,
        token=lambda _event_id, version: str(version).zfill(64), monotonic=lambda: 1.0,
        audit_replay=lambda _actor, _event: None,
    ))

    first = service.drain(max_attempts=2)
    second = service.drain(max_attempts=2)
    assert first["failed_count"] == 1 and first["dead_lettered_count"] == 0
    assert second["failed_count"] == 1 and second["dead_lettered_count"] == 1
    row = host.gateway.declared_v3_models["JobOutboxEvent"].rows[0]
    assert row["published"] is False and row["publish_claim_token"] == ""
    assert row["dead_lettered_at"] == NOW and len(calls) == 2


def test_v3_outbox_confirmation_crash_is_recovered_after_claim_timeout() -> None:
    gateway = _ConfirmationFailureGateway(plugin_id="training-core")
    host = _host(gateway)
    _event(host)
    current = [NOW]
    published = []
    service = _service(host, published, clock=lambda: current[0])
    gateway.fail_confirmation = True

    with pytest.raises(RuntimeError, match="confirmation"):
        service.drain(claim_timeout_seconds=120)
    row = host.gateway.declared_v3_models["JobOutboxEvent"].rows[0]
    assert row["published"] is False and row["publish_claim_token"]

    current[0] = NOW + timedelta(seconds=121)
    recovered = service.drain(claim_timeout_seconds=120)
    assert recovered["published_count"] == 1
    assert len(published) == 2
    assert row["published"] is True and row["publish_claim_token"] == ""


def test_v3_outbox_dead_letter_replay_requires_superuser_and_resets_state() -> None:
    from backend.dtos import ActorContext
    from backend.exceptions import Forbidden
    from backend.services.outbox_publisher_v3 import (
        OutboxPublisherDependencies,
        OutboxPublisherV3Service,
    )

    host = _host()
    event = _event(host)
    row = host.gateway.declared_v3_models["JobOutboxEvent"].rows[0]
    row.update({"failure_count": 5, "last_error": "down", "dead_lettered_at": NOW})
    audits = []
    service = OutboxPublisherV3Service(host.context().data, OutboxPublisherDependencies(
        publish=lambda _event_type, _payload: None, consume=lambda _event: None,
        now=lambda: NOW, token=lambda _event_id, _version: "a" * 64,
        audit_replay=lambda actor, replayed: audits.append((actor.user_id, replayed.id)),
        monotonic=lambda: 1.0,
    ))

    with pytest.raises(Forbidden):
        service.replay_dead_letter(ActorContext(user_id=7), event.key.id)
    replayed = service.replay_dead_letter(
        ActorContext(user_id=1, is_superuser=True), event.key.id,
    )
    assert replayed.failure_count == 0 and replayed.dead_lettered_at is None
    assert replayed.last_error == "" and audits == [(1, str(event.key.id))]
