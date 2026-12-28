"""校验环境预览的权限边界、规格约束、工作循环与真实数据事务契约。

覆盖：预览接口仅管理员与所有者可访问、创建幂等与命名校验、构建产物状态与摘要
校验、运行规格禁密钥禁出网且架构必须匹配、启动续租过期清理的完整循环、启动结果
不确定时先回收再删除、placement 架构或磁盘配额不可强制时不派发、票据签发的
所有者与租约约束及脱敏、调度按类型拆分并分页覆盖全部活跃行，以及在真实
PluginData 网关下不污染正式工作区相关模型。
"""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest
from django.test import RequestFactory


def uid():
    """生成一个随机 UUID 字符串，供各测试构造互不冲突的标识。

    Returns:
        str: 新生成的 UUID 字符串。
    """
    return str(uuid4())


def test_preview_is_admin_and_owner_only(monkeypatch):
    """验证预览相关接口对非超管用户一律返回 403，即使请求体自称超管。"""
    from backend.api.environment_preview import previews, preview, ticket, H
    req = RequestFactory()
    for verb, view, args in (
            ("GET", previews, ()), ("POST", previews, ()),
            ("GET", preview, (uid(),)), ("DELETE", preview, (uid(),)),
            ("POST", ticket, (uid(),))):
        request = req.generic(verb, "/")
        request.context = None
        request.jwt_payload = SimpleNamespace(user_id=10, username="normal", is_superuser=False)
        request.data = {"is_superuser": True}
        assert view(request, *args).status_code == 403


@pytest.fixture
def setup(monkeypatch):
    """准备预览仓储夹具：注册生命周期模型并预置一条可用的构建产物链。

    Args:
        monkeypatch: pytest 提供的补丁夹具，用于替换生命周期模型清单。

    Returns:
        tuple: (PreviewRepository 实例, attempt 主键, 已声明的 v3 模型字典)。
    """
    import test_v3_lifecycle as lifecycle
    from test_environment import config
    from test_v3_image_rollout import _template_row
    from backend.services.environment_preview import PreviewRepository
    monkeypatch.setattr(lifecycle, "_LIFECYCLE_MODELS", (
        "WorkspaceEnvPreview", "WorkspaceEnvAttempt", "WorkspaceEnvBuild",
        "WorkspaceRuntimeTemplateVersion"))
    host = lifecycle._host()
    data = host.context().data
    artifact, bid, attempt = uid(), uid(), uid()
    row = _template_row(template_id=artifact, version=2, state="active")
    from backend.services.environment import EnvironmentRecipe
    row["architectures_json"] = ["arm64"]
    row["origin"] = "environment_builder"
    row["recipe_hash"] = EnvironmentRecipe.parse(config()).digest
    models = host.gateway.declared_v3_models
    models["WorkspaceRuntimeTemplateVersion"].rows.append(row)
    models["WorkspaceEnvBuild"].rows.append({"id": bid, "version": 1, "input_json": config()})
    models["WorkspaceEnvAttempt"].rows.append({"id": attempt, "version": 1,
        "build_id": bid, "arch": "arm64", "state": "succeeded", "artifact_id": artifact,
        "image_digest": row["image_digest"]})
    return PreviewRepository(data), attempt, models


def test_create_idempotency_and_owner(setup):
    """验证按幂等键重复创建返回同一预览，他人不可见不可操作，冲突与非法名称被拒。"""
    from backend.exceptions import WorkspaceForbidden, WorkspaceConflictError, WorkspaceValidationError
    repo, attempt, models = setup
    now = datetime.now(timezone.utc)
    key = uid()
    first = repo.create(1, attempt, key, now=now)
    assert first == repo.create(1, attempt, key, now=now)
    assert first["state"] == "queued"
    assert len(repo.list(2)) == 0
    for method in (repo.owned, repo.view, repo.stop):
        with pytest.raises(WorkspaceForbidden):
            method(2, first["id"])
    with pytest.raises(WorkspaceConflictError):
        repo.create(1, uid(), key, now=now)
    with pytest.raises(WorkspaceValidationError):
        repo.create(1, "../workspace", key, now=now)
    assert repo.stop(1, first["id"])["state"] == "deleting"
    assert repo.stop(1, first["id"])["state"] == "deleting"


