"""Venv Runner 事件处理器测试：派发、监控轮询、缓存恢复与日志落盘。"""
from __future__ import annotations


def test_collect_retries_failed_rpc_and_consumes_inline_receipt(in_memory_cache, monkeypatch):
    """采集 RPC 失败后重排队并消费内联回执，重试轮次与错误原因随行传递。"""
    from unittest.mock import Mock
    from backend import event_handlers
    from backend.services import lifecycle, state_cache
    from backend.services import guarded_artifact_collection

    plugin, deps = Mock(), Mock()
    monkeypatch.setattr(event_handlers, "_build_lifecycle_deps", lambda *_: deps)
    monkeypatch.setattr(event_handlers, "_delete_secret_redactions", lambda *_: None)
    monkeypatch.setattr(lifecycle, "do_cleanup", Mock(return_value=True))
    state_cache.save_exec_state("exec1", {
        "job_id": "job-1", "node_uuid": "node1", "collect_artifacts": True,
        "actor_context": {}, "last_known_state": "completed",
    })
    plan = {"files": [{"path": "best.pt"}], "transfer_id": "t", "working_dir": ""}
    plugin.call_plugin_api.side_effect = [plan, plan, {"finalized": True}, {}]
    collect = Mock(side_effect=[RuntimeError("guarded chunk unconfirmed"),
        {"pending":False,"progressed":True,"finish":{"finished":True}}])
    monkeypatch.setattr(guarded_artifact_collection,"collect_guarded_batch",collect)
    event_handlers.cleanup_task_handler(plugin, {"exec_handle_id": "exec1"})
    retry = plugin.host_enqueue_task.call_args.args[2]
    assert retry["collection_round"] == 1 and "RuntimeError" in retry["collection_error"]
    event_handlers.cleanup_task_handler(plugin, retry)
    deps.get_node_operation_result.assert_not_called()
    assert collect.call_count == 2
    assert plugin.call_plugin_api.call_args_list[2].args[1] == "training.artifacts.cleanup_done"
    assert plugin.call_plugin_api.call_args_list[2].kwargs["finalize_only"] is True
import base64
import hashlib
from dataclasses import asdict
import json
import shlex

from _venv_helpers import make_allocation, make_job_spec


def _dispatched_event_payload(*, runner_kind="venv", **overrides):
    """构造调度器派发事件载荷，可按需覆盖 Runner 类型等字段。"""
    job_spec = make_job_spec()
    alloc = make_allocation(job_id=job_spec.job_id)
    payload = {
        "job_id": job_spec.job_id,
        "runner_kind": runner_kind,
        "runner_plugin_id": "training-runner-venv",
        "job_spec": asdict(job_spec),
        "allocation": asdict(alloc),
        "actor_context": {"user_id": 99, "is_superuser": True},
    }
    payload.update(overrides)
    return payload


from src.tests.runner_secret_store import SecretStore


