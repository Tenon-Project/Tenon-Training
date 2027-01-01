"""v3 派发链路的幂等、身份校验、失败补偿与不确定性判定测试。"""
from __future__ import annotations

from copy import deepcopy
from dataclasses import fields
import json
from threading import Barrier, Event, Thread

import pytest

from src.plugin_sdk.workload import RunnerDispatchReceipt


DISPATCH_ID = "b" * 64
PLUGIN_ID = "training-runner-venv"
RUNNER_KIND = "venv"


from src.tests.runner_secret_store import SecretStore


class _Plugin(SecretStore):
    """只支持执行注册的最小插件桩。"""

    plugin_id = PLUGIN_ID

    def call_plugin_api(self, _plugin_id, callable_name, *_args, **kwargs):
        """仅支持执行注册，其余 API 视为未预期调用。"""
        if callable_name == "training.runner.execution.register":
            return {"runner_resource_id": kwargs["resource_id"]}
        raise AssertionError(f"unexpected plugin API: {callable_name}")


class _DefaultExecutorPlugin(_Plugin):
    """默认执行器路径的插件桩，可按失败模式注入各类故障。"""

    def __init__(
        self,
        *,
        fail_mode: str = "",
        process_identity: object = 123,
    ) -> None:
        """按失败模式初始化桩插件，并准备调用记录容器。"""
        self.fail_mode = fail_mode
        self.dispatch_handle = f"dispatch-{DISPATCH_ID}"
        self.process_identity = process_identity
        self.dispatch_calls: list[str] = []
        self.output_open_calls: list[dict[str,object]] = []
        self.artifact_input_calls: list[dict[str, object]] = []
        self._request_actions: dict[str, str] = {}
        self._request_payloads = {}
        self.published: list[tuple[str, dict[str, object]]] = []
        self.host_open_realtime_stream = None
        self.host_close_realtime_stream = None
        # 采样是可选能力：桩插件按"宿主未提供"模拟。
        self.host_enable_per_process_gpu = None
        self.host_disable_per_process_gpu = None
        self.host_get_per_process_gpu_config = None

    def call_plugin_api(self, _plugin_id, callable_name, *_args, **_kwargs):
        """按 API 名返回预置响应，并按失败模式注入注册异常。"""
        if callable_name == "training.job.get":
            assert _kwargs["actor_context"] == {"user_id": 0, "service_caller_plugin_id": "training-runner-venv"}
            return {"id": _kwargs["job_id"], "cancel_requested": False, "runner_exec_handle": self.dispatch_handle, "assigned_node_uuids": ["node-1"]}
        if callable_name == "training.logs.open_reliable_output":
            self.output_open_calls.append(dict(_kwargs))
            return {"opened":True,"job_id":_args[0],"exec_handle_id":_kwargs["exec_handle_id"],
                    "node_uuid":_kwargs["node_uuid"],"cursor_id":"cursor-1","next_sequence":0}
        if callable_name == "training.secrets.resolve_for_job":
            return {
                "items": [
                    {"env_name": "HF_TOKEN", "value": "plaintext-secret"}
                ]
            }
        if callable_name == "training.artifacts.inputs":
            self.artifact_input_calls.append(dict(_kwargs))
            return {
                "files": [],
                "code_repo_ref": {
                    "snapshot_id": "snapshot-1",
                    "object_key": "code-snapshots/snapshot-1.tar.gz",
                    "content_hash": "a" * 64,
                    "archive_format": "tar.gz",
                    "presigned_url": "http://storage.local/code-snapshots/snapshot-1.tar.gz",
                },
            }
        if callable_name == "training.tracking.start_run_for_job":
            assert _kwargs["runner_exec_handle"] == self.dispatch_handle
            assert _kwargs["node_uuid"] == "node-1"
            assert _kwargs["project_id"] == "project-1"
            assert type(_kwargs["attempt_generation"]) is int and _kwargs["attempt_generation"] > 0
            return {
                "id": "run-1",
                "attempt": {"id": "attempt-1"},
                "tracking_token": {"token": "tracking-secret"},
            }
        if callable_name == "training.runner.execution.register":
            assert _kwargs["project_id"] == "project-1"
            assert type(_kwargs["attempt_generation"]) is int and _kwargs["attempt_generation"] > 0
            if self.fail_mode in {"registration_failure", "registration_response_lost"}:
                raise RuntimeError("training-core unavailable")
            return {"runner_resource_id": _kwargs["resource_id"]}
        if callable_name == "training.runner.execution.get":
            if self.fail_mode == "registration_failure":
                return None
            if self.fail_mode == "registration_response_lost":
                return {
                    "job_id": "job-1", "exec_handle_id": f"dispatch-{DISPATCH_ID}",
                    "resource_id": "pid:123", "node_uuid": "node-1",
                    "runner_kind": RUNNER_KIND, "runner_plugin_id": PLUGIN_ID,
                }
        raise AssertionError(f"unexpected plugin API: {callable_name}")

    def get_setting(self, _key, default=""):
        """所有设置项都返回默认值。"""
        return default

    def host_dispatch_node_action(
        self,
        _actor,
        _node_uuid,
        action,
        _payload,
    ):
        """记录动作派发并分配递增的请求标识，可按模式拒绝启动。"""
        self.dispatch_calls.append(action)
        if action.endswith(":launch"):
            assert _payload.get("reliable_output") is True and self.output_open_calls
        if (
            self.fail_mode == "launch_dispatch_rejected"
            and action.endswith(":launch")
        ):
            raise RuntimeError("launch Port rejected")
        request_id = f"request-{len(self.dispatch_calls)}"
        self._request_actions[request_id] = action
        self._request_payloads[request_id] = dict(_payload)
        return {"request_id": request_id}

    def host_get_node_operation_result(self, _actor, request_id):
        """按动作与失败模式返回节点操作结果。"""
        action = self._request_actions[request_id]
        if (
            self.fail_mode == "launch_result_failure_after_accept"
            and action.endswith(":launch")
        ):
            raise RuntimeError("launch result unavailable")
        if (
            self.fail_mode == "launch_negative_ack"
            and action.endswith(":launch")
        ):
            return {
                "status": "completed",
                "result": {"ok": False, "message": "launch rejected"},
            }
        if (
            self.fail_mode == "launch_failed_status"
            and action.endswith(":launch")
        ):
            return {"status": "failed", "error": "launch rejected"}
        if self.fail_mode == "quota_prepare" and action.endswith(":prepare") or self.fail_mode == "quota_launch" and action.endswith(":launch"):
            return {"status": "failed", "error": "节点缺少 CAP_SYS_ADMIN，无法挂载磁盘配额卷"}
        if self.fail_mode == "quota_conflict" and action.endswith(":launch"):
            return {"status": "failed", "error": "配额卷不支持自动缩容，请保留原配额"}
        if self.fail_mode == "missing_entry" and action.endswith(":launch"):
            return {"status": "failed", "error": "FileNotFoundError: workspace/nonexistent/entry.py"}
        if self.fail_mode == "isolation_account" and action.endswith(":launch"):
            return {"status": "failed", "error": "节点无权创建 Venv 隔离账户"}
        if action.endswith(":launch"):
            result = (
                {}
                if self.fail_mode == "missing_process_identity"
                else {"process_id": self.process_identity}
            )
        elif action.endswith(":cleanup"):
            result = {"ok": True, "cleaned": True, **{k:v for k,v in self._request_payloads[request_id].items() if k in {"job_id", "attempt_id", "attempt_generation"}}}
        else:
            result = {"ok": True}
        return {"status": "completed", "result": result}

    def host_execute_command_on_node(self, **_kwargs):
        """v3 派发禁止走旧命令通道，命中即断言失败。"""
        raise AssertionError("V3 dispatch 应使用 host_dispatch_node_action")

    def publish_event(self, event_name, payload):
        """记录领域事件，启动前失败模式下抛异常。"""
        if self.fail_mode == "prestart_event_failure":
            raise RuntimeError("event port unavailable")
        self.published.append((event_name, dict(payload)))

    def publish_event_strict(self, event_name, payload):
        """严格模式发布复用同一记录逻辑。"""
        self.publish_event(event_name, payload)