def test_preview_rejects_failed_and_mismatching_build(setup):
    """验证构建尝试处于失败态或镜像摘要与产物不一致时拒绝创建预览。"""
    from backend.exceptions import WorkspaceConflictError
    repo, attempt, models = setup
    row = models["WorkspaceEnvAttempt"].rows[0]
    for patch in ({"state": "failed"}, {"state": "succeeded", "image_digest": "sha256:" + "0" * 64}):
        row.update(patch)
        with pytest.raises(WorkspaceConflictError):
            repo.create(1, attempt, uid(), now=datetime.now(timezone.utc))


def test_preview_spec_disallows_secrets_and_network_and_wrong_arch(setup):
    """验证预览运行规格不含密钥与出网、卷引用绑定工作区，且架构不匹配的池被拒。"""
    from backend.services.environment_preview import _attempt, _pool, _runtime_request
    from backend.runtime_identity import to_host_runtime_identity
    from backend.exceptions import WorkspaceConflictError
    from src.apps.core.runtime_control.contracts import parse_runtime_spec
    repo, attempt, _ = setup
    created = repo.create(1, attempt, uid(), now=datetime.now(timezone.utc))
    row = repo.owned(1, created["id"])
    fields, artifact, recipe = _attempt(repo.data, attempt)
    pool = {"id": uid(), "architectures": ["arm64"], "available": True,
            "draining": False, "storage_mode": "node_local"}
    fake = SimpleNamespace(list_pools=lambda actor: [dict(pool, architectures=["x86_64"])])
    with pytest.raises(WorkspaceConflictError):
        _pool(fake, row.fields, "arm64")
    spec = _runtime_request(row.fields, artifact, recipe, pool)["spec"]
    assert spec["project_id"] == spec["workspace_id"] == row.fields["runtime_resource_id"]
    assert spec["secret_files"] == []
    assert spec["network"]["dns_policy"] == "deny_all"
    assert spec["network"]["allowed_hosts"] == []
    assert spec["plugin_environment"] == {"SM_WORKSPACE_ENV_PREVIEW": "1"}
    assert spec["volume"]["volume_ref"] == "workspace-volume://" + spec["workspace_id"]
    # 用宿主真实的严格线格式校验，而不是夹具 DTO。
    parsed = parse_runtime_spec(to_host_runtime_identity(spec))
    assert parsed.resource_id == spec["workspace_id"]


