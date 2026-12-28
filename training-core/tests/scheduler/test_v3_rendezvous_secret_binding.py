"""Gang 会合密钥绑定回归：申领补偿、绑定释放与并发围栏。"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest

from src.plugin_sdk.errors import PluginConflictError
from src.plugin_sdk.testing import FakeHost


pytestmark = pytest.mark.unit


class _SecretHost:
    """模拟宿主密钥申领/解析/删除三接口并统计调用次数的内存替身。"""

    def __init__(self, data_gateway) -> None:
        """初始化申领存储、数据网关引用与各接口调用计数。"""
        self.data_gateway = data_gateway
        self.claims: dict[tuple[str, str], dict[str, object]] = {}
        self.claim_calls = 0
        self.resolve_calls = 0
        self.delete_calls = 0

    def _assert_outside_data_transaction(self) -> None:
        """断言宿主密钥接口不会在数据事务内被调用。"""
        assert self.data_gateway.v3_transaction_snapshots == []

    def host_claim_secret(self, namespace, key, value, claim_token, **kwargs):
        """申领密钥：未撤销时冲突，已撤销时代号自增后重新占位。"""
        self._assert_outside_data_transaction()
        self.claim_calls += 1
        identity = (namespace, key)
        existing = self.claims.get(identity)
        if existing is not None:
            if not existing["revoked"]:
                raise PluginConflictError("occupied")
            next_generation = int(existing["claim_generation"]) + 1
        else:
            next_generation = 1
        existing = {
            "value": value,
            "claim_token": claim_token,
            "claim_id": str(uuid4()),
            "claim_generation": next_generation,
            "metadata": dict(kwargs["metadata"]),
            "expires_at": kwargs["expires_at"],
            "revoked": False,
        }
        self.claims[identity] = existing
        return {
            "plugin_id": "training-core",
            "namespace": namespace,
            "key": key,
            "secret_ref": f"plugin-secret://training-core/{namespace}/{key}",
            "key_version": 1,
            "masked_value": "abc***def",
            "metadata": dict(existing["metadata"]),
            "expires_at": existing["expires_at"].isoformat(),
            "revoked": False,
            "claim_token": claim_token,
            "claim_id": existing["claim_id"],
            "claim_generation": existing["claim_generation"],
            "created": True,
        }

    def host_resolve_secret(self, namespace, key):
        """解析已申领密钥，已撤销时抛 KeyError。"""
        self._assert_outside_data_transaction()
        self.resolve_calls += 1
        existing = self.claims[(namespace, key)]
        if existing["revoked"]:
            raise KeyError("revoked")
        return SimpleNamespace(
            plugin_id="training-core",
            namespace=namespace,
            key=key,
            secret_ref=f"plugin-secret://training-core/{namespace}/{key}",
            value=existing["value"],
            key_version=1,
            claim_token=existing["claim_token"],
            claim_id=existing["claim_id"],
            claim_generation=existing["claim_generation"],
        )

    def host_delete_claimed_secret(
        self,
        namespace,
        key,
        claim_token,
        claim_id,
        claim_generation,
    ):
        """按令牌、claim_id 与代号精确比对后撤销密钥；不匹配视为过期。"""
        self._assert_outside_data_transaction()
        self.delete_calls += 1
        existing = self.claims.get((namespace, key))
        if (
            existing is None
            or existing["claim_token"] != claim_token
            or existing["claim_id"] != claim_id
            or existing["claim_generation"] != claim_generation
        ):
            return {"deleted": False, "replayed": False, "stale": True}
        if existing["revoked"]:
            return {"deleted": False, "replayed": True, "stale": False}
        existing["revoked"] = True
        return {"deleted": True, "replayed": False, "stale": False}


def _host() -> FakeHost:
    """构造声明 GangSet 与密钥绑定模型的测试宿主。"""
    host = FakeHost(plugin_id="training-core").declare_model(
        "GangSet",
        fields={
            "id": "uuid",
            "root_job_id": "str",
            "expected_members": "int",
            "members_ready": "int",
            "members_completed": "int",
            "rendezvous_master_addr": "str",
            "rendezvous_master_port": "int",
            "rendezvous_secret_redacted": "str",
            "state": "str",
            "version": "int",
            "idempotency_key": "str",
            "created_at": "datetime",
            "updated_at": "datetime",
        },
        operations=("get", "list", "create", "update"),
        readable_fields=(
            "root_job_id",
            "expected_members",
            "members_ready",
            "members_completed",
            "rendezvous_master_addr",
            "rendezvous_master_port",
            "rendezvous_secret_redacted",
            "state",
            "version",
            "idempotency_key",
            "created_at",
            "updated_at",
        ),
        writable_fields=(
            "root_job_id",
            "expected_members",
            "members_ready",
            "members_completed",
            "rendezvous_master_addr",
            "rendezvous_master_port",
            "rendezvous_secret_redacted",
            "state",
        ),
        filters={"root_job_id": ("eq",), "state": ("eq",)},
        ordering=("id",),
        scope="plugin",
        idempotency_field="idempotency_key",
    )
    return host.declare_model(
        "GangRendezvousSecretBinding",
        fields={
            "id": "uuid",
            "gang_id": "str",
            "root_job_id": "str",
            "secret_ref": "str",
            "claim_id": "str",
            "claim_generation": "int",
            "state": "str",
            "released_at": "datetime",
            "invalidated_at": "datetime",
            "invalid_reason": "str",
            "version": "int",
            "idempotency_key": "str",
            "created_at": "datetime",
            "updated_at": "datetime",
        },
        operations=("list", "create", "update"),
        readable_fields=(
            "gang_id",
            "root_job_id",
            "secret_ref",
            "claim_id",
            "claim_generation",
            "state",
            "released_at",
            "invalidated_at",
            "invalid_reason",
            "version",
            "idempotency_key",
            "created_at",
            "updated_at",
        ),
        writable_fields=(
            "gang_id",
            "root_job_id",
            "secret_ref",
            "claim_id",
            "claim_generation",
            "state",
            "released_at",
            "invalidated_at",
            "invalid_reason",
        ),
        filters={
            "gang_id": ("eq",),
            "root_job_id": ("eq",),
            "claim_id": ("eq",),
            "state": ("eq",),
        },
        ordering=("gang_id", "id"),
        scope="plugin",
        idempotency_field="idempotency_key",
    )


def _repository(host: FakeHost):
    """从测试宿主构造调度器数据仓储。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    return SchedulerDataRepository(host.context().data)


