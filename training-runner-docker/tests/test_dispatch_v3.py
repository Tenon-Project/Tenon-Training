from __future__ import annotations

from copy import deepcopy
from dataclasses import fields
import json
from threading import Barrier, Event, Thread

import pytest

from src.plugin_sdk.workload import RunnerDispatchReceipt


DISPATCH_ID = "a" * 64
PLUGIN_ID = "training-runner-docker"
RUNNER_KIND = "docker"
CONTAINER_ID = "b" * 64


from src.tests.runner_secret_store import SecretStore


class _Plugin(SecretStore):
    plugin_id = PLUGIN_ID

    def call_plugin_api(self, _plugin_id, callable_name, *_args, **kwargs):
        if callable_name == "training.runner.execution.register":
            return {"runner_resource_id": kwargs["resource_id"]}
        raise AssertionError(f"unexpected plugin API: {callable_name}")


class _DefaultExecutorPlugin(_Plugin):
    def __init__(
        self,
        *,
        fail_mode: str = "",
        container_identity: object = CONTAINER_ID,
    ) -> None:
        self.fail_mode = fail_mode
        self.container_identity = container_identity
        self.dispatch_calls: list[tuple[str, str]] = []
        self.output_open_calls: list[dict[str, object]] = []
        self.node_actions: list[str] = []
        self._request_operations: dict[str, str] = {}
        self.published: list[tuple[str, dict[str, object]]] = []
        self.host_open_realtime_stream = None
        self.host_close_realtime_stream = None
        # 采样是可选能力：桩插件按"宿主未提供"模拟。
        self.host_enable_per_process_gpu = None
        self.host_disable_per_process_gpu = None
        self.host_get_per_process_gpu_config = None

    def call_plugin_api(self, _plugin_id, callable_name, *_args, **_kwargs):
        if callable_name == "training.logs.open_reliable_output":
            assert _args == ("job-1",) and _kwargs == {"exec_handle_id":f"dispatch-{DISPATCH_ID}","node_uuid":"node-1"}
            self.output_open_calls.append(dict(_kwargs))
            return {"opened":True,"job_id":_args[0],"exec_handle_id":_kwargs["exec_handle_id"],
                    "node_uuid":_kwargs["node_uuid"],"cursor_id":"cursor-1","next_sequence":0}
        if callable_name == "training.logs.existing_output_scope":
            assert _args == ("job-1",) and _kwargs == {"exec_handle_id":f"dispatch-{DISPATCH_ID}","node_uuid":"node-1","project_id":"project-1"}
            return {"exists":bool(self.output_open_calls),"job_id":_args[0],"exec_handle_id":_kwargs["exec_handle_id"],
                    "node_uuid":_kwargs["node_uuid"],"cursor_id":"cursor-1","next_sequence":0}
        if callable_name == "training.secrets.resolve_for_job":
            return {
                "items": [
                    {"env_name": "HF_TOKEN", "value": "plaintext-secret"}
                ]
            }
        if callable_name == "training.tracking.start_run_for_job":
            return {
                "id": "run-1",
                "attempt": {"id": "attempt-1"},
                "tracking_token": {"token": "tracking-secret"},
            }
        if callable_name == "training.code_snapshot.resolve_for_runner":
            return {"presigned_url": "https://objects.invalid/code-secret"}
        if callable_name == "training.runner.execution.register":
            if self.fail_mode in {"registration_failure", "registration_response_lost"}:
                raise RuntimeError("training-core unavailable")
            return {"runner_resource_id": _kwargs["resource_id"]}
        if callable_name == "training.runner.execution.get":
            if self.fail_mode == "registration_failure":
                return None
            if self.fail_mode == "registration_response_lost":
                return {
                    "job_id": "job-1", "exec_handle_id": f"dispatch-{DISPATCH_ID}",
                    "resource_id": CONTAINER_ID, "node_uuid": "node-1",
                    "runner_kind": RUNNER_KIND, "runner_plugin_id": PLUGIN_ID,
                }
        raise AssertionError(f"unexpected plugin API: {callable_name}")

    def get_setting(self, _key, default=""):
        return default

    def host_dispatch_node_action(self,actor,node,action,payload):
        assert node=="node-1"
        self.node_actions.append(action)
        if action.endswith(":follow"):
            assert self.output_open_calls and payload["container_id"]==CONTAINER_ID
            return {"accepted":True}
        if action.endswith(":launch_probe"):
            # Failure fixtures have no exact proven started execution.
            return {"status":"failed","request_id":payload["request_id"]}
        raise AssertionError(f"unexpected signed Node action {action}")

    def host_dispatch_docker_action(
        self,
        _actor,
        _node_uuid,
        resource,
        operation,
        _payload,
    ):
        self.dispatch_calls.append((resource, operation))
        if (
            self.fail_mode == "create_dispatch_rejected"
            and operation == "create"
        ):
            raise RuntimeError("create Port rejected")
        if (
            self.fail_mode == "create_non_dict_response"
            and operation == "create"
        ):
            return True
        if (
            self.fail_mode == "create_missing_request_id"
            and operation == "create"
        ):
            return {}
        request_id = f"request-{len(self.dispatch_calls)}"
        self._request_operations[request_id] = operation
        return {"request_id": request_id}

    def host_get_node_operation_result(self, _actor, request_id):
        operation = self._request_operations[request_id]
        if (
            self.fail_mode == "create_result_failure_after_accept"
            and operation == "create"
        ):
            raise RuntimeError("create result unavailable")
        if (
            self.fail_mode == "create_negative_ack"
            and operation == "create"
        ):
            return {
                "status": "completed",
                "result": {"ok": False, "message": "create rejected"},
            }
        if operation == "create":
            result = (
                {}
                if self.fail_mode == "missing_container_identity"
                else {"container_id": self.container_identity}
            )
        else:
            result = {"ok": True}
        return {"status": "completed", "result": result}

    def publish_event(self, event_name, payload):
        if self.fail_mode == "prestart_event_failure":
            raise RuntimeError("event port unavailable")
        self.published.append((event_name, dict(payload)))