class Host:
    """假运行时宿主：按固定顺序记录调用，并模拟租约、placement 与缺席状态。"""

    def __init__(self):
        """初始化池、租约、placement 标识与调用记录，缺席标记默认为假。"""
        self.pool = uid()
        self.lease = uid()
        self.placement = uid()
        self.calls = []
        self.absent = False

    def list_pools(self, _):
        """返回单个可用且未排空的 arm64 节点本地池。"""
        return [{"id": self.pool, "architectures": ["arm64"], "available": True,
                 "draining": False, "storage_mode": "node_local"}]

    def summary(self, rid, state="active"):
        """构造指定状态的租约摘要，有效期为当前时间加 180 秒。"""
        return {"workspace_id": rid, "lease_id": self.lease, "placement_id": self.placement,
                "state": state, "fencing_epoch": 1, "placement_version": 1,
                "expires_at": (datetime.now(timezone.utc) + timedelta(seconds=180)).isoformat()}

    def prepare_runtime(self, request):
        """记录 prepare 调用，返回 acquiring 状态摘要。"""
        self.calls.append(("prepare", request))
        return self.summary(request["spec"]["workspace_id"], "acquiring")

    def resolve_runtime_placement(self, rid):
        """返回目标池与 arm64 架构，并声明支持磁盘硬配额。"""
        return {"workspace_id": rid, "pool_id": self.pool, "architecture": "arm64", "disk_hard_quota": True}

    def start_runtime(self, request):
        """记录 start 调用，返回 active 状态摘要。"""
        self.calls.append(("start", request))
        return self.summary(request["spec"]["workspace_id"])

    def cancel_runtime_start(self, request):
        """记录 cancel 调用并把运行时标记为已缺席。"""
        self.calls.append(("cancel", request))
        self.absent = True
        return {"workspace_id": request["workspace_id"], "request_id": request["request_id"],
                "state": "cancelled", "lease_id": self.lease, "fencing_epoch": 1,
                "placement_version": 1, "forced_with_unsaved_risk": False}

    def resolve_runtime_absence(self, rid):
        """按当前缺席标记返回运行时是否存在。"""
        return {"workspace_id": rid, "absent": self.absent}

    def delete_volume(self, request):
        """断言运行时已缺席后记录 delete 调用，并返回卷删除成功。"""
        assert self.absent
        self.calls.append(("delete", request))
        return {"workspace_id": request["workspace_id"], "volume_ref": request["volume_ref"], "deleted": True}

    def resolve_runtime_lease(self, rid):
        """按缺席标记返回租约是否活跃，有效期为当前时间加 20 秒。"""
        return {"workspace_id": rid, "active": not self.absent, "lease_id": self.lease,
                "fencing_epoch": 1, "placement_version": 1,
                "expires_at": (datetime.now(timezone.utc) + timedelta(seconds=20)).isoformat()}

    def renew_runtime(self, request):
        """记录 renew 调用，返回续租后的摘要。"""
        self.calls.append(("renew", request))
        return self.summary(request["workspace_id"])


def _run_sweep(module, plugin):
    """跑一轮对账并把入队任务逐个执行完，同时断言入队数量与返回值一致。

    Args:
        module: 被测的 environment_preview 服务模块。
        plugin: 提供数据上下文与入队能力的假插件对象。

    Returns:
        None: 仅执行副作用，不返回结果。
    """
    tasks = []
    plugin.host_enqueue_task = lambda queue, task_type, payload, **kwargs: tasks.append((task_type, payload))
    result = module.reconcile_previews(plugin, {})
    assert result == {"enqueued": len(tasks)}
    for task_type, payload in tasks:
        module.process_preview(plugin, payload, kind=task_type.rsplit("_", 1)[-1])


def test_preview_worker_start_renew_expire_and_cleanup(setup, monkeypatch):
    """验证预览从启动、续租到过期清理的完整循环，并按租约校验运行时事件。"""
    from backend.services import environment_preview as module
    repo, attempt, _ = setup
    created = repo.create(1, attempt, uid(), now=datetime.now(timezone.utc))
    plugin = SimpleNamespace(ctx=SimpleNamespace(data=repo.data))
    host = Host()
    monkeypatch.setattr(module, "workspace_runtime_host", lambda _: host)
    _run_sweep(module, plugin)
    row = repo.owned(1, created["id"])
    assert row.fields["state"] == "running"
    rid = row.fields["runtime_resource_id"]
    with pytest.raises(module.WorkspaceForbidden):
        module.preview_runtime_event(plugin, {"workspace_id": rid, "lease_id": host.lease,
                                              "event_type": "action", "payload": {"name": "submit_training"}})
    assert module.preview_runtime_event(plugin, {"workspace_id": rid, "lease_id": host.lease,
                                                "event_type": "volume_usage"})["accepted"]
    with pytest.raises(module.WorkspaceForbidden):
        module.preview_runtime_event(plugin, {"workspace_id": rid, "lease_id": uid(), "event_type": "volume_usage"})
    _run_sweep(module, plugin)
    assert [kind for kind, _ in host.calls] == ["prepare", "start", "renew"]
    repo.update(row, {"expires_at": datetime.now(timezone.utc) - timedelta(seconds=1)})
    _run_sweep(module, plugin)
    assert repo.view(1, created["id"])["state"] == "deleted"
    assert [kind for kind, _ in host.calls][-2:] == ["cancel", "delete"]
    assert host.calls[-1][1]["volume_ref"] == f"workspace-volume://{rid}"


