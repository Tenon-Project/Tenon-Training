from __future__ import annotations

from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

from src.plugin_sdk.data import CreateRecord, RecordKey
from src.plugin_sdk.testing import FakeHost
from workspace_test_manifest import load_test_manifest


def _host() -> FakeHost:
    """创建测试宿主，加载清单中的数据库模型"""
    host = FakeHost(plugin_id="training-workspace")
    models = load_test_manifest()['database_models']
    for model in models:
        if model['name'] not in {'Workspace', 'WorkspaceCapabilityGrant', 'WorkspaceOperation', 'WorkspaceRuntimeBinding', 'WorkspaceCodeAccessPolicy', 'WorkspaceReservation'}:
            continue
        access = model['access']
        host.declare_model(
            model['name'], fields={name: spec['type'] for name, spec in model['fields'].items()},
            operations=tuple(access['operations']), readable_fields=tuple(access['readable_fields']),
            writable_fields=tuple(access['writable_fields']), filters={name: tuple(ops) for name, ops in access['filters'].items()},
            ordering=tuple(access['ordering']), version_field=access['concurrency']['version_field'],
            idempotency_field=access['concurrency']['idempotency_field'],
        )
    return host


OPERATION_ID = '33333333-3333-4333-8333-333333333333'
CLAIM_ID = '44444444-4444-4444-8444-444444444444'


def _start(host: FakeHost, workspace_id: str, lease_id: str, *, operation_id: str = OPERATION_ID):
    """启动工作区运行时，创建操作和绑定记录"""
    data = host.context().data
    workspace = next(row for row in host.gateway.declared_v3_models['Workspace'].rows if row['id'] == workspace_id)
    workspace.update(state='starting', desired_state='running')
    host.gateway.declared_v3_models['WorkspaceOperation'].rows.append({
        'id': operation_id, 'workspace_id': workspace_id, 'kind': 'start', 'state': 'running', 'version': 1,
        'result_json': {}, 'capability_cleanup_state': 'none',
    })
    data.repository('WorkspaceRuntimeBinding').create(CreateRecord({
        'workspace_id': workspace_id, 'runtime_operation_id': operation_id, 'lease_id': lease_id,
        'runtime_state': 'acquiring',
    }), idempotency_key=f'binding:{workspace_id}')
    data.repository('WorkspaceCodeAccessPolicy').create(CreateRecord({
        'workspace_id': workspace_id, 'project_id': workspace['project_id'],
        'owner_user_id': workspace['owner_user_id'], 'source_version': 1, 'applied_version': 1, 'role': 'write',
    }), idempotency_key=f'policy:{workspace_id}')


def _reserve(host, workspace_id, lease_id, *, epoch, scopes, expires_at):
    """预订密钥意图，创建能力凭据预留"""
    from backend.repositories.capability import WorkspaceCapabilityRepository
    from backend.capability_contracts import CapabilitySecretIntent

    workspace = next(row for row in host.gateway.declared_v3_models['Workspace'].rows if row['id'] == workspace_id)
    return WorkspaceCapabilityRepository(host.context().data).reserve_secret_intent(CapabilitySecretIntent(
        project_id=workspace['project_id'], workspace_id=workspace_id, user_id=workspace['owner_user_id'],
        operation_id=OPERATION_ID, lease_id=lease_id, fencing_epoch=epoch, scopes=scopes,
        audience='runtime', expires_at=expires_at, now=expires_at - timedelta(hours=1),
    ))

def _workspace(
    host: FakeHost,
    *,
    project_id: str,
    owner_user_id: int,
    state: str = "running",
    deleted_at=None,
):
    """创建工作区测试数据并返回记录键"""
    workspace_id = host.next_uuid("Workspace")
    host.gateway.declared_v3_models["Workspace"].rows.append({
        "id": workspace_id,
        "project_id": project_id,
        "owner_user_id": owner_user_id,
        "state": state,
        "max_runtime_seconds": 3600,
        "deleted_at": deleted_at,
        "version": 1,
    })
    return RecordKey(workspace_id)