def _payload() -> dict[str, object]:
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
                "docker_image": "python:3.12",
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


def _receipt(*, dispatch_id: str = DISPATCH_ID) -> RunnerDispatchReceipt:
    return RunnerDispatchReceipt(
        dispatch_id=dispatch_id,
        job_id="job-1",
        runner_kind=RUNNER_KIND,
        runner_plugin_id=PLUGIN_ID,
        exec_handle_id=f"dispatch-{dispatch_id}",
        node_uuid="node-1",
        resource_id=CONTAINER_ID,
    )


@pytest.mark.parametrize("gpu_indices", [[0], []], ids=["gpu", "cpu"])
def test_v3_dispatch_claims_once_and_replays_same_exact_receipt(in_memory_cache, gpu_indices: list[int]) -> None:
    from backend.services.dispatch_v3 import (
        configure_dispatch_executor,
        dispatch_runner_envelope_v3,
    )

    calls: list[object] = []

    def executor(**kwargs):
        calls.append(kwargs)
        return _receipt()

    configure_dispatch_executor(executor)
    payload = _payload()
    payload["allocation"]["assignments"][0]["gpu_indices"] = gpu_indices
    first = dispatch_runner_envelope_v3(_Plugin(), payload)
    second = dispatch_runner_envelope_v3(_Plugin(), deepcopy(payload))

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
        "resource_id": CONTAINER_ID,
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
    from src.apps.plugin.core.invocation import (
        InvocationContextManager,
        create_invocation_context,
    )
    from backend.hooks import dispatch_runner_v3
    from backend.services.dispatch_v3 import configure_dispatch_executor
    from src.plugin_sdk.runtime import bind_plugin

    configure_dispatch_executor(lambda **_: _receipt())
    invocation = create_invocation_context(
        caller_plugin_id=caller_plugin_id,
        target_plugin_id=PLUGIN_ID,
        capability="plugin.api",
        callable_name="training.runner.dispatch.v3",
        actor_user_id=actor_user_id,
    )

    with InvocationContextManager(invocation), bind_plugin(_Plugin()):
        with pytest.raises(ValueError, match="caller|user|Scheduler|调用|身份"):
            dispatch_runner_v3(_payload())

    assert in_memory_cache.store == {}


def test_v3_hook_default_executor_happy_path_replays_without_second_container(
    in_memory_cache,
) -> None:
    from backend.hooks import dispatch_runner_v3
    from src.plugin_sdk.runtime import bind_plugin

    plugin = _DefaultExecutorPlugin()
    with bind_plugin(plugin):
        first = dispatch_runner_v3(_payload())
        second = dispatch_runner_v3(deepcopy(_payload()))

    assert second == first == _receipt().to_payload()
    assert plugin.dispatch_calls == [
        ("container", "create"),
        ("container", "start"),
    ]
    assert len(plugin.output_open_calls)==1
    assert plugin.node_actions==["plugin:training-runner-docker:follow"]*2


