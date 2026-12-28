"""backend.event_handlers 调度事件订阅者的行为测试。"""
from __future__ import annotations

import base64
import hashlib
from dataclasses import asdict

from _docker_helpers import make_allocation, make_job_spec


def _dispatched_event_payload(*, runner_kind="docker", **overrides):
    """构造调度器任务派发事件的载荷。

    Args:
        runner_kind: 事件声明的 Runner 类型。
        overrides: 需要覆盖的顶层字段。

    Returns:
        dict: 含作业规格、GPU 分配与 actor 上下文的派发事件载荷。
    """
    job_spec = make_job_spec()
    alloc = make_allocation(job_id=job_spec.job_id)
    payload = {
        "job_id": job_spec.job_id,
        "runner_kind": runner_kind,
        "runner_plugin_id": "training-runner-docker",
        "job_spec": asdict(job_spec),
        "allocation": asdict(alloc),
        "actor_context": {"user_id": 99, "is_superuser": True},
    }
    payload.update(overrides)
    return payload


from src.tests.runner_secret_store import SecretStore

FORMAL_DISPATCH_ID = "a" * 64
FORMAL_CONTAINER_ID = "b" * 64


def _formal_dispatch(plugin, payload=None):
    """走当前已认证的正式单例派发路径，而非被拒绝的旧事件形态。

    Args:
        plugin: 接收宿主调用的桩插件。
        payload: 可选的派发事件载荷，用于覆盖默认作业字段。

    Returns:
        派发回执对象。
    """
    from backend.services.dispatch_v3 import dispatch_runner_envelope_v3
    from test_dispatch_v3 import _payload
    request = _payload()
    original = payload or _dispatched_event_payload()
    request["job_id"] = original["job_id"]
    request["job_spec"].update({
        "job_id": original["job_id"], "project_id": original["job_spec"]["project_id"],
        "env_preset_version_spec": original["job_spec"]["env_preset_version_spec"],
        "entrypoint": original["job_spec"]["entrypoint"], "args": list(original["job_spec"]["args"]),
        "env_vars": [list(x) for x in original["job_spec"]["env_vars"]],
        "secret_refs": list(original["job_spec"].get("secret_refs") or ()),
        "secret_bindings": list(original["job_spec"].get("secret_bindings") or ()),
        "code_repo_ref": {}, "service_endpoints": [],
        "repro_bundle": original["job_spec"]["repro_bundle"],
    })
    request["allocation"] = {"job_id": original["job_id"], "assignments": [{
        "node_uuid": "node-uuid-1", "gpu_indices": [0], "rendezvous": None,
    }]}
    request["actor_context"] = {"user_id": 99, "is_superuser": False, "service_caller_plugin_id": "training-core"}
    return dispatch_runner_envelope_v3(plugin, request,
        trusted_caller_plugin_id="training-core", invocation_actor_user_id=99)


def _project_gang_member(plugin, handle_id, state):
    """把执行句柄登记为 gang 成员，使其走旧的 Docker 字节缓冲采集路径。

    Args:
        plugin: 桩插件，用于承载 gang 成员列表。
        handle_id: 执行句柄标识。
        state: 执行状态字典，会被就地补全并写入状态缓存。
    """
    state.update(handle_id=handle_id, project_id="project-1", gang_id="gang-1")
    plugin.gang_members = [{
        "job_id": state["job_id"], "project_id": state["project_id"],
        "exec_handle_id": handle_id, "resource_id": state["container_id"],
        "node_uuid": state["node_uuid"], "gang_id": state["gang_id"],
        "runner_kind": "docker", "runner_plugin_id": plugin.plugin_id,
        "started_at_ms": state["started_at_ms"], "actor_context": state["actor_context"],
    }]
    from backend.services import state_cache
    state_cache.save_exec_state(handle_id, state)



class _StubPlugin(SecretStore):
    """记录全部宿主调用的桩插件，覆盖 Runner 所需的宿主能力。"""

    plugin_id = "training-runner-docker"

    def __init__(self):
        """初始化各类调用记录容器与默认密钥项。"""
        self.published = []
        self.realtime_events = []
        self.host_calls = []
        self.enqueued_tasks = []
        self.storage_writes = []
        self.plugin_api_calls = []
        self.gang_members = []
        self.node_actions = []
        self.output_receipts = []
        self.secret_items = [{"name": "HF_TOKEN", "value": "hf_runtime_token"}]

    def publish_event(self, name, data):
        """记录发布的领域事件。"""
        self.published.append((name, dict(data)))

    def publish_event_strict(self, name, data):
        """严格模式发布同样走记录路径。"""
        return self.publish_event(name, data)

    def host_push_realtime_event(self, stream_id, event_type, data, **kwargs):
        """记录 Runner 推送到宿主实时流的日志事件。"""
        self.realtime_events.append((stream_id, event_type, dict(data), dict(kwargs)))

    # 以下 host_* 方法经 _default_build_lifecycle_deps 注入 LifecycleDeps
    def host_dispatch_docker_action(self, actor, node_uuid, resource, operation, payload):
        """记录 Docker 动作派发并按资源类型返回请求编号。"""
        self.host_calls.append(("dispatch", resource, operation, dict(payload)))
        if (resource, operation) == ("container", "create"):
            return {"request_id": "req-c", "status": "dispatched"}
        if (resource, operation) == ("container", "start"):
            return {"request_id": "req-s", "status": "dispatched"}
        if (resource, operation) == ("container", "stop"):
            return {"request_id": "req-stop", "status": "dispatched"}
        return {"request_id": "req-x", "status": "dispatched"}

    def host_get_node_operation_result(self, actor, request_id):
        """按请求编号返回节点操作结果，创建请求回填容器标识。"""
        if request_id == "req-c":
            return {"status": "completed", "result": {"container_id": FORMAL_CONTAINER_ID}}
        return {"status": "completed", "result": {}}

    def host_dispatch_node_action(self, actor, node_uuid, action, payload):
        """校验日志跟随动作的参数与前置回执后记录调用。"""
        assert action == "plugin:training-runner-docker:follow"
        assert node_uuid == "node-uuid-1" and payload["container_id"] == FORMAL_CONTAINER_ID
        assert self.output_receipts
        self.node_actions.append((action, dict(payload)))
        return {"accepted": True}

    def host_enqueue_task(self, queue, task_type, payload, idempotency_key=None):
        """记录 Runner 自己派发的后台任务。"""
        item = {
            "queue": queue,
            "task_type": task_type,
            "payload": dict(payload),
            "idempotency_key": idempotency_key,
        }
        self.enqueued_tasks.append(item)
        return {"task_id": f"task-{len(self.enqueued_tasks)}"}

    def host_storage_write(self, key, data, **kwargs):
        """记录对象存储写入，用于断言日志改走 Core 存储 API。"""
        self.storage_writes.append((key, bytes(data), dict(kwargs)))

    def call_plugin_api(self, target_plugin_id, api_name, *args, **kwargs):
        """按目标插件与 API 名返回预置响应，未登记的调用直接报错。"""
        if (target_plugin_id, api_name) == ("training-core", "training.logs.resume_offsets"):
            return {"stdout": 0, "stderr": 0}
        self.plugin_api_calls.append((target_plugin_id, api_name, args, kwargs))
        if (target_plugin_id, api_name) == (
            "training-core", "training.runner.execution.list_active",
        ):
            rows = self.gang_members if kwargs.get("gang") else []
            return {"items": list(rows), "total": len(rows), "next_page": None}
        if (target_plugin_id, api_name) == ("training-core", "training.runner.gang.member.terminal"):
            assert any(row["job_id"] == kwargs["job_id"] and row["exec_handle_id"] == kwargs["handle"]
                       and row["resource_id"] == kwargs["resource_id"] for row in self.gang_members)
            return {"accepted": True}
        if (target_plugin_id, api_name) == ("training-core", "training.logs.open_reliable_output"):
            job_id, = args
            self.output_receipts.append(dict(kwargs))
            return {"opened": True, "job_id": job_id, **kwargs, "cursor_id": "cursor-1", "next_sequence": 0}
        if (target_plugin_id, api_name) == ("training-core", "training.runner.execution.register"):
            return {"runner_resource_id": kwargs["resource_id"]}
        if (target_plugin_id, api_name) == ("training-core", "training.secrets.resolve_for_job"):
            return {"items": list(self.secret_items)}
        if (target_plugin_id, api_name) == ("training-core", "training.tracking.start_run_for_job"):
            return {
                "id": "run-abc-001",
                "attempt": {"id": "attempt-abc-001"},
                "tracking_token": {"token": "smt_runtime_token"},
            }
        if (target_plugin_id, api_name) == ("training-core", "training.logs.store_chunk"):
            job_id, = args
            stream = str(kwargs["stream"])
            offset = int(kwargs["offset"])
            data = base64.b64decode(str(kwargs["data_base64"]), validate=True)
            return {
                "object_key": f"jobs/{job_id}/executions/{kwargs['exec_handle_id']}/logs/{stream}/{hashlib.sha256(data).hexdigest()}/{offset:020d}.bin",
                "byte_size": len(data),
            }
        raise AssertionError(f"unexpected plugin api {target_plugin_id}.{api_name}")

    def get_setting(self, key, default=None):
        """返回预置的系统设置，仅 tracking_uri 有值。"""
        if key == "tracking_uri":
            return "https://panel.example.test"
        return default

    host_open_realtime_stream = None
    host_close_realtime_stream = None
    # 按进程加速器采样是可选能力：桩插件按"宿主未提供"模拟，覆盖降级路径。
    host_enable_per_process_gpu = None
    host_disable_per_process_gpu = None
    host_get_per_process_gpu_config = None


