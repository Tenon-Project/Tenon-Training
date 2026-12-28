import json
from copy import deepcopy
from types import SimpleNamespace
from uuid import uuid4

import pytest
from django.test import RequestFactory


def _host_with_legacy(arches=("x86_64",)):
    """构建包含遗留环境的测试宿主夹具"""
    import test_v3_lifecycle as fixture
    from unittest.mock import patch
    from test_v3_image_rollout import _template_row

    with patch.object(fixture, "_LIFECYCLE_MODELS", tuple(dict.fromkeys(fixture._LIFECYCLE_MODELS + ("WorkspaceEnvPreview", "WorkspaceEnvRequest")))):
        host = fixture._host()
    row = _template_row(template_id=str(uuid4()), version=2, state="active")
    row["architectures_json"] = list(arches)
    host.gateway.declared_v3_models["WorkspaceRuntimeTemplateVersion"].rows.append(row)
    return host, row


def test_legacy_import_pins_actual_signed_image_and_never_guesses_recipe():
    """验证遗留导入绑定实际签名镜像且不猜测配方"""
    from backend.repositories.environment import EnvironmentRepository
    from backend.services.environment_legacy import seed_legacy_environment, LEGACY_GLOBAL_RESOURCES
    from backend.exceptions import WorkspaceConflictError

    host, legacy = _host_with_legacy(("amd64", "aarch64"))
    data = host.context().data
    models = host.gateway.declared_v3_models
    untouched_models = {n: deepcopy(models[n].rows) for n in
                        ("Workspace", "WorkspaceImageBinding", "WorkspaceReservation", "WorkspaceRuntimeTemplateVersion")}
    rid = seed_legacy_environment(data, 1)
    assert seed_legacy_environment(data, 5) == rid
    repo = EnvironmentRepository(data)
    assert repo.read()["draft"] is None
    assert repo.history()[0]["code_server"] is None
    current = repo.current()
    assert current.revision_id == rid
    assert current.resources.__dict__ == LEGACY_GLOBAL_RESOURCES
    assert {t.arch for t in current.targets} == {"x86_64", "arm64"}
    for t in current.targets:
        assert t.artifact_id == legacy["id"]
        assert repo.artifact_digest(t.artifact_id, t.arch) == legacy["image_digest"]
    assert repo.current_details()["resource_only"] is False
    assert {n: models[n].rows for n in untouched_models} == untouched_models
    legacy["image_digest"] = "sha256:" + "c" * 64
    with pytest.raises(WorkspaceConflictError):
        repo.artifact_digest(legacy["id"], "x86_64")


def test_legacy_ambiguous_arch_or_absent_attestation_fails_closed():
    """验证遗留导入在架构歧义或验证缺失时拒绝操作"""
    from test_v3_image_rollout import _template_row
    from backend.services.environment_legacy import seed_legacy_environment
    from backend.exceptions import WorkspaceConflictError

    host, legacy = _host_with_legacy()
    data = host.context().data
    other = _template_row(template_id=str(uuid4()), version=3, state="active")
    rows = host.gateway.declared_v3_models["WorkspaceRuntimeTemplateVersion"].rows
    rows.append(other)
    with pytest.raises(WorkspaceConflictError, match="多个"):
        seed_legacy_environment(data, 1)
    rows = host.gateway.declared_v3_models["WorkspaceRuntimeTemplateVersion"].rows
    rows[:] = [row for row in rows if row["id"] != other["id"]]
    rows[0]["attestation_hash"] = None
    with pytest.raises(WorkspaceConflictError, match="有效验证"):
        seed_legacy_environment(data, 1)
    assert not host.gateway.declared_v3_models["WorkspaceEnvHead"].rows


def _request(body=None, *, user=1, admin=True, method="POST"):
    """构建带 JWT 载荷的 HTTP 请求对象"""
    request = RequestFactory().generic(method, "/admin/environment/changes", HTTP_IDEMPOTENCY_KEY=body["request_id"] if body else "")
    request.context = None
    request.jwt_payload = SimpleNamespace(user_id=user, username="actor", is_superuser=admin)
    request.data = body
    return request