def test_old_node_rejects_matching_outputs_before_container_create(in_memory_cache):
    from backend.hooks import dispatch_runner_v3
    from backend.services.dispatch_v3 import RunnerLaunchArgumentError
    from src.plugin_sdk.runtime import bind_plugin

    plugin=_DefaultExecutorPlugin()
    probes=[]
    def old_node(actor,node,action,payload):
        probes.append((node,action,payload))
        return {"status":"failed","request_id":payload["request_id"]}
    plugin.host_dispatch_node_action=old_node
    payload=_payload();payload["job_spec"]["repro_bundle"]["artifact_outputs"]=[
        {"name":"weights","path":".","type":"model","required":True,"mode":"files","pattern_kind":"glob","pattern":"run_*.pt"}]
    with bind_plugin(plugin),pytest.raises(RunnerLaunchArgumentError,match="升级节点"):
        dispatch_runner_v3(payload)
    assert len(probes)==1 and probes[0][1]=="plugin:training-runner-docker:collect_manifest"
    assert plugin.dispatch_calls==[]


def test_registration_failure_retains_singleton_container_and_dispatch_claim(
    in_memory_cache,
) -> None:
    from backend.hooks import dispatch_runner_v3
    from backend.services import state_cache
    from backend.services.dispatch_v3 import RunnerDispatchUncertainError
    from src.plugin_sdk.runtime import bind_plugin

    plugin = _DefaultExecutorPlugin(fail_mode="registration_failure")
    with bind_plugin(plugin), pytest.raises(RunnerDispatchUncertainError, match="不确定"):
        dispatch_runner_v3(_payload())

    assert plugin.dispatch_calls == [
        ("container", "create"),
        ("container", "start"),
    ]
    assert state_cache.load_exec_state(f"dispatch-{DISPATCH_ID}")["container_id"]==CONTAINER_ID
    assert state_cache.load_dispatch_state(DISPATCH_ID) is not None
    assert state_cache.list_active_execs() == []


def test_registration_response_loss_keeps_committed_container(in_memory_cache) -> None:
    from backend.hooks import dispatch_runner_v3
    from backend.services import state_cache
    from src.plugin_sdk.runtime import bind_plugin

    plugin = _DefaultExecutorPlugin(fail_mode="registration_response_lost")
    with bind_plugin(plugin):
        result = dispatch_runner_v3(_payload())

    assert result == _receipt().to_payload()
    assert plugin.dispatch_calls == [
        ("container", "create"),
        ("container", "start"),
    ]
    assert state_cache.load_exec_state(f"dispatch-{DISPATCH_ID}") is not None


def test_v3_hook_default_executor_unknown_container_is_sticky_uncertain_and_keeps_redactions(
    in_memory_cache,
) -> None:
    from backend import event_handlers
    from backend.hooks import dispatch_runner_v3
    from backend.services.dispatch_v3 import RunnerDispatchUncertainError
    from src.plugin_sdk.runtime import bind_plugin

    plugin = _DefaultExecutorPlugin(fail_mode="missing_container_identity")
    with bind_plugin(plugin):
        with pytest.raises(RunnerDispatchUncertainError):
            dispatch_runner_v3(_payload())
        with pytest.raises(RunnerDispatchUncertainError):
            dispatch_runner_v3(deepcopy(_payload()))

    assert plugin.dispatch_calls == [("container", "create")]
    assert event_handlers._SECRET_REDACTIONS[f"dispatch-{DISPATCH_ID}"] == (
        b"plaintext-secret",
        b"tracking-secret",
        b"https://objects.invalid/code-secret",
    )


@pytest.mark.parametrize(
    "container_identity",
    (
        True,
        123,
        " container-1",
        "container-1 ",
        "container 1",
        "container\n1",
        "x" * 129,
    ),
)
def test_v3_hook_malformed_container_identity_is_sticky_uncertain(
    in_memory_cache,
    container_identity,
) -> None:
    from backend.hooks import dispatch_runner_v3
    from backend.services.dispatch_v3 import RunnerDispatchUncertainError
    from src.plugin_sdk.runtime import bind_plugin

    plugin = _DefaultExecutorPlugin(container_identity=container_identity)
    with bind_plugin(plugin):
        with pytest.raises(RunnerDispatchUncertainError):
            dispatch_runner_v3(_payload())
        with pytest.raises(RunnerDispatchUncertainError):
            dispatch_runner_v3(deepcopy(_payload()))

    assert plugin.dispatch_calls == [("container", "create")]