def _payload() -> dict[str, object]:
    """构造一份字段完整的 v3 派发信封。"""
    return {
        "dispatch_id": DISPATCH_ID,
        "queue_entry_id": "entry-1",
        "queue_entry_version": 7,
        "job_id": "job-1",
        "runner_kind": RUNNER_KIND,
        "runner_plugin_id": PLUGIN_ID,
        "job_spec": {
            "job_id": "job-1",
            "project_id": "project-1",
            "env_preset_version_spec": {
                "kind": RUNNER_KIND,
                "python_version": "3.12",
            },
            "entrypoint": "python",
            "args": ["-m", "train"],
            "env_vars": [["EPOCHS", "10"]],
            "working_dir": "/workspace",
            "timeout_seconds": 3600,
            "repro_bundle": {"seed": 7},
            "dataset_version_refs": [{"dataset_id": "dataset-1", "version": 3}],
            "secret_refs": ["secret-ref-1"],
            "secret_bindings": [
                {"env_name": "HF_TOKEN", "secret_ref": "secret-ref-1"},
            ],
            "code_repo_ref": {"snapshot_id": "snapshot-1"},
            "service_endpoints": [
                {
                    "name": "tensorboard",
                    "protocol": "http",
                    "container_port": 6006,
                    "base_path": "/tensorboard/",
                },
            ],
            "submitted_by_user_id": 1,
        },
        "allocation": {
            "job_id": "job-1",
            "assignments": [
                {
                    "node_uuid": "node-1",
                    "gpu_indices": [0],
                    "rendezvous": None,
                },
            ],
        },
        "actor_context": {
            "user_id": 42,
            "is_superuser": False,
            "service_caller_plugin_id": "training-core",
        },
    }


def _default_executor_payload() -> dict[str, object]:
    """在基础信封上改用相对工作目录，适配默认执行器路径。"""
    payload = _payload()
    payload["job_spec"]["working_dir"] = "workspace"
    return payload


def _receipt(*, dispatch_id: str = DISPATCH_ID) -> RunnerDispatchReceipt:
    """构造一份与默认派发信封对应的回执。"""
    return RunnerDispatchReceipt(
        dispatch_id=dispatch_id,
        job_id="job-1",
        runner_kind=RUNNER_KIND,
        runner_plugin_id=PLUGIN_ID,
        exec_handle_id=f"dispatch-{dispatch_id}",
        node_uuid="node-1",
        resource_id="pid:123",
    )


def test_v3_dispatch_claims_once_and_replays_same_exact_receipt(in_memory_cache) -> None:
    """同一派发标识只执行一次执行器，重放返回逐字段相同的回执。"""
    from backend.services.dispatch_v3 import (
        configure_dispatch_executor,
        dispatch_runner_envelope_v3,
    )

    calls: list[object] = []

    def executor(**kwargs):
        """记录执行器调用并返回固定回执。"""
        calls.append(kwargs)
        return _receipt()

    configure_dispatch_executor(executor)
    first = dispatch_runner_envelope_v3(_Plugin(), _payload())
    second = dispatch_runner_envelope_v3(_Plugin(), deepcopy(_payload()))

    assert type(first) is RunnerDispatchReceipt
    assert second == first
    assert len(calls) == 1
    assert first.to_payload() == {
        "dispatch_id": DISPATCH_ID,
        "job_id": "job-1",
        "runner_kind": RUNNER_KIND,
        "runner_plugin_id": PLUGIN_ID,
        "exec_handle_id": f"dispatch-{DISPATCH_ID}",
        "node_uuid": "node-1",
        "resource_id": "pid:123",
    }
    assert "plaintext-secret" not in repr(in_memory_cache.store)


@pytest.mark.parametrize(
    ("caller_plugin_id", "actor_user_id"),
    (
        ("malicious-plugin", 42),
        ("training-scheduler", 7),
    ),
)
def test_v3_hook_rejects_forged_invocation_identity_before_claim(
    in_memory_cache,
    caller_plugin_id,
    actor_user_id,
) -> None:
    """伪造的调用方插件或用户身份在认领派发前就被拒绝，缓存不留痕。"""
    from src.apps.plugin.core.invocation import (
        InvocationContextManager,
        create_invocation_context,
    )
    from backend.hooks import dispatch_runner_v3
    from src.plugin_sdk.runtime import bind_plugin

    plugin = _DefaultExecutorPlugin()
    invocation = create_invocation_context(
        caller_plugin_id=caller_plugin_id,
        target_plugin_id=PLUGIN_ID,
        capability="plugin.api",
        callable_name="training.runner.dispatch.v3",
        actor_user_id=actor_user_id,
    )
    with InvocationContextManager(invocation), bind_plugin(plugin):
        with pytest.raises(ValueError, match="caller|user|Scheduler|调用|身份"):
            dispatch_runner_v3(_payload())

    assert in_memory_cache.store == {}
    assert plugin.dispatch_calls == []


def test_v3_hook_default_executor_happy_path_replays_without_second_process(
    in_memory_cache,
) -> None:
    """默认执行器成功路径下重放只返回回执，不重复派发节点动作。"""
    from backend.hooks import dispatch_runner_v3
    from src.plugin_sdk.runtime import bind_plugin

    plugin = _DefaultExecutorPlugin()
    with bind_plugin(plugin):
        first = dispatch_runner_v3(_default_executor_payload())
        second = dispatch_runner_v3(deepcopy(_default_executor_payload()))

    assert second == first == _receipt().to_payload()
    assert plugin.dispatch_calls == [
        "plugin:training-runner-venv:prepare",
        "plugin:training-runner-venv:launch",
    ]


@pytest.mark.parametrize("field", [None, "attempt_id", "attempt_generation", "project_id", "request_digest", "process_id"])
def test_reconcile_verifies_preparing_process_without_relaunch(in_memory_cache, field):
    from backend.hooks import dispatch_runner_v3, reconcile_runner_v3
    from backend.services import state_cache
    from src.plugin_sdk.runtime import bind_plugin
    from src.plugin_sdk.runner_dispatch import RunnerDispatchUncertainError

    plugin = _DefaultExecutorPlugin()
    with bind_plugin(plugin):
        first = dispatch_runner_v3(_default_executor_payload())
        actions = list(plugin.dispatch_calls)
        handle = first["exec_handle_id"]
        if field:
            cached = state_cache.load_exec_state(handle)
            cached[field] = 8 if field == "attempt_generation" else "mismatch"
            state_cache.save_exec_state(handle, cached)
            with pytest.raises(RunnerDispatchUncertainError):
                reconcile_runner_v3(_default_executor_payload())
        else:
            assert reconcile_runner_v3(_default_executor_payload()) == first
        assert actions == plugin.dispatch_calls


def test_old_node_rejects_matching_outputs_before_venv_prepare(in_memory_cache):
    """旧节点不支持展开规则时，在准备venv之前就拒绝并提示升级。"""
    from backend.hooks import dispatch_runner_v3
    from backend.services.dispatch_v3 import RunnerLaunchArgumentError
    from src.plugin_sdk.runtime import bind_plugin

    plugin=_DefaultExecutorPlugin()
    payload=_default_executor_payload();payload["job_spec"]["repro_bundle"]["artifact_outputs"]=[
        {"name":"weights","path":".","type":"model","required":True,"mode":"files","pattern_kind":"glob","pattern":"run_*.pt"}]
    with bind_plugin(plugin),pytest.raises(RunnerLaunchArgumentError,match="升级节点"):
        dispatch_runner_v3(payload)
    assert plugin.dispatch_calls==["plugin:training-runner-venv:collect_manifest"]
    assert plugin.output_open_calls==[]


@pytest.mark.parametrize("bad_proof", [False, True])
def test_cancel_after_prepare_dispatch_never_launches_and_requires_exact_cleanup(in_memory_cache, bad_proof):
    """准备后收到取消绝不启动，清理证明世代不符时不发布确认回执。"""
    from backend.hooks import dispatch_runner_v3
    from src.plugin_sdk.runner_dispatch import RunnerDispatchUncertainError
    from src.plugin_sdk.runtime import bind_plugin

    class CancelAfterPrepare(_DefaultExecutorPlugin):
        """准备后收到取消请求的插件桩。"""

        def call_plugin_api(self, plugin_id, callable_name, *_args, **kwargs):
            """首次派发后把任务标记为已请求取消。"""
            if callable_name == "training.job.get" and self.dispatch_calls:
                return {"id": "job-1", "cancel_requested": True,
                        "cancel_attempt_id": f"dispatch-{DISPATCH_ID}",
                        "cancel_attempt_generation": 7, "cancel_node_uuid": "node-1"}
            return super().call_plugin_api(plugin_id, callable_name, *_args, **kwargs)

        def host_get_node_operation_result(self, actor, request_id):
            """为取消准备与清理返回带证明的结果，可注入错误世代。"""
            action = self._request_actions[request_id]
            if action.endswith(":cancel_prepare") or action.endswith(":cleanup"):
                payload = self._request_payloads[request_id]
                proof = {k: payload[k] for k in ("job_id", "attempt_id", "attempt_generation")}
                if action.endswith(":cancel_prepare"):
                    proof["stopped"] = True
                else:
                    proof["cleaned"] = True
                    if bad_proof:
                        proof["attempt_generation"] = 6
                return {"status": "completed", "result": {
                    "ok": True, "plugin_id": PLUGIN_ID, "action": action,
                    "request_id": request_id, "result": {"ok": True, **proof}}}
            return super().host_get_node_operation_result(actor, request_id)

    plugin = CancelAfterPrepare()
    with bind_plugin(plugin), pytest.raises(RunnerDispatchUncertainError):
        dispatch_runner_v3(_default_executor_payload())
    assert plugin.dispatch_calls == [
        "plugin:training-runner-venv:prepare",
        "plugin:training-runner-venv:cancel_prepare",
        "plugin:training-runner-venv:cleanup",
    ]
    receipts = [body for name, body in plugin.published
                if name == "runner.exec.state_changed" and body.get("cancel_cleanup_ack")]
    if bad_proof:
        assert receipts == []
    else:
        assert len(receipts) == 1
        assert receipts[0]["queue_entry_version"] == 7
        assert receipts[0]["handle_id"] == f"dispatch-{DISPATCH_ID}"
        assert receipts[0]["node_uuid"] == "node-1"