def test_preview_uncertain_start_reclaims_before_delete(setup, monkeypatch):
    """验证启动结果不确定时先取消回收再删卷，两轮收敛到 deleted 状态。"""
    from backend.services import environment_preview as module
    repo, attempt, _ = setup
    created = repo.create(1, attempt, uid(), now=datetime.now(timezone.utc))
    plugin = SimpleNamespace(ctx=SimpleNamespace(data=repo.data))
    host = Host()
    monkeypatch.setattr(module, "workspace_runtime_host", lambda _: host)
    def failed(request):
        host.calls.append(("start", request))
        raise RuntimeError("uncertain external side effect")
    host.start_runtime = failed
    _run_sweep(module, plugin)
    assert repo.view(1, created["id"])["state"] == "deleting"
    _run_sweep(module, plugin)
    assert repo.view(1, created["id"])["state"] == "deleted"
    assert [kind for kind, _ in host.calls] == ["prepare", "start", "cancel", "delete"]

def test_preview_wrong_placement_never_dispatches(setup, monkeypatch):
    """验证 placement 架构不匹配时不启动运行时，仅准备后取消并删卷。"""
    from backend.services import environment_preview as module
    repo, attempt, _ = setup
    created = repo.create(1, attempt, uid(), now=datetime.now(timezone.utc))
    plugin = SimpleNamespace(ctx=SimpleNamespace(data=repo.data))
    host = Host()
    host.resolve_runtime_placement = lambda rid: {"workspace_id": rid, "pool_id": host.pool, "architecture": "x86_64"}
    monkeypatch.setattr(module, "workspace_runtime_host", lambda _: host)
    _run_sweep(module, plugin)
    assert repo.view(1, created["id"])["state"] == "deleting"
    assert [kind for kind, _ in host.calls] == ["prepare"]
    _run_sweep(module, plugin)
    assert [kind for kind, _ in host.calls] == ["prepare", "cancel", "delete"]


def test_preview_ticket_owner_state_lease_and_namespace(setup, monkeypatch):
    """验证票据签发受所有者、运行状态与租约有效期约束，且 URL 与审计均脱敏。"""
    from backend.api import environment_preview as api
    from backend.services.ide_public_endpoint import WorkspaceIdePublicEndpoint
    import json
    repo, attempt, _ = setup
    now = datetime.now(timezone.utc)
    created = repo.create(1, attempt, uid(), now=now)
    row = repo.owned(1, created["id"])
    rid = row.fields["runtime_resource_id"]
    audits = []
    plugin = SimpleNamespace(ctx=SimpleNamespace(data=repo.data), write_audit=lambda *args: audits.append(args))
    host = Host()
    issued = []
    def issue(request):
        """记录签发请求并返回带过期时间的测试票据。"""
        issued.append(request)
        return {"workspace_id": rid, "ticket": "wrt2.test", "expires_at": int((now + timedelta(seconds=30)).timestamp())}
    host.issue_ticket = issue
    monkeypatch.setattr(api.H, "plugin_service", lambda: plugin)
    monkeypatch.setattr(api, "workspace_runtime_host", lambda proc: host)
    monkeypatch.setattr(api, "workspace_ide_public_endpoint", lambda *args, **kwargs:
        WorkspaceIdePublicEndpoint("https://ide.example.test", url_style="subdomain"))
    request = RequestFactory().post("/")
    request.context = None
    request.data = {}
    request.jwt_payload = SimpleNamespace(user_id=1, username="admin", is_superuser=True)
    assert api.ticket(request, created["id"]).status_code == 409
    row = repo.update(row, {"state": "running", "lease_id": host.lease})
    request.jwt_payload.user_id = 2
    assert api.ticket(request, created["id"]).status_code == 403
    request.jwt_payload.user_id = 1
    response = api.ticket(request, created["id"])
    assert response.status_code == 200
    value = json.loads(response.content)["data"]
    assert "wrt2" not in value["ide_url"]
    assert issued == [{"workspace_id": rid, "user_id": 1, "route_namespace": rid}]
    assert response["Cache-Control"] == "no-store, max-age=0"
    repo.update(row, {"expires_at": now - timedelta(seconds=1)})
    assert api.ticket(request, created["id"]).status_code == 409
    assert len(issued) == 1
    assert len(audits) == 1 and "wrt2" not in str(audits)