def test_guard_pass_executes_once_and_request_poll_is_actor_bound(monkeypatch):
    """验证审批通过执行一次且请求轮询与操作者绑定"""
    from test_environment import config
    from backend.api import environment
    from backend.repositories.environment import EnvironmentRepository
    from backend.services.environment_legacy import seed_legacy_environment
    from backend.services import environment_requests

    host, _ = _host_with_legacy()
    data = host.context().data
    rid = seed_legacy_environment(data, 1)
    saved = EnvironmentRepository(data).save(1, 0, config())
    plugin = SimpleNamespace(ctx=SimpleNamespace(data=data))
    monkeypatch.setattr(environment.H, "plugin_service", lambda: plugin)
    calls = []
    operation_id, guard_id = str(uuid4()), str(uuid4())
    monkeypatch.setattr(environment.guard, "submit", lambda **kwargs: {"outcome": "pass", "guard_id": guard_id, "status": "pass"})
    monkeypatch.setattr(environment_requests, "execute_change", lambda _data, actor, payload: calls.append((actor, payload)) or operation_id)
    body = {"action": "build", "request_id": str(uuid4()), "draft_hash": saved["draft_hash"],
            "base_revision_id": rid, "options": {}}
    for _ in range(2):
        response = environment.environment_change(_request(body))
        assert response.status_code == 200
        assert json.loads(response.content)["data"]["result_id"] == operation_id
    assert calls == [(1, body)]
    response = environment.environment_request(_request(method="GET"), body["request_id"])
    assert response.status_code == 200
    assert json.loads(response.content)["data"]["state"] == "succeeded"
    assert environment.environment_request(_request(user=2, method="GET"), body["request_id"]).status_code == 404
    assert environment.environment_request(_request(admin=False, method="GET"), body["request_id"]).status_code == 403


def test_guard_confirm_request_is_pending_until_executor(monkeypatch):
    """验证确认请求在执行器前保持待处理状态"""
    from test_environment import config
    from backend.api import environment
    from backend.repositories.environment import EnvironmentRepository
    from backend.services.environment_legacy import seed_legacy_environment
    from backend.services import environment_requests

    host, _ = _host_with_legacy()
    data = host.context().data
    rid = seed_legacy_environment(data, 1)
    saved = EnvironmentRepository(data).save(1, 0, config())
    plugin = SimpleNamespace(ctx=SimpleNamespace(data=data))
    monkeypatch.setattr(environment.H, "plugin_service", lambda: plugin)
    calls = []
    guard_id = str(uuid4())
    monkeypatch.setattr(environment.guard, "submit", lambda **kwargs: {"outcome": "confirm", "guard_id": guard_id, "status": "challenged"})
    monkeypatch.setattr(environment.guard, "get_status", lambda gid: {"guard_id": gid, "kind_id": "plugin:training-workspace/environment_build", "status": "confirmed", "subsystem": "confirm"})
    monkeypatch.setattr(environment_requests, "execute_change", lambda _data, actor, payload: calls.append((actor, payload)) or "build-id")
    body = {"action": "build", "request_id": str(uuid4()), "draft_hash": saved["draft_hash"],
            "base_revision_id": rid, "options": {}}
    response = environment.environment_change(_request(body))
    assert response.status_code == 202
    assert not calls
    status = environment.environment_request(_request(method="GET"), body["request_id"])
    assert json.loads(status.content)["data"]["state"] == "confirmed"
    from backend.exceptions import WorkspaceForbidden
    with pytest.raises(WorkspaceForbidden):
        environment_requests.execute_authorized(data, 1, body, str(uuid4()))
    assert environment_requests.execute_authorized(data, 1, body, guard_id)["state"] == "succeeded"
    assert environment_requests.execute_authorized(data, 1, body, guard_id)["state"] == "succeeded"
    assert calls == [(1, body)]