def test_dispatch_fetches_code_delivery_without_artifact_declarations(
    in_memory_cache,
) -> None:
    """只绑定代码镜像、未声明任何制品时，仍必须取回代码归档。

    否则节点工作区里没有源码，而 launch 已按 ``workspace/train.py`` 解析出
    可执行路径，任务会以 FileNotFoundError 失败。
    """
    from backend.hooks import dispatch_runner_v3
    from src.plugin_sdk.runtime import bind_plugin

    payload = _default_executor_payload()
    assert payload["job_spec"]["code_repo_ref"] == {"snapshot_id": "snapshot-1"}
    assert "artifact_inputs" not in payload["job_spec"]["repro_bundle"]
    assert "artifact_outputs" not in payload["job_spec"]["repro_bundle"]

    plugin = _DefaultExecutorPlugin()
    with bind_plugin(plugin):
        dispatch_runner_v3(payload)

    assert len(plugin.artifact_input_calls) == 1
    assert plugin.artifact_input_calls[0]["job_id"] == "job-1"
    assert plugin.artifact_input_calls[0]["node_uuid"] == "node-1"


def test_dispatch_skips_code_delivery_for_jobs_without_snapshot(in_memory_cache) -> None:
    """未绑定代码镜像且无制品声明的任务不产生多余的宿主调用。"""
    from backend.hooks import dispatch_runner_v3
    from src.plugin_sdk.runtime import bind_plugin

    payload = _default_executor_payload()
    payload["job_spec"]["code_repo_ref"] = {}

    plugin = _DefaultExecutorPlugin()
    with bind_plugin(plugin):
        dispatch_runner_v3(payload)

    assert plugin.artifact_input_calls == []


def test_registration_failure_cleans_process_and_releases_dispatch_claim(
    in_memory_cache,
) -> None:
    """执行注册失败触发补偿清理，派发认领与执行状态一并释放。"""
    from backend.hooks import dispatch_runner_v3
    from backend.services import state_cache
    from backend.services.dispatch_v3 import RunnerDispatchCompensatedError
    from src.plugin_sdk.runtime import bind_plugin

    plugin = _DefaultExecutorPlugin(fail_mode="registration_failure")
    with bind_plugin(plugin), pytest.raises(RunnerDispatchCompensatedError, match="补偿清理"):
        dispatch_runner_v3(_default_executor_payload())

    assert plugin.dispatch_calls == [
        "plugin:training-runner-venv:prepare",
        "plugin:training-runner-venv:launch",
        "plugin:training-runner-venv:cleanup",
    ]
    assert state_cache.load_exec_state(f"dispatch-{DISPATCH_ID}") is None
    assert state_cache.load_dispatch_state(DISPATCH_ID) is None
    assert state_cache.list_active_execs() == []


def test_registration_response_loss_keeps_committed_process(in_memory_cache) -> None:
    """注册响应丢失但进程已提交时保留执行状态，不重复启动。"""
    from backend.hooks import dispatch_runner_v3
    from backend.services import state_cache
    from src.plugin_sdk.runtime import bind_plugin

    plugin = _DefaultExecutorPlugin(fail_mode="registration_response_lost")
    with bind_plugin(plugin):
        result = dispatch_runner_v3(_default_executor_payload())

    assert result == _receipt().to_payload()
    assert plugin.dispatch_calls == [
        "plugin:training-runner-venv:prepare",
        "plugin:training-runner-venv:launch",
    ]
    assert state_cache.load_exec_state(f"dispatch-{DISPATCH_ID}") is not None


def test_v3_hook_default_executor_unknown_process_is_sticky_uncertain_and_keeps_redactions(
    in_memory_cache,
) -> None:
    """进程身份未知时判定为粘性不确定，脱敏材料保留以便后续清理。"""
    from backend import event_handlers
    from backend.hooks import dispatch_runner_v3
    from backend.services.dispatch_v3 import RunnerDispatchUncertainError
    from src.plugin_sdk.runtime import bind_plugin

    plugin = _DefaultExecutorPlugin(fail_mode="missing_process_identity")
    with bind_plugin(plugin):
        with pytest.raises(RunnerDispatchUncertainError):
            dispatch_runner_v3(_default_executor_payload())
        with pytest.raises(RunnerDispatchUncertainError):
            dispatch_runner_v3(deepcopy(_default_executor_payload()))

    assert plugin.dispatch_calls == [
        "plugin:training-runner-venv:prepare",
        "plugin:training-runner-venv:launch",
    ]
    # 代码镜像的预签名 URL 同样属于下发凭据，必须与密钥、追踪令牌一起登记脱敏。
    assert event_handlers._SECRET_REDACTIONS[f"dispatch-{DISPATCH_ID}"] == (
        b"plaintext-secret",
        b"tracking-secret",
        b"http://storage.local/code-snapshots/snapshot-1.tar.gz",
    )


@pytest.mark.parametrize(
    "process_identity",
    (
        True,
        0,
        -1,
        "0",
        "-1",
        "abc",
        "pid:abc",
        " 123",
        "123 ",
        "12 3",
        "pid:123 ",
    ),
)
def test_v3_hook_malformed_process_identity_is_sticky_uncertain(
    in_memory_cache,
    process_identity,
) -> None:
    """各类畸形进程身份（布尔、负数、带空格、含内部空格）一律粘性不确定。"""
    from backend.hooks import dispatch_runner_v3
    from backend.services.dispatch_v3 import RunnerDispatchUncertainError
    from src.plugin_sdk.runtime import bind_plugin

    plugin = _DefaultExecutorPlugin(process_identity=process_identity)
    with bind_plugin(plugin):
        with pytest.raises(RunnerDispatchUncertainError):
            dispatch_runner_v3(_default_executor_payload())
        with pytest.raises(RunnerDispatchUncertainError):
            dispatch_runner_v3(deepcopy(_default_executor_payload()))

    assert plugin.dispatch_calls == [
        "plugin:training-runner-venv:prepare",
        "plugin:training-runner-venv:launch",
    ]


@pytest.mark.parametrize("process_identity", (123, "123", "pid:123"))
def test_v3_hook_process_identity_forms_are_canonicalized(
    in_memory_cache,
    process_identity,
) -> None:
    """整数、字符串与 pid: 前缀三种进程身份写法统一归一化。"""
    from backend.hooks import dispatch_runner_v3
    from backend.services import state_cache
    from src.plugin_sdk.runtime import bind_plugin

    plugin = _DefaultExecutorPlugin(process_identity=process_identity)
    with bind_plugin(plugin):
        receipt = dispatch_runner_v3(_default_executor_payload())

    exec_state = state_cache.load_exec_state(receipt["exec_handle_id"])
    assert exec_state["process_id"] == "pid:123"


def test_v3_hook_launch_result_failure_after_accept_is_sticky_uncertain(
    in_memory_cache,
) -> None:
    """启动请求已被接受但结果读取失败时判定粘性不确定，不再重发。"""
    from backend.hooks import dispatch_runner_v3
    from backend.services.dispatch_v3 import RunnerDispatchUncertainError
    from src.plugin_sdk.runtime import bind_plugin

    plugin = _DefaultExecutorPlugin(
        fail_mode="launch_result_failure_after_accept"
    )
    with bind_plugin(plugin):
        with pytest.raises(RunnerDispatchUncertainError):
            dispatch_runner_v3(_default_executor_payload())
        with pytest.raises(RunnerDispatchUncertainError):
            dispatch_runner_v3(deepcopy(_default_executor_payload()))

    assert plugin.dispatch_calls == [
        "plugin:training-runner-venv:prepare",
        "plugin:training-runner-venv:launch",
    ]


