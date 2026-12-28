from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest


def _provider() -> dict[str, object]:
    """创建推理提供方的测试配置数据"""
    return {
        "name": "managed-openai", "protocol": "openai_chat", "base_url": "https://api.example.test/v1",
        "egress_policy": "approved-ai", "timeout_seconds": 30, "max_concurrency": 2,
        "max_request_bytes": 1024, "max_response_bytes": 2048, "max_stream_seconds": 60,
        "models_json": ["gpt-4.1-mini"],
    }


class Repository:
    """推理服务的测试仓储实现，模拟提供方、凭据和会话管理"""

    def __init__(self):
        """初始化测试仓储，加载默认提供方"""
        self.providers = [{"id": str(uuid4()), **_provider(), "state": "active", "version": 1}]
        self.credentials: list[dict[str, object]] = []
        self.pool: list[dict[str, object]] = []
        self.sessions: list[dict[str, object]] = []
        self.policies: list[dict[str, object]] = []
        self.sources: list[dict[str, object]] = []
        self.installations: list[dict[str, object]] = []
        self.runs: list[dict[str, object]] = []

    def create_provider(self, values, key):
        return {"id": str(uuid4()), **values, "idempotency_key": key, "version": 1}

    def list_providers(self, *, active_only):
        return tuple(item for item in self.providers if not active_only or item["state"] == "active")

    def get_provider(self, provider_id):
        return next((dict(item) for item in self.providers if item["id"] == provider_id), None)

    def update_provider(self, provider_id, values, expected_version):
        return {"id": provider_id, **values, "version": expected_version + 1}

    def create_credential(self, values, key):
        value = {"id": str(uuid4()), **values, "idempotency_key": key, "version": 1}
        self.credentials.append(value)
        return dict(value)

    def update_credential(self, credential_id, values, expected_version):
        current = next(item for item in self.credentials if item["id"] == credential_id)
        if current["version"] != expected_version:
            raise RuntimeError("inference credential changed")
        current.update(values)
        current["version"] += 1
        return dict(current)

    def get_credential_by_idempotency(self, key):
        return next((dict(item) for item in self.credentials if item["idempotency_key"] == key), None)

    def list_credentials(self, *, provider_id, owner_user_id, platform_only):
        values = [item for item in self.credentials if not provider_id or item["provider_id"] == provider_id]
        if platform_only:
            values = [item for item in values if item["owner_kind"] == "platform"]
        elif owner_user_id is not None:
            values = [item for item in values if item["owner_user_id"] == owner_user_id]
        return tuple(dict(item) for item in values)

    def create_pool_member(self, values, key):
        value = {"id": str(uuid4()), **values, "idempotency_key": key, "version": 1}
        self.pool.append(value)
        return dict(value)

    def list_pool_members(self, provider_id):
        return tuple(dict(item) for item in self.pool if item["provider_id"] == provider_id)

    def create_session(self, values, key):
        value = {"id": str(uuid4()), **values, "idempotency_key": key, "version": 1}
        self.sessions.append(value)
        return dict(value)

    def update_session(self, session_id, values, expected_version):
        current = next(item for item in self.sessions if item["id"] == session_id)
        if current["version"] != expected_version:
            raise RuntimeError("inference session changed")
        current.update(values)
        current["version"] += 1
        return dict(current)

    def list_sessions(self, *, workspace_id, owner_user_id):
        return tuple(dict(item) for item in self.sessions if item["workspace_id"] == workspace_id and (owner_user_id is None or item["owner_user_id"] == owner_user_id))

    def active_session(self, *, workspace_id, owner_user_id, provider_id, model_id, credential_source):
        return next((dict(item) for item in reversed(self.sessions) if item["workspace_id"] == workspace_id and item["owner_user_id"] == owner_user_id and item["provider_id"] == provider_id and item["model_id"] == model_id and (credential_source is None or item["credential_source"] == credential_source) and item["state"] == "active"), None)

    def list_usage(self, **_kwargs):
        return ()

    def upsert_policy(self, values, key):
        existing = next((item for item in self.policies if item["project_id"] == values["project_id"]), None)
        if existing is not None:
            existing.update({"extensions_json": values["extensions_json"], "state": values["state"], "revision": existing["revision"] + 1})
            return dict(existing)
        value = {"id": str(uuid4()), **values, "idempotency_key": key}
        self.policies.append(value)
        return dict(value)

    def create_source(self, values, key):
        value = {"id": str(uuid4()), **values, "idempotency_key": key}
        self.sources.append(value)
        return dict(value)

    def list_sources(self, *, active_only):
        return tuple(dict(item) for item in self.sources if not active_only or item["state"] == "active")

    def list_policies(self):
        return tuple(dict(item) for item in self.policies)

    def create_installation(self, values, key):
        value = {"id": str(uuid4()), **values, "idempotency_key": key}
        self.installations.append(value)
        return dict(value)

    def list_installations(self, *, workspace_id):
        return tuple(dict(item) for item in self.installations if item["workspace_id"] == workspace_id)

    def reserve_run(self, values, *, now, lease_seconds):
        value = {"id": str(uuid4()), **values, "reservation_id": str(uuid4()), "now": now, "lease_seconds": lease_seconds}
        self.runs.append(value)
        return dict(value)