def _create_gang(repository):
    """创建一个期望两名成员的双成员 Gang 集合并返回其根作业号。"""
    root_job_id = str(uuid4())
    gang = repository.create_gang_set(
        root_job_id=root_job_id,
        expected_members=2,
        rendezvous_master_port=29500,
    )
    return gang, root_job_id


def _bind(repository, gang, root_job_id, claim_id, generation=1):
    """为指定 gang 绑定一次密钥申领声明。"""
    return repository.bind_gang_rendezvous_secret_claim(
        gang_id=gang.id,
        root_job_id=root_job_id,
        secret_ref=(
            "plugin-secret://training-core/gang-rendezvous/"
            f"{gang.id}"
        ),
        claim_id=claim_id,
        claim_generation=generation,
    )


def test_v3_gang_secret_binding_persists_replays_and_releases_with_fencing():
    """绑定可重放，释放要求代号匹配，库内不落令牌与明文。"""
    host = _host()
    repository = _repository(host)
    gang, root_job_id = _create_gang(repository)
    claim_id = str(uuid4())
    first = _bind(repository, gang, root_job_id, claim_id)
    replayed = _bind(repository, gang, root_job_id, claim_id)
    recovered = repository.get_gang_rendezvous_secret_binding(gang.id)
    now = datetime.fromtimestamp(host.gateway.fixed_time, tz=timezone.utc)
    stale = repository.release_gang_rendezvous_secret_binding(
        gang_id=gang.id,
        claim_id=claim_id,
        claim_generation=2,
        released_at=now + timedelta(minutes=1),
    )
    released = repository.release_gang_rendezvous_secret_binding(
        gang_id=gang.id,
        claim_id=claim_id,
        claim_generation=1,
        released_at=now + timedelta(minutes=2),
    )
    release_replay = repository.release_gang_rendezvous_secret_binding(
        gang_id=gang.id,
        claim_id=claim_id,
        claim_generation=1,
        released_at=now + timedelta(minutes=3),
    )

    assert first.created is True
    assert replayed.created is False
    assert recovered is not None and recovered.id == first.id
    assert recovered.claim_id == claim_id
    assert stale.stale is True
    assert released.released is True and released.binding is not None
    assert released.binding.version == first.version + 1
    assert release_replay.replayed is True
    row = host.gateway.declared_v3_models["GangRendezvousSecretBinding"].rows[0]
    assert "claim_token" not in row
    assert "value" not in row
    assert row["state"] == "released"