@pytest.mark.parametrize(
    "fail_mode",
    ("launch_negative_ack", "launch_failed_status"),
)
def test_v3_hook_launch_negative_ack_is_compensated_and_retryable(
    in_memory_cache,
    fail_mode,
) -> None:
    """节点明确否定启动时走补偿清理，换派发标识后可重新派发。"""
    from backend.hooks import dispatch_runner_v3
    from backend.services.dispatch_v3 import RunnerDispatchCompensatedError
    from src.plugin_sdk.runtime import bind_plugin

    plugin = _DefaultExecutorPlugin(fail_mode=fail_mode)
    with bind_plugin(plugin):
        with pytest.raises(RunnerDispatchCompensatedError):
            dispatch_runner_v3(_default_executor_payload())
        retry = _default_executor_payload()
        retry["dispatch_id"] = "c" * 64
        retry["queue_entry_version"] = 8
        plugin.dispatch_handle = "dispatch-" + "c" * 64
        with pytest.raises(RunnerDispatchCompensatedError):
            dispatch_runner_v3(retry)

    assert plugin.dispatch_calls == [
        "plugin:training-runner-venv:prepare",
        "plugin:training-runner-venv:launch",
        "plugin:training-runner-venv:cleanup",
        "plugin:training-runner-venv:prepare",
        "plugin:training-runner-venv:launch",
        "plugin:training-runner-venv:cleanup",
    ]


@pytest.mark.parametrize("mode", ["quota_prepare", "quota_launch"])
def test_v3_hook_preserves_quota_failure(in_memory_cache, mode) -> None:
    """节点缺少配额能力时抛出配额不可用，保留原始诊断语义。"""
    from backend.hooks import dispatch_runner_v3
    from backend.services.dispatch_v3 import RunnerQuotaUnavailableError
    from src.plugin_sdk.runtime import bind_plugin

    with bind_plugin(_DefaultExecutorPlugin(fail_mode=mode)), pytest.raises(RunnerQuotaUnavailableError):
        dispatch_runner_v3(_default_executor_payload())


def test_v3_hook_preserves_quota_conflict(in_memory_cache) -> None:
    """配额卷无法自动缩容时抛出配额冲突，不误判为可重试失败。"""
    from backend.hooks import dispatch_runner_v3
    from backend.services.dispatch_v3 import RunnerQuotaConflictError
    from src.plugin_sdk.runtime import bind_plugin

    with bind_plugin(_DefaultExecutorPlugin(fail_mode="quota_conflict")), pytest.raises(RunnerQuotaConflictError):
        dispatch_runner_v3(_default_executor_payload())


def test_v3_hook_preserves_missing_entry(in_memory_cache) -> None:
    """训练入口文件缺失时抛出入口缺失错误。"""
    from backend.hooks import dispatch_runner_v3
    from backend.services.dispatch_v3 import RunnerEntrypointMissingError
    from src.plugin_sdk.runtime import bind_plugin

    plugin = _DefaultExecutorPlugin(fail_mode="missing_entry")
    with bind_plugin(plugin), pytest.raises(RunnerEntrypointMissingError):
        dispatch_runner_v3(_default_executor_payload())


def test_v3_hook_preserves_isolation_account_failure(in_memory_cache) -> None:
    """节点无权创建隔离账户时抛出对应错误，不退化为普通失败。"""
    from backend.hooks import dispatch_runner_v3
    from backend.services.dispatch_v3 import RunnerIsolationAccountUnavailableError
    from src.plugin_sdk.runtime import bind_plugin

    plugin = _DefaultExecutorPlugin(fail_mode="isolation_account")
    with bind_plugin(plugin), pytest.raises(RunnerIsolationAccountUnavailableError):
        dispatch_runner_v3(_default_executor_payload())


def test_v3_hook_launch_port_exception_is_sticky_uncertain(
    in_memory_cache,
) -> None:
    """启动 Port 抛异常时判定粘性不确定，避免重复启动同一任务。"""
    from backend.hooks import dispatch_runner_v3
    from backend.services.dispatch_v3 import RunnerDispatchUncertainError
    from src.plugin_sdk.runtime import bind_plugin

    plugin = _DefaultExecutorPlugin(fail_mode="launch_dispatch_rejected")
    with bind_plugin(plugin):
        with pytest.raises(RunnerDispatchUncertainError):
            dispatch_runner_v3(_default_executor_payload())
        with pytest.raises(RunnerDispatchUncertainError):
            dispatch_runner_v3(deepcopy(_default_executor_payload()))

    assert plugin.dispatch_calls == [
        "plugin:training-runner-venv:prepare",
        "plugin:training-runner-venv:launch",
    ]


def test_v3_default_executor_redaction_registration_failure_is_prelaunch_compensated(
    in_memory_cache,
    monkeypatch,
) -> None:
    """脱敏登记失败属启动前失败，直接补偿且不派发任何节点动作。"""
    from backend import event_handlers
    from backend.hooks import dispatch_runner_v3
    from backend.services.dispatch_v3 import RunnerDispatchCompensatedError
    from src.plugin_sdk.runtime import bind_plugin

    plugin = _DefaultExecutorPlugin()
    monkeypatch.setattr(
        event_handlers,
        "_register_secret_redactions",
        lambda *_args: (_ for _ in ()).throw(RuntimeError("registry unavailable")),
    )
    with bind_plugin(plugin):
        with pytest.raises(RunnerDispatchCompensatedError):
            dispatch_runner_v3(_default_executor_payload())

    assert plugin.dispatch_calls == []


def test_v3_hook_default_executor_prestart_port_failure_drops_secret_material(
    in_memory_cache,
) -> None:
    """启动前事件端口故障时补偿回滚，并丢弃已登记的密钥材料。"""
    from backend import event_handlers
    from backend.hooks import dispatch_runner_v3
    from backend.services import lifecycle
    from backend.services.dispatch_v3 import RunnerDispatchCompensatedError
    from src.plugin_sdk.runtime import bind_plugin

    handle_id = f"dispatch-{DISPATCH_ID}"
    plugin = _DefaultExecutorPlugin(fail_mode="prestart_event_failure")
    with bind_plugin(plugin):
        with pytest.raises(RunnerDispatchCompensatedError):
            dispatch_runner_v3(_default_executor_payload())

    assert plugin.dispatch_calls == []
    assert handle_id not in event_handlers._SECRET_REDACTIONS
    assert handle_id not in lifecycle._RUNTIME_LAUNCH_SPECS


def test_runner_dispatch_receipt_is_exact_immutable_and_builds_fresh_payload() -> None:
    """回执字段冻结、类型严格、拒绝子类，每次生成全新载荷字典。"""
    assert [field.name for field in fields(RunnerDispatchReceipt)] == [
        "dispatch_id",
        "job_id",
        "runner_kind",
        "runner_plugin_id",
        "exec_handle_id",
        "node_uuid",
        "resource_id",
    ]
    receipt = _receipt()
    first = receipt.to_payload()
    second = receipt.to_payload()
    assert first == second
    assert first is not second
    first["job_id"] = "changed"
    assert receipt.job_id == "job-1"

    with pytest.raises((TypeError, ValueError)):
        RunnerDispatchReceipt(
            dispatch_id=True,
            job_id="job-1",
            runner_kind=RUNNER_KIND,
            runner_plugin_id=PLUGIN_ID,
            exec_handle_id="exec-1",
            node_uuid="node-1",
            resource_id="pid:123",
        )
    with pytest.raises(ValueError, match="runner_kind"):
        RunnerDispatchReceipt(
            dispatch_id=DISPATCH_ID,
            job_id="job-1",
            runner_kind="unknown",
            runner_plugin_id=PLUGIN_ID,
            exec_handle_id="exec-1",
            node_uuid="node-1",
            resource_id="pid:123",
        )

    class _ReceiptSubclass(RunnerDispatchReceipt):
        """用于验证回执禁止被继承的子类。"""

        pass

    with pytest.raises(TypeError, match="子类"):
        _ReceiptSubclass(**_receipt().to_payload())


