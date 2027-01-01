"""worker 实时处理器（live v3）的宿主端口绑定测试。

用替身插件对象验证 TensorBoard 会话、代码快照、归档与 outbox 发布处理器
只经宿主声明的存储/服务/任务/审计端口工作，并在触达数据层前拒绝未知字段。
"""

from __future__ import annotations

from types import SimpleNamespace


class _Plugin:
    """记录全部宿主端口调用的插件替身，用于断言处理器的副作用边界。"""

    def __init__(self, host, objects: dict[str, bytes]) -> None:
        """绑定宿主上下文并准备初始对象存储内容与调用记录容器。"""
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
        """按前缀子串匹配返回对象键列表。"""
        return tuple(key for key in self.objects if prefix in key)

    def host_storage_list_page(self, prefix, *, cursor=None, limit=1000):
        keys = sorted(key for key in self.host_storage_list(prefix) if cursor is None or key > cursor)
        return {"items": [{"key": key} for key in keys[:limit]],
                "next_cursor": keys[limit - 1] if len(keys) > limit else None}

    def host_storage_read(self, key: str, *, max_bytes: int | None = None):
        """读取对象内容，缺失时返回空字节，可按 max_bytes 截断。"""
        value = self.objects.get(key, b"")
        return value if max_bytes is None else value[:max_bytes]

    def host_storage_write(self, key: str, content: bytes, *, content_type: str):
        """写入对象并强制校验 content_type 必须是 gzip。"""
        assert content_type == "application/gzip"
        self.objects[key] = bytes(content)
        return SimpleNamespace(key=key, size_bytes=len(content))

    def ensure_data_dir(self, path: str):
        """把插件内路径映射为宿主私有目录路径。"""
        return f"/private/{path}"

    def write_file(self, path: str, content: bytes, *, mode: str):
        """以二进制模式写入本地文件并强制校验 mode。"""
        assert mode == "wb"
        self.files[path] = bytes(content)
        return len(content)

    def host_start_local_service(self, service_id: str, **values):
        """记录一次本地服务启动参数并返回运行中的句柄。"""
        self.started.append({"service_id": service_id, **values})
        return SimpleNamespace(running=True)

    def host_stop_local_service(self, service_id: str):
        """记录被停止的本地服务标识。"""
        self.stopped.append(service_id)
        return True

    def host_get_local_service_status(self, _service_id: str):
        """返回由 running 开关决定的服务状态。"""
        return SimpleNamespace(running=self.running)

    def host_enqueue_task(self, queue, task_type, payload, *, idempotency_key):
        """记录入队的队列、任务类型、载荷与幂等键。"""
        self.enqueued.append((queue, task_type, dict(payload), idempotency_key))
        return "task-1"

    def publish_event_strict(self, event_type: str, payload: dict[str, object]):
        """记录发布的域事件类型与载荷。"""
        self.published.append((event_type, dict(payload)))

    def write_audit(self, user_id: int, action: str, module: str, content: str):
        """记录一条审计条目。"""
        self.audits.append((user_id, action, module, content))

    def host_create_git_source_archive(self, **_values):
        """返回固定的 Git 源码归档元数据，不执行真实打包。"""
        return SimpleNamespace(
            object_key="code/archive.tar.gz",
            content_hash="d" * 64,
            size_bytes=123,
            commit_sha="a" * 40,
            commit_subject="Train classifier", commit_author="Example Author",
            committed_at="2026-10-23T09:00:00+08:00",
        )

    def host_storage_head(self, key: str):
        """返回对象大小元数据，对象不存在时返回 None。"""
        value = self.objects.get(key)
        return None if value is None else {"size_bytes": len(value)}

    def host_storage_sha256(self, _key: str):
        """返回固定的 64 位十六进制摘要占位值。"""
        return "d" * 64

    def host_storage_delete(self, key: str):
        """删除对象，缺失时也不报错。"""
        self.objects.pop(key, None)
        return True


def test_live_v3_tensorboard_prepare_binds_only_host_ports() -> None:
    """验证 prepare 处理器只经宿主端口拉起 TensorBoard 并落地事件文件。"""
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
    """验证事件解析处理器在访问数据前拒绝含未知字段的载荷。"""
    import pytest

    from test_v3_tensorboard_ingest import _host
    from backend.services.workers_live_v3 import tensorboard_event_parse_handler_v3

    plugin = _Plugin(_host(), {})
    with pytest.raises(ValueError, match="未知字段"):
        tensorboard_event_parse_handler_v3(plugin, {"unexpected": True})


def test_live_v3_tensorboard_sweep_requeues_missing_runtime(monkeypatch) -> None:
    """验证巡检发现运行时缺失时以带尝试序号的幂等键重新入队。"""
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
    """验证代码快照经宿主 Git 归档端口物化并把快照置为 ready。"""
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
    """验证归档 worker 同时绑定数据与存储端口，产出归档记录与事件。"""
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
    """验证 outbox 发布后依次写审计并入队统一时间线物化任务。"""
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
    """验证 outbox 发布处理器在访问数据前拒绝含未知字段的载荷。"""
    import pytest

    from test_v3_outbox_publisher import _host
    from backend.services.workers_live_v3 import publish_outbox_events_handler_v3

    plugin = _Plugin(_host(), {})
    with pytest.raises(ValueError, match="未知字段"):
        publish_outbox_events_handler_v3(plugin, {"limit": 100})