def test_lifecycle_host_callbacks_rebind_runner_sdk_context() -> None:
    """生命周期依赖回调必须绑回 Runner 自身的 SDK 上下文执行。"""
    from types import SimpleNamespace

    from backend.event_handlers import _default_build_lifecycle_deps
    from src.plugin_sdk.runtime import bind_context, get_context

    runner_context = SimpleNamespace(plugin_id="training-runner-docker")
    foreign_context = SimpleNamespace(plugin_id="training-scheduler")
    seen: list[str] = []

    class ContextAwarePlugin:
        """在回调中读取当前 SDK 上下文的感知型桩插件。"""

        ctx = runner_context
        host_open_realtime_stream = None
        host_close_realtime_stream = None
        host_enable_per_process_gpu = None
        host_disable_per_process_gpu = None
        host_get_per_process_gpu_config = None

        @staticmethod
        def host_dispatch_docker_action(*_args, **_kwargs):
            """记录回调时生效的插件上下文标识。"""
            seen.append(get_context().plugin_id)
            return {"request_id": "request-1"}

        @staticmethod
        def host_get_node_operation_result(*_args, **_kwargs):
            """记录回调时生效的插件上下文标识。"""
            seen.append(get_context().plugin_id)
            return {"status": "completed", "result": {}}

        @staticmethod
        def publish_event(*_args, **_kwargs):
            """记录发布事件时生效的插件上下文标识。"""
            seen.append(get_context().plugin_id)

    with bind_context(runner_context):
        deps = _default_build_lifecycle_deps(ContextAwarePlugin(), {"user_id": 7})
    with bind_context(foreign_context):
        deps.dispatch_docker_action({}, "node-1", "image", "inspect", {})
        deps.get_node_operation_result({}, "request-1")
        deps.publish_event("runner.exec.state_changed", {})
        assert get_context() is foreign_context

    assert seen == ["training-runner-docker"] * 3


def test_handler_rejects_non_docker_runner_kind(in_memory_cache):
    """非 docker 类型的派发事件被忽略，不派发宿主动作也不发事件。"""
    from backend.event_handlers import handle_scheduler_job_dispatched

    plugin = _StubPlugin()
    handle_scheduler_job_dispatched(plugin, _dispatched_event_payload(runner_kind="venv"))
    # 非 docker 类型：既不派发宿主动作，也不发布事件
    assert plugin.host_calls == []
    assert plugin.published == []


def test_handler_rejects_other_runner_plugin_id(in_memory_cache):
    """指向其它 Runner 插件的派发事件被忽略。"""
    from backend.event_handlers import handle_scheduler_job_dispatched

    plugin = _StubPlugin()
    handle_scheduler_job_dispatched(
        plugin,
        _dispatched_event_payload(runner_plugin_id="training-runner-venv"),
    )
    assert plugin.host_calls == []


def test_handler_full_launch_flow(in_memory_cache):
    """旧事件不触发启动，正式派发完成创建、启动、登记与状态缓存写入。"""
    from backend.event_handlers import handle_scheduler_job_dispatched
    from backend.services import state_cache

    plugin = _StubPlugin()
    handle_scheduler_job_dispatched(plugin, _dispatched_event_payload())
    assert plugin.host_calls == [] and plugin.plugin_api_calls == []
    assert any(name == "runner.exec.state_changed" and event["state"] == "failed"
               for name, event in plugin.published)

    receipt = _formal_dispatch(plugin)
    ops = [(c[1], c[2]) for c in plugin.host_calls]
    assert ops.count(("container", "create")) == ops.count(("container", "start")) == 1
    assert receipt.job_id == "job-abc-001" and receipt.resource_id == FORMAL_CONTAINER_ID
    assert state_cache.list_active_execs() == [receipt.exec_handle_id]
    assert len(plugin.node_actions) == 1
    state = state_cache.load_exec_state(receipt.exec_handle_id)
    assert state["container_id"] == receipt.resource_id and state["job_id"] == receipt.job_id