@pytest.mark.parametrize(
    "mutate",
    (
        lambda payload: payload.update({"unknown": True}),
        lambda payload: payload.pop("queue_entry_id"),
        lambda payload: payload.update({"queue_entry_version": True}),
        lambda payload: payload["job_spec"].update({"timeout_seconds": True}),
        lambda payload: payload["job_spec"].update({"args": ("not", "json")}),
        lambda payload: payload["job_spec"]["repro_bundle"].update({"loss": float("nan")}),
        lambda payload: payload["job_spec"]["service_endpoints"][0].update(
            {"container_port": True}
        ),
        lambda payload: payload["allocation"]["assignments"][0].update(
            {"gpu_indices": [True]}
        ),
        lambda payload: payload.update({"runner_kind": "docker"}),
        lambda payload: payload["job_spec"].update({"job_id": "other-job"}),
        lambda payload: payload["allocation"].update({"job_id": "other-job"}),
    ),
)
def test_v3_dispatch_rejects_non_exact_envelope_before_claim(
    in_memory_cache,
    mutate,
) -> None:
    """信封字段缺失、类型不符或与任务不匹配时在认领前被拒。"""
    from backend.services.dispatch_v3 import dispatch_runner_envelope_v3

    payload = _payload()
    mutate(payload)

    with pytest.raises((TypeError, ValueError)):
        dispatch_runner_envelope_v3(_Plugin(), payload)
    assert in_memory_cache.store == {}


def test_v3_dispatch_rejects_dict_subclass_envelope_before_claim(
    in_memory_cache,
) -> None:
    """信封必须是精确 dict，子类实例在认领前被拒。"""
    from backend.services.dispatch_v3 import dispatch_runner_envelope_v3

    class _Envelope(dict):
        """用于验证信封必须是精确 dict 的子类。"""

        pass

    with pytest.raises(TypeError, match="精确 dict"):
        dispatch_runner_envelope_v3(_Plugin(), _Envelope(_payload()))
    assert in_memory_cache.store == {}


def test_v3_dispatch_rejects_malformed_public_dtos_before_claim(
    in_memory_cache,
    monkeypatch,
) -> None:
    """公共 DTO 被替换成非预期类型时在认领前被拒。"""
    from backend import event_handlers
    from backend.services.dispatch_v3 import dispatch_runner_envelope_v3

    monkeypatch.setattr(
        event_handlers,
        "_coerce_dtos",
        lambda *_: (object(), object()),
    )

    with pytest.raises(TypeError, match="DTO"):
        dispatch_runner_envelope_v3(_Plugin(), _payload())
    assert in_memory_cache.store == {}


def test_v3_dispatch_atomic_claim_reports_in_progress_without_second_execution(
    in_memory_cache,
) -> None:
    """并发派发同一标识时只有一个执行器运行，其余报进行中。"""
    from backend.services.dispatch_v3 import (
        RunnerDispatchInProgressError,
        configure_dispatch_executor,
        dispatch_runner_envelope_v3,
    )

    start = Barrier(3)
    executor_entered = Event()
    in_progress_observed = Event()
    release = Event()
    results: list[RunnerDispatchReceipt] = []
    errors: list[Exception] = []
    executor_calls = 0

    def executor(**_):
        """阻塞等待放行信号，用于观察并发认领窗口。"""
        nonlocal executor_calls
        executor_calls += 1
        executor_entered.set()
        assert release.wait(timeout=2)
        return _receipt()

    def worker() -> None:
        """等待起跑信号后发起一次派发并记录结果。"""
        start.wait(timeout=2)
        try:
            results.append(
                dispatch_runner_envelope_v3(
                    _Plugin(),
                    _payload(),
                    trusted_caller_plugin_id="training-core",
                    invocation_actor_user_id=42,
                )
            )
        except RunnerDispatchInProgressError as exc:
            errors.append(exc)
            in_progress_observed.set()

    configure_dispatch_executor(executor)
    threads = [Thread(target=worker), Thread(target=worker)]
    for thread in threads:
        thread.start()
    start.wait(timeout=2)
    assert executor_entered.wait(timeout=2)
    assert in_progress_observed.wait(timeout=2)
    release.set()
    for thread in threads:
        thread.join(timeout=2)

    assert all(not thread.is_alive() for thread in threads)
    assert executor_calls == 1
    assert results == [_receipt()]
    assert len(errors) == 1
    assert "处理中" in str(errors[0])


def test_v3_dispatch_rejects_same_id_with_changed_payload(in_memory_cache) -> None:
    """同一派发标识配上被改动的载荷时按请求摘要不符拒绝。"""
    from backend.services.dispatch_v3 import (
        configure_dispatch_executor,
        dispatch_runner_envelope_v3,
    )

    configure_dispatch_executor(lambda **_: _receipt())
    dispatch_runner_envelope_v3(_Plugin(), _payload())
    changed = _payload()
    changed["job_spec"]["args"] = ["-m", "other"]

    with pytest.raises(ValueError, match="dispatch|digest|载荷|重用"):
        dispatch_runner_envelope_v3(_Plugin(), changed)


@pytest.mark.parametrize(
    "actor",
    (
        {"user_id": 42, "is_superuser": True, "service_caller_plugin_id": "training-scheduler"},
        {"user_id": True, "is_superuser": False, "service_caller_plugin_id": "training-scheduler"},
        {"user_id": 42, "is_superuser": False, "service_caller_plugin_id": "other"},
        {"user_id": 42, "is_superuser": False},
    ),
)
def test_v3_dispatch_rejects_untrusted_actor_before_claim(
    in_memory_cache,
    actor: dict[str, object],
) -> None:
    """操作者身份不可信（超管、布尔 user_id、非调度器调用方）时认领前拒绝。"""
    from backend.services.dispatch_v3 import dispatch_runner_envelope_v3

    payload = _payload()
    payload["actor_context"] = actor
    with pytest.raises((TypeError, ValueError), match="actor|user|superuser|caller|字段"):
        dispatch_runner_envelope_v3(_Plugin(), payload)
    assert in_memory_cache.store == {}


def test_v3_dispatch_compensated_failure_releases_claim_for_retry(in_memory_cache) -> None:
    """可补偿失败释放派发认领，同一载荷可重新执行。"""
    from backend.services.dispatch_v3 import (
        RunnerDispatchCompensatedError,
        configure_dispatch_executor,
        dispatch_runner_envelope_v3,
    )

    attempts = 0

    def executor(**_):
        """首次抛可补偿失败，第二次返回正常回执。"""
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RunnerDispatchCompensatedError("prepare_failed")
        return _receipt()

    configure_dispatch_executor(executor)
    with pytest.raises(RunnerDispatchCompensatedError, match="prepare_failed"):
        dispatch_runner_envelope_v3(_Plugin(), _payload())
    assert dispatch_runner_envelope_v3(_Plugin(), _payload()) == _receipt()
    assert attempts == 2


def test_v3_dispatch_uncertain_failure_never_launches_again(in_memory_cache) -> None:
    """不确定性失败后该派发永久禁止重放，执行器只被调用一次。"""
    from backend.services.dispatch_v3 import (
        RunnerDispatchUncertainError,
        configure_dispatch_executor,
        dispatch_runner_envelope_v3,
    )

    calls = 0

    def executor(**_):
        """抛出启动后状态未知的异常。"""
        nonlocal calls
        calls += 1
        raise RuntimeError("post_start_state_unknown")

    configure_dispatch_executor(executor)
    with pytest.raises(RunnerDispatchUncertainError, match="uncertain|不确定"):
        dispatch_runner_envelope_v3(_Plugin(), _payload())
    with pytest.raises(RunnerDispatchUncertainError, match="uncertain|不确定"):
        dispatch_runner_envelope_v3(_Plugin(), _payload())
    assert calls == 1


def test_v3_dispatch_rejects_malformed_executor_receipt_as_uncertain(in_memory_cache) -> None:
    """执行器回执与派发标识不符时判定为不确定，不写完成状态。"""
    from backend.services.dispatch_v3 import (
        RunnerDispatchUncertainError,
        configure_dispatch_executor,
        dispatch_runner_envelope_v3,
    )

    configure_dispatch_executor(lambda **_: _receipt(dispatch_id="a" * 64))
    with pytest.raises(RunnerDispatchUncertainError, match="receipt|回执|uncertain|不确定"):
        dispatch_runner_envelope_v3(_Plugin(), _payload())