class _StubPlugin(SecretStore):
    """记录宿主调用、事件与存储写入的桩插件，未声明的能力按宿主未提供降级。"""
    plugin_id = "training-runner-venv"
    host_open_realtime_stream = None
    host_close_realtime_stream = None
    # 按进程加速器采样是可选能力：桩插件按"宿主未提供"模拟，覆盖降级路径。
    host_enable_per_process_gpu = None
    host_disable_per_process_gpu = None
    host_get_per_process_gpu_config = None

    def __init__(self):
        """初始化各类调用记录与预置密钥项。"""
        self.published = []
        self.realtime_events = []
        self.host_calls = []
        self.storage_writes = []
        self.plugin_api_calls = []
        self.secret_items = [{"name": "HF_TOKEN", "value": "hf_runtime_token"}]
        self.enqueued_tasks = []

    def host_enqueue_task(self, queue, task_type, payload, idempotency_key=None):
        """记录入队的后台任务并返回固定任务标识。"""
        item = {"queue": queue, "task_type": task_type, "payload": dict(payload), "idempotency_key": idempotency_key}
        self.enqueued_tasks.append(item)
        return {"task_id": "cleanup-task"}

    def publish_event(self, name, data):
        """记录发布的领域事件。"""
        self.published.append((name, dict(data)))

    def publish_event_strict(self, name, data):
        """严格模式发布复用同一记录逻辑。"""
        return self.publish_event(name, data)

    def host_push_realtime_event(self, stream_id, event_type, data, **kwargs):
        """记录 Runner 推送到宿主实时流的日志事件。"""
        self.realtime_events.append((stream_id, event_type, dict(data), dict(kwargs)))

    def host_execute_command_on_node(self, **kwargs):
        """按动作类型返回对应的请求标识。"""
        self.host_calls.append(dict(kwargs))
        shell = kwargs.get("shell", "")
        if "plugin:training-runner-venv:launch" in shell:
            return {"request_id": "req-launch"}
        if "plugin:training-runner-venv:signal" in shell:
            return {"request_id": "req-signal"}
        return {"request_id": "req-prep"}

    def host_get_node_operation_result(self, actor, request_id):
        """启动请求返回进程号，其余请求返回空结果。"""
        if request_id == "req-launch":
            return {"status": "completed", "result": {"pid": 123}}
        return {"status": "completed", "result": {}}

    def host_dispatch_node_action(self, actor_context, node_uuid, action, payload):
        """把动作派发包装成 tenon-node-action 命令走同一记录路径。"""
        body = json.dumps(
            {"action": action, "payload": payload},
            ensure_ascii=False,
            sort_keys=True,
        )
        return self.host_execute_command_on_node(
            node_uuid=node_uuid,
            shell=f"tenon-node-action {shlex.quote(body)}",
            base_path="/",
            timeout_seconds=30,
            capture_stdout=True,
            actor_context=actor_context,
            payload=payload,
        )

    def host_storage_presigned_get(self, key, *, expires_seconds, absolute=False):
        """返回绝对预签名地址，供节点直接下载。"""
        assert absolute is True
        return "https://s3.test/" + key

    def host_storage_write(self, key, data, **kwargs):
        """记录对象存储写入。"""
        self.storage_writes.append((key, bytes(data), dict(kwargs)))

    def call_plugin_api(self, target_plugin_id, api_name, *args, **kwargs):
        """按 API 名返回预置响应，未知调用直接断言失败。"""
        if (target_plugin_id, api_name) == ("training-core", "training.logs.resume_offsets"):
            return {"stdout": 0, "stderr": 0}
        self.plugin_api_calls.append((target_plugin_id, api_name, args, kwargs))
        if (target_plugin_id, api_name) == (
            "training-core", "training.runner.execution.list_active",
        ):
            return []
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
        """仅 tracking_uri 有值，其余返回默认值。"""
        if key == "tracking_uri":
            return "https://panel.example.test"
        return default


def test_required_output_failure_prevents_reclaim(in_memory_cache, monkeypatch):
    """必需产物采集失败时只做结算，不回收工作区。"""
    from unittest.mock import Mock
    from backend import event_handlers
    from backend.services import lifecycle, state_cache

    plugin, deps = Mock(), Mock()
    monkeypatch.setattr(event_handlers, "_build_lifecycle_deps", lambda *_: deps)
    monkeypatch.setattr(event_handlers, "_delete_secret_redactions", lambda *_: None)
    cleaned = Mock(return_value=True)
    monkeypatch.setattr(lifecycle, "do_cleanup", cleaned)
    state_cache.save_exec_state("exec1", {
        "job_id": "job-1", "node_uuid": "node1", "collect_artifacts": True,
        "actor_context": {}, "last_known_state": "completed",
    })
    def call(_target, api, **kwargs):
        """准备阶段返回待结算回执，结算阶段回报必需产物失败。"""
        if api == "training.artifacts.prepare":
            return {"finalizing_receipts":[{"index":0,"status":"missing"}],"transfer_id":"transfer","files":[{"path":"best"}]}
        return {"finished": True, "failed_required": ["best"], "failed_paths":["best"], "finalized": True}
    plugin.call_plugin_api.side_effect = call
    event_handlers.cleanup_task_handler(plugin, {
        "exec_handle_id": "exec1", "collection_request_id": "request", "collection_transfer_id": "transfer",
    })
    cleaned.assert_not_called()
    assert plugin.call_plugin_api.call_args.args[1] == "training.artifacts.cleanup_done"
    assert "best" in plugin.call_plugin_api.call_args.kwargs["reason"]
    assert plugin.call_plugin_api.call_args.kwargs["finalize_only"] is True