@pytest.mark.parametrize("attack", ("extra_field", "boolean_generation"))
def test_v3_gang_secret_binding_rejects_malformed_create_and_rolls_back(attack):
    """绑定创建响应多出字段或代号为布尔时拒绝并回滚。"""
    host = _host()
    repository = _repository(host)
    gang, root_job_id = _create_gang(repository)
    original_call_data = host.gateway.call_data

    def call_data(model: str, operation: str, request: object):
        """在绑定创建响应上注入额外字段或布尔代号。"""
        result = original_call_data(model, operation, request)
        if (model, operation) != ("GangRendezvousSecretBinding", "create"):
            return result
        if attack == "extra_field":
            return result._replace(fields={**dict(result.fields), "unexpected": "forged"})
        return result._replace(
            fields={**dict(result.fields), "claim_generation": True},
        )

    host.gateway.call_data = call_data

    with pytest.raises(ValueError, match="binding 响应无效"):
        _bind(repository, gang, root_job_id, str(uuid4()))

    assert host.gateway.declared_v3_models["GangRendezvousSecretBinding"].rows == []
    assert any(
        name == "data:_transaction:rollback"
        for name, _args, _kwargs in host.gateway.calls
    )


def test_v3_gang_secret_binding_retries_complete_release_transaction_after_cas():
    """释放遇到 CAS 冲突后重试，整笔事务重跑且只回滚一次。"""
    host = _host()
    repository = _repository(host)
    gang, root_job_id = _create_gang(repository)
    claim_id = str(uuid4())
    first = _bind(repository, gang, root_job_id, claim_id)
    original_call_data = host.gateway.call_data
    update_attempts = 0

    def call_data(model: str, operation: str, request: object):
        """首次绑定更新注入 CAS 冲突，之后放行。"""
        nonlocal update_attempts
        if (model, operation) == ("GangRendezvousSecretBinding", "update"):
            update_attempts += 1
            if update_attempts == 1:
                raise PluginConflictError("injected Secret binding CAS conflict")
        return original_call_data(model, operation, request)

    host.gateway.call_data = call_data
    now = datetime.fromtimestamp(host.gateway.fixed_time, tz=timezone.utc)

    released = repository.release_gang_rendezvous_secret_binding(
        gang_id=gang.id,
        claim_id=claim_id,
        claim_generation=first.claim_generation,
        released_at=now + timedelta(minutes=1),
    )

    assert released.released is True
    assert update_attempts == 2
    assert sum(
        name == "data:_transaction:rollback"
        for name, _args, _kwargs in host.gateway.calls
    ) == 1


def test_v3_gang_secret_binding_rejects_wrong_root_without_partial_row():
    """根作业号不匹配时拒绝绑定，不留下半条绑定记录。"""
    host = _host()
    repository = _repository(host)
    gang, _root_job_id = _create_gang(repository)

    with pytest.raises(ValueError, match="当前不可绑定"):
        _bind(repository, gang, str(uuid4()), str(uuid4()))

    assert host.gateway.declared_v3_models["GangRendezvousSecretBinding"].rows == []