def test_gc_keeps_active_arch_sources_historical_bindings_and_external_aliases():
    """验证垃圾回收保留活跃架构源、历史绑定和外部别名"""
    from backend.services.environment_gc import image_reclamation_plan
    from backend.services.environment_legacy import seed_legacy_environment
    from test_v3_image_rollout import _template_row

    host, legacy = _host_with_legacy()
    data = host.context().data
    seed_legacy_environment(data, 1)
    repo = host.gateway.declared_v3_models["WorkspaceRuntimeTemplateVersion"].rows
    def managed(version, digest):
        row = _template_row(template_id=str(uuid4()), version=version, state="active")
        row.update(origin="environment_builder", image_digest=digest)
        repo.append(row)
        return row
    shared = managed(3, legacy["image_digest"])
    free = managed(4, "sha256:"+"c"*64)
    bound = managed(5, "sha256:"+"d"*64)
    host.gateway.declared_v3_models["WorkspaceImageBinding"].rows.append({
        "id": str(uuid4()), "version": 1, "current_template_id": bound["id"],
    })
    snapshot = deepcopy(repo)
    plan = image_reclamation_plan(data)
    assert plan["physical_reclamation"] == "not_supported"
    assert {i["artifact_id"] for i in plan["candidates"]} == {free["id"]}
    assert set(plan["protected"]) >= {legacy["id"], shared["id"], bound["id"]}
    assert repo == snapshot


def test_partial_apply_preserves_imported_arch_and_full_rollback_restores_legacy():
    """验证部分应用保留导入架构且完整回滚恢复遗留状态"""
    from backend.services.environment_legacy import seed_legacy_environment, LEGACY_GLOBAL_RESOURCES
    from backend.repositories.environment import EnvironmentRepository
    from backend.services.environment import EnvironmentRecipe
    from test_environment import config
    from test_v3_image_rollout import _template_row
    from uuid import uuid4

    host, legacy = _host_with_legacy()
    data = host.context().data
    env = EnvironmentRepository(data)
    baseline = seed_legacy_environment(data, 1)
    saved = env.save(1, 0, config())
    recipe = EnvironmentRecipe.parse(config())
    rows = host.gateway.declared_v3_models
    artifact = _template_row(template_id=str(uuid4()), version=3, state="draft")
    artifact.update(origin="environment_builder", recipe_hash=recipe.digest,
                    image_digest="sha256:"+"c"*64, architectures_json=["arm64"],
                    signature_ref="", attestation_hash=None, scan_ref="minio-object://fixture/scan",
                    lock_ref="minio-object://fixture/packages", startup_digest="sha256:"+"d"*64,
                    base_image_digest="sha256:"+"e"*64)
    rows["WorkspaceRuntimeTemplateVersion"].rows.append(artifact)
    bid = str(uuid4())
    rows["WorkspaceEnvBuild"].rows.append({
        "id":bid, "input_hash":saved["draft_hash"], "input_json":config(), "state":"partial", "version":1,
    })
    for arch, state in (("arm64","succeeded"),("loongarch64","failed")):
        rows["WorkspaceEnvAttempt"].rows.append({
            "id":str(uuid4()), "build_id":bid, "arch":arch, "attempt":1, "version":1, "state":state,
            "artifact_id":artifact["id"] if state == "succeeded" else None,
            "image_digest":artifact["image_digest"] if state == "succeeded" else None,
        })
    active = env.apply_verified(actor_id=1, request_id=str(uuid4()), build_id=bid,
                                expected_hash=saved["draft_hash"],base_revision_id=baseline,
                                accepted=["arm64"],confirm_partial=True)
    current=env.current()
    assert {t.arch:t.artifact_id for t in current.targets}=={"x86_64":legacy["id"],"arm64":artifact["id"]}
    assert current.resources.memory_bytes==8<<30
    assert env.artifact_digest(legacy["id"],"x86_64")==legacy["image_digest"]
    assert env.artifact_digest(artifact["id"],"arm64")==artifact["image_digest"]
    # 恢复原始签名镜像及其原始资源值；不可验证的软件配方保持明确不可用
    restored=env.rollback(actor_id=1,request_id=str(uuid4()),base_revision_id=active,
                          target_id=baseline,expected_hash=saved["draft_hash"])
    assert restored!=baseline
    assert env.current().resources.__dict__==LEGACY_GLOBAL_RESOURCES
    assert len(env.current().targets)==1
    assert env.current().resolve("x86_64")[0].artifact_id==legacy["id"]
    assert env.read()["draft"] is None
    assert env.history()[0]["code_server"] is None
    assert env.artifact_digest(artifact["id"],"arm64")==artifact["image_digest"]