def _grant(
    host: FakeHost,
    *,
    workspace_id: str,
    project_id: str,
    user_id: int,
    token_hash: str,
    lease_id: str,
    fencing_epoch: int = 3,
    scopes: list[str] | None = None,
    expires_at: datetime | None = None,
    revoked_at=None,
    secret_ref: str = "plugin-secret://training-workspace/runtime-capability/probe",
):
    """创建能力授权记录"""
    return host.context().data.repository("WorkspaceCapabilityGrant").create(
        CreateRecord({
            "workspace_id": workspace_id,
            "project_id": project_id,
            "user_id": user_id,
            "scopes_json": list(scopes or ["git:read"]),
            "token_hash": token_hash,
            "token_hash_prefix": token_hash[:16],
            "secret_ref": secret_ref,
            "secret_claim_id": None,
            "secret_claim_generation": 0,
            "secret_deleted_at": None,
            "lease_id": lease_id,
            "fencing_epoch": fencing_epoch,
            "expires_at": expires_at or datetime(2026, 7, 17, 12, tzinfo=timezone.utc),
            "revoked_at": revoked_at,
            "revoke_reason": "" if revoked_at is None else "test_revoke",
        }),
        idempotency_key=f"grant:{token_hash}",
    )


def test_capability_reads_are_owned_and_reject_deleted_workspace():
    """验证能力读取属于所有者且拒绝已删除工作区"""
    from backend.repositories.capability import WorkspaceCapabilityRepository

    host = _host()
    project_id = str(uuid4())
    workspace = _workspace(host, project_id=project_id, owner_user_id=7)
    _workspace(
        host,
        project_id=project_id,
        owner_user_id=7,
        deleted_at=datetime(2026, 7, 17, tzinfo=timezone.utc),
    )
    repository = WorkspaceCapabilityRepository(host.context().data)

    record = repository.get_owned_active_workspace(
        project_id=project_id,
        workspace_id=str(workspace.id),
        owner_user_id=7,
    )

    assert record is not None
    assert record.workspace_id == str(workspace.id)
    assert record.owner_user_id == 7
    assert record.max_runtime_seconds == 3600
    assert repository.get_owned_active_workspace(
        project_id=project_id,
        workspace_id=str(workspace.id),
        owner_user_id=8,
    ) is None


def test_capability_grant_reads_exclude_revoked_grants_and_bind_lease():
    """验证能力授权读取排除已撤销授权并绑定租约"""
    from backend.repositories.capability import WorkspaceCapabilityRepository

    host = _host()
    project_id = str(uuid4())
    workspace = _workspace(host, project_id=project_id, owner_user_id=9)
    active_hash = "a" * 64
    lease_id = str(uuid4())
    _grant(
        host,
        workspace_id=str(workspace.id),
        project_id=project_id,
        user_id=9,
        token_hash=active_hash,
        lease_id=lease_id,
    )
    _grant(
        host,
        workspace_id=str(workspace.id),
        project_id=project_id,
        user_id=9,
        token_hash="b" * 64,
        lease_id=str(uuid4()),
        revoked_at=datetime(2026, 7, 17, tzinfo=timezone.utc),
    )
    repository = WorkspaceCapabilityRepository(host.context().data)

    grant = repository.get_active_grant_by_token_hash(active_hash)
    assert grant is not None
    assert grant.workspace_id == str(workspace.id)
    assert grant.lease_id == lease_id
    assert grant.token_hash == active_hash
    assert repository.get_active_grant_by_token_hash("b" * 64) is None
    assert repository.get_active_grant_for_lease(
        workspace_id=str(workspace.id),
        lease_id=lease_id,
        fencing_epoch=3,
    ) == grant


@pytest.mark.parametrize(
    "state",
    (
        "pending",
        "provisioning",
        "stopped",
        "queued",
        "starting",
        "running",
        "idle",
        "stopping",
        "dormant",
        "failed",
        "expired",
        "deleting",
        "deleted",
    ),
)
def test_workspace_record_accepts_every_persisted_state(state: str):
    """验证工作区记录接受每个持久化状态"""
    from backend.repositories.capability import WorkspaceCapabilityRepository

    host = _host()
    project_id = str(uuid4())
    workspace = _workspace(
        host,
        project_id=project_id,
        owner_user_id=10,
        state=state,
    )

    record = WorkspaceCapabilityRepository(
        host.context().data,
    ).get_owned_active_workspace(
        project_id=project_id,
        workspace_id=str(workspace.id),
        owner_user_id=10,
    )

    assert record is not None
    assert record.state == state