def test_v3_persisted_secret_recovers_in_new_process_without_reclaiming():
    """新进程从既有绑定恢复同一密钥，不重新申领，且 repr 不泄漏凭据。"""
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.rendezvous_secret_binding_v3 import (
        ensure_persisted_gang_rendezvous_secret,
    )

    host = _host()
    first_repository = _repository(host)
    gang, root_job_id = _create_gang(first_repository)
    secret_host = _SecretHost(host.gateway)
    now = datetime(2026, 7, 17, 4, 0, tzinfo=timezone.utc)

    first = ensure_persisted_gang_rendezvous_secret(
        secret_host,
        first_repository,
        gang_id=gang.id,
        root_job_id=root_job_id,
        now=now,
        expires_at=now + timedelta(hours=2),
    )
    recovered = ensure_persisted_gang_rendezvous_secret(
        secret_host,
        SchedulerDataRepository(host.context().data),
        gang_id=gang.id,
        root_job_id=root_job_id,
        now=now + timedelta(minutes=1),
        expires_at=now + timedelta(hours=2),
    )

    assert first.recovered is False
    assert recovered.recovered is True
    assert recovered.material.value == first.material.value
    assert recovered.binding.claim_id == first.binding.claim_id
    assert secret_host.claim_calls == 1
    assert secret_host.resolve_calls == 1
    assert first.material.value not in repr(first)
    assert first.material.claim_token not in repr(first)
    assert first.material.claim_id not in repr(first)
    assert "claim_generation=" not in repr(first)
    assert first.binding.claim_id not in repr(first.binding)
    assert "claim_generation=" not in repr(first.binding)
    row = host.gateway.declared_v3_models["GangRendezvousSecretBinding"].rows[0]
    assert first.material.value not in repr(row)
    assert first.material.claim_token not in repr(row)


def test_v3_persisted_secret_compensates_claim_after_binding_write_failure(monkeypatch):
    """绑定落库失败时补偿撤销已申领密钥，下次重新申领且代号自增。"""
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.rendezvous_secret_binding_v3 import (
        ensure_persisted_gang_rendezvous_secret,
    )

    host = _host()
    first_repository = _repository(host)
    gang, root_job_id = _create_gang(first_repository)
    secret_host = _SecretHost(host.gateway)
    now = datetime(2026, 7, 17, 4, 0, tzinfo=timezone.utc)
    original_bind = SchedulerDataRepository.bind_gang_rendezvous_secret_claim
    failures = 0

    def fail_first_binding(self, **kwargs):
        """首次绑定落库注入崩溃，其余调用放行。"""
        nonlocal failures
        if self is first_repository and failures == 0:
            failures += 1
            raise RuntimeError("injected binding persistence crash")
        return original_bind(self, **kwargs)

    monkeypatch.setattr(
        SchedulerDataRepository,
        "bind_gang_rendezvous_secret_claim",
        fail_first_binding,
    )
    with pytest.raises(RuntimeError, match="persistence crash"):
        ensure_persisted_gang_rendezvous_secret(
            secret_host,
            first_repository,
            gang_id=gang.id,
            root_job_id=root_job_id,
            now=now,
            expires_at=now + timedelta(hours=2),
        )

    assert host.gateway.declared_v3_models["GangRendezvousSecretBinding"].rows == []
    assert secret_host.delete_calls == 1
    assert secret_host.claims[("gang-rendezvous", gang.id)]["revoked"] is True
    recovered = ensure_persisted_gang_rendezvous_secret(
        secret_host,
        SchedulerDataRepository(host.context().data),
        gang_id=gang.id,
        root_job_id=root_job_id,
        now=now + timedelta(minutes=1),
        expires_at=now + timedelta(hours=2),
    )

    assert recovered.recovered is False
    assert recovered.material.created is True
    assert recovered.material.claim_generation == 2
    assert secret_host.claim_calls == 2
    assert secret_host.resolve_calls == 0
    assert len(host.gateway.declared_v3_models["GangRendezvousSecretBinding"].rows) == 1