def test_handler_injects_tracking_env_into_container(in_memory_cache):
    """追踪运行信息以环境变量注入容器，且状态缓存中的令牌已脱敏。"""
    from backend.event_handlers import handle_scheduler_job_dispatched

    plugin = _StubPlugin()
    _formal_dispatch(plugin)

    assert (
        "training-core",
        "training.tracking.start_run_for_job",
        ("job-abc-001",),
        {
            "runner_kind": "docker",
            "framework": "docker",
            "name": "docker:job-abc-001",
            "issue_token": True,
        },
    ) in plugin.plugin_api_calls
    create_payloads = [
        call[3] for call in plugin.host_calls
        if call[1:3] == ("container", "create")
    ]
    assert create_payloads
    env = {item["key"]: item["value"] for item in create_payloads[0]["env"]}
    assert env["SM_JOB_ID"] == "job-abc-001"
    assert env["SM_PROJECT_ID"] == "proj-xyz"
    assert env["SM_TRACKING_URI"] == "https://panel.example.test"
    assert env["SM_RUN_ID"] == "run-abc-001"
    assert env["SM_ATTEMPT_ID"] == "attempt-abc-001"
    assert env["SM_TRACKING_TOKEN"] == "smt_runtime_token"

    from backend.services import state_cache
    from backend.services.monitor import list_active_execs

    active = list_active_execs()
    assert active
    cached = state_cache.load_exec_state(active[0])
    assert "smt_runtime_token" not in str(cached)
    assert "[REDACTED_SECRET]" in str(cached)


def test_handler_injects_job_secret_refs_into_container_env(in_memory_cache):
    """作业声明的密钥引用被解析注入容器，状态缓存中只留脱敏占位。"""
    from backend.event_handlers import handle_scheduler_job_dispatched

    plugin = _StubPlugin()
    payload = _dispatched_event_payload()
    payload["job_spec"]["secret_refs"] = ["HF_TOKEN"]

    _formal_dispatch(plugin, payload)

    assert (
        "training-core",
        "training.secrets.resolve_for_job",
        ("job-abc-001",),
        {},
    ) in plugin.plugin_api_calls
    create_payloads = [
        call[3] for call in plugin.host_calls
        if call[1:3] == ("container", "create")
    ]
    assert create_payloads
    env = {item["key"]: item["value"] for item in create_payloads[0]["env"]}
    assert env["HF_TOKEN"] == "hf_runtime_token"

    from backend.services import state_cache
    from backend.services.monitor import list_active_execs

    active = list_active_execs()
    assert active
    cached = state_cache.load_exec_state(active[0])
    cached_env = {item["key"]: item["value"] for item in cached["spec"]["env"]}
    assert cached_env["HF_TOKEN"] == "[REDACTED_SECRET]"
    assert "hf_runtime_token" not in str(cached)


def test_handler_injects_bound_secret_into_requested_env_name(in_memory_cache):
    """Runner 必须使用解析结果的 env_name，而不是暴露内部 Secret 名称。"""
    from backend.event_handlers import handle_scheduler_job_dispatched

    plugin = _StubPlugin()
    plugin.secret_items = [{
        "name": "workspace-secret-1",
        "env_name": "PASSWORD",
        "value": "workspace_runtime_password",
    }]
    payload = _dispatched_event_payload()
    payload["job_spec"]["secret_bindings"] = [{
        "env_name": "PASSWORD",
        "secret_ref": "workspace-secret-1",
    }]

    _formal_dispatch(plugin, payload)

    create_payloads = [
        call[3] for call in plugin.host_calls
        if call[1:3] == ("container", "create")
    ]
    assert create_payloads
    env = {item["key"]: item["value"] for item in create_payloads[0]["env"]}
    assert env["PASSWORD"] == "workspace_runtime_password"
    assert "workspace-secret-1" not in env

    from backend.services import state_cache
    from backend.services.monitor import list_active_execs

    cached = state_cache.load_exec_state(list_active_execs()[0])
    cached_env = {item["key"]: item["value"] for item in cached["spec"]["env"]}
    assert cached_env["PASSWORD"] == "[REDACTED_SECRET]"


def test_secret_redactor_masks_runtime_values():
    """注册后按句柄遮蔽运行时密钥值，注销后停止遮蔽。"""
    from backend.event_handlers import (
        _drop_secret_redactions,
        _redact_for_handle,
        _register_secret_redactions,
    )

    _register_secret_redactions("exec-1", ("hf_runtime_token",))
    assert _redact_for_handle("exec-1", b"token=hf_runtime_token\n") == b"token=****************\n"
    _drop_secret_redactions("exec-1")


def test_handler_publishes_failed_on_dto_error(in_memory_cache):
    """DTO 校验失败时发布 failed 状态事件以便前端可见。"""
    from backend.event_handlers import handle_scheduler_job_dispatched

    plugin = _StubPlugin()
    bad_payload = {
        "runner_kind": "docker",
        "job_spec": {"job_id": "j-1"},  # 缺少必填字段
        "allocation": {"job_id": "j-1", "assignments": ()},
    }
    handle_scheduler_job_dispatched(plugin, bad_payload)
    # 应发布一条 failed 的 state_changed 事件用于可见性
    names = [n for n, _ in plugin.published]
    assert any(n == "runner.exec.state_changed" for n in names)
    failed = [d for n, d in plugin.published if n == "runner.exec.state_changed"]
    assert any(d.get("state") == "failed" for d in failed)


def test_handler_ignores_missing_fields(in_memory_cache):
    """载荷字段缺失时静默忽略，不派发宿主动作也不抛异常。"""
    from backend.event_handlers import handle_scheduler_job_dispatched

    plugin = _StubPlugin()
    handle_scheduler_job_dispatched(plugin, {"runner_kind": "docker"})
    # 无宿主调用，且不抛异常
    assert plugin.host_calls == []


def test_cancel_handler_signals_term(in_memory_cache):
    """取消事件按 job_id 找到活跃执行并下发容器停止。"""
    from backend.event_handlers import (
        configure_start_monitor,
        handle_scheduler_job_cancel_requested,
        handle_scheduler_job_dispatched,
    )

    plugin = _StubPlugin()
    # do_launch 会自动加入活跃集合，因此取消能按 job_id 找到它
    configure_start_monitor(lambda *a, **k: None)
    _formal_dispatch(plugin)
    plugin.host_calls.clear()

    handle_scheduler_job_cancel_requested(plugin, {
        "job_id": "job-abc-001",
        "runner_kind": "docker",
    })
    ops = [(c[1], c[2]) for c in plugin.host_calls]
    assert ("container", "stop") in ops