def test_ambiguous_legacy_requires_exact_guarded_selection_and_catalog_hash():
    """验证歧义遗留需要精确的受保护选择和目录哈希"""
    from backend.services.environment_legacy import seed_legacy_environment, legacy_migration_status
    from backend.services.environment_actions import execute_change
    from backend.repositories.environment import EnvironmentRepository
    from backend.exceptions import WorkspaceConflictError
    from test_v3_image_rollout import _template_row

    host, initial = _host_with_legacy()
    data = host.context().data
    competing = _template_row(template_id=str(uuid4()), version=3, state="active")
    host.gateway.declared_v3_models["WorkspaceRuntimeTemplateVersion"].rows.append(competing)
    choices=legacy_migration_status(data)
    assert choices["state"]=="choose"
    assert {a["artifact_id"] for a in choices["candidates"][0]["artifacts"]}=={initial["id"],competing["id"]}
    body={"action":"legacy_import","request_id":str(uuid4()),"draft_hash":choices["selection_hash"],
          "base_revision_id":None,"options":{"targets":{"x86_64":competing["id"]}}}
    with pytest.raises(WorkspaceConflictError):
        execute_change(data,1,body|{"draft_hash":"f"*64})
    assert EnvironmentRepository(data).current() is None
    chosen=execute_change(data,1,body)
    env=EnvironmentRepository(data)
    assert env.current().revision_id==chosen
    assert env.current().targets[0].artifact_id==competing["id"]
    with pytest.raises(WorkspaceConflictError):
        execute_change(data,1,body|{"request_id":str(uuid4())})


def test_live_managed_recheck_rejects_missing_registry_image_before_commit(monkeypatch):
    """验证实时托管复查在提交前拒绝缺失注册表镜像"""
    from backend.services import environment_requests
    from backend.services.environment_legacy import seed_legacy_environment
    from backend.repositories.environment import EnvironmentRepository
    from backend.repositories.environment_requests import EnvironmentRequestRepository
    from backend.services.environment import EnvironmentRecipe
    from test_environment import config
    from test_v3_image_rollout import _template_row
    host,_=_host_with_legacy()
    data=host.context().data
    baseline=seed_legacy_environment(data,1)
    env=EnvironmentRepository(data)
    saved=env.save(1,0,config())
    artifact=_template_row(template_id=str(uuid4()),version=3,state="draft")
    artifact.update(origin="environment_builder",image_digest="sha256:"+"c"*64,
                    architectures_json=["arm64"])
    host.gateway.declared_v3_models["WorkspaceRuntimeTemplateVersion"].rows.append(artifact)
    build=str(uuid4())
    host.gateway.declared_v3_models["WorkspaceEnvAttempt"].rows.append({
        "id":str(uuid4()),"build_id":build,"arch":"arm64","attempt":1,"state":"succeeded",
        "artifact_id":artifact["id"],"image_digest":artifact["image_digest"],"version":1})
    from backend import runtime_host
    calls=[]
    monkeypatch.setattr(runtime_host,"workspace_runtime_host",lambda _:SimpleNamespace(
        check_runtime_image=lambda request:dict(admitted=True,**request),
        verify_runtime_image=lambda request:calls.append(request) or dict(verified=False,**request)))
    body={"action":"apply","request_id":str(uuid4()),"draft_hash":saved["draft_hash"],
          "base_revision_id":baseline,"options":{"build_id":build,"accepted":["arm64"],"confirm_partial":True}}
    EnvironmentRequestRepository(data).begin(1,body)
    monkeypatch.setattr(environment_requests,"execute_change",lambda *args:pytest.fail("must not move pointer"))
    state=environment_requests.execute_authorized(data,1,body,str(uuid4()),plugin=object())
    assert state["state"]=="failed"
    assert len(calls)==1
    assert env.current().revision_id==baseline