def test_collect_consumes_rpc_receipts_before_cleanup(in_memory_cache, monkeypatch):
    """采集分批消费回执，全部完成前不回收，完成后才带依赖清理。"""
    from unittest.mock import Mock
    from backend import event_handlers
    from backend.services import lifecycle, state_cache
    from backend.services import guarded_artifact_collection

    plugin = Mock()
    deps = Mock()
    monkeypatch.setattr(event_handlers, "_build_lifecycle_deps", lambda *_: deps)
    monkeypatch.setattr(event_handlers, "_delete_secret_redactions", lambda *_: None)
    cleaned = Mock(return_value=True)
    monkeypatch.setattr(lifecycle, "do_cleanup", cleaned)
    state_cache.save_exec_state("exec1", {
        "job_id": "job-1", "node_uuid": "node1", "collect_artifacts": True,
        "actor_context": {}, "last_known_state": "completed",
    })
    plugin.call_plugin_api.return_value = {
        "files": [{"path": "outputs/model/best.pt"}], "transfer_id": "transfer1", "working_dir": "", "finalized": True,
    }
    collect = Mock(side_effect=[{"pending":True,"progressed":True},{"pending":False,"progressed":True,"finish":{"finished":True}}])
    monkeypatch.setattr(guarded_artifact_collection,"collect_guarded_batch",collect)
    event_handlers.cleanup_task_handler(plugin, {"exec_handle_id": "exec1"})
    cleaned.assert_not_called()
    assert collect.call_args.args[-1]["files"] == [{"path":"outputs/model/best.pt"}]
    event_handlers.cleanup_task_handler(plugin, plugin.host_enqueue_task.call_args.args[2])
    assert collect.call_count == 2
    assert plugin.call_plugin_api.call_args_list[-2].args[1] == "training.artifacts.cleanup_done"
    assert plugin.call_plugin_api.call_args_list[-2].kwargs["finalize_only"] is True
    cleaned.assert_called_once_with("exec1", False, deps)


def test_dispatched_event_filtered_by_runner_kind(in_memory_cache):
    """Runner 类型不匹配时事件被忽略，不下发任何节点命令。"""
    from backend.event_handlers import handle_scheduler_job_dispatched
    plugin = _StubPlugin()
    handle_scheduler_job_dispatched(plugin, _dispatched_event_payload(runner_kind="docker"))
    assert plugin.host_calls == []


def test_dispatched_event_filtered_by_runner_plugin_id(in_memory_cache):
    """Runner 插件标识不匹配时事件被忽略。"""
    from backend.event_handlers import handle_scheduler_job_dispatched
    plugin = _StubPlugin()
    handle_scheduler_job_dispatched(plugin, _dispatched_event_payload(runner_plugin_id="other"))
    assert plugin.host_calls == []


def test_dispatched_event_prepare_and_launch(in_memory_cache):
    """派发事件依次触发准备与启动，并注册一次监控。"""
    from backend.event_handlers import configure_start_monitor, handle_scheduler_job_dispatched
    from backend.services import state_cache
    monitor_calls = []
    configure_start_monitor(lambda plugin, exec_handle, job_id, actor: monitor_calls.append(exec_handle.handle_id))
    plugin = _StubPlugin()
    handle_scheduler_job_dispatched(plugin, _dispatched_event_payload())
    assert any("plugin:training-runner-venv:prepare" in call["shell"] for call in plugin.host_calls)
    assert any("plugin:training-runner-venv:launch" in call["shell"] for call in plugin.host_calls)
    assert len(monitor_calls) == 1
    assert state_cache.load_exec_state(monitor_calls[0])["process_id"] == "pid:123"