@pytest.mark.django_db(transaction=True)
def test_preview_real_plugin_data_transactions_and_worker(setup_real_preview, monkeypatch):
    """在真实 PluginData 网关与模型契约上验证预览创建幂等与启停收敛。

    刻意不使用内存 SDK 模拟器，确认预览记录独立于 Workspace 模型且不产生能力
    授权与 Git 绑定副作用。
    """
    repo, attempt, models = setup_real_preview
    from backend.services import environment_preview as module
    from backend.api import environment_preview as api

    host = Host()
    audits = []
    plugin = SimpleNamespace(ctx=SimpleNamespace(data=repo.data), write_audit=lambda *args: audits.append(args))
    monkeypatch.setattr(module, "workspace_runtime_host", lambda _: host)
    monkeypatch.setattr(api.H, "plugin_service", lambda: plugin)
    request = RequestFactory().post("/")
    request.context = None
    request.jwt_payload = SimpleNamespace(user_id=7, username="admin", is_superuser=True)
    request.data = {"attempt_id": attempt, "request_id": uid()}
    import json
    response = api.previews(request)
    assert response.status_code == 202
    result = json.loads(response.content)["data"]
    assert json.loads(api.previews(request).content)["data"]["id"] == result["id"]
    assert models["WorkspaceEnvPreview"].objects.count() == 1
    assert models["Workspace"].objects.count() == 0
    _run_sweep(module, plugin)
    assert repo.view(7, result["id"])["state"] == "running"
    request.method = "DELETE"
    request.data = {}
    assert api.preview(request, result["id"]).status_code == 202
    _run_sweep(module, plugin)
    assert repo.view(7, result["id"])["state"] == "deleted"
    assert models["WorkspaceEnvPreview"].objects.count() == 1
    assert models["Workspace"].objects.count() == 0
    assert not models["WorkspaceCapabilityGrant"].objects.exists()
    assert not models["WorkspaceGitBinding"].objects.exists()


@pytest.fixture
def setup_real_preview(workspace_database):
    """在真实数据库上预置产物链并交出预览仓储，用后清理相关记录。

    Args:
        workspace_database: 提供真实 Django 模型与数据库会话的夹具。

    Yields:
        tuple: (基于真实网关的 PreviewRepository, attempt 主键, 模型字典)。
    """
    from src.plugin_sdk.data import DataClient
    from test_v3_lifecycle_real_host import _Gateway
    from test_environment import config
    from test_v3_image_rollout import _runtime_defaults
    from backend.services.environment import EnvironmentRecipe
    from backend.services.environment_preview import PreviewRepository
    models = workspace_database
    for name in ("WorkspaceEnvPreview", "WorkspaceEnvAttempt", "WorkspaceEnvBuild"):
        models[name].objects.all().delete()
    bid, artifact, attempt = uid(), uid(), uid()
    recipe = config()
    models["WorkspaceRuntimeTemplateVersion"].objects.create(
        id=artifact, name="preview-test-artifact", version=1, image_digest="sha256:"+"a"*64,
        extension_digest="sha256:"+"b"*64, architectures_json=["arm64"],
        runtime_defaults_json=_runtime_defaults(), origin="environment_builder",
        recipe_hash=EnvironmentRecipe.parse(recipe).digest,
        sbom_ref="minio-object://test/preview", verified_at=datetime.now(timezone.utc),
        vulnerability_state="clean", rollout_state="draft",
    )
    models["WorkspaceEnvBuild"].objects.create(id=bid, draft_seq=1, input_json=recipe,
        input_hash="a"*64, architectures_json=recipe["architectures"], actor_id=7,
        state="partial", request_id=uid(), idempotency_key=uid())
    models["WorkspaceEnvAttempt"].objects.create(id=attempt, build_id=bid, arch="arm64",
        attempt=1, state="succeeded", image_digest="sha256:"+"a"*64,
        builder_job_id="test", last_event_seq=1, artifact_id=artifact, idempotency_key=uid())
    try:
        yield PreviewRepository(DataClient(_Gateway())), attempt, models
    finally:
        for name in ("WorkspaceEnvPreview", "WorkspaceEnvAttempt", "WorkspaceEnvBuild"):
            models[name].objects.all().delete()