def test_v3_dispatch_recovers_completed_receipt_from_exact_exec_state_after_marker_write_interrupt(
    in_memory_cache,
    monkeypatch,
) -> None:
    """完成标记写入中断后，凭精确匹配的执行状态恢复回执且不重复执行。"""
    from backend.services import state_cache
    from backend.services.dispatch_v3 import (
        configure_dispatch_executor,
        dispatch_runner_envelope_v3,
    )

    calls = 0

    def executor(**_):
        """先落盘完整执行状态再返回回执，模拟标记写入前的中断点。"""
        nonlocal calls
        calls += 1
        state_cache.save_exec_state(
            f"dispatch-{DISPATCH_ID}",
            {
                "handle_id": f"dispatch-{DISPATCH_ID}",
                "process_id": "pid:123",
                "node_uuid": "node-1",
                "job_id": "job-1",
                "project_id": "project-1",
                "started_at_ms": 1_700_000_000_000,
                "actor_context": {
                    "user_id": 42,
                    "is_superuser": False,
                    "service_caller_plugin_id": "training-core",
                },
                "last_known_state": "running",
                "exit_code": None,
                "spec": {},
                "secret_env_keys": [],
                "dispatch_id": DISPATCH_ID,
                "request_digest": next(
                    value
                    for (namespace, _), raw in in_memory_cache.store.items()
                    if namespace == "dispatch_state"
                    for key, value in json.loads(raw).items()
                    if key == "request_digest"
                ),
            },
        )
        return _receipt()

    original_save = state_cache.save_dispatch_state
    interrupted = True

    def save_with_interrupt(dispatch_id, state):
        """首次写完成标记时抛异常模拟中断。"""
        nonlocal interrupted
        if interrupted and state.get("status") == "completed":
            interrupted = False
            raise RuntimeError("completion marker interrupted")
        return original_save(dispatch_id, state)

    configure_dispatch_executor(executor)
    monkeypatch.setattr(state_cache, "save_dispatch_state", save_with_interrupt)

    with pytest.raises(RuntimeError, match="completion marker interrupted"):
        dispatch_runner_envelope_v3(_Plugin(), _payload())

    assert dispatch_runner_envelope_v3(_Plugin(), _payload()) == _receipt()
    state_cache.delete_dispatch_state(DISPATCH_ID)
    assert dispatch_runner_envelope_v3(_Plugin(), _payload()) == _receipt()
    assert calls == 1


def test_v3_deterministic_lifecycle_replay_rejects_malformed_exec_state(
    in_memory_cache,
) -> None:
    """执行状态字段畸形时启动重放直接判定不确定，不重新派发。"""
    from backend.services import state_cache
    from backend.services.lifecycle import (
        LifecycleDeps,
        VenvDispatchUncertainError,
        do_launch,
    )

    exec_handle_id = f"dispatch-{DISPATCH_ID}"
    state_cache.save_prep_state(
        exec_handle_id,
        {
            "job_id": "job-1",
            "project_id": "project-1",
            "node_uuid": "node-1",
            "spec": {},
            "secret_env_keys": [],
            "actor_context": {},
            "created_at_ms": 1,
            "dispatch_id": DISPATCH_ID,
            "request_digest": "c" * 64,
        },
    )
    state_cache.save_exec_state(
        exec_handle_id,
        {
            "handle_id": exec_handle_id,
            "process_id": "",
            "node_uuid": "node-1",
            "job_id": "job-1",
            "started_at_ms": True,
            "last_known_state": "unknown",
            "dispatch_id": DISPATCH_ID,
            "request_digest": "c" * 64,
        },
    )
    deps = LifecycleDeps(
        actor_context={},
        execute_command_on_node=lambda **_: pytest.fail("不得重新派发 Venv"),
        get_node_operation_result=lambda *_: pytest.fail("不得轮询节点"),
        publish_event=lambda *_: None,
    )

    with pytest.raises(VenvDispatchUncertainError, match="exec state|执行身份|不一致"):
        do_launch(exec_handle_id, deps, exec_handle_id=exec_handle_id)


def test_v3_secret_resolution_failure_is_compensated_and_secret_free(
    in_memory_cache,
    monkeypatch,
) -> None:
    """密钥注入失败走补偿，异常串与缓存都不含明文密钥。"""
    from backend import event_handlers
    from backend.services.dispatch_v3 import (
        RunnerDispatchCompensatedError,
        dispatch_runner_envelope_v3,
    )

    def fail_before_prepare(*_args, **_kwargs):
        """在准备前抛出带明文密钥的异常，用于验证脱敏。"""
        raise RuntimeError("plaintext-secret")

    monkeypatch.setattr(event_handlers, "_inject_secret_env_vars", fail_before_prepare)

    with pytest.raises(RunnerDispatchCompensatedError) as exc_info:
        dispatch_runner_envelope_v3(_Plugin(), _payload())

    assert "plaintext-secret" not in str(exc_info.value)
    assert "plaintext-secret" not in repr(in_memory_cache.store)
    assert not any(
        namespace == "dispatch_state"
        for namespace, _ in in_memory_cache.store
    )


def test_v3_prepare_transport_failure_drops_raw_secrets_and_preserves_identity(
    in_memory_cache,
) -> None:
    """准备阶段传输失败时丢弃运行时启动规格，但保留派发身份与摘要。"""
    from _venv_helpers import make_allocation, make_job_spec
    from backend.services import lifecycle, state_cache
    from backend.services.lifecycle import LifecycleDeps, VenvDispatchUncertainError, do_prepare

    handle_id = f"dispatch-{DISPATCH_ID}"
    deps = LifecycleDeps(
        actor_context={},
        execute_command_on_node=lambda **_: pytest.fail("应使用 node action Port"),
        get_node_operation_result=lambda *_: {},
        publish_event=lambda *_: None,
        dispatch_node_action=lambda *_: (_ for _ in ()).throw(
            RuntimeError("prepare failed")
        ),
    )
    job = make_job_spec(
        env_vars=(("HF_TOKEN", "plaintext-secret"),),
        secret_refs=("HF_TOKEN",),
    )

    with pytest.raises(VenvDispatchUncertainError):
        do_prepare(
            job,
            make_allocation(),
            deps,
            handle_id=handle_id,
            dispatch_id=DISPATCH_ID,
            request_digest="c" * 64,
        )

    assert handle_id not in lifecycle._RUNTIME_LAUNCH_SPECS
    assert state_cache.load_prep_state(handle_id)["dispatch_id"] == DISPATCH_ID
    assert "plaintext-secret" not in repr(in_memory_cache.store)



def test_v3_prepare_pending_timeout_retains_identity_without_replaying(in_memory_cache, monkeypatch):
    """准备中超时保留派发身份，不因重试而重复准备。"""
    from _venv_helpers import make_allocation, make_job_spec
    from backend.services import lifecycle, state_cache

    now = [0.0]
    request_ids = []
    monkeypatch.setitem(lifecycle._DISPATCH_TIMEOUT_BY_ACTION, lifecycle.NODE_VENV_PREPARE, 1)

    def dispatch(_actor, _node, _action, payload):
        """记录派发的请求标识并原样返回。"""
        request_ids.append(payload["request_id"])
        return {"request_id": payload["request_id"]}

    deps = lifecycle.LifecycleDeps(
        actor_context={},
        execute_command_on_node=lambda **_: pytest.fail("expected node action"),
        get_node_operation_result=lambda *_: {"status": "running"},
        publish_event=lambda *_: None,
        dispatch_node_action=dispatch,
        clock=lambda: now[0],
        sleep=lambda seconds: now.__setitem__(0, now[0] + seconds),
    )
    handle = f"dispatch-{DISPATCH_ID}"
    with pytest.raises(lifecycle.VenvDispatchUncertainError):
        lifecycle.do_prepare(
            make_job_spec(), make_allocation(), deps, handle_id=handle,
            dispatch_id=DISPATCH_ID, request_digest="c" * 64,
        )
    assert request_ids == [f"{handle}-prepare"]
    assert state_cache.load_prep_state(handle)["request_digest"] == "c" * 64
    assert handle not in lifecycle._RUNTIME_LAUNCH_SPECS


def test_v3_prepare_cache_write_failure_drops_raw_runtime_secret_spec(
    in_memory_cache,
    monkeypatch,
) -> None:
    """准备状态写缓存失败时丢弃运行时启动规格，不留明文密钥。"""
    from _venv_helpers import make_allocation, make_job_spec
    from backend.services import lifecycle, state_cache
    from backend.services.lifecycle import LifecycleDeps, do_prepare

    handle_id = f"dispatch-{DISPATCH_ID}"
    deps = LifecycleDeps(
        actor_context={},
        execute_command_on_node=lambda **_: pytest.fail("不得调用节点"),
        get_node_operation_result=lambda *_: pytest.fail("不得轮询节点"),
        publish_event=lambda *_: None,
        dispatch_node_action=lambda *_: pytest.fail("不得调用节点"),
    )
    monkeypatch.setattr(
        state_cache,
        "save_prep_state",
        lambda *_: (_ for _ in ()).throw(RuntimeError("prep cache unavailable")),
    )
    job = make_job_spec(
        env_vars=(("HF_TOKEN", "plaintext-secret"),),
        secret_refs=("HF_TOKEN",),
    )

    with pytest.raises(RuntimeError, match="prep cache unavailable"):
        do_prepare(
            job,
            make_allocation(),
            deps,
            handle_id=handle_id,
            dispatch_id=DISPATCH_ID,
            request_digest="c" * 64,
        )

    assert handle_id not in lifecycle._RUNTIME_LAUNCH_SPECS
    assert "plaintext-secret" not in repr(in_memory_cache.store)