def test_dispatched_event_injects_tracking_env_into_process(in_memory_cache):
    """追踪运行标识与运行时令牌注入启动环境，缓存中令牌脱敏。"""
    from backend.event_handlers import handle_scheduler_job_dispatched

    plugin = _StubPlugin()
    handle_scheduler_job_dispatched(plugin, _dispatched_event_payload())

    assert (
        "training-core",
        "training.tracking.start_run_for_job",
        ("job-abc-001",),
        {
            "runner_kind": "venv",
            "framework": "venv",
            "name": "venv:job-abc-001",
            "issue_token": True,
        },
    ) in plugin.plugin_api_calls
    launch_calls = [call for call in plugin.host_calls if "plugin:training-runner-venv:launch" in call["shell"]]
    assert launch_calls
    launch_payload = _node_action_payload(launch_calls[0]["shell"])
    launch_env = {item["key"]: item["value"] for item in launch_payload["env"]}
    assert launch_env["SM_JOB_ID"] == "job-abc-001"
    assert launch_env["SM_PROJECT_ID"] == "proj-xyz"
    assert launch_env["SM_TRACKING_URI"] == "https://panel.example.test"
    assert launch_env["SM_RUN_ID"] == "run-abc-001"
    assert launch_env["SM_ATTEMPT_ID"] == "attempt-abc-001"
    assert launch_env["SM_TRACKING_TOKEN"] == "smt_runtime_token"
    assert "SM_TRACKING_TOKEN" in launch_payload["isolation"]["env_allowlist"]

    from backend.services import state_cache
    from backend.services.monitor import list_active_execs

    active = list_active_execs()
    assert active
    cached = state_cache.load_exec_state(active[0])
    assert "smt_runtime_token" not in str(cached)
    assert "[REDACTED_SECRET]" in str(cached)


def test_requirements_presigner_materializes_inline_text():
    """内联 requirements 文本先落成对象再给出预签名地址。"""
    from backend.event_handlers import _build_requirements_presigner

    plugin = _StubPlugin()
    job = make_job_spec(env_preset_version_spec={
        "kind": "venv",
        "python_version": "3.11",
        "requirements_text": "# smoke",
    })

    url = _build_requirements_presigner(plugin)(job)

    assert url.startswith(
        "https://s3.test/training-runner-venv/requirements/proj-xyz/job-abc-001/"
    )
    assert plugin.storage_writes
    key, data, kwargs = plugin.storage_writes[0]
    assert key.endswith(".txt")
    assert data == b"# smoke"
    assert kwargs["content_type"] == "text/plain"


def test_dispatched_event_injects_job_secret_refs_into_process_env(in_memory_cache):
    """任务级 Secret 按引用注入启动环境，执行状态只留脱敏占位。"""
    from backend.event_handlers import handle_scheduler_job_dispatched

    plugin = _StubPlugin()
    payload = _dispatched_event_payload()
    payload["job_spec"]["secret_refs"] = ["HF_TOKEN"]

    handle_scheduler_job_dispatched(plugin, payload)

    assert (
        "training-core",
        "training.secrets.resolve_for_job",
        ("job-abc-001",),
        {},
    ) in plugin.plugin_api_calls
    from backend.services import state_cache
    from backend.services.monitor import list_active_execs

    launch_calls = [call for call in plugin.host_calls if "plugin:training-runner-venv:launch" in call["shell"]]
    assert launch_calls
    launch_payload = _node_action_payload(launch_calls[0]["shell"])
    launch_env = {item["key"]: item["value"] for item in launch_payload["env"]}
    assert launch_env["HF_TOKEN"] == "hf_runtime_token"

    active = list_active_execs()
    assert active
    state = state_cache.load_exec_state(active[0])
    env = {item["key"]: item["value"] for item in state["spec"]["env"]}
    assert env["HF_TOKEN"] == "[REDACTED_SECRET]"
    assert "hf_runtime_token" not in str(state)


def test_dispatched_event_injects_bound_secret_into_process_env(in_memory_cache):
    """Venv Runner 必须按 env_name 注入绑定 Secret 并在缓存中脱敏。"""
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

    handle_scheduler_job_dispatched(plugin, payload)

    launch_calls = [call for call in plugin.host_calls if "plugin:training-runner-venv:launch" in call["shell"]]
    assert launch_calls
    launch_payload = _node_action_payload(launch_calls[0]["shell"])
    launch_env = {item["key"]: item["value"] for item in launch_payload["env"]}
    assert launch_env["PASSWORD"] == "workspace_runtime_password"
    assert "workspace-secret-1" not in launch_env

    from backend.services import state_cache
    from backend.services.monitor import list_active_execs

    state = state_cache.load_exec_state(list_active_execs()[0])
    env = {item["key"]: item["value"] for item in state["spec"]["env"]}
    assert env["PASSWORD"] == "[REDACTED_SECRET]"