def test_historical_capability_grant_with_null_idempotency_key_remains_readable():
    """验证幂等键为空的历史能力授权保持可读"""
    from backend.repositories.capability import WorkspaceCapabilityRepository

    host = _host()
    project_id = str(uuid4())
    workspace = _workspace(host, project_id=project_id, owner_user_id=10)
    token_hash = "e" * 64
    created = _grant(
        host,
        workspace_id=str(workspace.id),
        project_id=project_id,
        user_id=10,
        token_hash=token_hash,
        lease_id=str(uuid4()),
    )
    row = next(
        item
        for item in host.gateway.declared_v3_models["WorkspaceCapabilityGrant"].rows
        if item["id"] == str(created.key.id)
    )
    row["idempotency_key"] = None

    record = WorkspaceCapabilityRepository(
        host.context().data,
    ).get_active_grant_by_token_hash(token_hash)

    assert record is not None
    assert record.idempotency_key is None


def test_capability_grant_accepts_real_host_iso_datetime_transport():
    """验证能力授权接受真实宿主 ISO 日期时间传输"""
    from backend.repositories.capability import WorkspaceCapabilityRepository

    host = _host()
    project_id = str(uuid4())
    workspace = _workspace(host, project_id=project_id, owner_user_id=10)
    token_hash = "f" * 64
    created = _grant(
        host,
        workspace_id=str(workspace.id),
        project_id=project_id,
        user_id=10,
        token_hash=token_hash,
        lease_id=str(uuid4()),
    )
    row = next(
        item
        for item in host.gateway.declared_v3_models["WorkspaceCapabilityGrant"].rows
        if item["id"] == str(created.key.id)
    )
    expected = row["expires_at"]
    row["expires_at"] = expected.isoformat()

    record = WorkspaceCapabilityRepository(
        host.context().data,
    ).get_active_grant_by_token_hash(token_hash)

    assert record is not None
    assert record.expires_at == expected


def test_capability_lease_read_requires_exact_fencing_epoch():
    """验证能力租约读取需要精确围栏纪元"""
    from backend.repositories.capability import WorkspaceCapabilityRepository

    host = _host()
    project_id = str(uuid4())
    workspace = _workspace(host, project_id=project_id, owner_user_id=10)
    lease_id = str(uuid4())
    for epoch, token_hash in ((3, "a" * 64), (4, "b" * 64)):
        _grant(
            host,
            workspace_id=str(workspace.id),
            project_id=project_id,
            user_id=10,
            token_hash=token_hash,
            lease_id=lease_id,
            fencing_epoch=epoch,
        )
    repository = WorkspaceCapabilityRepository(host.context().data)

    current = repository.get_active_grant_for_lease(
        workspace_id=str(workspace.id),
        lease_id=lease_id,
        fencing_epoch=4,
    )

    assert current is not None
    assert current.fencing_epoch == 4
    assert current.token_hash == "b" * 64


@pytest.mark.parametrize("fencing_epoch", (True, 0, -1, "4"))
def test_capability_lease_read_rejects_invalid_epoch_before_data_access(
    fencing_epoch: object,
):
    """验证能力租约读取在数据访问前拒绝无效纪元"""
    from backend.repositories.capability import WorkspaceCapabilityRepository

    host = _host()
    host.gateway.calls.clear()

    with pytest.raises(ValueError, match="fencing_epoch"):
        WorkspaceCapabilityRepository(
            host.context().data,
        ).get_active_grant_for_lease(
            workspace_id=str(uuid4()),
            lease_id=str(uuid4()),
            fencing_epoch=fencing_epoch,
        )

    assert not [
        name
        for name, _args, _kwargs in host.gateway.calls
        if name.startswith("data:")
    ]