def test_cancel_handler_ignores_unknown_runner_kind(in_memory_cache):
    """非 docker 类型的取消事件被忽略。"""
    from backend.event_handlers import handle_scheduler_job_cancel_requested

    plugin = _StubPlugin()
    handle_scheduler_job_cancel_requested(plugin, {
        "job_id": "job-abc-001",
        "runner_kind": "venv",
    })
    assert plugin.host_calls == []


def test_cancel_handler_ignores_missing_job_id(in_memory_cache):
    """取消事件缺少 job_id 时不派发任何宿主动作。"""
    from backend.event_handlers import handle_scheduler_job_cancel_requested

    plugin = _StubPlugin()
    handle_scheduler_job_cancel_requested(plugin, {})
    assert plugin.host_calls == []


def test_handler_handles_event_object_with_data_attr(in_memory_cache):
    """带 data 属性的事件对象不被当作合法派发，仅正式路径可创建容器。"""
    from backend.event_handlers import handle_scheduler_job_dispatched

    class _EventObj:
        """把载荷包装成事件对象的旧式载体。"""

        def __init__(self, data):
            """把派发载荷存到 data 属性上。"""
            self.data = data

    plugin = _StubPlugin()
    event = _EventObj(_dispatched_event_payload())
    handle_scheduler_job_dispatched(plugin, event)
    # 旧式事件（对象或映射）不得解析凭据或创建容器
    assert plugin.host_calls == [] and plugin.plugin_api_calls == []
    assert any(name == "runner.exec.state_changed" and item["state"] == "failed"
               for name, item in plugin.published)
    receipt = _formal_dispatch(plugin, event.data)
    ops = [(c[1], c[2]) for c in plugin.host_calls]
    assert ("container", "create") in ops
    assert receipt.job_id == event.data["job_id"]


def test_flush_log_uses_training_core_storage_api_before_event():
    """日志先经 Core 存储 API 落盘，再推送实时流与含指标的事件。"""
    from backend.event_handlers import _flush_log_to_s3

    plugin = _StubPlugin()
    payload = b'{"e": "step", "i": 3, "loss": 0.25, "accuracy": 0.75}\nplain\n{"e":"done","n":3}\n'
    key = _flush_log_to_s3(plugin, "job-1", "stdout", 1024, payload, exec_handle_id="execution-1")

    assert key == f"jobs/job-1/executions/execution-1/logs/stdout/{hashlib.sha256(payload).hexdigest()}/00000000000000001024.bin"
    assert plugin.storage_writes == []
    target, api_name, args, kwargs = plugin.plugin_api_calls[-1]
    assert (target, api_name, args) == (
        "training-core", "training.logs.store_chunk", ("job-1",),
    )
    assert kwargs["stream"] == "stdout"
    assert kwargs["offset"] == 1024
    assert base64.b64decode(kwargs["data_base64"], validate=True) == payload
    assert plugin.realtime_events == [(
        "jobs/job-1/stdout",
        "log",
        {"text": payload.decode("utf-8"), "offset": 1024},
        {"seq": 1024},
    )]
    assert plugin.published[0][0] == "runner.exec.log_chunk"
    event = plugin.published[0][1]
    assert event["lines_count"] == 3
    assert event["metrics"] == [
        {"step": 3, "name": "loss", "value": 0.25},
        {"step": 3, "name": "accuracy", "value": 0.75},
    ]


def test_monitor_tick_unwraps_node_docker_result_shapes(in_memory_cache):
    """监控 tick 解开节点 Docker 结果信封并完成终态结算与清理入队。"""
    from backend.event_handlers import monitor_tick_handler
    from backend.services import state_cache
    from backend.services.monitor import add_active_exec, list_active_execs

    class _MonitorPlugin(_StubPlugin):
        """按请求编号返回 inspect 与 logs 结果的监控桩插件。"""

        def host_dispatch_docker_action(self, actor, node_uuid, resource, operation, payload):
            """按资源与操作返回固定请求标识，其余组合视为断言失败。"""
            if (resource, operation) == ("container", "inspect"):
                return {"request_id": "req-inspect"}
            if (resource, operation) == ("container", "logs"):
                return {"request_id": "req-logs"}
            raise AssertionError((resource, operation))

        def host_get_node_operation_result(self, actor, request_id):
            """按请求编号返回终态容器信息与日志增量，其余返回处理中。"""
            if request_id == "req-inspect":
                return {
                    "status": "completed",
                    "result": {
                        "ok": True,
                        "data": {
                            "State": {
                                "Status": "exited",
                                "ExitCode": 0,
                                "OOMKilled": False,
                            },
                        },
                    },
                }
            if request_id == "req-logs":
                return {
                    "status": "completed",
                    "result": {"ok": True, "data": {"stdout_base64": base64.b64encode(b"metric=1\n").decode(), "stderr_base64": "", "stdout_has_more": False, "stderr_has_more": False}},
                }
            return {"status": "pending"}

    handle_id = "exec-node-result"
    plugin = _MonitorPlugin()
    _project_gang_member(plugin, handle_id, {
        "job_id": "job-1",
        "node_uuid": "node-1",
        "container_id": "container-1",
        "actor_context": {"user_id": 99, "is_superuser": True},
        "started_at_ms": 1000,
        "last_known_state": "running",
    })
    add_active_exec(handle_id)

    from backend.event_handlers import _persist_secret_redactions
    _persist_secret_redactions(plugin, handle_id, ())
    stats = monitor_tick_handler(plugin, {})

    assert stats["terminated"] == 1
    assert handle_id not in list_active_execs()
    completed = [
        data for name, data in plugin.published
        if name == "runner.exec.state_changed" and data.get("state") == "completed"
    ]
    assert completed and completed[0]["exit_code"] == 0
    assert any(
        target == "training-core" and api_name == "training.logs.store_chunk"
        for target, api_name, _args, _kwargs in plugin.plugin_api_calls
    ), "terminal log tail should be delivered through training-core API"
    assert plugin.enqueued_tasks == [{
        "queue": "default",
        "task_type": "training_runner_docker.cleanup",
        "payload": {"exec_handle_id": handle_id, "retain_artifacts": False},
        "idempotency_key": f"runner-docker-cleanup:{handle_id}",
    }]