def _service(repository: Repository, events: list[tuple[str, dict, str]]):
    """创建推理服务的测试实例，注入依赖"""
    from backend.services.inference import WorkspaceInferenceService
    return WorkspaceInferenceService(
        repository,
        store_secret=lambda key, value: f"plugin-secret://training-workspace/workspace-inference/{key}",
        delete_secret=lambda _reference: None,
        enqueue=lambda kind, payload, key: events.append((kind, payload, key)),
        now=lambda: datetime(2026, 8, 8, tzinfo=timezone.utc),
    )


def _actor(user_id=7, superuser=False):
    """创建操作者上下文的测试辅助函数"""
    from backend.dtos import ActorContext
    return ActorContext(user_id=user_id, is_superuser=superuser)


def _workspace(owner=7):
    """创建工作区的测试配置数据"""
    return {"id": str(uuid4()), "project_id": str(uuid4()), "owner_user_id": owner}


def _artifact(extension_id="vendor.safe"):
    """创建扩展制品的测试配置数据"""
    return {"extension_id": extension_id, "version": "1.2.3", "sha256": "a" * 64, "artifact_ref": "minio-object://training-workspace/extensions/vendor.safe.vsix", "signature_ref": "minio-object://training-workspace/extensions/vendor.safe.vsix.sig", "capabilities": ["chat"]}


def _source():
    """创建扩展源的测试配置数据"""
    return {"name": "workspace-extensions", "artifact_prefix": "minio-object://training-workspace/extensions", "public_key_ref": "plugin-secret://training-workspace/extension-signing/public"}


def test_platform_pool_requires_admin_and_never_returns_secret_ref():
    """验证平台池需要管理员权限且从不返回密钥引用"""
    from backend.exceptions import WorkspaceForbidden
    repository, events = Repository(), []
    service = _service(repository, events)

    with pytest.raises(WorkspaceForbidden):
        service.save_credential(_actor(), provider_id=repository.providers[0]["id"], api_key="not-a-real-key", idempotency_key="u-credential", platform=True)

    saved = service.save_credential(_actor(superuser=True), provider_id=repository.providers[0]["id"], api_key="not-a-real-key", idempotency_key="platform-credential", platform=True)
    assert "secret_ref" not in saved
    assert repository.credentials[0]["secret_ref"].startswith("plugin-secret://training-workspace/")
    assert "not-a-real-key" not in repr(saved)