def test_capability_replacement_is_transactional_and_replay_does_not_change_grant():
    """验证能力替换是事务性的且重放不改变授权"""
    from backend.repositories.capability import WorkspaceCapabilityRepository

    host = _host()
    project_id = str(uuid4())
    workspace = _workspace(host, project_id=project_id, owner_user_id=11)
    workspace_id = str(workspace.id)
    old_secret_ref = "plugin-secret://training-workspace/runtime-capability/old"
    _grant(
        host,
        workspace_id=workspace_id,
        project_id=project_id,
        user_id=11,
        token_hash="a" * 64,
        lease_id=str(uuid4()),
        secret_ref=old_secret_ref,
    )
    repository = WorkspaceCapabilityRepository(host.context().data)
    new_lease_id = str(uuid4())
    expires_at = datetime(2026, 7, 17, 13, tzinfo=timezone.utc)
    _start(host, workspace_id, new_lease_id)
    _reserve(host, workspace_id, new_lease_id, epoch=4, scopes=('git:read', 'git:write'), expires_at=expires_at)

    created, superseded_refs, replayed = repository.replace_active_grant(
        workspace_id=workspace_id,
        project_id=project_id,
        user_id=11,
        operation_id=OPERATION_ID,
        scopes=("git:read", "git:write"),
        token_hash="b" * 64,
        secret_ref=f"plugin-secret://training-workspace/runtime-capability/workspace-{workspace_id}-{OPERATION_ID}-active",
        secret_claim_id=CLAIM_ID,
        secret_claim_generation=1,
        lease_id=new_lease_id,
        fencing_epoch=4,
        expires_at=expires_at,
        revoked_at=datetime(2026, 7, 17, 12, tzinfo=timezone.utc),
        idempotency_key=f"capability:runtime:{workspace_id}:{new_lease_id}:4",
    )

    assert replayed is False
    assert superseded_refs == (old_secret_ref,)
    assert created.lease_id == new_lease_id
    assert created.fencing_epoch == 4
    assert created.scopes == ("git:read", "git:write")
    assert host.gateway.declared_v3_models['WorkspaceOperation'].rows[0]['capability_cleanup_state'] == 'complete'
    first_call_count = len(host.gateway.calls)

    repeated, repeated_refs, repeated_replayed = repository.replace_active_grant(
        workspace_id=workspace_id,
        project_id=project_id,
        user_id=11,
        operation_id=OPERATION_ID,
        scopes=("git:read", "git:write"),
        token_hash="b" * 64,
        secret_ref=f"plugin-secret://training-workspace/runtime-capability/workspace-{workspace_id}-{OPERATION_ID}-active",
        secret_claim_id=CLAIM_ID,
        secret_claim_generation=1,
        lease_id=new_lease_id,
        fencing_epoch=4,
        expires_at=expires_at,
        revoked_at=datetime(2026, 7, 17, 12, tzinfo=timezone.utc),
        idempotency_key=f"capability:runtime:{workspace_id}:{new_lease_id}:4",
    )

    assert repeated == created
    assert repeated_refs == ()
    assert repeated_replayed is True
    replay_operations = [
        operation
        for operation, _args, _kwargs in host.gateway.calls[first_call_count:]
        if operation.startswith("data:")
    ]
    assert replay_operations[0] == 'data:_transaction:begin'
    assert replay_operations[-1] == 'data:_transaction:commit'
    assert 'data:WorkspaceCapabilityGrant:create' not in replay_operations
    assert 'data:WorkspaceCapabilityGrant:update' not in replay_operations


def test_capability_replacement_rolls_back_revocation_when_create_fails():
    """验证能力替换在创建失败时回滚撤销"""
    from backend.repositories.capability import WorkspaceCapabilityRepository

    host = _host()
    project_id = str(uuid4())
    workspace = _workspace(host, project_id=project_id, owner_user_id=12)
    workspace_id = str(workspace.id)
    old_hash = "c" * 64
    old = _grant(
        host,
        workspace_id=workspace_id,
        project_id=project_id,
        user_id=12,
        token_hash=old_hash,
        lease_id=str(uuid4()),
    )
    original_call_data = host.gateway.call_data

    def call_data(repository: str, operation: str, request: object):
        if (repository, operation) == ("WorkspaceCapabilityGrant", "create"):
            raise RuntimeError("sensitive database failure")
        return original_call_data(repository, operation, request)

    host.gateway.call_data = call_data
    repository = WorkspaceCapabilityRepository(host.context().data)
    new_lease_id = str(uuid4())
    _start(host, workspace_id, new_lease_id)
    _reserve(host, workspace_id, new_lease_id, epoch=5, scopes=('git:read',), expires_at=datetime(2026, 7, 17, 13, tzinfo=timezone.utc))

    with pytest.raises(RuntimeError, match="sensitive database failure"):
        repository.replace_active_grant(
            workspace_id=workspace_id,
            project_id=project_id,
            user_id=12,
            operation_id=OPERATION_ID,
            scopes=("git:read",),
            token_hash="d" * 64,
            secret_ref=f"plugin-secret://training-workspace/runtime-capability/workspace-{workspace_id}-{OPERATION_ID}-active",
            secret_claim_id=CLAIM_ID,
            secret_claim_generation=1,
            lease_id=new_lease_id,
            fencing_epoch=5,
            expires_at=datetime(2026, 7, 17, 13, tzinfo=timezone.utc),
            revoked_at=datetime(2026, 7, 17, 12, tzinfo=timezone.utc),
            idempotency_key=f"capability:runtime:{workspace_id}:{new_lease_id}:5",
        )

    rows = host.gateway.declared_v3_models["WorkspaceCapabilityGrant"].rows
    assert len(rows) == 1
    assert rows[0]["id"] == str(old.key.id)
    assert rows[0]["token_hash"] == old_hash
    assert rows[0]["revoked_at"] is None
    assert rows[0]["revoke_reason"] == ""
    operation = host.gateway.declared_v3_models['WorkspaceOperation'].rows[0]
    assert operation['capability_cleanup_state'] == 'pending'
    assert operation['result_json'].get('capability_committed', []) == []
    assert [
        operation
        for operation, _args, _kwargs in host.gateway.calls
        if operation.startswith("data:")
    ][-1] == "data:_transaction:rollback"