def test_secret_redactor_masks_runtime_values():
    """注册后的运行时密钥值在日志中被替换为固定掩码。"""
    from backend.event_handlers import (
        _drop_secret_redactions,
        _redact_for_handle,
        _register_secret_redactions,
    )

    _register_secret_redactions("exec-1", ("hf_runtime_token",))
    assert _redact_for_handle("exec-1", b"token=hf_runtime_token\n") == b"token=****************\n"
    _drop_secret_redactions("exec-1")


def _node_action_payload(shell: str) -> dict:
    """校验命令行形态并解出启动动作的 payload。"""
    parts = shlex.split(shell)
    assert parts[0] == "tenon-node-action"
    body = json.loads(parts[1])
    assert body["action"] == "plugin:training-runner-venv:launch"
    return body["payload"]


def test_cancel_sends_term(in_memory_cache):
    """取消请求下发 TERM 信号到已启动的进程。"""
    from backend.event_handlers import handle_scheduler_job_cancel_requested, handle_scheduler_job_dispatched
    plugin = _StubPlugin()
    handle_scheduler_job_dispatched(plugin, _dispatched_event_payload())
    plugin.host_calls.clear()
    handle_scheduler_job_cancel_requested(plugin, {"job_id": "job-abc-001", "runner_kind": "venv"})
    assert any("plugin:training-runner-venv:signal" in call["shell"] and "TERM" in call["shell"] for call in plugin.host_calls)


def test_cancel_ignores_other_runner_kind(in_memory_cache):
    """取消请求的 Runner 类型不匹配时不下发信号。"""
    from backend.event_handlers import handle_scheduler_job_cancel_requested
    plugin = _StubPlugin()
    handle_scheduler_job_cancel_requested(plugin, {"job_id": "job-abc-001", "runner_kind": "docker"})
    assert plugin.host_calls == []


def test_monitor_tick_polls_active_execs(in_memory_cache):
    """监控轮询逐个探测活动执行，探测载荷带请求标识与进程号。"""
    from backend.event_handlers import monitor_tick_handler, _persist_secret_redactions
    from backend.services import state_cache
    from backend.services.monitor import add_active_exec
    plugin = _StubPlugin()
    _persist_secret_redactions(plugin, 'e1', ())
    state_cache.save_exec_state("e1", {
        "handle_id": "e1",
        "node_uuid": "node-1",
        "process_id": "pid:1",
        "job_id": "job-1",
        "started_at_ms": 100,
        "last_known_state": "running",
        "actor_context": {"user_id": 1},
    })
    add_active_exec("e1")
    dispatched = []

    def dispatch_node_action(actor, node_uuid, action, payload):
        """记录探测派发并返回固定请求标识。"""
        dispatched.append((actor, node_uuid, action, payload))
        return {"request_id": "probe-request"}

    plugin.host_dispatch_node_action = dispatch_node_action
    plugin.host_get_node_operation_result = lambda _actor, _request_id: {
        "status": "completed",
        "result": {"status": "running", "pid": 1},
    }
    stats = monitor_tick_handler(plugin, {})
    assert stats["scanned"] == 1
    assert stats["polled"] == 1
    assert dispatched[0][2] == "plugin:training-runner-venv:probe"
    assert dispatched[0][3]["request_id"]
    assert dispatched[0][3]["job_id"] == "job-1"
    assert dispatched[0][3]["pid"] == 1


def test_terminal_cleanup_enqueue_recovers_without_republishing(in_memory_cache):
    """清理入队失败后下一轮重试成功，且不重复发布终态事件。"""
    from unittest.mock import Mock
    from backend import event_handlers
    from backend.services import state_cache

    plugin = _StubPlugin()
    plugin.host_enqueue_task = Mock(side_effect=[ConnectionError(), "task-id"])
    state_cache.save_exec_state("finished", {
        "handle_id": "finished", "last_known_state": "completed", "cleanup_enqueue_pending": True,
    })
    state_cache.add_active_exec("finished")
    assert event_handlers.monitor_tick_handler(plugin, {})["errors"] == 1
    assert "finished" in state_cache.list_active_execs()
    assert event_handlers.monitor_tick_handler(plugin, {})["errors"] == 0
    assert "finished" not in state_cache.list_active_execs()
    assert not plugin.published
    assert plugin.host_enqueue_task.call_count == 2