def test_v3_persisted_secret_finishes_binding_release_after_host_delete_crash(monkeypatch):
    """宿主删除后绑定更新崩溃时，下次释放按重放补齐 released 状态。"""
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.rendezvous_secret_binding_v3 import (
        ensure_persisted_gang_rendezvous_secret,
        release_persisted_gang_rendezvous_secret,
    )

    host = _host()
    first_repository = _repository(host)
    gang, root_job_id = _create_gang(first_repository)
    secret_host = _SecretHost(host.gateway)
    now = datetime(2026, 7, 17, 4, 0, tzinfo=timezone.utc)
    ensure_persisted_gang_rendezvous_secret(
        secret_host,
        first_repository,
        gang_id=gang.id,
        root_job_id=root_job_id,
        now=now,
        expires_at=now + timedelta(hours=2),
    )
    original_release = SchedulerDataRepository.release_gang_rendezvous_secret_binding
    failures = 0

    def fail_first_release(self, **kwargs):
        """宿主删除成功后注入绑定释放崩溃，其余调用放行。"""
        nonlocal failures
        if self is first_repository and failures == 0:
            failures += 1
            raise RuntimeError("injected post-delete binding crash")
        return original_release(self, **kwargs)

    monkeypatch.setattr(
        SchedulerDataRepository,
        "release_gang_rendezvous_secret_binding",
        fail_first_release,
    )
    with pytest.raises(RuntimeError, match="post-delete"):
        release_persisted_gang_rendezvous_secret(
            secret_host,
            first_repository,
            gang_id=gang.id,
            released_at=now + timedelta(minutes=1),
        )
    row = host.gateway.declared_v3_models["GangRendezvousSecretBinding"].rows[0]
    assert row["state"] == "active"

    recovered = release_persisted_gang_rendezvous_secret(
        secret_host,
        SchedulerDataRepository(host.context().data),
        gang_id=gang.id,
        released_at=now + timedelta(minutes=2),
    )

    assert recovered.replayed is True
    assert recovered.binding is not None and recovered.binding.state == "released"
    assert secret_host.delete_calls == 2
    assert host.gateway.declared_v3_models["GangRendezvousSecretBinding"].rows[0]["state"] == "released"


def test_v3_persisted_secret_recovers_committed_binding_after_response_loss(monkeypatch):
    """绑定已提交但响应丢失时，下次直接恢复而不撤销密钥。"""
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.rendezvous_secret_binding_v3 import (
        ensure_persisted_gang_rendezvous_secret,
    )

    host = _host()
    repository = _repository(host)
    gang, root_job_id = _create_gang(repository)
    secret_host = _SecretHost(host.gateway)
    now = datetime(2026, 7, 17, 4, 0, tzinfo=timezone.utc)
    original_bind = SchedulerDataRepository.bind_gang_rendezvous_secret_claim
    failures = 0

    def commit_then_lose_response(self, **kwargs):
        """首次绑定先提交成功再抛异常，模拟响应丢失。"""
        nonlocal failures
        result = original_bind(self, **kwargs)
        if self is repository and failures == 0:
            failures += 1
            raise RuntimeError("injected committed binding response loss")
        return result

    monkeypatch.setattr(
        SchedulerDataRepository,
        "bind_gang_rendezvous_secret_claim",
        commit_then_lose_response,
    )

    recovered = ensure_persisted_gang_rendezvous_secret(
        secret_host,
        repository,
        gang_id=gang.id,
        root_job_id=root_job_id,
        now=now,
        expires_at=now + timedelta(hours=2),
    )

    assert recovered.recovered is True
    assert recovered.binding.state == "active"
    assert secret_host.delete_calls == 0
    assert len(host.gateway.declared_v3_models["GangRendezvousSecretBinding"].rows) == 1