def test_monitor_tick_carries_terminal_log_wait_start_across_ticks(in_memory_cache):
    """终态日志落盘失败时等待起点写入执行状态，超过宽限后沿用该起点放行结算。"""
    from backend.event_handlers import _persist_secret_redactions, monitor_tick_handler
    from backend.services import state_cache
    from backend.services.monitor import TERMINAL_LOG_GRACE_SECONDS, add_active_exec, list_active_execs

    class _LogOutagePlugin(_StubPlugin):
        """模拟日志存储不可用的监控桩插件。"""

        def host_dispatch_docker_action(self, actor, node_uuid, resource, operation, payload):
            """按资源与操作返回固定请求标识，其余组合视为断言失败。"""
            if (resource, operation) == ("container", "inspect"):
                return {"request_id": "req-inspect"}
            if (resource, operation) == ("container", "logs"):
                return {"request_id": "req-logs"}
            raise AssertionError((resource, operation))

        def host_get_node_operation_result(self, actor, request_id):
            """按请求编号返回终态容器信息与完整日志，其余返回处理中。"""
            if request_id == "req-inspect":
                return {"status": "completed", "result": {"ok": True, "data": {"State": {"Status": "exited", "ExitCode": 0, "OOMKilled": False}}}}
            if request_id == "req-logs":
                return {"status": "completed", "result": {"ok": True, "data": {
                    "stdout_base64": base64.b64encode(b"training finished\n").decode(),
                    "stderr_base64": "", "stdout_has_more": False, "stderr_has_more": False}}}
            return {"status": "pending"}

        def call_plugin_api(self, target_plugin_id, api_name, *args, **kwargs):
            """日志分块落盘一律抛连接错误，其余调用沿用父类行为。"""
            if api_name == "training.logs.store_chunk":
                raise ConnectionError("log storage outage")
            return super().call_plugin_api(target_plugin_id, api_name, *args, **kwargs)

    handle_id = "exec-log-outage"
    plugin = _LogOutagePlugin()
    _project_gang_member(plugin, handle_id, {
        "job_id": "job-1",
        "node_uuid": "node-1",
        "container_id": "container-1",
        "actor_context": {"user_id": 99, "is_superuser": True},
        "started_at_ms": 1000,
        "last_known_state": "running",
    })
    add_active_exec(handle_id)
    _persist_secret_redactions(plugin, handle_id, ())

    assert monitor_tick_handler(plugin, {})["terminated"] == 0
    since = state_cache.load_exec_state(handle_id)["terminal_log_failed_since_ms"]
    assert since > 0 and handle_id in list_active_execs() and not plugin.published

    state_cache.update_exec_state(
        handle_id, terminal_log_failed_since_ms=since - TERMINAL_LOG_GRACE_SECONDS * 1000 - 1)
    assert monitor_tick_handler(plugin, {})["terminated"] == 1
    terminal = [event for name, event in plugin.published if name == "runner.exec.state_changed"]
    assert len(terminal) == 1 and terminal[0]["logs_incomplete"] is True
    assert handle_id not in list_active_execs()


def test_monitor_tick_recovers_active_container_after_cache_loss(in_memory_cache):
    """Redis 全失后重建索引，脱敏材料缺失时不得推进执行终态。"""
    from backend.event_handlers import monitor_tick_handler
    from backend.services import state_cache
    from backend.services.monitor import list_active_execs

    class _RecoveryPlugin(_StubPlugin):
        """从 Core 权威列表恢复活跃执行的桩插件。"""

        def call_plugin_api(self, target_plugin_id, api_name, *args, **kwargs):
            """活跃执行列表接口返回单条恢复项，其余沿用父类行为。"""
            if (target_plugin_id, api_name) == (
                "training-core", "training.runner.execution.list_active",
            ):
                return {"items": [{
                    "job_id": "job-recovered",
                    "project_id": "project-recovered",
                    "exec_handle_id": "exec-recovered",
                    "resource_id": "container-recovered",
                    "node_uuid": "node-recovered",
                    "runner_kind": "docker",
                    "runner_plugin_id": self.plugin_id,
                    "started_at_ms": 1234,
                    "actor_context": {"user_id": 7},
                }], "total": 1, "next_page": None}
            return super().call_plugin_api(target_plugin_id, api_name, *args, **kwargs)

        def host_dispatch_docker_action(
            self, actor, node_uuid, resource, operation, payload,
        ):
            """断言只用恢复出的 actor 与节点探查容器状态。"""
            self.host_calls.append(("dispatch", resource, operation, dict(payload)))
            assert actor == {"user_id": 7}
            assert node_uuid == "node-recovered"
            assert (resource, operation) == ("container", "inspect")
            return {"request_id": "req-recovered-inspect"}

        def host_get_node_operation_result(self, actor, request_id):
            """断言 actor 与请求编号，并返回运行中状态。"""
            assert actor == {"user_id": 7}
            assert request_id == "req-recovered-inspect"
            return {
                "status": "completed",
                "result": {"State": {"Status": "running"}},
            }

    plugin = _RecoveryPlugin()
    state_cache.add_active_exec("stale-overwritten-handle")
    stats = monitor_tick_handler(plugin, {})

    assert stats == {
        "scanned": 1, "polled": 0, "terminated": 0,
        "errors": 1, "recovered": 1, "runtime_limit_enforced": 0,
    }
    assert list_active_execs() == ["exec-recovered"]
    assert state_cache.load_exec_state("exec-recovered") == {
        "handle_id": "exec-recovered",
        "container_id": "container-recovered",
        "node_uuid": "node-recovered",
        "job_id": "job-recovered",
        "project_id": "project-recovered",
        "started_at_ms": 1234,
        "actor_context": {"user_id": 7},
        "last_known_state": "preparing",
        "exit_code": None,
        "recovered_without_log_context": True,
    }
    assert not plugin.host_calls and not plugin.published and not plugin.enqueued_tasks


def test_active_recovery_paginates_beyond_500_and_rebuilds_partial_index(
    in_memory_cache,
):
    """恢复流程跨页拉取超过单页上限的执行，且不覆盖已有状态。"""
    from backend.event_handlers import _recover_active_execs
    from backend.services import state_cache

    class _PagedPlugin(_StubPlugin):
        """按页返回 501 条活跃执行的桩插件。"""

        def __init__(self):
            """继承记录字段并额外记录请求过的页码。"""
            super().__init__()
            self.pages = []

        def call_plugin_api(self, target_plugin_id, api_name, *args, **kwargs):
            """断言只查活跃执行列表，并按页返回 501 条记录。"""
            assert (target_plugin_id, api_name) == (
                "training-core", "training.runner.execution.list_active",
            )
            if kwargs.get("gang"):
                return {"items": [], "total": 0, "next_page": None}
            page = kwargs["page"]
            self.pages.append(page)
            start = (page - 1) * 500
            count = 500 if page == 1 else 1
            return {
                "items": [{
                    "job_id": f"job-{index}",
                    "project_id": "project-recovered",
                    "exec_handle_id": f"exec-{index}",
                    "resource_id": f"container-{index}",
                    "node_uuid": "node-recovered",
                    "runner_kind": "docker",
                    "runner_plugin_id": self.plugin_id,
                    "started_at_ms": index,
                    "actor_context": {"user_id": 7},
                } for index in range(start, start + count)],
                "total": 501,
                "next_page": 2 if page == 1 else None,
            }

    state_cache.save_exec_state("exec-0", {"already": "present"})
    plugin = _PagedPlugin()
    recovered, handles = _recover_active_execs(plugin, state_cache, runner_kind="docker")
    assert recovered == 501
    assert len(handles) == 501
    assert plugin.pages == [1, 2]
    assert len(state_cache.list_active_execs()) == 501
    assert state_cache.load_exec_state("exec-0") == {"already": "present"}