def test_user_byok_is_not_eligible_for_platform_pool_and_runs_are_enqueued():
    """验证用户 BYOK 不符合平台池条件且运行被入队"""
    from backend.exceptions import WorkspaceValidationError
    repository, events = Repository(), []
    service = _service(repository, events)
    provider_id = repository.providers[0]["id"]
    user_credential = service.save_credential(_actor(), provider_id=provider_id, api_key="user-secret-key", idempotency_key="user-key", platform=False)
    with pytest.raises(WorkspaceValidationError):
        service.add_pool_member(_actor(superuser=True), provider_id=provider_id, credential_id=user_credential["id"], priority=1, max_concurrency=1, rpm_limit=0, tpm_limit=0, idempotency_key="bad-pool")

    platform_credential = service.save_credential(_actor(superuser=True), provider_id=provider_id, api_key="platform-secret-key", idempotency_key="platform-key", platform=True)
    pool = service.add_pool_member(_actor(superuser=True), provider_id=provider_id, credential_id=platform_credential["id"], priority=1, max_concurrency=1, rpm_limit=0, tpm_limit=0, idempotency_key="good-pool")
    workspace = _workspace()
    session = service.open_session(_actor(), workspace=workspace, provider_id=provider_id, credential_source="platform", model_id="gpt-4.1-mini", idempotency_key="session-one")
    assert session["pool_member_id"] == pool["id"]
    run = service.enqueue_run(_actor(), session=session, request_hash="b" * 64, idempotency_key="run-one")
    assert events == [("training_workspace.inference.dispatch", {"run_id": run["id"]}, f"inference-run:{run['id']}")]


def test_platform_admission_uses_the_managed_pool_and_never_exposes_key_value():
    """验证平台接受使用托管池且从不暴露密钥值"""
    repository, events = Repository(), []
    service = _service(repository, events)
    provider_id = repository.providers[0]["id"]
    credential = service.save_credential(_actor(superuser=True), provider_id=provider_id, api_key="platform-secret-key", idempotency_key="platform-key", platform=True)
    service.add_pool_member(_actor(superuser=True), provider_id=provider_id, credential_id=credential["id"], priority=1, max_concurrency=1, rpm_limit=0, tpm_limit=0, idempotency_key="pool")

    admission = service.admit_platform_run(
        _actor(), workspace=_workspace(), protocol="openai_chat", model_id="gpt-4.1-mini",
        request_hash="a" * 64, idempotency_key="broker-request-1",
    )

    assert admission["model_id"] == "gpt-4.1-mini"
    assert admission["credential_ref"].startswith("plugin-secret://training-workspace/workspace-inference/inference.platform.")
    assert "platform-secret-key" not in repr(admission)
    assert events == []


def test_runtime_broker_settlement_requires_the_agent_event_workspace_binding():
    """验证运行时代理结算需要 Agent 事件的工作区绑定"""
    from backend.exceptions import WorkspaceForbidden

    class SettlementRepository(Repository):
        def __init__(self):
            super().__init__()
            self.settlements = []
            self.run_id = str(uuid4())
            self.workspace_id = str(uuid4())

        def run_with_reservation(self, run_id):
            assert run_id == self.run_id
            return ({"workspace_id": self.workspace_id}, {"state": "reserved"})

        def settle_run(self, *, run_id, usage, outcome, now):
            self.settlements.append((run_id, dict(usage), outcome, now))
            return {"run_id": run_id, "state": "settled"}

    repository, events = SettlementRepository(), []
    service = _service(repository, events)
    with pytest.raises(WorkspaceForbidden, match="workspace differs"):
        service.settle_runtime_broker_run(
            workspace_id=str(uuid4()),
            run_id=repository.run_id,
            usage={"input_tokens": 1, "output_tokens": 2, "total_tokens": 3},
            outcome="completed",
        )
    assert repository.settlements == []

    result = service.settle_runtime_broker_run(
        workspace_id=repository.workspace_id,
        run_id=repository.run_id,
        usage={"input_tokens": 1, "output_tokens": 2, "total_tokens": 3},
        outcome="completed",
    )
    assert result == {"run_id": repository.run_id, "state": "settled"}
    assert repository.settlements[0][0:3] == (
        repository.run_id,
        {"input_tokens": 1, "output_tokens": 2, "total_tokens": 3},
        "completed",
    )