def test_v3_hook_create_result_failure_after_accept_is_sticky_uncertain(
    in_memory_cache,
) -> None:
    from backend.hooks import dispatch_runner_v3
    from backend.services.dispatch_v3 import RunnerDispatchUncertainError
    from src.plugin_sdk.runtime import bind_plugin

    plugin = _DefaultExecutorPlugin(
        fail_mode="create_result_failure_after_accept"
    )
    with bind_plugin(plugin):
        with pytest.raises(RunnerDispatchUncertainError):
            dispatch_runner_v3(_payload())
        with pytest.raises(RunnerDispatchUncertainError):
            dispatch_runner_v3(deepcopy(_payload()))

    assert plugin.dispatch_calls == [("container", "create")]


def test_v3_hook_create_negative_ack_requires_exact_reconciliation(
    in_memory_cache,
) -> None:
    from backend.hooks import dispatch_runner_v3
    from backend.services.dispatch_v3 import RunnerDispatchUncertainError
    from src.plugin_sdk.runtime import bind_plugin

    plugin = _DefaultExecutorPlugin(fail_mode="create_negative_ack")
    with bind_plugin(plugin):
        with pytest.raises(RunnerDispatchUncertainError):
            dispatch_runner_v3(_payload())
        with pytest.raises(RunnerDispatchUncertainError):
            dispatch_runner_v3(deepcopy(_payload()))

    assert plugin.dispatch_calls == [
        ("container", "create"),
    ]


def test_v3_hook_create_port_exception_is_sticky_uncertain(
    in_memory_cache,
) -> None:
    from backend.hooks import dispatch_runner_v3
    from backend.services.dispatch_v3 import RunnerDispatchUncertainError
    from src.plugin_sdk.runtime import bind_plugin

    plugin = _DefaultExecutorPlugin(fail_mode="create_dispatch_rejected")
    with bind_plugin(plugin):
        with pytest.raises(RunnerDispatchUncertainError):
            dispatch_runner_v3(_payload())
        with pytest.raises(RunnerDispatchUncertainError):
            dispatch_runner_v3(deepcopy(_payload()))

    assert plugin.dispatch_calls == [("container", "create")]


@pytest.mark.parametrize(
    "fail_mode",
    ("create_non_dict_response", "create_missing_request_id"),
)
def test_v3_hook_malformed_create_dispatch_response_is_sticky_uncertain(
    in_memory_cache,
    fail_mode,
) -> None:
    from backend.hooks import dispatch_runner_v3
    from backend.services.dispatch_v3 import RunnerDispatchUncertainError
    from src.plugin_sdk.runtime import bind_plugin

    plugin = _DefaultExecutorPlugin(fail_mode=fail_mode)
    with bind_plugin(plugin):
        with pytest.raises(RunnerDispatchUncertainError):
            dispatch_runner_v3(_payload())
        with pytest.raises(RunnerDispatchUncertainError):
            dispatch_runner_v3(deepcopy(_payload()))

    assert plugin.dispatch_calls == [("container", "create")]


def test_v3_default_executor_redaction_registration_failure_is_prelaunch_compensated(
    in_memory_cache,
    monkeypatch,
) -> None:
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
            dispatch_runner_v3(_payload())

    assert plugin.dispatch_calls == []


def test_v3_hook_default_executor_prestart_port_failure_drops_secret_material(
    in_memory_cache,
) -> None:
    from backend import event_handlers
    from backend.hooks import dispatch_runner_v3
    from backend.services import lifecycle
    from backend.services.dispatch_v3 import RunnerDispatchCompensatedError
    from src.plugin_sdk.runtime import bind_plugin

    handle_id = f"dispatch-{DISPATCH_ID}"
    plugin = _DefaultExecutorPlugin(fail_mode="prestart_event_failure")
    with bind_plugin(plugin):
        with pytest.raises(RunnerDispatchCompensatedError):
            dispatch_runner_v3(_payload())

    assert plugin.dispatch_calls == []
    assert handle_id not in event_handlers._SECRET_REDACTIONS
    assert handle_id not in lifecycle._RUNTIME_LAUNCH_SPECS