def test_v3_durable_exec_state_survives_active_registry_failure(
    in_memory_cache,
    monkeypatch,
) -> None:
    """活动执行索引注册失败不影响持久执行状态，启动只派发一次。"""
    from _venv_helpers import make_allocation, make_job_spec
    from backend.services import monitor, state_cache
    from backend.services.lifecycle import LifecycleDeps, do_launch, do_prepare

    actions = []

    def dispatch_node_action(_actor, _node_uuid, action, _payload):
        """记录动作并对启动动作返回进程标识。"""
        actions.append(action)
        if action.endswith(":launch"):
            return {"process_id": "pid:123"}
        return {}

    deps = LifecycleDeps(
        actor_context={},
        execute_command_on_node=lambda **_: pytest.fail("应使用 node action Port"),
        get_node_operation_result=lambda *_: {},
        publish_event=lambda *_: None,
        dispatch_node_action=dispatch_node_action,
    )
    prep = do_prepare(
        make_job_spec(),
        make_allocation(),
        deps,
        handle_id=f"dispatch-{DISPATCH_ID}",
        dispatch_id=DISPATCH_ID,
        request_digest="c" * 64,
    )
    monkeypatch.setattr(
        monitor,
        "add_active_exec",
        lambda *_: (_ for _ in ()).throw(RuntimeError("registry unavailable")),
    )

    execution = do_launch(
        prep.handle_id,
        deps,
        exec_handle_id=f"dispatch-{DISPATCH_ID}",
    )

    assert execution.process_id == "pid:123"
    assert state_cache.load_exec_state(execution.handle_id)["process_id"] == "pid:123"
    assert len([action for action in actions if action.endswith(":launch")]) == 1


def _started_venv_lifecycle(*, cleanup_succeeds: bool):
    """构造一套已启动的生命周期依赖，可控制清理是否成功。"""
    from backend.services.lifecycle import LifecycleDeps

    actions = []

    def dispatch(_actor, _node_uuid, action, payload):
        """记录动作，启动返回进程标识，清理按开关成败。"""
        actions.append(action)
        if action.endswith(":launch"):
            return {"process_id": "pid:123"}
        if action.endswith(":cleanup"):
            assert set(payload) == {
                "request_id",
                "job_id",
                "retain_artifacts",
            }
            if not cleanup_succeeds:
                raise RuntimeError("cleanup unavailable")
        return {}

    return (
        LifecycleDeps(
            actor_context={},
            execute_command_on_node=lambda **_: pytest.fail("应使用 node action Port"),
            get_node_operation_result=lambda *_: {},
            publish_event=lambda *_: None,
            dispatch_node_action=dispatch,
        ),
        actions,
    )


def test_v3_venv_state_save_failure_cleans_started_process_and_is_retryable(
    in_memory_cache,
    monkeypatch,
) -> None:
    """执行状态写失败时清理已启动进程，结论可重试。"""
    from _venv_helpers import make_allocation, make_job_spec
    from backend.services import state_cache
    from backend.services.lifecycle import VenvDispatchError, do_launch, do_prepare

    deps, actions = _started_venv_lifecycle(cleanup_succeeds=True)
    prep = do_prepare(
        make_job_spec(),
        make_allocation(),
        deps,
        handle_id=f"dispatch-{DISPATCH_ID}",
        dispatch_id=DISPATCH_ID,
        request_digest="c" * 64,
    )
    monkeypatch.setattr(
        state_cache,
        "save_exec_state",
        lambda *_: (_ for _ in ()).throw(RuntimeError("state unavailable")),
    )

    with pytest.raises(VenvDispatchError, match="已清理"):
        do_launch(
            prep.handle_id,
            deps,
            exec_handle_id=f"dispatch-{DISPATCH_ID}",
        )

    assert actions[-1].endswith(":cleanup")
    assert state_cache.load_prep_state(prep.handle_id) is None


def test_v3_venv_state_save_and_cleanup_failure_is_uncertain(
    in_memory_cache,
    monkeypatch,
) -> None:
    """执行状态与清理同时失败时判定不确定，避免重复启动。"""
    from _venv_helpers import make_allocation, make_job_spec
    from backend.services import state_cache
    from backend.services.lifecycle import (
        VenvDispatchUncertainError,
        do_launch,
        do_prepare,
    )

    deps, actions = _started_venv_lifecycle(cleanup_succeeds=False)
    prep = do_prepare(
        make_job_spec(),
        make_allocation(),
        deps,
        handle_id=f"dispatch-{DISPATCH_ID}",
        dispatch_id=DISPATCH_ID,
        request_digest="c" * 64,
    )
    monkeypatch.setattr(
        state_cache,
        "save_exec_state",
        lambda *_: (_ for _ in ()).throw(RuntimeError("state unavailable")),
    )

    with pytest.raises(VenvDispatchUncertainError, match="不确定"):
        do_launch(
            prep.handle_id,
            deps,
            exec_handle_id=f"dispatch-{DISPATCH_ID}",
        )

    assert actions[-1].endswith(":cleanup")


def test_v3_venv_launch_port_exception_removes_prep_state_and_is_uncertain(
    in_memory_cache,
) -> None:
    """启动 Port 抛异常时移除准备状态并判定不确定。"""
    from _venv_helpers import make_allocation, make_job_spec
    from backend.services import state_cache
    from backend.services.lifecycle import (
        LifecycleDeps,
        VenvDispatchUncertainError,
        do_launch,
        do_prepare,
    )

    calls = 0

    def dispatch(_actor, _node_uuid, action, _payload):
        """启动动作抛异常，其余动作返回空结果。"""
        nonlocal calls
        calls += 1
        if action.endswith(":launch"):
            raise RuntimeError("launch dispatch rejected")
        return {}

    deps = LifecycleDeps(
        actor_context={},
        execute_command_on_node=lambda **_: pytest.fail("应使用 node action Port"),
        get_node_operation_result=lambda *_: {},
        publish_event=lambda *_: None,
        dispatch_node_action=dispatch,
    )
    prep = do_prepare(
        make_job_spec(),
        make_allocation(),
        deps,
        handle_id=f"dispatch-{DISPATCH_ID}",
        dispatch_id=DISPATCH_ID,
        request_digest="c" * 64,
    )

    with pytest.raises(VenvDispatchUncertainError, match="不确定"):
        do_launch(
            prep.handle_id,
            deps,
            exec_handle_id=f"dispatch-{DISPATCH_ID}",
        )

    assert calls == 2
    assert state_cache.load_prep_state(prep.handle_id) is None


def test_v3_venv_launch_without_resource_identity_is_uncertain(
    in_memory_cache,
) -> None:
    """节点未返回资源身份时启动判定不确定，不写执行状态。"""
    from _venv_helpers import make_allocation, make_job_spec
    from backend.services.lifecycle import (
        LifecycleDeps,
        VenvDispatchUncertainError,
        do_launch,
        do_prepare,
    )

    deps = LifecycleDeps(
        actor_context={},
        execute_command_on_node=lambda **_: pytest.fail("应使用 node action Port"),
        get_node_operation_result=lambda *_: {},
        publish_event=lambda *_: None,
        dispatch_node_action=lambda *_: {},
    )
    prep = do_prepare(
        make_job_spec(),
        make_allocation(),
        deps,
        handle_id=f"dispatch-{DISPATCH_ID}",
        dispatch_id=DISPATCH_ID,
        request_digest="c" * 64,
    )

    with pytest.raises(VenvDispatchUncertainError, match="identity|身份|不确定"):
        do_launch(
            prep.handle_id,
            deps,
            exec_handle_id=f"dispatch-{DISPATCH_ID}",
        )


def test_v3_venv_launch_timeout_after_request_id_is_uncertain(
    in_memory_cache,
) -> None:
    """已拿到请求标识后超时判定不确定，因为进程可能已启动。"""
    from _venv_helpers import make_allocation, make_job_spec
    from backend.services.lifecycle import (
        LifecycleDeps,
        VenvDispatchUncertainError,
        do_launch,
        do_prepare,
    )

    now = [0.0]

    def dispatch(_actor, _node_uuid, action, _payload):
        """准备动作返回空结果，启动动作返回请求标识。"""
        if action.endswith(":prepare"):
            return {}
        return {"request_id": "req-launch"}

    deps = LifecycleDeps(
        actor_context={},
        execute_command_on_node=lambda **_: pytest.fail("应使用 node action Port"),
        get_node_operation_result=lambda *_: {"status": "pending"},
        publish_event=lambda *_: None,
        dispatch_node_action=dispatch,
        dispatch_timeout_seconds=1,
        dispatch_poll_interval_seconds=0.5,
        clock=lambda: now[0],
        sleep=lambda seconds: now.__setitem__(0, now[0] + seconds),
    )
    prep = do_prepare(
        make_job_spec(),
        make_allocation(),
        deps,
        handle_id=f"dispatch-{DISPATCH_ID}",
        dispatch_id=DISPATCH_ID,
        request_digest="c" * 64,
    )

    with pytest.raises(VenvDispatchUncertainError, match="不确定|uncertain"):
        do_launch(
            prep.handle_id,
            deps,
            exec_handle_id=f"dispatch-{DISPATCH_ID}",
        )


