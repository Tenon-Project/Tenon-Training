"""按需启用的 PostgreSQL 与专用 RustFS 受保护日志集成测试。"""

import base64
from hashlib import sha256
import json
import os
from dataclasses import replace

import pytest
from django.test import override_settings

from src.apps.plugin.core.guarded_object_factory import guarded_storage_for_owner
from src.apps.plugin.core.guarded_object_storage import GuardedStorageUnavailable
from src.apps.plugin.core.guarded_object_storage import canonical_policy_digest, required_bucket_policy
from backend.dtos import ActorContext
from backend.exceptions import Conflict, IDORError
from backend.reliable_log_keys import PLATFORM_LOG_INTENT_EVENT
from backend.services.guarded_platform_logs import GuardedPlatformLogStore
from backend.services.log_ingest_v3 import LogIngestV3Service
from backend.services.reliable_logs import ReliableFrame, ReliableOutputScope
from backend.repositories.log_ingest import LogIngestRepository
from test_guarded_owned_purge_db import _client, _facts, F
from test_reliable_logs import Ports


pytestmark = pytest.mark.django_db(transaction=True)


@pytest.mark.parametrize("runner_kind", ["venv", "docker"])
def test_disabled_cannot_downgrade_then_exact_prep_and_formal_retry_commits(runner_kind):
    """受保护日志在关闭时拒绝降级写入，开启后按精确摘要提交并支持翻页与重试。"""
    endpoint = os.getenv("TEST_GUARDED_LOG_S3_ENDPOINT")
    if not endpoint:
        pytest.skip("dedicated isolated guarded RustFS fixture absent")
    bucket = "tenon-guarded-logs-fixture"
    cfg = {
        "ENABLED": True, "ENDPOINT": endpoint, "BUCKET": bucket,
        "ACCESS_KEY": "fixture-guarded", "SECRET_KEY": "fixture-guarded-password",
        "POLICY_SHA256": canonical_policy_digest(json.dumps(required_bucket_policy(bucket))),
        "OWNER_QUOTAS_JSON": json.dumps({"training-core": {
            "max_bytes": 16 * 1024 * 1024, "max_keys": 1024, "max_object_bytes": 1024 * 1024,
        }}),
    }
    generic = {"BUCKET": "fixture-generic", "ACCESS_KEY": "fixture-root", "SECRET_KEY": "fixture-root-password"}
    project, _exp, job = _facts("dispatching")
    job.runner_exec_handle = "dispatch-" + "a" * 64
    job.runner_kind = runner_kind
    job.save(update_fields=["runner_exec_handle", "runner_kind"])
    handle = job.runner_exec_handle
    job_id = str(job.id)
    prep = b'[TENON_PREP_V1] {"stage":"code"}\n' if runner_kind == "venv" else \
        b'[TENON_PREP_V1] {"stage":"docker_code_requested"}\n'
    formal = b"actual training stdout\n"
    frame = ReliableFrame.parse(job_id, handle, "node-1", runner_kind,
        sequence=0, stream="stdout", stream_offset=0,
        prefix_length=0, prefix_digest=sha256(b"").hexdigest(),
        tail_digest=sha256(formal).hexdigest(), raw_digest=sha256(formal).hexdigest(),
        data_base64=base64.b64encode(formal).decode())

    def generic_forbidden(*args, **kwargs):
        """断言受保护日志绝不走通用对象存储通道。

        Args:
            *args: 未使用的位置参数。
            **kwargs: 未使用的关键字参数。

        Raises:
            AssertionError: 一旦有调用即说明发生了降级写入。
        """
        raise AssertionError("protected log attempted generic storage")

    def write(key, body, digest):
        """经属主受保护端口写入不可变对象。

        Args:
            key: 对象键。
            body: 对象内容。
            digest: 期望的 SHA-256 摘要。

        Returns:
            写入结果对象。
        """
        return guarded_storage_for_owner("training-core").write_immutable(key, body, expected_sha256=digest)

    read_keys = []

    def read(key, digest, size):
        """经属主受保护端口读取不可变对象并记录读取的键。

        Args:
            key: 对象键。
            digest: 期望的 SHA-256 摘要。
            size: 期望的字节数。

        Returns:
            读取到的对象内容。
        """
        read_keys.append(key)
        return guarded_storage_for_owner("training-core").read_immutable(key, expected_sha256=digest, expected_size=size)

    ports = Ports()
    deps = replace(ports.deps(), storage_write=generic_forbidden,
        storage_read=generic_forbidden, storage_delete=generic_forbidden,
        immutable_write=write, immutable_read=read)
    data = _client()
    service = LogIngestV3Service(data, deps)

    def store_prep(body=prep, exec_handle=handle, offset=1_000_000):
        """写入一段准备阶段日志并返回落库记录。

        Args:
            body: 准备阶段日志内容，默认为标准准备帧。
            exec_handle: 执行句柄，用于归属校验。
            offset: 源偏移量。

        Returns:
            dict: 日志服务返回的落库记录。
        """
        return service.store(job_id, stream="stdout", offset=offset,
            data_base64=base64.b64encode(body).decode(), exec_handle_id=exec_handle,
            runner_kind=runner_kind, preparation=True)

    with override_settings(S3=generic, GUARDED_OBJECT_STORAGE={**cfg, "ENABLED": False}):
        with pytest.raises(GuardedStorageUnavailable):
            store_prep()
        scope = ReliableOutputScope(job_id, handle, "node-1", runner_kind)
        service.open_reliable_output(scope)
        with pytest.raises(GuardedStorageUnavailable):
            service.store_reliable_frame(frame)
        assert not F.get_model("TrainingJobLogChunk").objects.filter(job_id=job.id).exists()
        with pytest.raises(Conflict):
            service.store(job_id, stream="stdout", offset=0, data_base64=base64.b64encode(formal).decode(),
                          exec_handle_id=handle, runner_kind=runner_kind)

    with override_settings(S3=generic, GUARDED_OBJECT_STORAGE=cfg):
        port = guarded_storage_for_owner("training-core")
        port.verify_startup()
        record = store_prep()
        assert record["ingest"]["created"]
        assert store_prep()["ingest"]["created"] is False
        from backend.services.guarded_platform_logs import Conflict as PlatformConflict
        with pytest.raises(PlatformConflict):
            store_prep(b"conflicting preparation bytes\n")
        if runner_kind == "docker":
            with pytest.raises(PlatformConflict):
                store_prep(offset=20_000_001)
        with pytest.raises(IDORError):
            store_prep(exec_handle="dispatch-" + "b" * 64)
        ack = service.store_reliable_frame(frame)
        assert service.store_reliable_frame(frame) == ack
        history = service.history(ActorContext(1, is_superuser=True), job_id, stream="all")
        assert [(row["text"], row["preparation"]) for row in history["chunks"]] == [
            (prep.decode(), True), (formal.decode(), False)]
        before_reads = len(read_keys)
        latest = service.history(ActorContext(1, is_superuser=True), job_id, stream="all", limit=1)
        assert len(read_keys) - before_reads == 0
        assert [row['text'] for row in latest['chunks']] == [formal.decode()]
        assert latest['has_more'] and latest['next_before_seq'] == latest['chunks'][0]['seq']
        earlier = service.history(ActorContext(1, is_superuser=True), job_id, stream="all", limit=1, before_seq=latest['next_before_seq'])
        assert [row['text'] for row in earlier['chunks']] == [prep.decode()] and not earlier['has_more']
        catchup = service.history(ActorContext(1, is_superuser=True), job_id, stream="all", limit=1, after_seq=earlier['chunks'][0]['seq'])
        assert [row['text'] for row in catchup['chunks']] == [formal.decode()] and not catchup['has_more']
        with pytest.raises(IDORError):
            service.history(ActorContext(1234), job_id, stream="all")
        event = F.get_model("JobOutboxEvent").objects.get(aggregate_id=job.id, event_type=PLATFORM_LOG_INTENT_EVENT)
        GuardedPlatformLogStore(data, LogIngestRepository(data), deps).push(str(event.id))
        assert ports.pushes[-1][4] == prep
        assert not ports.objects
        # 新执行有各自的源偏移零语义，但任务全局历史游标必须按入库顺序保留两次尝试。
        next_handle = "dispatch-" + "b" * 64
        job.runner_exec_handle = next_handle
        job.save(update_fields=['runner_exec_handle'])
        store_prep(exec_handle=next_handle)
        retry = service.history(ActorContext(1, is_superuser=True), job_id, stream="all", limit=2,
                                after_seq=earlier['chunks'][0]['seq'])
        assert [row['text'] for row in retry['chunks']] == [formal.decode(), prep.decode()]
        assert retry['chunks'][0]['seq'] < retry['chunks'][1]['seq'] and not retry['has_more']