def test_capability_revocation_is_transactional_and_replay_has_no_updates():
    """验证能力撤销是事务性的且重放无更新"""
    from backend.repositories.capability import WorkspaceCapabilityRepository

    host = _host()
    project_id = str(uuid4())
    workspace = _workspace(host, project_id=project_id, owner_user_id=13)
    workspace_id = str(workspace.id)
    active_refs = (
        "plugin-secret://training-workspace/runtime-capability/active-a",
        "plugin-secret://training-workspace/runtime-capability/active-b",
    )
    for index, secret_ref in enumerate(active_refs):
        _grant(
            host,
            workspace_id=workspace_id,
            project_id=project_id,
            user_id=13,
            token_hash=str(index + 1) * 64,
            lease_id=str(uuid4()),
            secret_ref=secret_ref,
        )
    _grant(
        host,
        workspace_id=workspace_id,
        project_id=project_id,
        user_id=13,
        token_hash="9" * 64,
        lease_id=str(uuid4()),
        revoked_at=datetime(2026, 7, 17, 10, tzinfo=timezone.utc),
        secret_ref="plugin-secret://training-workspace/runtime-capability/already-revoked",
    )
    repository = WorkspaceCapabilityRepository(host.context().data)
    revoked_at = datetime(2026, 7, 17, 12, tzinfo=timezone.utc)

    refs = repository.revoke_active_grants(
        workspace_id=workspace_id,
        revoked_at=revoked_at,
        reason="workspace_deleted",
    )

    assert refs == active_refs
    first_call_count = len(host.gateway.calls)
    assert repository.revoke_active_grants(
        workspace_id=workspace_id,
        revoked_at=revoked_at,
        reason="workspace_deleted",
    ) == ()
    assert [
        operation
        for operation, _args, _kwargs in host.gateway.calls[first_call_count:]
        if operation.startswith("data:")
    ] == [
        "data:_transaction:begin",
        "data:WorkspaceCapabilityGrant:list",
        "data:_transaction:commit",
    ]