def test_active_recovery_rejects_non_terminating_pagination(in_memory_cache):
    """分页始终不终止时拒绝恢复并回退到缓存索引。"""
    from backend.event_handlers import _recover_active_execs
    from backend.services import state_cache

    class _NonTerminatingPlugin(_StubPlugin):
        """始终返回下一页编号的桩插件。"""

        def __init__(self):
            """继承记录字段并额外记录请求过的页码。"""
            super().__init__()
            self.pages = []

        def call_plugin_api(self, *_args, **kwargs):
            """每次请求都返回递增的下一页编号，构造永不终止的分页。"""
            page = kwargs["page"]
            self.pages.append(page)
            return {"items": [], "total": 0, "next_page": page + 1}

    state_cache.add_active_exec("cached-handle")
    plugin = _NonTerminatingPlugin()

    assert _recover_active_execs(plugin, state_cache, runner_kind="docker") == (
        0, ["cached-handle"],
    )
    assert plugin.pages == [1]
    assert state_cache.list_active_execs() == ["cached-handle"]


def _assert_invalid_pagination_falls_back_to_cache(responses, *, expected_pages):
    """断言非法分页响应下恢复被拒且回退到缓存索引。

    Args:
        responses: 按调用顺序返回的分页响应列表。
        expected_pages: 期望实际请求过的页码序列。
    """
    from backend.event_handlers import _recover_active_execs
    from backend.services import state_cache

    class _InvalidPaginationPlugin(_StubPlugin):
        """按序返回预置非法分页响应的桩插件。"""

        def __init__(self):
            """继承记录字段并额外记录请求过的页码。"""
            super().__init__()
            self.pages = []

        def call_plugin_api(self, *_args, **kwargs):
            """记录页码并按调用顺序返回预置的非法分页响应。"""
            self.pages.append(kwargs["page"])
            return responses[len(self.pages) - 1]

    state_cache.add_active_exec("cached-handle")
    plugin = _InvalidPaginationPlugin()
    assert _recover_active_execs(plugin, state_cache, runner_kind="docker") == (
        0, ["cached-handle"],
    )
    assert plugin.pages == expected_pages
    assert state_cache.list_active_execs() == ["cached-handle"]


def test_active_recovery_rejects_total_beyond_fixed_page_budget(in_memory_cache):
    """total 超出固定分页预算时拒绝恢复。"""
    from backend.event_handlers import ACTIVE_RECOVERY_MAX_PAGES, ACTIVE_RECOVERY_PAGE_SIZE

    total = ACTIVE_RECOVERY_MAX_PAGES * ACTIVE_RECOVERY_PAGE_SIZE + 1
    _assert_invalid_pagination_falls_back_to_cache(
        [{"items": [], "total": total, "next_page": 2}], expected_pages=[1],
    )


def test_active_recovery_rejects_total_change_across_pages(in_memory_cache):
    """跨页 total 发生变化视为不一致，拒绝恢复。"""
    _assert_invalid_pagination_falls_back_to_cache([
        {"items": [], "total": 501, "next_page": 2},
        {"items": [], "total": 502, "next_page": None},
    ], expected_pages=[1, 2])


def test_active_recovery_rejects_early_pagination_termination(in_memory_cache):
    """首页即声明无下一页但 total 未取完时拒绝恢复。"""
    _assert_invalid_pagination_falls_back_to_cache(
        [{"items": [], "total": 501, "next_page": None}], expected_pages=[1],
    )


def test_active_recovery_rejects_next_page_after_terminal_page(in_memory_cache):
    """total 已满却仍给出下一页编号时拒绝恢复。"""
    _assert_invalid_pagination_falls_back_to_cache(
        [{"items": [], "total": 500, "next_page": 2}], expected_pages=[1],
    )


def test_monitor_tick_uses_persistent_handles_on_every_tick(in_memory_cache):
    """每次 tick 都重新向 Core 拉取权威活跃列表，不依赖进程内缓存。"""
    from backend.event_handlers import monitor_tick_handler
    from backend.services import state_cache

    class _HealthyPlugin(_StubPlugin):
        """统计 Core 活跃列表调用次数的桩插件。"""

        calls = 0

        def call_plugin_api(self, *args, **kwargs):
            """累加调用次数并返回空的活跃列表。"""
            self.calls += 1
            return {"items": [], "total": 0, "next_page": None}

    plugin = _HealthyPlugin()
    assert monitor_tick_handler(plugin, {})["recovered"] == 0
    assert plugin.calls == 2
    assert monitor_tick_handler(plugin, {})["recovered"] == 0
    assert plugin.calls == 4


def test_active_recovery_write_failure_retries_without_complete_marker(
    in_memory_cache, monkeypatch,
):
    """恢复过程中写缓存失败时不标记完成，下次 tick 可完整重试。"""
    from backend.event_handlers import _recover_active_execs
    from backend.services import state_cache

    class _PluginWithTwo(_StubPlugin):
        """返回两条活跃执行的桩插件。"""

        def call_plugin_api(self, *_args, **_kwargs):
            """返回两条活跃执行，供写失败重试场景使用。"""
            return {
                "items": [{
                    "job_id": f"job-{index}", "project_id": "project-1",
                    "exec_handle_id": f"exec-{index}",
                    "resource_id": f"container-{index}", "node_uuid": "node-1",
                    "runner_kind": "docker", "runner_plugin_id": self.plugin_id,
                    "started_at_ms": index + 1, "actor_context": {"user_id": 7},
                } for index in range(2)],
                "total": 2, "next_page": None,
            }

    original = state_cache.save_exec_state
    calls = 0

    def _fail_second(handle_id, value):
        """第二次写入执行状态时抛错，用于验证恢复可整体重试。"""
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("redis interrupted")
        return original(handle_id, value)

    monkeypatch.setattr(state_cache, "save_exec_state", _fail_second)
    plugin = _PluginWithTwo()
    assert _recover_active_execs(plugin, state_cache, runner_kind="docker") == (0, [])

    monkeypatch.setattr(state_cache, "save_exec_state", original)
    assert _recover_active_execs(plugin, state_cache, runner_kind="docker") == (
        2, ["exec-0", "exec-1"],
    )
    assert state_cache.list_active_execs() == ["exec-0", "exec-1"]