def test_monitor_tick_recovers_active_process_after_cache_loss(in_memory_cache):
    """Redis 全失后重建索引，脱敏材料缺失时保持安全等待，不探测或清理。"""
    from backend.event_handlers import monitor_tick_handler
    from backend.services import state_cache
    from backend.services.monitor import list_active_execs

    class _RecoveryPlugin(_StubPlugin):
        """返回单条待恢复活跃执行的桩插件。"""

        def call_plugin_api(self, target_plugin_id, api_name, *args, **kwargs):
            """活动执行清单返回一条待恢复记录，其余走基类。"""
            if (target_plugin_id, api_name) == (
                "training-core", "training.runner.execution.list_active",
            ):
                return {"items": [{
                    "job_id": "job-recovered",
                    "project_id": "project-recovered",
                    "exec_handle_id": "exec-recovered",
                    "resource_id": "pid:321",
                    "node_uuid": "node-recovered",
                    "runner_kind": "venv",
                    "runner_plugin_id": self.plugin_id,
                    "started_at_ms": 1234,
                    "actor_context": {"user_id": 7},
                }], "total": 1, "next_page": None}
            return super().call_plugin_api(target_plugin_id, api_name, *args, **kwargs)

        def host_dispatch_node_action(self, actor_context, node_uuid, action, payload):
            """断言恢复后的探测使用原执行的操作者身份。"""
            self.host_calls.append({
                "actor_context": actor_context,
                "node_uuid": node_uuid,
                "action": action,
                "payload": dict(payload),
            })
            assert actor_context == {"user_id": 7}
            assert node_uuid == "node-recovered"
            assert action == "plugin:training-runner-venv:probe"
            assert payload["pid"] == 321
            return {"request_id": "req-recovered-probe"}

        def host_get_node_operation_result(self, actor, request_id):
            """恢复探测返回仍在运行。"""
            assert actor == {"user_id": 7}
            assert request_id == "req-recovered-probe"
            return {"status": "completed", "result": {"status": "running", "pid": 321}}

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
        "process_id": "pid:321",
        "node_uuid": "node-recovered",
        "job_id": "job-recovered",
        "project_id": "project-recovered",
        "started_at_ms": 1234,
        "actor_context": {"user_id": 7},
        "last_known_state": "preparing",
        "exit_code": None,
        "recovered_without_log_context": True,
    }
    assert plugin.host_calls == [] and plugin.published == []
    assert plugin.enqueued_tasks == []


def test_active_recovery_paginates_beyond_500_and_rebuilds_partial_index(
    in_memory_cache,
):
    """活动执行超过单页上限时按页拉全，且不覆盖已存在的执行状态。"""
    from backend.event_handlers import _recover_active_execs
    from backend.services import state_cache

    class _PagedPlugin(_StubPlugin):
        """跨页返回 501 条活动执行的桩插件。"""

        def __init__(self):
            """继承记录字段并额外记录请求过的页码。"""
            super().__init__()
            self.pages = []

        def call_plugin_api(self, target_plugin_id, api_name, *args, **kwargs):
            """按页码返回 500 条加 1 条，共 501 条活动执行。"""
            assert (target_plugin_id, api_name) == (
                "training-core", "training.runner.execution.list_active",
            )
            page = kwargs["page"]
            self.pages.append(page)
            start = (page - 1) * 500
            count = 500 if page == 1 else 1
            return {
                "items": [{
                    "job_id": f"job-{index}",
                    "project_id": "project-recovered",
                    "exec_handle_id": f"exec-{index}",
                    "resource_id": f"pid:{index + 1}",
                    "node_uuid": "node-recovered",
                    "runner_kind": "venv",
                    "runner_plugin_id": self.plugin_id,
                    "started_at_ms": index,
                    "actor_context": {"user_id": 7},
                } for index in range(start, start + count)],
                "total": 501,
                "next_page": 2 if page == 1 else None,
            }

    state_cache.save_exec_state("exec-0", {"already": "present"})
    plugin = _PagedPlugin()
    recovered, handles = _recover_active_execs(plugin, state_cache, runner_kind="venv")
    assert recovered == 501
    assert len(handles) == 501
    assert plugin.pages == [1, 2]
    assert len(state_cache.list_active_execs()) == 501
    assert state_cache.load_exec_state("exec-0") == {"already": "present"}