def test_preview_refuses_unenforceable_disk_quota(setup, monkeypatch):
    """验证池不支持磁盘硬配额时拒绝启动并留下容量错误，随后取消并删卷。"""
    from backend.services import environment_preview as module
    repo, attempt, _ = setup
    created = repo.create(1, attempt, uid(), now=datetime.now(timezone.utc))
    plugin = SimpleNamespace(ctx=SimpleNamespace(data=repo.data))
    host = Host()
    host.resolve_runtime_placement = lambda rid: {
        "workspace_id": rid, "pool_id": host.pool, "architecture": "arm64", "disk_hard_quota": False,
    }
    monkeypatch.setattr(module, "workspace_runtime_host", lambda _: host)
    _run_sweep(module, plugin)
    assert [kind for kind, _ in host.calls] == ["prepare"]
    assert "容量" in repo.view(1, created["id"])["error"]
    _run_sweep(module, plugin)
    assert repo.view(1, created["id"])["state"] == "deleted"
    assert [kind for kind, _ in host.calls] == ["prepare", "cancel", "delete"]


def test_preview_dispatch_is_rpc_free_and_splits_renewals_and_operations(setup, monkeypatch):
    """验证调度只入队不直连宿主，按状态拆分续租与操作任务并拒绝类型错配。"""
    from backend.services import environment_preview as module
    repo, attempt, _ = setup
    now = datetime.now(timezone.utc)
    first = repo.create(1, attempt, uid(), now=now)
    second = repo.create(2, attempt, uid(), now=now)
    third = repo.create(3, attempt, uid(), now=now)
    repo.update(repo.owned(2, second["id"]), {"state": "running"})
    repo.update(repo.owned(3, third["id"]), {"state": "running", "expires_at": now - timedelta(seconds=1)})
    calls = []
    plugin = SimpleNamespace(ctx=SimpleNamespace(data=repo.data),
        host_enqueue_task=lambda *args, **kwargs: calls.append((args, kwargs)))
    monkeypatch.setattr(module, "workspace_runtime_host", lambda _: pytest.fail("dispatcher or stale worker called host"))
    assert module.reconcile_previews(plugin, {}) == {"enqueued": 3}
    result = {args[2]["preview_id"]: (args[0], args[1], kwargs["coalesce_key"]) for args, kwargs in calls}
    assert result[first["id"]] == ("workspace-preview-operations", "training_workspace.environment_preview_operation", "preview:" + first["id"])
    assert result[second["id"]] == ("workspace-preview-renewals", "training_workspace.environment_preview_renewal", "preview:" + second["id"])
    assert result[third["id"]][0] == "workspace-preview-operations"
    assert module.process_preview(plugin, {"preview_id": first["id"]}, kind="renewal") == {"processed": 0}
    assert module.process_preview(plugin, {"preview_id": second["id"]}, kind="operation") == {"processed": 0}
    assert module.process_preview(plugin, {"preview_id": third["id"]}, kind="renewal") == {"processed": 0}
    assert module.process_preview(plugin, {"preview_id": uid()}, kind="operation") == {"processed": 0}
    with pytest.raises(ValueError):
        module.process_preview(plugin, {"preview_id": first["id"], "force": True}, kind="operation")


