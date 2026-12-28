"""V3 代码快照物化仓储与 Worker 测试。

验证快照认领/完成/失败的状态机与乐观版本防抢占（claim busy、stale
worker 不覆盖、superseded 清理）、跨项目仓库拒绝、上传哈希失败原子
更新快照与上传包、临时凭据吊销、恢复 Worker 与丢失提交回执下的对象
一致性（只保留当前对象的归档）。
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from src.plugin_sdk.data import CreateRecord
from src.plugin_sdk.testing import FakeHost


NOW = datetime.fromtimestamp(1_700_000_000, tz=timezone.utc)


def _host() -> FakeHost:
    """构造声明代码快照物化相关 v3 模型的 FakeHost。

    Returns:
        已声明 CodeSnapshot、CodeRepository 与 CodeUploadPackage 的 FakeHost。
    """
    host = FakeHost(plugin_id="training-core").declare_model(
        "CodeSnapshot",
        fields={
            "id": "uuid", "version": "int", "idempotency_key": "str",
            "project_id": "uuid", "repository_id": "uuid", "upload_package_id": "uuid",
            "source_kind": "str", "credential_ref": "str", "ref": "str", "status": "str",
            "error_message": "str", "commit_sha": "str", "content_hash": "str",
            "commit_subject": "str", "commit_author": "str", "committed_at": "datetime",
            "object_key": "str", "size_bytes": "int", "branch": "str", "updated_at": "datetime",
        },
        operations=("get", "create", "update"),
        readable_fields=(
            "project_id", "repository_id", "upload_package_id", "source_kind", "credential_ref",
            "ref", "status", "error_message", "commit_sha", "content_hash", "object_key",
            "size_bytes", "branch", "updated_at", "version",
        ),
        writable_fields=(
            "project_id", "repository_id", "upload_package_id", "source_kind", "credential_ref",
            "ref", "status", "error_message", "commit_sha", "content_hash", "object_key",
            "size_bytes", "branch",
            "commit_subject", "commit_author", "committed_at",
        ), filters={}, version_field="version", idempotency_field="idempotency_key",
        auto_now_fields=("updated_at",),
    ).declare_model(
        "CodeRepository",
        fields={
            "id": "uuid", "project_id": "uuid", "url": "str", "credential_ref": "str",
            "default_branch": "str", "status": "str", "external_id": "uuid",
        },
        operations=("list", "create"),
        readable_fields=("project_id", "url", "credential_ref", "default_branch", "status", "external_id"),
        writable_fields=("project_id", "url", "credential_ref", "default_branch", "status", "external_id"),
        filters={"id": ("eq",)}, version_field="",
        defaults={'external_id': None},
    ).declare_model(
        "CodeUploadPackage",
        fields={
            "id": "uuid", "version": "int", "idempotency_key": "str", "project_id": "uuid",
            "object_key": "str", "content_hash": "str", "size_bytes": "int", "status": "str",
        },
        operations=("get", "create", "update"),
        readable_fields=("project_id", "object_key", "content_hash", "size_bytes", "status", "version"),
        writable_fields=("project_id", "object_key", "content_hash", "size_bytes", "status"),
        filters={}, version_field="version", idempotency_field="idempotency_key",
    )
    return host


def _git_snapshot(host: FakeHost) -> tuple[str, str]:
    """创建 git 来源的代码仓库与 pending 状态快照。

    Args:
        host: FakeHost 实例。

    Returns:
        (仓库 ID, 快照 ID) 二元组。
    """
    data = host.context().data
    repository = data.repository("CodeRepository").create(CreateRecord({
        "project_id": "project-a", "url": "https://git.invalid/repo.git",
        "credential_ref": "secret-ref", "default_branch": "main", "status": "active",
    }), idempotency_key="repository")
    snapshot = data.repository("CodeSnapshot").create(CreateRecord({
        "project_id": "project-a", "repository_id": str(repository.key.id),
        "upload_package_id": None, "source_kind": "git", "credential_ref": "",
        "ref": "", "status": "pending", "error_message": "", "commit_sha": "",
        "content_hash": "", "object_key": "", "size_bytes": 0, "branch": "",
    }), idempotency_key="snapshot")
    return str(repository.key.id), str(snapshot.key.id)


def test_v3_snapshot_git_claim_complete_and_ready_replay() -> None:
    """验证 git 快照认领、完成转 ready，重放认领复用结果不再二次物化。"""
    from backend.repositories.code_snapshot_materialization import CodeSnapshotMaterializationRepository

    host = _host()
    _repository_id, snapshot_id = _git_snapshot(host)
    repository = CodeSnapshotMaterializationRepository(host.context().data)
    claim = repository.claim(snapshot_id, now=NOW, claim_timeout=timedelta(minutes=5))

    assert claim.status == "running" and claim.reused is False
    assert claim.repository_url == "https://git.invalid/repo.git"
    assert claim.ref == "main" and claim.credential_ref == "secret-ref"
    result = repository.complete(
        claim, commit_sha="a" * 40, content_hash="b" * 64,
        object_key="code/snapshot.tar.gz", size_bytes=123, branch="main",
    )
    replay = repository.claim(snapshot_id, now=NOW, claim_timeout=timedelta(minutes=5))
    assert result.status == replay.status == "ready"
    assert replay.reused is True


def test_v3_snapshot_managed_source_fact_is_loaded_from_repository_not_task_payload():
    """验证托管来源事实从仓库记录加载而非任务 payload，并影响出口策略判定。"""
    from uuid import uuid4
    from backend.repositories.code_snapshot_materialization import CodeSnapshotMaterializationRepository
    from backend.services.code_source_policy import source_archive_egress

    host = _host()
    _, snapshot_id = _git_snapshot(host)
    row = host.gateway.declared_v3_models['CodeRepository'].rows[0]
    row['external_id'] = str(uuid4())
    row['url'] = 'ssh://git@localhost:443/team/repo.git'
    claim = CodeSnapshotMaterializationRepository(host.context().data).claim(snapshot_id, now=NOW, claim_timeout=timedelta(minutes=5))
    assert claim.repository_managed is True
    assert source_archive_egress(claim.repository_url, managed=claim.repository_managed) == 'managed_local_code_sources'


def test_v3_snapshot_fresh_claim_is_busy_and_stale_worker_cannot_overwrite() -> None:
    """验证认领超时内的重复认领返回 busy，超时后新认领接管且旧 Worker 完成被拒。"""
    from backend.repositories.code_snapshot_materialization import CodeSnapshotMaterializationRepository

    host = _host()
    _repository_id, snapshot_id = _git_snapshot(host)
    repository = CodeSnapshotMaterializationRepository(host.context().data)
    first = repository.claim(snapshot_id, now=NOW, claim_timeout=timedelta(minutes=5))
    busy = repository.claim(
        snapshot_id, now=NOW + timedelta(minutes=1),
        claim_timeout=timedelta(minutes=5),
    )
    assert busy.status == "busy"

    host.gateway.fixed_time += 600
    second = repository.claim(snapshot_id, now=NOW + timedelta(minutes=10), claim_timeout=timedelta(minutes=5))
    assert second.version > first.version
    stale = repository.complete(
        first, commit_sha="a" * 40, content_hash="b" * 64,
        object_key="stale.tar.gz", size_bytes=1, branch="main",
    )
    assert stale.superseded is True
    assert host.gateway.declared_v3_models["CodeSnapshot"].rows[0]["status"] == "running"


def test_v3_snapshot_upload_failure_updates_snapshot_and_package_atomically() -> None:
    """验证上传失败时快照与上传包状态原子更新为 failed。"""
    from backend.repositories.code_snapshot_materialization import CodeSnapshotMaterializationRepository

    host = _host()
    data = host.context().data
    upload = data.repository("CodeUploadPackage").create(CreateRecord({
        "project_id": "project-a", "object_key": "uploads/source.tar.gz",
        "content_hash": "c" * 64, "size_bytes": 99, "status": "ready",
    }), idempotency_key="upload")
    snapshot = data.repository("CodeSnapshot").create(CreateRecord({
        "project_id": "project-a", "repository_id": None,
        "upload_package_id": str(upload.key.id), "source_kind": "upload", "credential_ref": "",
        "ref": "", "status": "pending", "error_message": "", "commit_sha": "",
        "content_hash": "", "object_key": "", "size_bytes": 0, "branch": "",
    }), idempotency_key="upload-snapshot")
    repository = CodeSnapshotMaterializationRepository(data)
    claim = repository.claim(
        str(snapshot.key.id), now=NOW, claim_timeout=timedelta(minutes=5),
    )
    result = repository.fail(claim, error_message="hash mismatch")

    assert result.status == "failed"
    assert host.gateway.declared_v3_models["CodeSnapshot"].rows[0]["error_message"] == "hash mismatch"
    assert host.gateway.declared_v3_models["CodeUploadPackage"].rows[0]["status"] == "failed"


def test_v3_snapshot_rejects_cross_project_repository_before_claim_write() -> None:
    """验证仓库跨项目时认领在写状态前即被拒绝，快照保持 pending。"""
    from backend.exceptions import ValidationError
    from backend.repositories.code_snapshot_materialization import CodeSnapshotMaterializationRepository

    host = _host()
    _repository_id, snapshot_id = _git_snapshot(host)
    host.gateway.declared_v3_models["CodeRepository"].rows[0]["project_id"] = "project-b"

    try:
        CodeSnapshotMaterializationRepository(host.context().data).claim(
            snapshot_id, now=NOW, claim_timeout=timedelta(minutes=5),
        )
    except ValidationError as exc:
        assert "不属于" in str(exc)
    else:
        raise AssertionError("cross-project repository must fail")
    assert host.gateway.declared_v3_models["CodeSnapshot"].rows[0]["status"] == "pending"


def test_v3_snapshot_worker_git_success_revokes_ephemeral_credential() -> None:
    """验证 git 物化成功后临时凭据被吊销。"""
    from backend.services.code_snapshot_worker_v3 import (
        CodeSnapshotWorkerDependencies, CodeSnapshotWorkerV3Service,
        CredentialBinding, SourceArchive,
    )

    host = _host()
    _repository_id, snapshot_id = _git_snapshot(host)
    host.gateway.declared_v3_models["CodeSnapshot"].rows[0]["credential_ref"] = "snapshot-secret"
    revoked = []
    dependencies = CodeSnapshotWorkerDependencies(
        create_git_archive=lambda **_kwargs: SourceArchive(
            "code/archive.tar.gz", "d" * 64, 123, "a" * 40,
        ),
        storage_head_size=lambda _key: None,
        storage_sha256=lambda _key: "",
        storage_delete=lambda _key: None,
        resolve_credential=lambda _project, _reference: CredentialBinding(
            "project-project-a", "snapshot-secret", "claim-token",
        ),
        revoke_credential=revoked.append,
    )

    result = CodeSnapshotWorkerV3Service(host.context().data, dependencies).materialize(
        {"snapshot_id": snapshot_id}, now=NOW,
    )

    assert result["status"] == "ready"
    assert revoked == [CredentialBinding("project-project-a", "snapshot-secret", "claim-token")]


def test_v3_snapshot_worker_upload_hash_failure_deletes_and_expires_source() -> None:
    """验证上传哈希校验失败时删除源对象并把上传包置为 expired。"""
    from backend.services.code_snapshot_worker_v3 import (
        CodeSnapshotWorkerDependencies, CodeSnapshotWorkerV3Service,
    )

    host = _host()
    data = host.context().data
    upload = data.repository("CodeUploadPackage").create(CreateRecord({
        "project_id": "project-a", "object_key": "uploads/source.tar.gz",
        "content_hash": "c" * 64, "size_bytes": 99, "status": "ready",
    }), idempotency_key="worker-upload")
    snapshot = data.repository("CodeSnapshot").create(CreateRecord({
        "project_id": "project-a", "repository_id": None,
        "upload_package_id": str(upload.key.id), "source_kind": "upload", "credential_ref": "",
        "ref": "", "status": "pending", "error_message": "", "commit_sha": "",
        "content_hash": "", "object_key": "", "size_bytes": 0, "branch": "",
    }), idempotency_key="worker-upload-snapshot")
    deleted = []
    dependencies = CodeSnapshotWorkerDependencies(
        create_git_archive=lambda **_kwargs: None,
        storage_head_size=lambda _key: 99,
        storage_sha256=lambda _key: "e" * 64,
        storage_delete=deleted.append,
        resolve_credential=lambda _project, _reference: None,
        revoke_credential=lambda _binding: None,
    )

    result = CodeSnapshotWorkerV3Service(data, dependencies).materialize(
        {"snapshot_id": str(snapshot.key.id)}, now=NOW,
    )

    assert result["status"] == "failed"
    assert deleted == ["uploads/source.tar.gz"]
    assert host.gateway.declared_v3_models["CodeUploadPackage"].rows[0]["status"] == "expired"


def test_v3_snapshot_worker_deletes_git_archive_when_claim_is_superseded() -> None:
    """验证认领被取代时 Worker 删除已生成的 git 归档对象。"""
    from src.plugin_sdk.data import RecordKey, UpdateRecord
    from backend.services.code_snapshot_worker_v3 import (
        CodeSnapshotWorkerDependencies, CodeSnapshotWorkerV3Service,
        CredentialBinding, SourceArchive,
    )

    host = _host()
    _repository_id, snapshot_id = _git_snapshot(host)
    deleted = []

    def archive(**_kwargs):
        repository = host.context().data.repository("CodeSnapshot")
        current = repository.get(key=RecordKey(snapshot_id), select=("status", "version"))
        repository.update(
            RecordKey(snapshot_id), UpdateRecord({"error_message": "new owner"}),
            expected_version=current.version, select=("status", "version"),
        )
        return SourceArchive("code/stale.tar.gz", "d" * 64, 123, "a" * 40)

    dependencies = CodeSnapshotWorkerDependencies(
        create_git_archive=archive,
        storage_head_size=lambda _key: None,
        storage_sha256=lambda _key: "",
        storage_delete=deleted.append,
        resolve_credential=lambda _project, _reference: CredentialBinding(
            "project-project-a", "repository-secret", "claim-token",
        ),
        revoke_credential=lambda _binding: None,
    )
    result = CodeSnapshotWorkerV3Service(host.context().data, dependencies).materialize(
        {"snapshot_id": snapshot_id}, now=NOW,
    )

    assert result["superseded"] is True
    assert deleted == ["code/stale.tar.gz"]
    assert host.gateway.declared_v3_models["CodeSnapshot"].rows[0]["status"] == "running"


def test_recovered_git_worker_keeps_its_archive_when_older_worker_finishes():
    """验证恢复的新 Worker 保留自身归档，旧 Worker 完成时删除自己的过期对象。"""
    from backend.services.code_snapshot_worker_v3 import (
        CodeSnapshotWorkerDependencies, CodeSnapshotWorkerV3Service, CredentialBinding, SourceArchive,
    )

    host = _host()
    _, snapshot_id = _git_snapshot(host)
    host.gateway.declared_v3_models['CodeSnapshot'].rows[0]['credential_ref'] = 'snapshot-secret'
    prefixes, deleted, objects, revoked = [], [], set(), []
    worker = None

    def archive(**kwargs):
        prefix = kwargs['object_prefix']
        prefixes.append(prefix)
        if len(prefixes) == 1:
            host.gateway.fixed_time += 660
            assert worker.materialize({'snapshot_id': snapshot_id}, now=NOW + timedelta(minutes=11))['status'] == 'ready'
        key = prefix + '/' + 'd' * 64 + '.tar.gz'
        objects.add(key)
        return SourceArchive(key, 'd' * 64, 123, 'a' * 40)

    def delete(key):
        deleted.append(key)
        objects.remove(key)

    worker = CodeSnapshotWorkerV3Service(host.context().data, CodeSnapshotWorkerDependencies(
        create_git_archive=archive, storage_head_size=lambda key: 0, storage_sha256=lambda key: '',
        storage_delete=delete, resolve_credential=lambda project, secret: CredentialBinding('ns', 'key', 'claim'),
        revoke_credential=revoked.append))
    result = worker.materialize({'snapshot_id': snapshot_id}, now=NOW)
    assert result['status'] == 'ready' and result['superseded'] is True
    assert 'object_key' not in result and 'content_hash' not in result
    assert len(set(prefixes)) == 2
    current = host.gateway.declared_v3_models['CodeSnapshot'].rows[0]
    assert objects == {current['object_key']}
    assert deleted == [prefixes[0] + '/' + 'd' * 64 + '.tar.gz']
    assert len(revoked) == 1


def test_ready_git_archive_survives_a_lost_commit_receipt(monkeypatch):
    """验证提交回执丢失时已就绪的 git 归档保留且仅吊销一次凭据。"""
    from backend.repositories.code_snapshot_materialization import CodeSnapshotMaterializationRepository
    from backend.services.code_snapshot_worker_v3 import (
        CodeSnapshotWorkerDependencies, CodeSnapshotWorkerV3Service, CredentialBinding, SourceArchive,
    )

    host = _host()
    _, snapshot_id = _git_snapshot(host)
    host.gateway.declared_v3_models['CodeSnapshot'].rows[0]['credential_ref'] = 'snapshot-secret'
    objects, deleted, revoked = set(), [], []
    original = CodeSnapshotMaterializationRepository.complete

    def complete(repository, *args, **kwargs):
        original(repository, *args, **kwargs)
        raise RuntimeError('commit receipt lost')

    def archive(**kwargs):
        key = kwargs['object_prefix'] + '/archive.tar.gz'
        objects.add(key)
        return SourceArchive(key, 'd' * 64, 123, 'a' * 40)

    def delete(key):
        deleted.append(key)
        objects.discard(key)

    monkeypatch.setattr(CodeSnapshotMaterializationRepository, 'complete', complete)
    worker = CodeSnapshotWorkerV3Service(host.context().data, CodeSnapshotWorkerDependencies(
        create_git_archive=archive, storage_head_size=lambda key: 0, storage_sha256=lambda key: '',
        storage_delete=delete, resolve_credential=lambda project, secret: CredentialBinding('ns', 'key', 'claim'),
        revoke_credential=revoked.append))
    result = worker.materialize({'snapshot_id': snapshot_id}, now=NOW)
    current = host.gateway.declared_v3_models['CodeSnapshot'].rows[0]
    assert current['status'] == result['status'] == 'ready'
    assert objects == {current['object_key']} and deleted == []
    assert 'error_message' not in result and len(revoked) == 1


def test_unknown_snapshot_owner_does_not_revoke_a_credential(monkeypatch):
    """验证归属未知且数据库不可用时不吊销凭据（凭据生命周期交由恢复流程）。"""
    from backend.repositories.code_snapshot_materialization import CodeSnapshotMaterializationRepository
    from backend.services.code_snapshot_worker_v3 import (
        CodeSnapshotWorkerDependencies, CodeSnapshotWorkerV3Service, CredentialBinding,
    )

    host = _host()
    _, snapshot_id = _git_snapshot(host)
    host.gateway.declared_v3_models['CodeSnapshot'].rows[0]['credential_ref'] = 'snapshot-secret'
    revoked = []

    def archive(**kwargs):
        raise RuntimeError('archive unavailable')

    def fail(*args, **kwargs):
        raise RuntimeError('database unavailable')

    monkeypatch.setattr(CodeSnapshotMaterializationRepository, 'fail', fail)
    worker = CodeSnapshotWorkerV3Service(host.context().data, CodeSnapshotWorkerDependencies(
        create_git_archive=archive, storage_head_size=lambda key: 0, storage_sha256=lambda key: '',
        storage_delete=lambda key: None, resolve_credential=lambda project, secret: CredentialBinding('ns', 'key', 'claim'),
        revoke_credential=revoked.append))
    with pytest.raises(RuntimeError, match='database unavailable'):
        worker.materialize({'snapshot_id': snapshot_id}, now=NOW)
    assert revoked == []