def test_broker_admission_uses_platform_by_default_and_user_byok_only_after_explicit_selection():
    """验证代理接受默认使用平台且用户 BYOK 仅在显式选择后"""
    repository, events = Repository(), []
    service = _service(repository, events)
    provider_id = repository.providers[0]["id"]
    platform = service.save_credential(_actor(superuser=True), provider_id=provider_id, api_key="platform-secret-key", idempotency_key="platform-key", platform=True)
    service.add_pool_member(_actor(superuser=True), provider_id=provider_id, credential_id=platform["id"], priority=1, max_concurrency=1, rpm_limit=0, tpm_limit=0, idempotency_key="pool")
    user = service.save_credential(_actor(), provider_id=provider_id, api_key="user-secret-key", idempotency_key="user-key", platform=False)

    workspace = _workspace()
    default_admission = service.admit_run(
        _actor(), workspace=workspace, protocol="openai_chat", model_id="gpt-4.1-mini",
        request_hash="b" * 64, idempotency_key="broker-user-byok",
    )
    assert default_admission["credential_source"] == "platform"
    assert f"inference.platform.{provider_id}." in default_admission["credential_ref"]

    service.open_session(
        _actor(), workspace=workspace, provider_id=provider_id, credential_source="user",
        model_id="gpt-4.1-mini", idempotency_key="select-user-byok",
    )
    admission = service.admit_run(
        _actor(), workspace=workspace, protocol="openai_chat", model_id="gpt-4.1-mini",
        request_hash="c" * 64, idempotency_key="broker-user-byok-explicit",
    )

    assert admission["credential_source"] == "user"
    assert f"inference.user.{provider_id}." in admission["credential_ref"]
    assert user["id"] != platform["id"]
    assert "user-secret-key" not in repr(admission)


def test_selected_user_byok_failure_never_silently_falls_back_to_platform_pool():
    """验证选定用户 BYOK 失败绝不静默回退到平台池"""
    from backend.exceptions import WorkspaceConflictError
    repository, events = Repository(), []
    service = _service(repository, events)
    provider_id = repository.providers[0]["id"]
    platform = service.save_credential(_actor(superuser=True), provider_id=provider_id, api_key="platform-secret-key", idempotency_key="platform-key", platform=True)
    service.add_pool_member(_actor(superuser=True), provider_id=provider_id, credential_id=platform["id"], priority=1, max_concurrency=1, rpm_limit=0, tpm_limit=0, idempotency_key="pool")
    user = service.save_credential(_actor(), provider_id=provider_id, api_key="user-secret-key", idempotency_key="user-key", platform=False)
    workspace = _workspace()
    service.open_session(_actor(), workspace=workspace, provider_id=provider_id, credential_source="user", model_id="gpt-4.1-mini", idempotency_key="select-user")
    next(item for item in repository.credentials if item["id"] == user["id"])["state"] = "revoked"

    with pytest.raises(WorkspaceConflictError, match="selected user"):
        service.admit_run(_actor(), workspace=workspace, protocol="openai_chat", model_id="gpt-4.1-mini", request_hash="d" * 64, idempotency_key="broker-selected-user")