def test_preview_dispatch_pages_all_active_rows(setup, monkeypatch):
    """验证调度分页覆盖全部活跃预览，超过单页容量时一条不漏地入队。"""
    from backend.services import environment_preview as module
    repo, attempt, _ = setup
    now = datetime.now(timezone.utc)
    ids = {repo.create(owner, attempt, uid(), now=now)["id"] for owner in range(1, 106)}
    calls = []
    plugin = SimpleNamespace(ctx=SimpleNamespace(data=repo.data),
        host_enqueue_task=lambda *args, **kwargs: calls.append((args, kwargs)))
    monkeypatch.setattr(module, "workspace_runtime_host", lambda _: pytest.fail("dispatcher called host"))
    assert module.reconcile_previews(plugin, {}) == {"enqueued": len(ids)}
    assert {args[2]["preview_id"] for args, _ in calls} == ids


def test_preview_renewal_runs_while_independent_start_is_blocked(setup, monkeypatch):
    """验证一个预览的启动被阻塞时，另一预览的续租仍能并发完成互不干扰。"""
    import threading
    from backend.services import environment_preview as module
    repo, attempt, _ = setup
    now = datetime.now(timezone.utc)
    first = repo.create(1, attempt, uid(), now=now)
    second = repo.create(2, attempt, uid(), now=now)
    repo.update(repo.owned(2, second["id"]), {"state": "running"})
    dispatched = []
    plugin = SimpleNamespace(ctx=SimpleNamespace(data=repo.data),
        host_enqueue_task=lambda *args, **kwargs: dispatched.append(args))
    start_entered, unblock_start, renewed = threading.Event(), threading.Event(), threading.Event()
    monkeypatch.setattr(module, "workspace_runtime_host", lambda _: object())

    def slow_start(repo, host, row):
        """标记启动已进入并等待放行，用于模拟长时间阻塞的启动过程。"""
        start_entered.set()
        assert unblock_start.wait(3)
        return row

    def renew(repo, host, row, now):
        """断言启动仍未放行时完成续租，证明两类任务互不阻塞。"""
        assert not unblock_start.is_set()
        renewed.set()
        return row

    monkeypatch.setattr(module, "_start", slow_start)
    monkeypatch.setattr(module, "_renew", renew)
    module.reconcile_previews(plugin, {})
    tasks = {args[0]: args[2] for args in dispatched}
    result = []
    t = threading.Thread(target=lambda: result.append(module.process_preview(
        plugin, tasks["workspace-preview-operations"], kind="operation")), daemon=True)
    t.start()
    try:
        assert start_entered.wait(1)
        assert module.process_preview(plugin, tasks["workspace-preview-renewals"], kind="renewal") == {"processed": 1}
        assert renewed.is_set() and t.is_alive()
    finally:
        unblock_start.set()
        t.join(3)
    assert not t.is_alive() and result == [{"processed": 1}]


def test_preview_corrupt_expiry_is_never_renewed(setup, monkeypatch):
    """验证持久化有效期损坏时按操作类任务处理，绝不作为续租依据。"""
    from backend.services import environment_preview as module
    repo, attempt, models = setup
    created = repo.create(1, attempt, uid(), now=datetime.now(timezone.utc))
    row = repo.owned(1, created["id"])
    # 模拟持久化旧记录异常，不接受损坏的有效期作为续租依据。
    repo.update(row, {"state": "running"})
    raw = models["WorkspaceEnvPreview"].rows[0]
    raw["expires_at"] = "invalid-date"
    assert module._preview_work_kind(repo.owned(1, created["id"]), datetime.now(timezone.utc)) == "operation"