def test_runner_dispatch_receipt_is_exact_immutable_and_builds_fresh_payload() -> None:
    from src.plugin_sdk import workload

    assert "RunnerDispatchReceipt" in workload.__all__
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
            resource_id="container-1",
        )
    with pytest.raises(ValueError, match="runner_kind"):
        RunnerDispatchReceipt(
            dispatch_id=DISPATCH_ID,
            job_id="job-1",
            runner_kind="unknown",
            runner_plugin_id=PLUGIN_ID,
            exec_handle_id="exec-1",
            node_uuid="node-1",
            resource_id="container-1",
        )

    class _ReceiptSubclass(RunnerDispatchReceipt):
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
        lambda payload: payload.update({"runner_kind": "venv"}),
        lambda payload: payload["job_spec"].update({"job_id": "other-job"}),
        lambda payload: payload["allocation"].update({"job_id": "other-job"}),
    ),
)
def test_v3_dispatch_rejects_non_exact_envelope_before_claim(
    in_memory_cache,
    mutate,
) -> None:
    from backend.services.dispatch_v3 import dispatch_runner_envelope_v3

    payload = _payload()
    mutate(payload)

    with pytest.raises((TypeError, ValueError)):
        dispatch_runner_envelope_v3(_Plugin(), payload)
    assert in_memory_cache.store == {}


def test_v3_dispatch_rejects_dict_subclass_envelope_before_claim(
    in_memory_cache,
) -> None:
    from backend.services.dispatch_v3 import dispatch_runner_envelope_v3

    class _Envelope(dict):
        pass

    with pytest.raises(TypeError, match="精确 dict"):
        dispatch_runner_envelope_v3(_Plugin(), _Envelope(_payload()))
    assert in_memory_cache.store == {}


def test_v3_dispatch_rejects_malformed_public_dtos_before_claim(
    in_memory_cache,
    monkeypatch,
) -> None:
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
        nonlocal executor_calls
        executor_calls += 1
        executor_entered.set()
        assert release.wait(timeout=2)
        return _receipt()

    def worker() -> None:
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
    from backend.services.dispatch_v3 import dispatch_runner_envelope_v3

    payload = _payload()
    payload["actor_context"] = actor
    with pytest.raises((TypeError, ValueError), match="actor|user|superuser|caller|字段"):
        dispatch_runner_envelope_v3(_Plugin(), payload)
    assert in_memory_cache.store == {}


def test_v3_dispatch_compensated_failure_releases_claim_for_retry(in_memory_cache) -> None:
    from backend.services.dispatch_v3 import (
        RunnerDispatchCompensatedError,
        configure_dispatch_executor,
        dispatch_runner_envelope_v3,
    )

    attempts = 0

    def executor(**_):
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
    from backend.services.dispatch_v3 import (
        RunnerDispatchUncertainError,
        configure_dispatch_executor,
        dispatch_runner_envelope_v3,
    )

    calls = 0

    def executor(**_):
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
    from backend.services.dispatch_v3 import (
        RunnerDispatchUncertainError,
        configure_dispatch_executor,
        dispatch_runner_envelope_v3,
    )

    configure_dispatch_executor(lambda **_: _receipt(dispatch_id="b" * 64))
    with pytest.raises(RunnerDispatchUncertainError, match="receipt|回执|uncertain|不确定"):
        dispatch_runner_envelope_v3(_Plugin(), _payload())


