"""Gang 执行成员注册、网络上报与资源绑定的持久化与权限校验。"""

from dataclasses import replace
from types import SimpleNamespace
from uuid import uuid4

import pytest

import training_core_test_factories as F


@pytest.mark.security
@pytest.mark.django_db(transaction=True)
def test_gang_member_registration_is_durable_and_bound_to_the_selected_node(monkeypatch):
    """成员注册限定调度调用方与已选节点，重复注册幂等且资源绑定唯一。"""
    import backend
    from backend.exceptions import Conflict, Forbidden, ValidationError
    from backend.repositories.job_queries import JobQueryRepository
    from backend.services import gang_executions as gang, tracking
    from backend.services.submission import SubmissionService

    F.bind_declared_worker_plugin(monkeypatch)
    F.make_user_pool(user_id=1, total="100")
    project = F.make_project(owner_user_id=1, pool_total="100")
    experiment = F.make_experiment(project_id=project.id)
    env = F.make_env_preset_version(project_id=project.id)
    nodes = [str(uuid4()), str(uuid4())]
    spec = replace(F.make_job_spec(
        project_id=project.id, experiment_id=experiment.id, env_version_id=env.id,
        gpu_count=1, runtime_seconds=600,
    ), node_constraint={"node_uuids": nodes})
    submitted = SubmissionService.submit(F.actor(1), spec)
    gang_id = str(uuid4())
    F.get_model("TrainingJob").objects.filter(id=submitted.job_id).update(
        state="allocating", runner_kind="docker", runner_exec_handle=gang._root_handle(gang_id),
    )
    data = tracking._data()
    monkeypatch.setattr(gang, "get_context", lambda: SimpleNamespace(data=data))
    caller = "other-plugin"
    monkeypatch.setattr(gang, "get_caller_plugin_id", lambda: caller)
    leases = []

    def issue(**request):
        """记录签发请求并返回递增的租约引用。"""
        leases.append(request)
        return SimpleNamespace(reference=f"lease-{len(leases)}")

    monkeypatch.setattr(backend, "_require_plugin", lambda: SimpleNamespace(host_issue_invocation_delegation=issue))
    request = {
        "job_id": submitted.job_id, "gang_id": gang_id,
        "members": [{"node_uuid": node, "dispatch_id": digest * 64}
                    for node, digest in zip(nodes, ("a", "b"), strict=True)],
    }
    with pytest.raises(Forbidden):
        gang.ensure_members(request)
    caller = "training-scheduler"
    with pytest.raises(Conflict):
        gang.ensure_members({**request, "members": [
            request["members"][0], {"node_uuid": str(uuid4()), "dispatch_id": "b" * 64},
        ]})
    issued = gang.ensure_members(request)
    gang.ensure_members(request)
    assert set(issued["members"]) == {"a" * 64, "b" * 64}
    assert len(leases) == 6
    assert F.get_model("TrainingGangExecution").objects.filter(job_id=submitted.job_id).count() == 2

    handle = "dispatch-" + "a" * 64
    job = JobQueryRepository(data).get(submitted.job_id)
    sample = {"source": nodes[0], "target": nodes[1], "connect_us": 1500, "throughput_kbps": 2_000_000}
    with pytest.raises(ValidationError):
        gang.record_network(job_id=submitted.job_id, gang_id=gang_id,
                            report={"ready": True, "links": [sample], "port": 29500, "owner_node": nodes[0]})
    reverse = {**sample, "source": nodes[1], "target": nodes[0]}
    gang.record_network(job_id=submitted.job_id, gang_id=gang_id,
                        report={"ready": True, "links": [sample, reverse], "port": 29500, "owner_node": nodes[0]})
    assert gang.job_network_report(data, job)["links"] == [sample, reverse]
    with pytest.raises(Conflict):
        gang.register(data, job, handle=handle, resource_id="container-a", node_uuid=nodes[1])
    root_attempt = tracking.ensure_attempt_for_job(
        F.actor(1), submitted.job_id, runner_exec_handle=gang._root_handle(gang_id),
        runner_kind="docker", state="running",
    )
    for _ in range(2):
        with F.sdk_call_context(caller_plugin_id="training-runner-docker",
                                callable_name="training.runner.execution.register"):
            assert tracking.api_register_runner_execution(
                job_id=submitted.job_id, exec_handle_id=handle, resource_id="container-a",
                node_uuid=nodes[0], runner_kind="docker",
            ) == {"runner_resource_id": "container-a"}
    root_row = F.get_model("TrainingJobAttempt").objects.get(pk=root_attempt["id"])
    assert root_row.runner_exec_handle == gang._root_handle(gang_id)
    assert root_row.runner_resource_id == ""
    with pytest.raises(Conflict):
        gang.register(data, job, handle=handle, resource_id="container-b", node_uuid=nodes[0])
    assert gang.list_active(data, page=1, page_size=500)["items"][0]["resource_id"] == "container-a"
    caller = "training-runner-docker"
    monkeypatch.setattr(gang, "get_actor_user_id", lambda **_: 20)
    with pytest.raises(Forbidden):
        gang.network_members(job_id=submitted.job_id, gang_id=gang_id)
    monkeypatch.setattr(gang, "get_actor_user_id", lambda **_: 1)
    assert gang.network_members(job_id=submitted.job_id, gang_id=gang_id) == sorted(nodes)
    gang.mark_terminal(data, job_id=submitted.job_id, handle=handle, resource_id="container-a")
    assert gang.list_active(data, page=1, page_size=500)["items"] == []
    assert gang.get(data, job_id=submitted.job_id, handle=handle)["state"] == "terminal"