def test_v3_dispatch_cache_bounds_claim_and_keeps_receipt_seven_days(
    in_memory_cache,
) -> None:
    """派发认领是原子的，认领态短 TTL 而完成回执保留七天。"""
    from backend.services import state_cache

    claimed = {
        "status": "claimed",
        "request_digest": "c" * 64,
        "job_id": "job-1",
        "runner_kind": RUNNER_KIND,
        "runner_plugin_id": PLUGIN_ID,
    }
    assert state_cache.claim_dispatch_state(DISPATCH_ID, claimed) is True
    assert state_cache.claim_dispatch_state(DISPATCH_ID, claimed) is False
    assert state_cache.load_dispatch_state(DISPATCH_ID) == claimed
    state_cache.save_dispatch_state(
        DISPATCH_ID,
        {
            **claimed,
            "status": "completed",
            "receipt": _receipt().to_payload(),
        },
    )
    assert state_cache.load_dispatch_state(DISPATCH_ID)["status"] == "completed"
    state_cache.delete_dispatch_state(DISPATCH_ID)
    assert state_cache.load_dispatch_state(DISPATCH_ID) is None
    assert all(
        namespace == "dispatch_state"
        and key == (("dispatch_id", DISPATCH_ID),)
        and ttl == (3900 if '"claimed"' in _value else 7 * 24 * 60 * 60)
        for namespace, key, _value, ttl in in_memory_cache.set_calls
    )


def test_v3_dispatch_cache_rejects_unbounded_or_non_json_state(
    in_memory_cache,
) -> None:
    """不可序列化的值与超界限长字段都被拒，缓存不留残余键。"""
    from backend.services import state_cache

    with pytest.raises((TypeError, ValueError)):
        state_cache.claim_dispatch_state(
            DISPATCH_ID,
            {
                "status": "claimed",
                "request_digest": "c" * 64,
                "job_id": "job-1",
                "runner_kind": RUNNER_KIND,
                "runner_plugin_id": PLUGIN_ID,
                "unsafe": object(),
            },
        )
    with pytest.raises(ValueError, match="过大|bounded|size"):
        state_cache.save_dispatch_state(
            DISPATCH_ID,
            {
                "status": "claimed",
                "request_digest": "c" * 64,
                "job_id": "x" * 20_000,
                "runner_kind": RUNNER_KIND,
                "runner_plugin_id": PLUGIN_ID,
            },
        )
    assert in_memory_cache.store == {}


def test_e146_venv_launch_nested_rpc_validation_rejection_is_permanent_not_uncertain(
    in_memory_cache,
) -> None:
    """E146: RPC 外层 ok=True 内层 ok=False 的参数校验拒绝必须归类为 RunnerLaunchArgumentError 且不落 uncertain。"""
    from backend.hooks import dispatch_runner_v3
    from backend.services.dispatch_v3 import RunnerLaunchArgumentError
    from src.plugin_sdk.runner_dispatch import RunnerDispatchValidationError
    from src.plugin_sdk.runtime import bind_plugin

    class _NestedRejectPlugin(_DefaultExecutorPlugin):
        """嵌套 RPC 内层返回校验拒绝的插件桩。"""

        def host_get_node_operation_result(self, _actor, request_id):
            """外层 ok 为真但内层 ok 为假，模拟嵌套 RPC 校验拒绝。"""
            action = self._request_actions[request_id]
            if action.endswith(":launch"):
                return {
                    "status": "completed",
                    "result": {
                        "plugin_id": PLUGIN_ID,
                        "action": action,
                        "request_id": request_id,
                        "ok": True,
                        "result": {
                            "ok": False,
                            "message": "训练启动参数无效: entrypoint must be a safe relative path",
                        },
                        "error": "",
                    },
                }
            return super().host_get_node_operation_result(_actor, request_id)

    plugin = _NestedRejectPlugin()
    with bind_plugin(plugin):
        with pytest.raises(RunnerLaunchArgumentError) as exc_info:
            dispatch_runner_v3(_default_executor_payload())
    assert isinstance(exc_info.value, RunnerDispatchValidationError)
    assert "entrypoint must be a safe relative path" in str(exc_info.value)
    # 进度流的关闭墓碑是有意保留的，用于拦住迟到的节点回调。
    # 除此之外不得残留派发认领、原始准备/执行状态或任何密钥。
    for namespace, keys in in_memory_cache.store:
        assert namespace == "prep_state"
        assert dict(keys)["handle_id"].startswith("log-dispatch-")
    assert "plaintext-secret" not in repr(in_memory_cache.store)


def test_e146_venv_launch_transport_failure_remains_sticky_uncertain(
    in_memory_cache,
) -> None:
    """E146: 真正的传输级失败（节点断连/超时）仍必须标记为 sticky uncertain 并保留原因。"""
    from backend.hooks import dispatch_runner_v3
    from backend.services.dispatch_v3 import RunnerDispatchUncertainError
    from src.plugin_sdk.runtime import bind_plugin

    class _TransportFailPlugin(_DefaultExecutorPlugin):
        """节点传输级断连的插件桩。"""

        def host_get_node_operation_result(self, _actor, request_id):
            """启动动作返回节点断连的传输级失败。"""
            action = self._request_actions[request_id]
            if action.endswith(":launch"):
                return {
                    "status": "failed",
                    "error": "NODE_DISCONNECTED: connection reset by peer",
                    "result": {"code": "NODE_DISCONNECTED", "ok": False},
                }
            return super().host_get_node_operation_result(_actor, request_id)

    plugin = _TransportFailPlugin()
    with bind_plugin(plugin):
        with pytest.raises(RunnerDispatchUncertainError, match="传输级失败"):
            dispatch_runner_v3(_default_executor_payload())
        with pytest.raises(RunnerDispatchUncertainError, match="传输级失败"):
            dispatch_runner_v3(deepcopy(_default_executor_payload()))
    assert plugin.dispatch_calls == [
        "plugin:training-runner-venv:prepare",
        "plugin:training-runner-venv:launch",
    ]


def test_e146_venv_prepare_value_error_maps_to_launch_argument_error(
    in_memory_cache,
) -> None:
    """E146: prepare 阶段确定性参数校验错误（ValueError）直接抛出 RunnerLaunchArgumentError。"""
    from backend.hooks import dispatch_runner_v3
    from backend.services.dispatch_v3 import RunnerLaunchArgumentError
    from src.plugin_sdk.runtime import bind_plugin

    payload = _default_executor_payload()
    payload["job_spec"]["working_dir"] = "/etc/passwd"
    plugin = _DefaultExecutorPlugin()
    with bind_plugin(plugin):
        with pytest.raises(RunnerLaunchArgumentError):
            dispatch_runner_v3(payload)
    assert plugin.dispatch_calls == []
    assert in_memory_cache.store == {}


def test_v3_venv_dispatch_registers_started_at_and_keeps_monitor_preparing(
    in_memory_cache,
) -> None:
    """V3 dispatch 启动用户训练代码后登记 started_at_ts，且不抢在 Core commit 前发 running。"""
    from backend.hooks import dispatch_runner_v3
    from backend.services import state_cache
    from src.plugin_sdk.runtime import bind_plugin

    register_calls: list[dict[str, object]] = []

    class _RecordingPlugin(_DefaultExecutorPlugin):
        """记录执行注册参数的插件桩。"""

        def call_plugin_api(self, _plugin_id, callable_name, *_args, **_kwargs):
            """记录执行注册调用，其余透传给基类。"""
            if callable_name == "training.runner.execution.register":
                register_calls.append(dict(_kwargs))
            return super().call_plugin_api(_plugin_id, callable_name, *_args, **_kwargs)

    plugin = _RecordingPlugin()
    with bind_plugin(plugin):
        receipt = dispatch_runner_v3(_default_executor_payload())

    exec_state = state_cache.load_exec_state(receipt["exec_handle_id"])
    assert exec_state is not None
    assert exec_state["last_known_state"] == "preparing"
    assert not any(
        name == "runner.exec.state_changed" and data.get("state") == "running"
        for name, data in plugin.published
    )
    assert len(register_calls) == 1
    assert isinstance(register_calls[0].get("started_at_ts"), int)
    assert register_calls[0]["started_at_ts"] >= 1