def test_revoked_byok_retries_secret_cleanup_after_a_transient_failure() -> None:
    """验证撤销的 BYOK 在瞬时失败后重试密钥清理"""
    from backend.services.inference import WorkspaceInferenceService

    repository, events = Repository(), []
    failures = [True]
    deleted: list[str] = []

    def delete_secret(reference: str) -> None:
        if failures and failures.pop():
            raise OSError("secret port unavailable")
        deleted.append(reference)

    service = WorkspaceInferenceService(
        repository,
        store_secret=lambda key, _value: f"plugin-secret://training-workspace/workspace-inference/{key}",
        delete_secret=delete_secret,
        enqueue=lambda kind, payload, key: events.append((kind, payload, key)),
        now=lambda: datetime(2026, 8, 8, tzinfo=timezone.utc),
    )
    credential = service.save_credential(
        _actor(), provider_id=repository.providers[0]["id"], api_key="user-secret-key",
        idempotency_key="user-key", platform=False,
    )

    with pytest.raises(OSError, match="secret port"):
        service.revoke_user_credential(
            _actor(), credential_id=credential["id"], expected_version=credential["version"],
        )
    persisted = repository.credentials[0]
    assert persisted["state"] == "revoked"
    assert persisted["secret_ref"].startswith("plugin-secret://training-workspace/")

    revoked = service.revoke_user_credential(
        _actor(), credential_id=credential["id"], expected_version=persisted["version"],
    )
    assert deleted and "secret_ref" not in revoked
    assert repository.credentials[0]["secret_ref"] == ""


def test_newer_user_byok_rotates_the_existing_session_on_next_admission() -> None:
    """验证较新用户 BYOK 在下次接受时轮换现有会话"""
    repository, events = Repository(), []
    service = _service(repository, events)
    provider_id = repository.providers[0]["id"]
    first = service.save_credential(
        _actor(), provider_id=provider_id, api_key="first-key",
        idempotency_key="user-key-one", platform=False,
    )
    workspace = _workspace()
    session = service.open_session(
        _actor(), workspace=workspace, provider_id=provider_id,
        credential_source="user", model_id="gpt-4.1-mini", idempotency_key="session-one",
    )
    second = service.save_credential(
        _actor(), provider_id=provider_id, api_key="second-key",
        idempotency_key="user-key-two", platform=False,
    )

    admission = service.admit_run(
        _actor(), workspace=workspace, protocol="openai_chat", model_id="gpt-4.1-mini",
        request_hash="e" * 64, idempotency_key="rotate-admission",
    )

    assert first["id"] != second["id"]
    assert repository.sessions[0]["id"] == session["id"]
    assert repository.sessions[0]["credential_id"] == second["id"]
    assert f"inference.user.{provider_id}." in admission["credential_ref"]


def test_usage_cost_is_derived_from_provider_pricing_not_client_input() -> None:
    """验证用量成本从提供方定价推导而非客户端输入"""
    from backend.repositories.inference import _cost_microunits

    provider = SimpleNamespace(fields={
        "pricing_json": {
            "gpt-4.1-mini": {
                "input_microunits_per_million": 1_000_000,
                "output_microunits_per_million": 3_000_000,
            },
        },
    })

    assert _cost_microunits(provider, "gpt-4.1-mini", 3, 5) == 18
    assert _cost_microunits(provider, "unpriced-model", 3, 5) == 0


def test_extension_request_must_match_current_policy_and_is_persisted_for_restart():
    """验证扩展请求必须匹配当前策略并为重启持久化"""
    from backend.exceptions import WorkspaceForbidden
    repository, events = Repository(), []
    service = _service(repository, events)
    workspace = _workspace()
    service.create_extension_source(_actor(superuser=True), value=_source(), idempotency_key="source-one")
    assert service.list_extension_sources(_actor(superuser=True)) == (
        {"name": "workspace-extensions", "state": "active", "version": 1},
    )
    service.set_extension_policy(_actor(superuser=True), project_id=workspace["project_id"], extensions=[_artifact()], idempotency_key="policy-one")
    installation = service.request_extension(_actor(), workspace=workspace, extension=_artifact(), idempotency_key="install-one")
    assert installation["state"] == "requested"
    assert service.list_installations(_actor(), workspace=workspace) == (installation,)
    assert events[-1] == ("training_workspace.extension.reconcile", {"installation_id": installation["id"]}, f"workspace-extension:{installation['id']}:1")
    with pytest.raises(WorkspaceForbidden):
        service.request_extension(_actor(), workspace=workspace, extension=_artifact("vendor.unapproved"), idempotency_key="install-two")


