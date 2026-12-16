from __future__ import annotations

from types import SimpleNamespace


class _Plugin:
    def __init__(self, host, objects: dict[str, bytes]) -> None:
        self.ctx = host.context()
        self.objects = objects
        self.files: dict[str, bytes] = {}
        self.started: list[dict[str, object]] = []
        self.stopped: list[str] = []
        self.enqueued: list[tuple[str, str, dict[str, object], str]] = []
        self.published: list[tuple[str, dict[str, object]]] = []
        self.audits: list[tuple[int, str, str, str]] = []
        self.running = True

    def host_storage_list(self, prefix: str):
        return tuple(key for key in self.objects if prefix in key)

    def host_storage_read(self, key: str, *, max_bytes: int | None = None):
        value = self.objects.get(key, b"")
        return value if max_bytes is None else value[:max_bytes]

    def host_storage_write(self, key: str, content: bytes, *, content_type: str):
        assert content_type == "application/gzip"
        self.objects[key] = bytes(content)
        return SimpleNamespace(key=key, size_bytes=len(content))

    def ensure_data_dir(self, path: str):
        return f"/private/{path}"

    def write_file(self, path: str, content: bytes, *, mode: str):
        assert mode == "wb"
        self.files[path] = bytes(content)
        return len(content)

    def host_start_local_service(self, service_id: str, **values):
        self.started.append({"service_id": service_id, **values})
        return SimpleNamespace(running=True)

    def host_stop_local_service(self, service_id: str):
        self.stopped.append(service_id)
        return True

    def host_get_local_service_status(self, _service_id: str):
        return SimpleNamespace(running=self.running)

    def host_enqueue_task(self, queue, task_type, payload, *, idempotency_key):
        self.enqueued.append((queue, task_type, dict(payload), idempotency_key))
        return "task-1"

    def publish_event_strict(self, event_type: str, payload: dict[str, object]):
        self.published.append((event_type, dict(payload)))

    def write_audit(self, user_id: int, action: str, module: str, content: str):
        self.audits.append((user_id, action, module, content))

    def host_create_git_source_archive(self, **_values):
        return SimpleNamespace(
            object_key="code/archive.tar.gz",
            content_hash="d" * 64,
            size_bytes=123,
            commit_sha="a" * 40,
            commit_subject="Train classifier", commit_author="Example Author",
            committed_at="2026-10-23T09:00:00+08:00",
        )

    def host_storage_head(self, key: str):
        value = self.objects.get(key)
        return None if value is None else {"size_bytes": len(value)}

    def host_storage_sha256(self, _key: str):
        return "d" * 64

    def host_storage_delete(self, key: str):
        self.objects.pop(key, None)
        return True


def test_live_v3_tensorboard_prepare_binds_only_host_ports() -> None:
    from test_v3_tensorboard_sessions import _Ports, _create, _fixture, _service
    from backend.services.workers_live_v3 import tensorboard_session_prepare_handler_v3

    host, project_id, job_id, _run_id = _fixture()
    created = _create(_service(host, _Ports()), project_id, job_id)
    object_key = f"plugin/training-core/tb-events/{job_id}/events.out.tfevents.1"
    plugin = _Plugin(host, {object_key: b"events"})

    result = tensorboard_session_prepare_handler_v3(
        plugin,
        {"session_id": created["id"]},
    )

    assert result["status"] == "active"
    assert result["event_files"] == 1
    assert plugin.started[0]["entry_point"] == "tensorboard"
    assert plugin.started[0]["cwd"].endswith(created["id"])
    assert tuple(plugin.files.values()) == (b"events",)


def test_live_v3_tensorboard_scan_rejects_unknown_payload_before_data_access() -> None:
    import pytest

    from test_v3_tensorboard_ingest import _host
    from backend.services.workers_live_v3 import tensorboard_event_parse_handler_v3

    plugin = _Plugin(_host(), {})
    with pytest.raises(ValueError, match="未知字段"):
        tensorboard_event_parse_handler_v3(plugin, {"unexpected": True})