def test_build_kind_crash_upgrade_cannot_rebind_old_request_or_receipt(monkeypatch):
    """验证构建类型崩溃升级不能重绑定旧请求或回执"""
    from src.plugin_sdk.data import CreateRecord
    from backend.api import environment
    from backend.exceptions import WorkspaceForbidden
    from backend.repositories.environment_requests import EnvironmentRequestRepository, payload_digest
    from backend.services.environment_requests import execute_authorized
    from backend.environment_guard_contract import full_guard_kind

    host, _ = _host_with_legacy()
    data = host.context().data
    reqs = EnvironmentRequestRepository(data)
    rows = data.repository("WorkspaceEnvRequest")
    monkeypatch.setattr(environment.H, "plugin_service", lambda: SimpleNamespace(ctx=SimpleNamespace(data=data)))
    monkeypatch.setattr(environment.guard, "submit", lambda **_kw: pytest.fail("old request must not be rebound"))
    for state, old_guard in (("submitting", None), ("challenged", str(uuid4())), ("executing", str(uuid4()))):
        body = {"action": "build", "request_id": str(uuid4()), "draft_hash": "1" * 64,
                "base_revision_id": str(uuid4()), "options": {}}
        row = rows.create(CreateRecord({
            "actor_id": 1, "action": "build", "key": body["request_id"],
            "payload_hash": payload_digest(body), "state": state, "guard_ref": old_guard,
            # 省略 guard_kind 精确模拟拆分前的写入方/迁移场景
        }), idempotency_key="environment-request:" + body["request_id"])
        response = environment.environment_change(_request(body))
        assert response.status_code == 200
        assert json.loads(response.content)["data"]["state"] == "invalidated"
        assert reqs.get(1, body["request_id"])["error_code"] == "stale_guard_kind"
        status = environment.environment_request(_request(method="GET"), body["request_id"])
        assert json.loads(status.content)["data"]["state"] == "invalidated"
        with pytest.raises(WorkspaceForbidden):
            reqs.submitted(1, body, str(uuid4()), "challenged")
        with pytest.raises(WorkspaceForbidden):
            execute_authorized(data, 1, body, old_guard or str(uuid4()))
        after = rows.get(key=row.key).fields
        assert after["state"] == state and after.get("guard_ref") == old_guard
        assert not after.get("guard_kind")

    # 现有 HIGH apply/rollback/legacy 请求保持相同类型
    old_apply = {"action": "rollback", "request_id": str(uuid4()), "draft_hash": "1" * 64,
                 "base_revision_id": str(uuid4()), "options": {"target_id": str(uuid4())}}
    old_guard = str(uuid4())
    rows.create(CreateRecord({
        "actor_id": 1, "action": "rollback", "key": old_apply["request_id"],
        "payload_hash": payload_digest(old_apply), "state": "challenged", "guard_ref": old_guard,
    }), idempotency_key="environment-request:" + old_apply["request_id"])
    assert reqs.begin(1, old_apply)["state"] == "challenged"

    new_build = {"action": "build", "request_id": str(uuid4()), "draft_hash": "1" * 64,
                 "base_revision_id": str(uuid4()), "options": {}}
    assert reqs.begin(1, new_build)["state"] == "submitting"
    row = reqs._find(rows, new_build["request_id"])
    assert row.fields["guard_kind"] == full_guard_kind("build")
    assert reqs.begin(1, new_build)["state"] == "submitting"


def test_new_build_api_routes_exact_kind_and_checks_pending_host_kind(monkeypatch):
    """验证新构建 API 路由精确类型并检查待处理宿主类型"""
    from test_environment import config
    from backend.api import environment
    from backend.repositories.environment import EnvironmentRepository
    from backend.services.environment_legacy import seed_legacy_environment

    host, _ = _host_with_legacy()
    data = host.context().data
    rid = seed_legacy_environment(data, 1)
    saved = EnvironmentRepository(data).save(1, 0, config())
    monkeypatch.setattr(environment.H, "plugin_service", lambda: SimpleNamespace(ctx=SimpleNamespace(data=data)))
    calls = []
    gid = str(uuid4())
    def submit(**kwargs):
        calls.append(kwargs)
        return {"outcome": "confirm", "guard_id": gid, "status": "challenged"}
    monkeypatch.setattr(environment.guard, "submit", submit)
    body = {"action": "build", "request_id": str(uuid4()), "draft_hash": saved["draft_hash"],
            "base_revision_id": rid, "options": {}}
    assert environment.environment_change(_request(body)).status_code == 202
    assert calls[0]["kind"] == "environment_build" and calls[0]["payload"] == body
    monkeypatch.setattr(environment.guard, "get_status", lambda _gid: {
        "guard_id": gid, "kind_id": "plugin:training-workspace/environment_change",
        "status": "confirmed", "subsystem": "confirm"})
    assert environment.environment_change(_request(body)).status_code == 403
    assert environment.environment_request(_request(method="GET"), body["request_id"]).status_code == 403
    assert len(calls) == 1