def test_active_recovery_rejects_non_terminating_pagination(in_memory_cache):
    """分页永不终止时放弃恢复，退回缓存中的活动执行索引。"""
    from backend.event_handlers import _recover_active_execs
    from backend.services import state_cache

    class _NonTerminatingPlugin(_StubPlugin):
        """始终给出下一页指针的桩插件，用于触发分页熔断。"""

        def __init__(self):
            """继承记录字段并额外记录请求过的页码。"""
            super().__init__()
            self.pages = []

        def call_plugin_api(self, *_args, **kwargs):
            """每页都返回空的下一页指针，构造无限分页。"""
            page = kwargs["page"]
            self.pages.append(page)
            return {"items": [], "total": 0, "next_page": page + 1}

    state_cache.add_active_exec("cached-handle")
    plugin = _NonTerminatingPlugin()

    assert _recover_active_execs(plugin, state_cache, runner_kind="venv") == (
        0, ["cached-handle"],
    )
    assert plugin.pages == [1]
    assert state_cache.list_active_execs() == ["cached-handle"]


def _assert_invalid_pagination_falls_back_to_cache(responses, *, expected_pages):
    """按预置响应驱动恢复流程，断言分页被拒且退回缓存索引。"""
    from backend.event_handlers import _recover_active_execs
    from backend.services import state_cache

    class _InvalidPaginationPlugin(_StubPlugin):
        """按序返回预置非法分页响应的桩插件。"""

        def __init__(self):
            """继承记录字段并额外记录请求过的页码。"""
            super().__init__()
            self.pages = []

        def call_plugin_api(self, *_args, **kwargs):
            """按页序返回预置响应并记录请求过的页码。"""
            self.pages.append(kwargs["page"])
            return responses[len(self.pages) - 1]

    state_cache.add_active_exec("cached-handle")
    plugin = _InvalidPaginationPlugin()
    assert _recover_active_execs(plugin, state_cache, runner_kind="venv") == (
        0, ["cached-handle"],
    )
    assert plugin.pages == expected_pages
    assert state_cache.list_active_execs() == ["cached-handle"]


def test_active_recovery_rejects_total_beyond_fixed_page_budget(in_memory_cache):
    """总数超过固定页数预算时直接拒绝，不做无界拉取。"""
    from backend.event_handlers import ACTIVE_RECOVERY_MAX_PAGES, ACTIVE_RECOVERY_PAGE_SIZE

    total = ACTIVE_RECOVERY_MAX_PAGES * ACTIVE_RECOVERY_PAGE_SIZE + 1
    _assert_invalid_pagination_falls_back_to_cache(
        [{"items": [], "total": total, "next_page": 2}], expected_pages=[1],
    )


def test_active_recovery_rejects_total_change_across_pages(in_memory_cache):
    """跨页总数发生变化视为分页不可信，拒绝恢复。"""
    _assert_invalid_pagination_falls_back_to_cache([
        {"items": [], "total": 501, "next_page": 2},
        {"items": [], "total": 502, "next_page": None},
    ], expected_pages=[1, 2])


def test_active_recovery_rejects_early_pagination_termination(in_memory_cache):
    """总数远超单页却提前终止分页时拒绝恢复。"""
    _assert_invalid_pagination_falls_back_to_cache(
        [{"items": [], "total": 501, "next_page": None}], expected_pages=[1],
    )


def test_active_recovery_rejects_next_page_after_terminal_page(in_memory_cache):
    """总数恰好填满一页却仍给出下一页指针时拒绝恢复。"""
    _assert_invalid_pagination_falls_back_to_cache(
        [{"items": [], "total": 500, "next_page": 2}], expected_pages=[1],
    )


def test_monitor_tick_uses_persistent_handles_on_every_tick(in_memory_cache):
    """每轮监控都读取持久化句柄，不做进程内缓存复用。"""
    from backend.event_handlers import monitor_tick_handler
    from backend.services import state_cache

    class _HealthyPlugin(_StubPlugin):
        """统计活动执行清单调用次数的桩插件。"""

        calls = 0

        def call_plugin_api(self, *args, **kwargs):
            """计数调用并返回空的活动执行清单。"""
            self.calls += 1
            return {"items": [], "total": 0, "next_page": None}

    plugin = _HealthyPlugin()
    assert monitor_tick_handler(plugin, {})["recovered"] == 0
    assert plugin.calls == 1
    assert monitor_tick_handler(plugin, {})["recovered"] == 0
    assert plugin.calls == 2