def test_v3_capability_service_keeps_secret_side_effects_outside_data_transactions():
    """验证 v3 能力服务将密钥副作用置于数据事务外"""
    from test_capability_secret_claims import SecretHost
    from backend.repositories.capability import WorkspaceCapabilityRepository
    from backend.services.capability import WorkspaceCapabilityService
    from backend.services.capability_secrets import claim_capability_secret, delete_capability_secret, recover_capability_secret

    host = _host()
    project_id = str(uuid4())
    workspace = _workspace(host, project_id=project_id, owner_user_id=21)
    workspace_id = str(workspace.id)
    lease_id = str(uuid4())
    _start(host, workspace_id, lease_id)
    now = datetime(2026, 7, 17, 12, tzinfo=timezone.utc)
    secret_events: list[tuple[str, str]] = []
    secrets = SecretHost()

    def store(intent, value):
        secret_events.append(('store', value))
        return claim_capability_secret(secrets, intent, value)

    def delete(claim):
        secret_events.append(('delete', claim.secret_ref))
        delete_capability_secret(secrets, claim)
    lease = {
        "workspace_id": workspace_id,
        "lease_id": lease_id,
        "fencing_epoch": 3,
        "placement_version": 2,
        "active": True,
        "expires_at": (datetime(2026, 7, 17, 12, 30, tzinfo=timezone.utc)).isoformat(),
    }

    service = WorkspaceCapabilityService(
        WorkspaceCapabilityRepository(host.context().data),
        resolve_runtime_lease=lambda _workspace_id: dict(lease),
        store_secret=store,
        delete_secret=delete,
        recover_secret=lambda intent, current: recover_capability_secret(secrets, intent, current),
        now=lambda: now,
        token_urlsafe=lambda _size: "z" * 64,
    )

    issued = service.issue(
        project_id=project_id,
        workspace_id=workspace_id,
        user_id=21,
        operation_id='33333333-3333-4333-8333-333333333333',
        scopes=("git:read",),
    )
    repeated = service.issue(
        project_id=project_id,
        workspace_id=workspace_id,
        user_id=21,
        operation_id='33333333-3333-4333-8333-333333333333',
        scopes=("git:read",),
    )

    assert repeated == issued
    assert secret_events == [("store", "z" * 64), ("store", "z" * 64)]
    calls = [name for name, _args, _kwargs in host.gateway.calls]
    assert calls.index("data:_transaction:commit") < len(calls)
    assert service.revoke_workspace(workspace_id, reason="workspace_stopped") == 1
    assert service.revoke_workspace(workspace_id, reason="workspace_stopped") == 0
    assert secret_events[-1] == ("delete", issued["secret_ref"])


def test_capability_revocation_rolls_back_all_rows_when_one_update_fails():
    """验证能力撤销在单个更新失败时回滚所有行"""
    from backend.repositories.capability import WorkspaceCapabilityRepository

    host = _host()
    project_id = str(uuid4())
    workspace = _workspace(host, project_id=project_id, owner_user_id=14)
    workspace_id = str(workspace.id)
    for index in range(2):
        _grant(
            host,
            workspace_id=workspace_id,
            project_id=project_id,
            user_id=14,
            token_hash=str(index + 3) * 64,
            lease_id=str(uuid4()),
        )
    original_call_data = host.gateway.call_data
    update_count = 0

    def call_data(repository: str, operation: str, request: object):
        nonlocal update_count
        if (repository, operation) == ("WorkspaceCapabilityGrant", "update"):
            update_count += 1
            if update_count == 2:
                raise RuntimeError("sensitive revoke failure")
        return original_call_data(repository, operation, request)

    host.gateway.call_data = call_data

    with pytest.raises(RuntimeError, match="sensitive revoke failure"):
        WorkspaceCapabilityRepository(
            host.context().data,
        ).revoke_active_grants(
            workspace_id=workspace_id,
            revoked_at=datetime(2026, 7, 17, 12, tzinfo=timezone.utc),
            reason="workspace_deleted",
        )

    rows = host.gateway.declared_v3_models["WorkspaceCapabilityGrant"].rows
    assert len(rows) == 2
    assert all(row["revoked_at"] is None for row in rows)
    assert all(row["revoke_reason"] == "" for row in rows)
    assert [
        operation
        for operation, _args, _kwargs in host.gateway.calls
        if operation.startswith("data:")
    ][-1] == "data:_transaction:rollback"