def test_v3_persisted_secret_bind_failure_remains_recoverable_when_compensation_fails(
    monkeypatch,
):
    """绑定与补偿双双失败时抛出需恢复错误，密钥仍可事后恢复。"""
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.rendezvous_secret_binding_v3 import (
        GangRendezvousSecretRecoveryRequiredError,
        ensure_persisted_gang_rendezvous_secret,
    )

    host = _host()
    repository = _repository(host)
    gang, root_job_id = _create_gang(repository)
    secret_host = _SecretHost(host.gateway)
    now = datetime(2026, 7, 17, 4, 0, tzinfo=timezone.utc)
    original_bind = SchedulerDataRepository.bind_gang_rendezvous_secret_claim
    failures = 0

    def fail_first_binding(self, **kwargs):
        """首次绑定注入失败，其余调用放行。"""
        nonlocal failures
        if self is repository and failures == 0:
            failures += 1
            raise RuntimeError("injected binding failure")
        return original_bind(self, **kwargs)

    delete_attempts = 0

    def fail_compensation(*args, **kwargs):
        """补偿删除注入失败，模拟撤销未生效。"""
        nonlocal delete_attempts
        secret_host._assert_outside_data_transaction()
        delete_attempts += 1
        raise RuntimeError("injected compensation failure")

    monkeypatch.setattr(
        SchedulerDataRepository,
        "bind_gang_rendezvous_secret_claim",
        fail_first_binding,
    )
    monkeypatch.setattr(secret_host, "host_delete_claimed_secret", fail_compensation)

    with pytest.raises(GangRendezvousSecretRecoveryRequiredError) as caught:
        ensure_persisted_gang_rendezvous_secret(
            secret_host,
            repository,
            gang_id=gang.id,
            root_job_id=root_job_id,
            now=now,
            expires_at=now + timedelta(hours=2),
        )
    assert isinstance(caught.value.__cause__, RuntimeError)
    assert str(caught.value.__cause__) == "injected binding failure"
    assert "claim" not in repr(caught.value).lower()

    assert delete_attempts == 1
    assert secret_host.claims[("gang-rendezvous", gang.id)]["revoked"] is False
    recovered = ensure_persisted_gang_rendezvous_secret(
        secret_host,
        SchedulerDataRepository(host.context().data),
        gang_id=gang.id,
        root_job_id=root_job_id,
        now=now + timedelta(minutes=1),
        expires_at=now + timedelta(hours=2),
    )
    assert recovered.recovered is True
    assert recovered.material.created is False
    assert recovered.binding.state == "active"


def test_v3_claim_compensation_invalidates_binding_that_races_after_delete(monkeypatch):
    """删除后抢跑写入的绑定被判定过期作废，宿主密钥仍被撤销。"""
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.rendezvous_secret_binding_v3 import (
        ensure_persisted_gang_rendezvous_secret,
    )

    host = _host()
    repository = _repository(host)
    gang, root_job_id = _create_gang(repository)
    secret_host = _SecretHost(host.gateway)
    now = datetime(2026, 7, 17, 4, 0, tzinfo=timezone.utc)
    original_bind = SchedulerDataRepository.bind_gang_rendezvous_secret_claim
    original_delete = secret_host.host_delete_claimed_secret
    failures = 0

    def fail_first_binding(self, **kwargs):
        """首次绑定注入提交前失败，其余调用放行。"""
        nonlocal failures
        if self is repository and failures == 0:
            failures += 1
            raise RuntimeError("injected pre-commit binding failure")
        return original_bind(self, **kwargs)

    def delete_then_bind(namespace, key, claim_token, claim_id, claim_generation):
        """删除完成后抢跑写入一条绑定，模拟补偿期间的并发。"""
        result = original_delete(
            namespace,
            key,
            claim_token,
            claim_id,
            claim_generation,
        )
        raced = original_bind(
            repository,
            gang_id=gang.id,
            root_job_id=root_job_id,
            secret_ref=(
                "plugin-secret://training-core/gang-rendezvous/"
                f"{gang.id}"
            ),
            claim_id=claim_id,
            claim_generation=claim_generation,
        )
        assert raced.state == "active"
        return result

    monkeypatch.setattr(
        SchedulerDataRepository,
        "bind_gang_rendezvous_secret_claim",
        fail_first_binding,
    )
    monkeypatch.setattr(secret_host, "host_delete_claimed_secret", delete_then_bind)

    with pytest.raises(RuntimeError, match="pre-commit binding failure"):
        ensure_persisted_gang_rendezvous_secret(
            secret_host,
            repository,
            gang_id=gang.id,
            root_job_id=root_job_id,
            now=now,
            expires_at=now + timedelta(hours=2),
        )

    terminal = repository.get_gang_rendezvous_secret_binding(gang.id)
    assert terminal is not None
    assert terminal.state == "invalid"
    assert terminal.invalid_reason == "stale"
    assert secret_host.claims[("gang-rendezvous", gang.id)]["revoked"] is True