def test_monitor_tick_keeps_terminal_handle_when_cleanup_enqueue_fails(in_memory_cache) -> None:
    """清理任务入队失败时保留 active handle，供下一次 tick 重试。"""
    from backend.event_handlers import monitor_tick_handler
    from backend.services import state_cache
    from backend.services.monitor import add_active_exec, list_active_execs

    class _EnqueueFailurePlugin(_StubPlugin):
        """模拟宿主队列暂时不可用。"""

        def host_dispatch_docker_action(
            self,
            actor: dict[str, object],
            node_uuid: str,
            resource: str,
            operation: str,
            payload: dict[str, object],
        ) -> dict[str, str]:
            """返回 inspect/logs 请求编号。"""
            del actor, node_uuid, payload
            if (resource, operation) == ("container", "inspect"):
                return {"request_id": "req-inspect"}
            if (resource, operation) == ("container", "logs"):
                return {"request_id": "req-logs"}
            raise AssertionError((resource, operation))

        def host_get_node_operation_result(
            self,
            actor: dict[str, object],
            request_id: str,
        ) -> dict[str, object]:
            """返回已成功退出的容器状态。"""
            del actor
            if request_id == "req-inspect":
                return {
                    "status": "completed",
                    "result": {
                        "ok": True,
                        "data": {"State": {"Status": "exited", "ExitCode": 0}},
                    },
                }
            if request_id == "req-logs":
                return {
                    "status": "completed",
                    "result": {"ok": True, "data": {"stdout_base64": "", "stderr_base64": "", "stdout_has_more": False, "stderr_has_more": False}},
                }
            return {"status": "pending"}

        def host_enqueue_task(
            self,
            queue: str,
            task_type: str,
            payload: dict[str, object],
            idempotency_key: str | None = None,
        ) -> dict[str, str]:
            """模拟 Redis/Worker 队列暂时不可用。"""
            del queue, task_type, payload, idempotency_key
            raise RuntimeError("queue unavailable")

    handle_id = "exec-cleanup-retry"
    plugin = _EnqueueFailurePlugin()
    _project_gang_member(plugin, handle_id, {
        "job_id": "job-cleanup-retry",
        "node_uuid": "node-1",
        "container_id": "container-1",
        "actor_context": {"user_id": 99, "is_superuser": True},
        "started_at_ms": 1000,
        "last_known_state": "running",
    })
    add_active_exec(handle_id)

    from backend.event_handlers import _persist_secret_redactions
    _persist_secret_redactions(plugin, handle_id, ())
    stats = monitor_tick_handler(plugin, {})
    assert stats["terminated"] == 1

    assert handle_id in list_active_execs()


def test_required_output_failure_retains_workspace(in_memory_cache, monkeypatch):
    """必需产物采集失败时先结算再清理，失败未持久化前保留工作区。"""
    from unittest.mock import Mock
    from backend import event_handlers
    from backend.services import lifecycle, state_cache, guarded_artifact_delivery

    plugin, deps = Mock(), Mock()
    monkeypatch.setattr(event_handlers, "_build_lifecycle_deps", lambda *_: deps)
    monkeypatch.setattr(event_handlers, "_delete_secret_redactions", lambda *_: None)
    order = []
    def cleaned(*args):
        """断言清理必须发生在结算之后，并记录清理时的保留开关。"""
        assert order[-1] == ("finalize", True)
        order.append(("cleanup", args[1]))
        return True
    cleanup = Mock(side_effect=cleaned)
    monkeypatch.setattr(lifecycle, "do_cleanup", cleanup)
    handle = "dispatch-" + "e" * 64
    state_cache.save_exec_state(handle, {
        "job_id": "job-1", "node_uuid": "node1", "collect_artifacts": True,
        "actor_context": {}, "last_known_state": "completed",
    })
    def core_api(target, api, **kwargs):
        """按 Core 产物接口返回准备结果、结算标记与清理回执。"""
        assert target == "training-core" and kwargs["job_id"] == "job-1"
        assert kwargs["exec_handle_id"] == handle and kwargs["node_uuid"] == "node1"
        if api == "training.artifacts.prepare":
            return {"files": [{"index": 0}], "transfer_id": "transfer", "pending": False}
        assert api == "training.artifacts.cleanup_done" and "best" in kwargs["reason"]
        if kwargs.get("finalize_only"):
            order.append(("finalize", True))
            return {"finalized": len(order) > 1}
        order.append(("receipt", True))
        return {"cleaned": True}
    plugin.call_plugin_api.side_effect = core_api
    collector = Mock(return_value={"pending": False, "progress": True,
                                  "finish": {"failed_required": ["best"]}})
    monkeypatch.setattr(guarded_artifact_delivery, "collect_batch", collector)
    payload = {"exec_handle_id": handle, "retain_artifacts": True}
    assert event_handlers.cleanup_task_handler(plugin, payload)["cleaned"] is False
    cleanup.assert_not_called()  # 保留到 Core 持久化必需产物失败为止
    assert state_cache.load_exec_state(handle) is not None
    assert event_handlers.cleanup_task_handler(plugin, payload)["cleaned"] is True
    cleanup.assert_called_once_with(handle, False, deps)  # 结算完成后不再有正式回放工作区
    assert order == [("finalize", True), ("finalize", True), ("cleanup", False), ("receipt", True)]


def test_cleanup_task_handler_removes_container_workspace_and_state(in_memory_cache) -> None:
    """独立 cleanup Worker 必须执行容器、目录和缓存清理。"""
    from backend.event_handlers import cleanup_task_handler
    from backend.services import state_cache
    from backend.services.monitor import add_active_exec, list_active_execs

    handle_id = "exec-cleanup-task"
    state_cache.save_exec_state(handle_id, {
        "job_id": "11111111-1111-1111-1111-111111111111",
        "project_id": "22222222-2222-2222-2222-222222222222",
        "node_uuid": "node-1",
        "container_id": "container-1",
        "actor_context": {"user_id": 99, "is_superuser": True},
    })
    add_active_exec(handle_id)
    plugin = _StubPlugin()

    result = cleanup_task_handler(plugin, {
        "exec_handle_id": handle_id,
        "retain_artifacts": False,
    })

    assert result == {"cleaned": True, "exec_handle_id": handle_id}
    assert any(call[1:3] == ("container", "remove") for call in plugin.host_calls)
    assert state_cache.load_exec_state(handle_id) is None
    assert handle_id not in list_active_execs()