def test_v3_dispatch_recovers_completed_receipt_from_exact_exec_state_after_marker_write_interrupt(
    in_memory_cache,
    monkeypatch,
) -> None:
    from backend.services import state_cache
    from backend.services.dispatch_v3 import (
        configure_dispatch_executor,
        dispatch_runner_envelope_v3,
    )

    calls = 0

    def executor(**_):
        nonlocal calls
        calls += 1
        state_cache.save_exec_state(
            f"dispatch-{DISPATCH_ID}",
            {
                "handle_id": f"dispatch-{DISPATCH_ID}",
                "container_id": CONTAINER_ID,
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
                "service_endpoints": [],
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
    from backend.services import state_cache
    from backend.services.lifecycle import (
        DockerDispatchUncertainError,
        LifecycleDeps,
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
            "container_id": "",
            "node_uuid": "node-1",
            "job_id": "job-1",
            "started_at_ms": True,
            "last_known_state": "unknown",
            "service_endpoints": [],
            "dispatch_id": DISPATCH_ID,
            "request_digest": "c" * 64,
        },
    )
    deps = LifecycleDeps(
        actor_context={},
        dispatch_docker_action=lambda *_: pytest.fail("不得重新派发 Docker"),
        get_node_operation_result=lambda *_: pytest.fail("不得轮询节点"),
        publish_event=lambda *_: None,
    )

    with pytest.raises(DockerDispatchUncertainError, match="exec state|执行身份|不一致"):
        do_launch(exec_handle_id, deps, exec_handle_id=exec_handle_id)


def test_v3_secret_resolution_failure_is_compensated_and_secret_free(
    in_memory_cache,
    monkeypatch,
) -> None:
    from backend import event_handlers
    from backend.services.dispatch_v3 import (
        RunnerDispatchCompensatedError,
        dispatch_runner_envelope_v3,
    )
    from src.plugin_sdk import Log
    records=[]
    canary="private-provider-canary-without-token-prefix-929356"

    def fail_before_prepare(*_args, **_kwargs):
        raise RuntimeError(canary)

    monkeypatch.setattr(event_handlers, "_inject_secret_env_vars", fail_before_prepare)

    sink=Log.add(lambda message: records.append(str(message)),level="ERROR")
    try:
        with pytest.raises(RunnerDispatchCompensatedError) as exc_info:
            dispatch_runner_envelope_v3(_Plugin(), _payload())
    finally:
        Log.remove(sink)

    assert "plaintext-secret" not in str(exc_info.value)
    assert "plaintext-secret" not in repr(in_memory_cache.store)
    assert canary not in str(exc_info.value) and canary not in repr(in_memory_cache.store)
    assert records and canary not in "\n".join(records)
    assert any("phase=prepare.secret_env" in m and "code=secret_provider_error" in m and "error=RuntimeError" in m for m in records)
    assert not any(
        namespace == "dispatch_state"
        for namespace, _ in in_memory_cache.store
    )


def test_v3_prepare_failure_log_identifies_safe_stage_without_payload(
    in_memory_cache,
    monkeypatch,
) -> None:
    from backend import event_handlers
    from backend.services import dispatch_v3
    from backend.services.dispatch_v3 import RunnerDispatchCompensatedError

    messages: list[str] = []

    def fail_tracking(*_args, **_kwargs):
        raise PermissionError("must-not-be-logged")

    monkeypatch.setattr(
        event_handlers,
        "_inject_secret_env_vars",
        lambda _plugin, payload: (payload, ()),
    )
    monkeypatch.setattr(event_handlers, "_inject_tracking_env_vars", fail_tracking)
    monkeypatch.setattr(dispatch_v3.Log, "error", messages.append)

    with pytest.raises(RunnerDispatchCompensatedError):
        dispatch_v3.dispatch_runner_envelope_v3(_Plugin(), _payload())

    assert len(messages) == 1
    assert "phase=prepare.tracking_env" in messages[0]
    assert "error=PermissionError" in messages[0]
    assert "must-not-be-logged" not in messages[0]


def test_v3_prepare_cache_write_failure_drops_raw_runtime_secret_spec(
    in_memory_cache,
    monkeypatch,
) -> None:
    from _docker_helpers import make_allocation, make_job_spec
    from backend.services import lifecycle, state_cache
    from backend.services.lifecycle import LifecycleDeps, do_prepare

    handle_id = f"dispatch-{DISPATCH_ID}"
    deps = LifecycleDeps(
        actor_context={},
        dispatch_docker_action=lambda *_: pytest.fail("不得调用节点"),
        get_node_operation_result=lambda *_: pytest.fail("不得轮询节点"),
        publish_event=lambda *_: None,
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


def _started_docker_lifecycle(*, cleanup_succeeds: bool):
    from backend.services.lifecycle import LifecycleDeps

    calls = []

    def dispatch(_actor, _node_uuid, resource, operation, _payload):
        calls.append((resource, operation))
        return {"request_id": f"req-{operation}"}

    def result(_actor, request_id):
        if request_id == "req-create":
            return {"status": "completed", "result": {"container_id": "container-1"}}
        if request_id == "req-remove" and not cleanup_succeeds:
            return {"status": "failed", "error": "cleanup unavailable"}
        return {"status": "completed", "result": {}}

    return (
        LifecycleDeps(
            actor_context={},
            dispatch_docker_action=dispatch,
            get_node_operation_result=result,
            publish_event=lambda *_: None,
        ),
        calls,
    )


def test_v3_docker_provisional_state_save_failure_does_not_start_or_remove_container(
    in_memory_cache,
    monkeypatch,
) -> None:
    from _docker_helpers import make_allocation, make_job_spec
    from backend.services import state_cache
    from backend.services.lifecycle import DockerDispatchUncertainError, do_launch, do_prepare

    deps, calls = _started_docker_lifecycle(cleanup_succeeds=True)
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

    with pytest.raises(DockerDispatchUncertainError, match="启动前身份持久化未确认"):
        do_launch(
            prep.handle_id,
            deps,
            exec_handle_id=f"dispatch-{DISPATCH_ID}",
        )

    assert calls==[("container","create")]
    assert state_cache.load_prep_state(prep.handle_id) is not None
    assert state_cache.load_exec_state(prep.handle_id) is None


def test_v3_docker_final_state_save_failure_preserves_started_container(
    in_memory_cache,
    monkeypatch,
) -> None:
    from _docker_helpers import make_allocation, make_job_spec
    from backend.services import state_cache
    from backend.services.lifecycle import (
        DockerDispatchUncertainError,
        do_launch,
        do_prepare,
    )

    deps, calls = _started_docker_lifecycle(cleanup_succeeds=False)
    prep = do_prepare(
        make_job_spec(),
        make_allocation(),
        deps,
        handle_id=f"dispatch-{DISPATCH_ID}",
        dispatch_id=DISPATCH_ID,
        request_digest="c" * 64,
    )
    original=state_cache.save_exec_state
    def fail_final(handle,state):
        if state.get("launch_phase")=="started":
            raise RuntimeError("final state unavailable")
        return original(handle,state)
    monkeypatch.setattr(state_cache,"save_exec_state",fail_final)

    with pytest.raises(DockerDispatchUncertainError, match="最终执行状态持久化未确认"):
        do_launch(
            prep.handle_id,
            deps,
            exec_handle_id=f"dispatch-{DISPATCH_ID}",
        )

    assert calls==[("container","create"),("container","start")]
    assert state_cache.load_exec_state(prep.handle_id)["launch_phase"]=="created"
    assert state_cache.load_prep_state(prep.handle_id) is not None


def test_v3_docker_create_port_exception_retains_prep_state_and_is_uncertain(
    in_memory_cache,
) -> None:
    from _docker_helpers import make_allocation, make_job_spec
    from backend.services import state_cache
    from backend.services.lifecycle import (
        DockerDispatchError,
        DockerDispatchUncertainError,
        LifecycleDeps,
        do_launch,
        do_prepare,
    )

    deps = LifecycleDeps(
        actor_context={},
        dispatch_docker_action=lambda *_: (_ for _ in ()).throw(
            DockerDispatchError("create dispatch rejected")
        ),
        get_node_operation_result=lambda *_: {},
        publish_event=lambda *_: None,
    )
    prep = do_prepare(
        make_job_spec(),
        make_allocation(),
        deps,
        handle_id=f"dispatch-{DISPATCH_ID}",
        dispatch_id=DISPATCH_ID,
        request_digest="c" * 64,
    )

    with pytest.raises(DockerDispatchUncertainError, match="unconfirmed"):
        do_launch(
            prep.handle_id,
            deps,
            exec_handle_id=f"dispatch-{DISPATCH_ID}",
        )

    assert state_cache.load_prep_state(prep.handle_id) is not None
    assert state_cache.load_exec_state(prep.handle_id) is None


def test_v3_docker_create_without_resource_identity_is_uncertain(
    in_memory_cache,
) -> None:
    from _docker_helpers import make_allocation, make_job_spec
    from backend.services.lifecycle import (
        DockerDispatchUncertainError,
        LifecycleDeps,
        do_launch,
        do_prepare,
    )

    deps = LifecycleDeps(
        actor_context={},
        dispatch_docker_action=lambda *_: {"request_id": "req-create"},
        get_node_operation_result=lambda *_: {
            "status": "completed",
            "result": {"ok": True},
        },
        publish_event=lambda *_: None,
    )
    prep = do_prepare(
        make_job_spec(),
        make_allocation(),
        deps,
        handle_id=f"dispatch-{DISPATCH_ID}",
        dispatch_id=DISPATCH_ID,
        request_digest="c" * 64,
    )

    with pytest.raises(DockerDispatchUncertainError, match="identity|身份|不确定"):
        do_launch(
            prep.handle_id,
            deps,
            exec_handle_id=f"dispatch-{DISPATCH_ID}",
        )


def test_v3_docker_create_timeout_after_request_id_is_uncertain(
    in_memory_cache,
) -> None:
    from _docker_helpers import make_allocation, make_job_spec
    from backend.services.lifecycle import (
        DockerDispatchUncertainError,
        LifecycleDeps,
        do_launch,
        do_prepare,
    )

    now = [0.0]
    deps = LifecycleDeps(
        actor_context={},
        dispatch_docker_action=lambda *_: {"request_id": "req-create"},
        get_node_operation_result=lambda *_: {"status": "pending"},
        publish_event=lambda *_: None,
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

    with pytest.raises(DockerDispatchUncertainError, match="unconfirmed"):
        do_launch(
            prep.handle_id,
            deps,
            exec_handle_id=f"dispatch-{DISPATCH_ID}",
        )


def test_v3_docker_start_failure_preserves_container_for_reconciliation(
    in_memory_cache,
) -> None:
    from _docker_helpers import make_allocation, make_job_spec
    from backend.services import state_cache
    from backend.services.lifecycle import (
        DockerDispatchError,
        DockerDispatchUncertainError,
        LifecycleDeps,
        do_launch,
        do_prepare,
    )

    operations = []

    def dispatch(_actor, _node_uuid, _resource, operation, _payload):
        operations.append(operation)
        if operation == "remove":
            raise RuntimeError("cleanup port unavailable")
        return {"request_id": f"req-{operation}"}

    def result(_actor, request_id):
        if request_id == "req-create":
            return {
                "status": "completed",
                "result": {"container_id": "container-1"},
            }
        raise DockerDispatchError("start failed")

    deps = LifecycleDeps(
        actor_context={},
        dispatch_docker_action=dispatch,
        get_node_operation_result=result,
        publish_event=lambda *_: None,
    )
    prep = do_prepare(
        make_job_spec(),
        make_allocation(),
        deps,
        handle_id=f"dispatch-{DISPATCH_ID}",
        dispatch_id=DISPATCH_ID,
        request_digest="c" * 64,
    )

    with pytest.raises(DockerDispatchUncertainError, match="清理|不确定"):
        do_launch(
            prep.handle_id,
            deps,
            exec_handle_id=f"dispatch-{DISPATCH_ID}",
        )
    assert operations==["create","start"]
    assert state_cache.load_exec_state(prep.handle_id)["launch_phase"]=="start_uncertain"
    assert state_cache.load_prep_state(prep.handle_id) is not None


def test_v3_dispatch_cache_bounds_claim_and_keeps_receipt_seven_days(
    in_memory_cache,
) -> None:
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


def test_e146_docker_nested_rpc_rejection_is_recognized_and_formal_execution_stays_uncertain(
    in_memory_cache,
) -> None:
    """Recognize the nested rejection; formal singleton still needs cleanup proof."""
    from backend.hooks import dispatch_runner_v3
    from backend.services.dispatch_v3 import RunnerDispatchUncertainError
    from backend.services import state_cache
    from backend.services.lifecycle import LifecycleDeps, _DockerDispatchRejectedError, _dispatch_and_wait
    from src.plugin_sdk.runtime import bind_plugin

    class _NestedRejectPlugin(_DefaultExecutorPlugin):
        def host_get_node_operation_result(self, _actor, request_id):
            operation = self._request_operations[request_id]
            if operation == "create":
                return {
                    "status": "completed",
                    "result": {
                        "ok": True,
                        "result": {"ok": False, "message": "invalid container command"},
                    },
                }
            return super().host_get_node_operation_result(_actor, request_id)

    raw_plugin = _NestedRejectPlugin()
    deps=LifecycleDeps(actor_context={},dispatch_docker_action=raw_plugin.host_dispatch_docker_action,
        get_node_operation_result=raw_plugin.host_get_node_operation_result,publish_event=lambda *_:None)
    with pytest.raises(_DockerDispatchRejectedError,match="invalid container command"):
        _dispatch_and_wait(deps,{},"node-1",("container","create"),{},uncertain_after_dispatch_attempt=True)
    plugin = _NestedRejectPlugin()
    with bind_plugin(plugin):
        with pytest.raises(RunnerDispatchUncertainError,match="create and cleanup unconfirmed"):
            dispatch_runner_v3(_payload())
        with pytest.raises(RunnerDispatchUncertainError):
            dispatch_runner_v3(deepcopy(_payload()))
    assert plugin.dispatch_calls==[("container","create")]
    assert state_cache.load_prep_state(f"dispatch-{DISPATCH_ID}") is not None
    assert state_cache.load_exec_state(f"dispatch-{DISPATCH_ID}") is None