def test_v3_bind_failure_does_not_delete_when_commit_state_cannot_be_read(monkeypatch):
    """提交状态无法确认时不删除密钥，交由后续恢复流程处理。"""
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.rendezvous_secret_binding_v3 import (
        GangRendezvousSecretRecoveryRequiredError,
        ensure_persisted_gang_rendezvous_secret,
    )

    host = _host()
    repository = _repository(host)
    gang, root_job_id = _create_gang(repository)
    secret_host = _SecretHost(host.gateway)
    now = datetime(2026, 7, 17, 4, 0, tzinfo=timezone.utc)
    original_bind = SchedulerDataRepository.bind_gang_rendezvous_secret_claim
    original_get = SchedulerDataRepository.get_gang_rendezvous_secret_binding
    binding_failures = 0
    reads = 0

    def fail_first_binding(self, **kwargs):
        """首次绑定注入失败且提交状态不可知。"""
        nonlocal binding_failures
        if self is repository and binding_failures == 0:
            binding_failures += 1
            raise RuntimeError("injected unknown binding commit state")
        return original_bind(self, **kwargs)

    def fail_recovery_read(self, gang_id):
        """恢复读取在第二次调用时注入失败。"""
        nonlocal reads
        if self is repository:
            reads += 1
            if reads == 2:
                raise RuntimeError("injected binding recovery read failure")
        return original_get(self, gang_id)

    monkeypatch.setattr(
        SchedulerDataRepository,
        "bind_gang_rendezvous_secret_claim",
        fail_first_binding,
    )
    monkeypatch.setattr(
        SchedulerDataRepository,
        "get_gang_rendezvous_secret_binding",
        fail_recovery_read,
    )

    with pytest.raises(GangRendezvousSecretRecoveryRequiredError):
        ensure_persisted_gang_rendezvous_secret(
            secret_host,
            repository,
            gang_id=gang.id,
            root_job_id=root_job_id,
            now=now,
            expires_at=now + timedelta(hours=2),
        )

    assert secret_host.delete_calls == 0
    assert secret_host.claims[("gang-rendezvous", gang.id)]["revoked"] is False
    recovered = ensure_persisted_gang_rendezvous_secret(
        secret_host,
        SchedulerDataRepository(host.context().data),
        gang_id=gang.id,
        root_job_id=root_job_id,
        now=now + timedelta(minutes=1),
        expires_at=now + timedelta(hours=2),
    )
    assert recovered.recovered is True
    assert recovered.binding.state == "active"


@pytest.mark.parametrize(
    ("failure", "reason"),
    (
        ("missing", "missing"),
        ("expired", "expired"),
        ("replaced", "replaced"),
        ("stale_token", "stale"),
    ),
)
def test_v3_active_binding_converges_when_host_material_is_unusable(failure, reason):
    """宿主密钥缺失、过期或被替换时绑定收敛为作废，重放不再查宿主。"""
    from backend.scheduler.services.rendezvous_secret_binding_v3 import (
        GangRendezvousSecretUnavailableError,
        ensure_persisted_gang_rendezvous_secret,
    )

    host = _host()
    repository = _repository(host)
    gang, root_job_id = _create_gang(repository)
    secret_host = _SecretHost(host.gateway)
    now = datetime(2026, 7, 17, 4, 0, tzinfo=timezone.utc)
    ensure_persisted_gang_rendezvous_secret(
        secret_host,
        repository,
        gang_id=gang.id,
        root_job_id=root_job_id,
        now=now,
        expires_at=now + timedelta(hours=2),
    )
    identity = ("gang-rendezvous", gang.id)
    if failure == "missing":
        del secret_host.claims[identity]
    elif failure == "expired":
        def expired(namespace, key):
            """模拟宿主密钥已过期，解析时抛 KeyError。"""
            secret_host._assert_outside_data_transaction()
            secret_host.resolve_calls += 1
            raise KeyError("secret expired")

        secret_host.host_resolve_secret = expired
    elif failure == "replaced":
        secret_host.claims[identity]["claim_id"] = str(uuid4())
        secret_host.claims[identity]["claim_generation"] = 2
    else:
        secret_host.claims[identity]["claim_token"] = "0" * 64

    with pytest.raises(GangRendezvousSecretUnavailableError) as caught:
        ensure_persisted_gang_rendezvous_secret(
            secret_host,
            repository,
            gang_id=gang.id,
            root_job_id=root_job_id,
            now=now + timedelta(minutes=1),
            expires_at=now + timedelta(hours=2),
        )
    assert caught.value.reason == reason
    terminal = repository.get_gang_rendezvous_secret_binding(gang.id)
    assert terminal is not None
    assert terminal.state == "invalid"
    assert terminal.invalid_reason == reason
    assert terminal.invalidated_at == now + timedelta(minutes=1)
    resolve_calls = secret_host.resolve_calls

    with pytest.raises(GangRendezvousSecretUnavailableError) as replayed:
        ensure_persisted_gang_rendezvous_secret(
            secret_host,
            repository,
            gang_id=gang.id,
            root_job_id=root_job_id,
            now=now + timedelta(minutes=2),
            expires_at=now + timedelta(hours=2),
        )
    assert replayed.value.reason == reason
    assert secret_host.resolve_calls == resolve_calls