def test_v3_capability_authenticator_binds_owner_scope_and_runtime_lease():
    """验证 v3 能力认证器绑定所有者、范围和运行时租约"""
    import hashlib

    from backend.repositories import WorkspaceCapabilityRepository
    from backend.services.capability_v3 import WorkspaceCapabilityAuthenticator

    host = _host()
    project_id = str(uuid4())
    workspace = _workspace(host, project_id=project_id, owner_user_id=15)
    workspace_id = str(workspace.id)
    lease_id = str(uuid4())
    token = "secure-workspace-capability-token-" + "x" * 32
    _grant(
        host,
        workspace_id=workspace_id,
        project_id=project_id,
        user_id=15,
        token_hash=hashlib.sha256(token.encode("utf-8")).hexdigest(),
        lease_id=lease_id,
        fencing_epoch=7,
        scopes=["git:write"],
    )
    lease_calls: list[str] = []

    def resolve_runtime_lease(requested_workspace_id: str):
        lease_calls.append(requested_workspace_id)
        return {
            "workspace_id": workspace_id,
            "lease_id": lease_id,
            "fencing_epoch": 7,
            "placement_version": 2,
            "active": True,
            "expires_at": "2026-07-17T12:30:00+00:00",
        }

    actor = WorkspaceCapabilityAuthenticator(
        WorkspaceCapabilityRepository(host.context().data),
        resolve_runtime_lease=resolve_runtime_lease,
        now=lambda: datetime(2026, 7, 17, 11, tzinfo=timezone.utc),
    ).authenticate(
        token,
        project_id=project_id,
        workspace_id=workspace_id,
        required_scope="git:read",
    )

    assert actor.user_id == 15
    assert actor.is_superuser is False
    assert lease_calls == [workspace_id]


@pytest.mark.parametrize(
    ("workspace_state", "project_matches", "lease_matches", "epoch_matches", "scope"),
    (
        ("stopped", True, True, True, "git:read"),
        ("running", False, True, True, "git:read"),
        ("running", True, False, True, "git:read"),
        ("running", True, True, False, "git:read"),
        ("running", True, True, True, "training:submit"),
    ),
)
def test_v3_capability_authenticator_rejects_identity_scope_and_lease_mismatch(
    workspace_state: str,
    project_matches: bool,
    lease_matches: bool,
    epoch_matches: bool,
    scope: str,
):
    """验证 v3 能力认证器拒绝身份、范围和租约不匹配"""
    import hashlib

    from backend.repositories import WorkspaceCapabilityRepository
    from backend.services.capability_v3 import WorkspaceCapabilityAuthenticator
    from backend.exceptions import WorkspaceForbidden

    host = _host()
    project_id = str(uuid4())
    workspace = _workspace(
        host,
        project_id=project_id,
        owner_user_id=16,
        state=workspace_state,
    )
    workspace_id = str(workspace.id)
    lease_id = str(uuid4())
    token = "secure-workspace-capability-token-" + "y" * 32
    _grant(
        host,
        workspace_id=workspace_id,
        project_id=project_id,
        user_id=16,
        token_hash=hashlib.sha256(token.encode("utf-8")).hexdigest(),
        lease_id=lease_id,
        fencing_epoch=8,
    )
    requested_project_id = project_id if project_matches else str(uuid4())

    with pytest.raises(WorkspaceForbidden):
        WorkspaceCapabilityAuthenticator(
            WorkspaceCapabilityRepository(host.context().data),
            resolve_runtime_lease=lambda _workspace_id: {
                "workspace_id": workspace_id,
                "lease_id": lease_id if lease_matches else str(uuid4()),
                "fencing_epoch": 8 if epoch_matches else 9,
                "placement_version": 2,
                "active": True,
                "expires_at": "2026-07-17T12:30:00+00:00",
            },
            now=lambda: datetime(2026, 7, 17, 11, tzinfo=timezone.utc),
        ).authenticate(
            token,
            project_id=requested_project_id,
            workspace_id=workspace_id,
            required_scope=scope,
        )


@pytest.mark.parametrize("token", (None, True, "short", "x" * 42, "x y" * 20))
def test_v3_capability_authenticator_rejects_invalid_token_before_data(token: object):
    """验证 v3 能力认证器在数据前拒绝无效令牌"""
    from backend.repositories import WorkspaceCapabilityRepository
    from backend.services.capability_v3 import WorkspaceCapabilityAuthenticator
    from backend.exceptions import WorkspaceForbidden

    host = _host()
    host.gateway.calls.clear()

    with pytest.raises(WorkspaceForbidden):
        WorkspaceCapabilityAuthenticator(
            WorkspaceCapabilityRepository(host.context().data),
            resolve_runtime_lease=lambda _workspace_id: pytest.fail("lease must not resolve"),
            now=lambda: datetime(2026, 7, 17, 11, tzinfo=timezone.utc),
        ).authenticate(
            token,
            project_id=str(uuid4()),
            workspace_id=str(uuid4()),
            required_scope="git:read",
        )

    assert not [
        name
        for name, _args, _kwargs in host.gateway.calls
        if name.startswith("data:")
    ]