def test_active_recovery_write_failure_retries_without_complete_marker(
    in_memory_cache, monkeypatch,
):
    """恢复写入中途失败时不留完成标记，下一轮可完整重做。"""
    from backend.event_handlers import _recover_active_execs
    from backend.services import state_cache

    class _PluginWithTwo(_StubPlugin):
        """返回两条活动执行的桩插件。"""

        def call_plugin_api(self, *_args, **_kwargs):
            """返回两条活动执行用于部分写入失败场景。"""
            return {
                "items": [{
                    "job_id": f"job-{index}", "project_id": "project-1",
                    "exec_handle_id": f"exec-{index}",
                    "resource_id": f"pid:{index + 1}", "node_uuid": "node-1",
                    "runner_kind": "venv", "runner_plugin_id": self.plugin_id,
                    "started_at_ms": index + 1, "actor_context": {"user_id": 7},
                } for index in range(2)],
                "total": 2, "next_page": None,
            }

    original = state_cache.save_exec_state
    calls = 0

    def _fail_second(handle_id, value):
        """第二次写入时模拟 Redis 中断。"""
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("redis interrupted")
        return original(handle_id, value)

    monkeypatch.setattr(state_cache, "save_exec_state", _fail_second)
    plugin = _PluginWithTwo()
    assert _recover_active_execs(plugin, state_cache, runner_kind="venv") == (0, [])

    monkeypatch.setattr(state_cache, "save_exec_state", original)
    assert _recover_active_execs(plugin, state_cache, runner_kind="venv") == (
        2, ["exec-0", "exec-1"],
    )
    assert state_cache.list_active_execs() == ["exec-0", "exec-1"]


def test_flush_log_uses_training_core_storage_api_before_event():
    """日志先经 Core 存储 API 落盘，再推实时流并发领域事件。"""
    from backend.event_handlers import _flush_log_to_s3

    plugin = _StubPlugin()
    payload = b'{"e": "step", "i": 4, "metrics": {"loss": 0.5, "accuracy": 0.625}}\n{"e":"done","n":1}\n'
    key = _flush_log_to_s3(plugin, "job-1", "stdout", 0, payload, exec_handle_id="execution-1")

    assert key == f"jobs/job-1/executions/execution-1/logs/stdout/{hashlib.sha256(payload).hexdigest()}/00000000000000000000.bin"
    assert plugin.storage_writes == []
    target, api_name, args, kwargs = plugin.plugin_api_calls[-1]
    assert (target, api_name, args) == (
        "training-core", "training.logs.store_chunk", ("job-1",),
    )
    assert kwargs["stream"] == "stdout"
    assert kwargs["offset"] == 0
    assert base64.b64decode(kwargs["data_base64"], validate=True) == payload
    assert plugin.realtime_events == [(
        "jobs/job-1/stdout",
        "log",
        {"text": payload.decode("utf-8"), "offset": 0},
        {"seq": 0},
    )]
    assert plugin.published[0][0] == "runner.exec.log_chunk"
    event = plugin.published[0][1]
    assert event["lines_count"] == 2
    assert event["metrics"] == [
        {"step": 4, "name": "loss", "value": 0.5},
        {"step": 4, "name": "accuracy", "value": 0.625},
    ]
def test_monitor_state_events_declare_venv_identity():
    """状态事件带 venv 身份与节点归属，终态附上完成时间。"""
    from types import SimpleNamespace
    from backend.services.monitor import _emit_state_changed

    published = []
    context = SimpleNamespace(handle_id='exec-1', job_id='job-1', node_uuid='node-a',
        started_at_ms=100_000, terminal_finished_at=101.5)
    dependencies = SimpleNamespace(save_state=lambda *_: None,
        publish_event=lambda name, payload: published.append((name, payload)))
    _emit_state_changed(context, dependencies, 'running', None)
    _emit_state_changed(context, dependencies, 'completed', 0)
    assert [event[1]['state'] for event in published] == ['running', 'completed']
    assert all(event[0] == 'runner.exec.state_changed' and event[1]['runner_kind'] == 'venv'
        for event in published)
    assert published[-1][1]['finished_at'] == 101.5
    # CPU 任务零 GPU 分配时，终态节点归属依赖事件里的 node_uuid 回填。
    assert all(event[1]['node_uuid'] == 'node-a' for event in published)
