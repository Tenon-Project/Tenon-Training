"""需显式开启的已播种制品预览 API / Worker / 网关集成验收（仅测试使用）。

隔离栈写入的是本地夹具镜像的可信摘要，并不声称它经过在线构建器的扫描。
运行时控制、租约管理、Worker 派发、IDE 票据与清理都是真实链路。
"""
import http.client
import json
import time
from http.cookies import SimpleCookie
from urllib.parse import urljoin, urlsplit
from uuid import uuid4


def accept_preview(*, panel, worker, public_port, public_netloc, public_scheme,
                   data_port, template_id, authorization, docker, public_json,
                   wait_until, cleanup_ids, image_digest, expect_hard_refusal=False):
    """驱动一次预览环境的创建、启动、票据交换、隔离性校验与删除清理。

    Args:
        panel: 面板容器名。
        worker: Worker 容器名。
        public_port: 面板对外端口。
        public_netloc: 面板对外主机与端口。
        public_scheme: 面板对外协议。
        data_port: 数据面端口。
        template_id: 作为种子来源的运行时模板版本 ID。
        authorization: 访问认证头。
        docker: 受控的 docker 执行函数。
        public_json: 发起真实 HTTP 请求的函数。
        wait_until: 轮询等待函数。
        cleanup_ids: 需要登记清理的资源 ID 列表，原地追加。
        image_digest: 期望的镜像摘要。
        expect_hard_refusal: 是否预期因宿主容量不支持而被硬性拒绝。

    Raises:
        AssertionError: 任一 HTTP 状态、容器隔离性或清理结果不符时。
        RuntimeError: 预览启动失败或超时未达期望状态时。
    """
    seed = """
import django, hashlib, json, uuid
from django.utils import timezone
django.setup()
from src.apps.plugin.core.manager import plugin_manager
from src.apps.plugin.core.database import PluginModelRegistry
plugin_manager.load_plugin("training-workspace")
def model(name): return PluginModelRegistry.get("training-workspace", name)
base = model("WorkspaceRuntimeTemplateVersion").objects.get(id=BASE)
assert base.image_digest == IMAGE_EXPECTED
arch = base.architectures_json[0]
recipe = {"code_server":"4.150.0","packages":[],"scripts":{"build":"","startup":"","timeout_seconds":60}}
config = {**recipe,"architectures":[arch],"resources":{"cpu_millicores":1000,"memory_bytes":4*1024**3,"disk_bytes":2*1024**3,"idle_timeout_seconds":180}}
hash_json = lambda value: hashlib.sha256(json.dumps(value,sort_keys=True,separators=(",",":"),ensure_ascii=False).encode()).hexdigest()
now=timezone.now()
build=model("WorkspaceEnvBuild").objects.create(id=uuid.uuid4(),draft_seq=1,input_json=config,input_hash=hash_json(config),architectures_json=[arch],actor_id=501,state="succeeded",request_id=uuid.uuid4(),finished_at=now,idempotency_key="preview-e2e-build")
artifact=model("WorkspaceRuntimeTemplateVersion").objects.create(id=uuid.uuid4(),name="environment-preview-e2e-fixture",version=1,image_digest=base.image_digest,extension_digest=base.extension_digest,architectures_json=[arch],runtime_defaults_json=base.runtime_defaults_json,config_schema_version=base.config_schema_version,volume_schema_version=base.volume_schema_version,min_gateway_version=base.min_gateway_version,min_agent_version=base.min_agent_version,min_protocol_version=base.min_protocol_version,sbom_ref="minio-object://preview-e2e/seeded-fixture",origin="environment_builder",recipe_hash=hash_json(recipe),verified_at=now,vulnerability_state="clean",rollout_state="draft")
attempt=model("WorkspaceEnvAttempt").objects.create(id=uuid.uuid4(),build_id=build.id,arch=arch,attempt=1,state="succeeded",image_digest=base.image_digest,builder_job_id="preview-e2e-seeded-fixture",last_event_seq=1,artifact_id=artifact.id,finished_at=now,idempotency_key="preview-e2e-attempt")
print(str(attempt.id))
"""
    seeded = docker("exec", panel, "python", "-c", seed.replace("BASE", repr(template_id)).replace("IMAGE_EXPECTED", repr(image_digest)))
    attempt_id = seeded.splitlines()[-1].strip()
    prefix = "/api/plugins/training-workspace/admin/environment/previews"

    def api(path, method="GET", body=None):
        """携带认证头调用预览接口，返回状态码、响应体与响应头。"""
        return public_json(public_port, path, host=public_netloc, scheme=public_scheme,
                           method=method, body=body, headers=authorization)

    status, payload, _ = api(prefix, "POST", {"attempt_id": attempt_id, "request_id": str(uuid4())})
    assert status == 202, f"preview create failed: HTTP {status}: {payload.get('message')}"
    preview_id = payload["data"]["id"]
    probe = (
        "import django; django.setup();"
        "from src.apps.plugin.core.manager import plugin_manager;plugin_manager.load_plugin('training-workspace');"
        "from src.apps.plugin.core.database import PluginModelRegistry;"
        "print(PluginModelRegistry.get('training-workspace','WorkspaceEnvPreview').objects.get(id="
        + repr(preview_id) + ").runtime_resource_id)"
    )
    rid = docker("exec", panel, "python", "-c", probe).splitlines()[-1].strip()
    cleanup_ids.append(rid)

    last_enqueued = [0.0]

    def enqueue():
        """经真实 Worker 宿主入队预览周期任务，并记录入队时刻。"""
        last_enqueued[0] = time.monotonic()
        # 通过真实 Worker 宿主入队完全一致的周期任务类型。
        script = (
            "import django;django.setup();"
            "from src.apps.workers.task_queue import TaskQueue;"
            "TaskQueue.enqueue(queue='default',task_type='training_workspace.environment_preview',"
            "payload={},idempotency_key=" + repr("preview-e2e:" + str(uuid4())) + ")"
        )
        docker("exec", panel, "python", "-c", script)

    def reaches(state):
        """轮询预览状态直至达到目标状态，必要时补投周期任务。"""
        status, result, _ = api(f"{prefix}/{preview_id}")
        assert status == 200, f"preview query failed: HTTP {status}"
        current = result["data"]
        if state == "running" and current["state"] in ("deleting", "deleted"):
            raise RuntimeError(f"preview start failed: {current.get('error')}")
        if current["state"] != state and time.monotonic() - last_enqueued[0] >= 30:
            enqueue()
        return current["state"] == state

    enqueue()
    if expect_hard_refusal:
        # 可移植的 Docker Desktop 没有经过校验的硬容量放置能力。
        # 真实 API 请求必须被拒绝并回收，且不得启动运行时容器。
        # 不得绕过校验，也不得伪造能力证明。
        final = {}
        def refused():
            """轮询预览直至被拒绝并清理完毕，期间不得启动容器。"""
            status, result, _ = api(f"{prefix}/{preview_id}")
            assert status == 200
            current = result["data"]
            final.update(current)
            if current["state"] == "running":
                raise AssertionError("unsupported preview capacity started a container")
            if current["state"] == "deleting" and time.monotonic() - last_enqueued[0] >= 2:
                enqueue()
            return current["state"] == "deleted"
        wait_until(refused, timeout=180, label="unsupported preview placement refusal and cleanup")
        assert final.get("error"), "preview refusal must retain a useful error"
        status, _, _ = api(f"{prefix}/{preview_id}/ticket", "POST", {})
        assert status == 409
        assert docker("ps", "-aq", "--filter", f"label=sm.workspace.id={rid}") == ""
        assert docker("volume", "ls", "-q", "--filter", f"label=sm.workspace.id={rid}") == ""
        assert docker("network", "ls", "-q", "--filter", f"label=sm.workspace.id={rid}") == ""
        print(f"PREVIEW_E2E hard quota unsupported: real API/Worker refused startup; cleaned; ticket denied; resource={rid}; error={final['error']}")
        return
    wait_until(lambda: reaches("running"), timeout=180, label="preview real Worker start")
    status, result, _ = api(f"{prefix}/{preview_id}/ticket", "POST", {})
    assert status == 200, f"preview ticket failed: HTTP {status} {result.get('message')}"
    ticket = result["data"]
    assert ticket["workspace_id"] == rid
    exchange_path = urlsplit(ticket["session_exchange_url"]).path
    ide_path = urlsplit(ticket["ide_url"]).path
    origin = f"{public_scheme}://{public_netloc}"
    connection = http.client.HTTPConnection("127.0.0.1", public_port, timeout=30)
    try:
        body = json.dumps({"ticket": ticket["ticket"]}).encode()
        connection.request("POST", exchange_path, body=body,
                           headers={"Host": public_netloc, "Origin": origin,
                                    "Content-Type": "application/json"})
        response = connection.getresponse()
        response.read()
        assert response.status == 303, f"preview session exchange HTTP {response.status}"
        cookie = SimpleCookie()
        cookie.load(response.getheader("Set-Cookie"))
        session = cookie["sm_workspace_session"].value
        # 跟随网关真实的 303 跳转，包含基址模式下必要的结尾斜杠；
        # 不得自行臆造首个 IDE 导航地址。
        ide_path = _redirect(origin, exchange_path, response.getheader("Location"), ide_path)
    finally:
        connection.close()
    for _ in range(5):
        connection = http.client.HTTPConnection("127.0.0.1", public_port, timeout=45)
        try:
            connection.request("GET", ide_path, headers={"Host": public_netloc, "Origin": origin,
                               "Cookie": f"sm_workspace_session={session}"})
            response = connection.getresponse()
            body = response.read(4 * 1024 * 1024)
            if response.status == 200:
                assert b"<!DOCTYPE html>" in body
                break
            assert response.status in (301, 302, 303, 307, 308), f"preview IDE response HTTP {response.status}"
            ide_path = _redirect(origin, ide_path, response.getheader("Location"), urlsplit(ticket["ide_url"]).path)
        finally:
            connection.close()
    else:
        raise AssertionError("preview code-server exceeded redirect limit")

    rows = docker("ps", "--format", "{{.Names}}", "--filter", f"label=sm.workspace.id={rid}").splitlines()
    runtime = next(name for name in rows if name.startswith("sm-ws-"))
    docker("exec", runtime, "sh", "-ec",
           "test ! -e /run/secrets/workspace-capability; "
           "test ! -e /run/secrets/workspace-git/id_ed25519; "
           "test ! -e /run/secrets/workspace-inference-capability; "
           "test ! -e /workspace/project/.git")
    networks = json.loads(docker("inspect", runtime, "--format", "{{json .NetworkSettings.Networks}}"))
    assert "sm-workspace-egress" not in networks
    assert docker("inspect", runtime, "--format", "{{.HostConfig.ReadonlyRootfs}}") == "true"
    status, _, _ = api(f"{prefix}/{preview_id}", "DELETE", {})
    assert status == 202
    enqueue()
    wait_until(lambda: reaches("deleted"), timeout=180, label="preview real stop and delete")
    assert docker("ps", "-aq", "--filter", f"label=sm.workspace.id={rid}") == ""
    assert docker("volume", "ls", "-q", "--filter", f"label=sm.workspace.id={rid}") == ""
    assert docker("network", "ls", "-q", "--filter", f"label=sm.workspace.id={rid}") == ""
    print(f"PREVIEW_E2E passed: real API/Worker/Gateway/code-server/ticket/isolated-volume cleanup (seeded fixture); resource={rid}")

def _redirect(origin, current_path, location, ide_prefix):
    """校验重定向目标仍停留在同一源与预览路由内，返回新的请求路径。

    Args:
        origin: 源地址（协议加主机端口）。
        current_path: 当前请求路径。
        location: 响应中的 Location 头。
        ide_prefix: 预览 IDE 路由前缀。

    Returns:
        跟随跳转后的请求路径（含查询串）。

    Raises:
        AssertionError: 缺少 Location、跨源跳转或跳出预览路由时。
    """
    if not location:
        raise AssertionError("preview redirect missing Location")
    target = urlsplit(urljoin(origin + current_path, location))
    expected = urlsplit(origin)
    assert target.scheme == expected.scheme and target.netloc == expected.netloc
    prefix = ide_prefix.rstrip("/")
    assert target.path == prefix or target.path.startswith(prefix + "/"), "preview redirect escaped its route"
    return target.path + ("?" + target.query if target.query else "")