def test_session_rejects_disabled_provider_or_model_outside_administrator_catalog():
    """验证会话拒绝禁用提供方或管理员目录外的模型"""
    from backend.exceptions import WorkspaceConflictError
    repository, events = Repository(), []
    service = _service(repository, events)
    provider_id = repository.providers[0]["id"]
    service.save_credential(_actor(), provider_id=provider_id, api_key="user-secret-key", idempotency_key="user-key", platform=False)
    workspace = _workspace()

    with pytest.raises(WorkspaceConflictError, match="provider or model"):
        service.open_session(_actor(), workspace=workspace, provider_id=provider_id, credential_source="user", model_id="not-approved", idempotency_key="bad-model")

    repository.providers[0]["state"] = "disabled"
    with pytest.raises(WorkspaceConflictError, match="provider or model"):
        service.open_session(_actor(), workspace=workspace, provider_id=provider_id, credential_source="user", model_id="gpt-4.1-mini", idempotency_key="disabled-provider")


def test_extension_policy_replaces_same_scope_with_a_new_revision():
    """验证扩展策略以新版本替换同范围策略"""
    repository, events = Repository(), []
    service = _service(repository, events)
    workspace = _workspace()
    service.create_extension_source(_actor(superuser=True), value=_source(), idempotency_key="source-one")
    first = service.set_extension_policy(_actor(superuser=True), project_id=workspace["project_id"], extensions=[_artifact()], idempotency_key="policy-one")
    second = service.set_extension_policy(_actor(superuser=True), project_id=workspace["project_id"], extensions=[_artifact("vendor.other")], idempotency_key="policy-two")
    assert second["id"] == first["id"]
    assert second["revision"] == 2


def test_admit_run_relay_mode_when_provider_configured(monkeypatch):
    """provider 配置 relay_provider_key 时，admission 声明中转意图。

    中转地址由宿主系统服务（llm_relay.ticket.issue）签发票据时下发，
    服务层只声明意图、不下发地址——地址属宿主配置，不属于 admission 契约。
    """
    repository, events = Repository(), []
    service = _service(repository, events)
    provider_id = repository.providers[0]["id"]
    repository.providers[0]["pricing_json"] = {"relay_provider_key": "panel-openai"}
    platform = service.save_credential(_actor(superuser=True), provider_id=provider_id, api_key="platform-secret-key", idempotency_key="platform-key", platform=True)
    service.add_pool_member(_actor(superuser=True), provider_id=provider_id, credential_id=platform["id"], priority=1, max_concurrency=1, rpm_limit=0, tpm_limit=0, idempotency_key="pool")

    admission = service.admit_run(
        _actor(), workspace=_workspace(), protocol="openai_chat", model_id="gpt-4.1-mini",
        request_hash="e" * 64, idempotency_key="relay-admission",
    )

    assert admission["relay_provider_key"] == "panel-openai"
    # 旧字段仍在：settle 与审计路径依赖它们。
    assert admission["credential_source"] == "platform"
    assert admission["base_url"] == "https://api.example.test/v1"


def test_admit_run_stays_direct_without_relay_config():
    """provider 未配置 relay_provider_key 时保持直连行为——既有测试不受影响。"""
    repository, events = Repository(), []
    service = _service(repository, events)
    provider_id = repository.providers[0]["id"]
    platform = service.save_credential(_actor(superuser=True), provider_id=provider_id, api_key="platform-secret-key", idempotency_key="platform-key", platform=True)
    service.add_pool_member(_actor(superuser=True), provider_id=provider_id, credential_id=platform["id"], priority=1, max_concurrency=1, rpm_limit=0, tpm_limit=0, idempotency_key="pool")

    admission = service.admit_run(
        _actor(), workspace=_workspace(), protocol="openai_chat", model_id="gpt-4.1-mini",
        request_hash="f" * 64, idempotency_key="direct-admission",
    )

    assert "relay_provider_key" not in admission