def test_monitor_tick_advances_read_offset_for_unflushed_buffer(in_memory_cache) -> None:
    """跨 tick 拉取必须跳过已进入内存缓冲但尚未落盘的日志字节。"""
    from backend.event_handlers import monitor_tick_handler
    from backend.services import state_cache
    from backend.services.monitor import add_active_exec

    class _PendingLogPlugin(_StubPlugin):
        """持续返回运行态并记录每次 Docker 日志读取偏移。"""

        def __init__(self) -> None:
            """继承记录字段并额外记录每次日志读取的请求载荷。"""
            super().__init__()
            self.log_reads: list[dict[str, object]] = []

        def host_dispatch_docker_action(
            self,
            actor: dict[str, object],
            node_uuid: str,
            resource: str,
            operation: str,
            payload: dict[str, object],
        ) -> dict[str, str]:
            """记录日志请求并返回可查询的节点操作编号。"""
            del actor, node_uuid
            if (resource, operation) == ("container", "inspect"):
                return {"request_id": "req-inspect"}
            if (resource, operation) == ("container", "logs"):
                self.log_reads.append(dict(payload))
                return {"request_id": f"req-logs-{len(self.log_reads)}"}
            raise AssertionError((resource, operation))

        def host_get_node_operation_result(
            self,
            actor: dict[str, object],
            request_id: str,
        ) -> dict[str, object]:
            """按请求编号返回运行态或本轮新增日志。"""
            del actor
            if request_id == "req-inspect":
                return {
                    "status": "completed",
                    "result": {
                        "ok": True,
                        "data": {"State": {"Status": "running", "ExitCode": 0}},
                    },
                }
            if request_id == "req-logs-1":
                return {
                    "status": "completed",
                    "result": {"ok": True, "data": {"stdout_base64": base64.b64encode(b"first\n").decode(), "stderr_base64": "", "stdout_has_more": False, "stderr_has_more": False}},
                }
            if request_id == "req-logs-2":
                return {
                    "status": "completed",
                    "result": {"ok": True, "data": {"stdout_base64": base64.b64encode(b"second\n").decode(), "stderr_base64": "", "stdout_has_more": False, "stderr_has_more": False}},
                }
            return {"status": "pending"}

    handle_id = "exec-pending-log"
    plugin = _PendingLogPlugin()
    _project_gang_member(plugin, handle_id, {
        "job_id": "job-pending-log",
        "node_uuid": "node-1",
        "container_id": "container-1",
        "actor_context": {"user_id": 99, "is_superuser": True},
        "started_at_ms": 1000,
        "last_known_state": "running",
    })
    add_active_exec(handle_id)
    from backend.event_handlers import _persist_secret_redactions
    _persist_secret_redactions(plugin, handle_id, ())

    monitor_tick_handler(plugin, {})
    monitor_tick_handler(plugin, {})

    assert [read["stdout_offset"] for read in plugin.log_reads] == [0, len(b"first\n")]
    assert [read["stderr_offset"] for read in plugin.log_reads] == [0, 0]

def test_formal_monitor_waits_for_exact_sealed_ack_without_legacy_log_reads(in_memory_cache):
    """单例执行只在可靠输出真正关闭并被 ACK 后才退出，不走旧的日志读取路径。"""
    from backend.event_handlers import monitor_tick_handler, _persist_secret_redactions
    from backend.services import state_cache
    from backend.services.monitor import add_active_exec

    handle = "dispatch-" + "c" * 64
    state = {"job_id": "job-formal-output", "project_id": "project-1", "handle_id": handle,
             "node_uuid": "node-1", "container_id": FORMAL_CONTAINER_ID,
             "actor_context": {"user_id": 99}, "started_at_ms": 1000, "last_known_state": "running"}

    class FormalPlugin(_StubPlugin):
        """记录封套 ACK 序号并驱动可靠输出关闭的正式桩插件。"""

        def __init__(self):
            """继承记录字段并初始化已确认序号与封口调用记录。"""
            super().__init__()
            self.ack = 0
            self.seals = []

        def call_plugin_api(self, target, api, *args, **kwargs):
            """返回单条活跃执行，并按当前 ACK 序号校验封口参数。"""
            if api == "training.runner.execution.list_active" and not kwargs.get("gang"):
                item = {"job_id": state["job_id"], "project_id": state["project_id"],
                        "exec_handle_id": handle, "resource_id": state["container_id"],
                        "node_uuid": state["node_uuid"], "runner_kind": "docker",
                        "runner_plugin_id": self.plugin_id, "started_at_ms": 1000,
                        "actor_context": state["actor_context"]}
                return {"items": [item], "total": 1, "next_page": None}
            if api == "training.logs.seal_output":
                assert target == "training-core" and args == (state["job_id"],)
                assert kwargs == {"exec_handle_id": handle, "node_uuid": "node-1",
                                  "final_sequence": 1, "capture_incomplete": False,
                                  "ack_sequence": self.ack}
                self.seals.append(dict(kwargs))
                return {"sealed": True, "final_sequence": 1, "capture_incomplete": False,
                        "ack_global_seq": self.ack, "terminal_ack_sequence": self.ack}
            return super().call_plugin_api(target, api, *args, **kwargs)

        def host_dispatch_docker_action(self, actor, node_uuid, resource, operation, payload):
            """断言只探查正式容器并返回固定请求编号。"""
            assert (resource, operation) == ("container", "inspect")
            assert node_uuid == "node-1" and payload["container_id"] == FORMAL_CONTAINER_ID
            return {"request_id": "inspect"}

        def host_get_node_operation_result(self, actor, request_id):
            """断言请求编号并返回已退出且非 OOM 的容器状态。"""
            assert request_id == "inspect"
            return {"status": "completed", "result": {"ok": True,
                    "data": {"State": {"Status": "exited", "ExitCode": 0, "OOMKilled": False}}}}

        def host_dispatch_node_action(self, actor, node_uuid, action, payload):
            """断言 follow 动作载荷，并返回带当前 ACK 序号的关闭回执。"""
            assert action == "plugin:training-runner-docker:follow" and node_uuid == "node-1"
            assert payload == {"request_id": handle, "job_id": state["job_id"],
                               "project_id": state["project_id"], "container_id": FORMAL_CONTAINER_ID}
            return {"capture_status": "closed", "receipt": {"capture_closed": True,
                    "ack_seq": self.ack, "final_seq": 1, "logs_incomplete": False,
                    "capture_incomplete": False}}

    plugin = FormalPlugin()
    state_cache.save_exec_state(handle, state)
    add_active_exec(handle)
    _persist_secret_redactions(plugin, handle, ())
    assert monitor_tick_handler(plugin, {})["terminated"] == 0
    assert handle in state_cache.list_active_execs() and not plugin.enqueued_tasks
    assert len(plugin.seals) == 1
    plugin.ack = 1
    assert monitor_tick_handler(plugin, {})["terminated"] == 1
    assert len(plugin.seals) == 2 and handle not in state_cache.list_active_execs()
    terminal = [data for name, data in plugin.published if name == "runner.exec.state_changed"]
    assert len(terminal) == 1 and terminal[0]["state"] == "completed" and terminal[0]["exit_code"] == 0
    assert not any(api == "training.logs.store_chunk" for _, api, _, _ in plugin.plugin_api_calls)
    assert plugin.enqueued_tasks[0]["payload"] == {"exec_handle_id": handle, "retain_artifacts": False}