def test_live_v3_tensorboard_sweep_requeues_missing_runtime(monkeypatch) -> None:
    from test_v3_tensorboard_sessions import NOW, _Ports, _activate, _create, _fixture, _service
    from backend.services import workers_live_v3

    monkeypatch.setattr(workers_live_v3, "system_now", lambda: NOW)

    host, project_id, job_id, _run_id = _fixture()
    created = _create(_service(host, _Ports()), project_id, job_id)
    _activate(host, created["id"])
    plugin = _Plugin(host, {})
    plugin.running = False

    result = workers_live_v3.tensorboard_session_sweep_handler_v3(plugin, {})

    assert result["requeued"] == 1
    # sweep 重放递增 prepare_attempt（0→1），幂等键带 attempt 作用域后缀。
    assert plugin.enqueued == [(
        "default",
        "training_core.tensorboard_session.prepare",
        {"session_id": created["id"]},
        f"tensorboard-session:{created['id']}:a1",
    )]


def test_live_v3_code_snapshot_materializes_through_host_archive_port() -> None:
    from test_v3_code_snapshot_materialization import _git_snapshot, _host
    from backend.services.workers_live_v3 import code_snapshot_materialize_handler_v3

    host = _host()
    _repository_id, snapshot_id = _git_snapshot(host)
    host.gateway.declared_v3_models["CodeRepository"].rows[0]["credential_ref"] = ""
    plugin = _Plugin(host, {})

    result = code_snapshot_materialize_handler_v3(plugin, {"snapshot_id": snapshot_id})

    assert result["status"] == "ready"
    assert result["object_key"] == "code/archive.tar.gz"
    assert host.gateway.declared_v3_models["CodeSnapshot"].rows[0]["status"] == "ready"


def test_live_v3_archive_worker_binds_data_and_storage_ports() -> None:
    from test_v3_archival_materialization import _facts, _host
    from backend.services.workers_live_v3 import archive_job_handler_v3

    host = _host()
    job_id = _facts(host)
    plugin = _Plugin(host, {"logs/stdout": b"out\n", "logs/stderr": b"err\n"})

    result = archive_job_handler_v3(plugin, {"job_id": job_id})

    assert result["archived"] is True
    assert plugin.objects[result["bundle_object_key"]]
    assert len(host.gateway.declared_v3_models["ExperimentArchive"].rows) == 1
    assert len(host.gateway.declared_v3_models["JobOutboxEvent"].rows) == 1


def test_live_v3_outbox_publishes_then_audits_and_enqueues_timeline() -> None:
    from test_v3_outbox_publisher import _event, _host
    from backend.services.workers_live_v3 import publish_outbox_events_handler_v3

    host = _host()
    event = _event(host)
    plugin = _Plugin(host, {})

    result = publish_outbox_events_handler_v3(plugin, {"event_id": str(event.key.id)})

    assert result == {
        "processed_count": 1,
        "published_count": 1,
        "failed_count": 0,
        "dead_lettered_count": 0,
    }
    assert plugin.published == [(
        "training.job.submitted",
        {"job_id": "job-1"},
    )]
    assert plugin.audits[0][1:3] == ("training.job.submitted", "TrainingJobs")
    assert plugin.enqueued == [(
        "default",
        "training_core.materialize_unified_timeline",
        {
            "job_id": "job-1",
            "project_id": "22222222-2222-2222-2222-222222222222",
            "limit": 1,
        },
        f"outbox-timeline:{event.key.id}",
    )]


def test_live_v3_outbox_rejects_unknown_payload_before_data_access() -> None:
    import pytest

    from test_v3_outbox_publisher import _host
    from backend.services.workers_live_v3 import publish_outbox_events_handler_v3

    plugin = _Plugin(_host(), {})
    with pytest.raises(ValueError, match="未知字段"):
        publish_outbox_events_handler_v3(plugin, {"limit": 100})