def test_v3_release_marks_binding_invalid_when_host_claim_is_stale():
    """宿主侧申领已被替换时，释放把绑定标为过期作废。"""
    from backend.scheduler.services.rendezvous_secret_binding_v3 import (
        GangRendezvousSecretUnavailableError,
        ensure_persisted_gang_rendezvous_secret,
        release_persisted_gang_rendezvous_secret,
    )

    host = _host()
    repository = _repository(host)
    gang, root_job_id = _create_gang(repository)
    secret_host = _SecretHost(host.gateway)
    now = datetime(2026, 7, 17, 4, 0, tzinfo=timezone.utc)
    ensure_persisted_gang_rendezvous_secret(
        secret_host,
        repository,
        gang_id=gang.id,
        root_job_id=root_job_id,
        now=now,
        expires_at=now + timedelta(hours=2),
    )
    secret_host.claims[("gang-rendezvous", gang.id)]["claim_id"] = str(uuid4())
    secret_host.claims[("gang-rendezvous", gang.id)]["claim_generation"] = 2

    result = release_persisted_gang_rendezvous_secret(
        secret_host,
        repository,
        gang_id=gang.id,
        released_at=now + timedelta(minutes=1),
    )

    assert (result.deleted, result.replayed, result.stale) == (False, False, True)
    assert result.binding is not None
    assert result.binding.state == "invalid"
    assert result.binding.invalid_reason == "stale"
    with pytest.raises(GangRendezvousSecretUnavailableError, match="stale"):
        ensure_persisted_gang_rendezvous_secret(
            secret_host,
            repository,
            gang_id=gang.id,
            root_job_id=root_job_id,
            now=now + timedelta(minutes=2),
            expires_at=now + timedelta(hours=2),
        )


def test_v3_concurrent_release_normalizes_host_delete_and_database_replay(monkeypatch):
    """并发释放的宿主删除与数据库重放被归一为一次真实删除。"""
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.rendezvous_secret_binding_v3 import (
        ensure_persisted_gang_rendezvous_secret,
        release_persisted_gang_rendezvous_secret,
    )

    host = _host()
    repository = _repository(host)
    gang, root_job_id = _create_gang(repository)
    secret_host = _SecretHost(host.gateway)
    now = datetime(2026, 7, 17, 4, 0, tzinfo=timezone.utc)
    ensure_persisted_gang_rendezvous_secret(
        secret_host,
        repository,
        gang_id=gang.id,
        root_job_id=root_job_id,
        now=now,
        expires_at=now + timedelta(hours=2),
    )
    original_release = SchedulerDataRepository.release_gang_rendezvous_secret_binding

    def concurrent_release_then_replay(self, **kwargs):
        """先真实释放再重放一次，模拟并发释放窗口。"""
        first = original_release(self, **kwargs)
        assert first.released is True
        replay = original_release(self, **kwargs)
        assert replay.replayed is True
        return replay

    monkeypatch.setattr(
        SchedulerDataRepository,
        "release_gang_rendezvous_secret_binding",
        concurrent_release_then_replay,
    )

    result = release_persisted_gang_rendezvous_secret(
        secret_host,
        repository,
        gang_id=gang.id,
        released_at=now + timedelta(minutes=1),
    )

    assert (result.deleted, result.replayed, result.stale) == (True, False, False)
    assert result.binding is not None and result.binding.state == "released"
