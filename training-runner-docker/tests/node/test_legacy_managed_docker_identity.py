"""Managed Docker identity compatibility and exact owner boundary."""
from dataclasses import asdict
from types import SimpleNamespace
from uuid import uuid4

import pytest
import sys
from src.tests.plugin_modules import REPOSITORY_ROOT

NODE_REPOSITORY_ROOT = REPOSITORY_ROOT / "node"
assert (NODE_REPOSITORY_ROOT / "node_agent").is_dir(), NODE_REPOSITORY_ROOT
if str(NODE_REPOSITORY_ROOT) not in sys.path:
    sys.path.insert(0, str(NODE_REPOSITORY_ROOT))

from node_agent.plugins.managed_docker_identity import (
    profile_for_owner, profile_for_labels,
)
from runner_docker_host_policy_fixture import PROFILE
from node_agent.plugins.docker_log_follow import DockerLogBinding, DockerFollowIntegrityError, validate_inspect
from node_agent.plugins.runtime_port import NodePluginRuntimePort
from node_agent.services.docker import DockerService
from utils.security import SecurityError


def _values():
    return dict(job_id=str(uuid4()), project_id=str(uuid4()),
                exec_handle_id="dispatch-"+"a"*64, generation=7)


def test_deployed_legacy_wire_and_private_binding_are_byte_compatible():
    values = _values()
    # Explicit deployed fixtures: changing an old label or persistent record
    # is a compatibility failure, not a way to satisfy the boundary checker.
    assert PROFILE.execution_labels(**values) == {
        "sm.training.plugin":"training-runner-docker",
        "sm.training.job_id":values["job_id"], "sm.training.project_id":values["project_id"],
        "sm.training.exec_handle_id":values["exec_handle_id"], "sm.training.attempt_generation":"7",
    }
    labels = PROFILE.execution_labels(**values)
    assert profile_for_labels(labels) == PROFILE and PROFILE.has_canonical_execution(labels)
    assert PROFILE.container_name(values["job_id"]) == "sm-train-"+values["job_id"]
    binding = DockerLogBinding(values["job_id"], values["project_id"], str(uuid4()),
        values["exec_handle_id"],"b"*64,"2026-01-01T00:00:00Z")
    assert set(asdict(binding)) == {"job_id","project_id","node_uuid","exec_handle_id","container_id","started_at"}
    for name, value in (("job_id", str(uuid4())),("project_id",str(uuid4())),
                         ("exec_handle_id","dispatch-"+"c"*64),("generation",8)):
        assert not PROFILE.matches_execution(labels, **(values | {name:value}))
    assert profile_for_labels(labels | {PROFILE.owner_label:"untrusted-plugin"}) is None
    with pytest.raises(SecurityError, match="host identity profile"):
        profile_for_owner("untrusted-plugin")


def test_other_signed_capability_cannot_open_old_managed_container_log():
    class Runtime:
        _plugin_id = PROFILE.owner
        def _require(self, value):
            assert value=="runtime.docker.logs"
        def _require_capability(self,value):
            assert value=="docker.logs.follow"
        def _safe_enabled(self, key, default):
            return key=="docker_manager"
    port=Runtime()
    NodePluginRuntimePort._require_docker_follow(port)
    port._plugin_id = "other-signed-plugin"
    with pytest.raises(SecurityError, match="host identity profile"):
        NodePluginRuntimePort._require_docker_follow(port)


def test_actual_docker_input_binding_checks_profile_owner_scope_and_mount(tmp_path):
    values=_values()
    node=str(uuid4())
    service=DockerService(None,host_config_getter=lambda:{"server":{"node_uuid":node},
        "plugin_runtime":{"data_root":str(tmp_path)}})
    binding={"node_uuid":node, **{k:v for k,v in values.items() if k!="generation"},
             "attempt_generation":values["generation"]}
    payload={"guarded_input_binding":binding,"labels":PROFILE.execution_labels(**values),
        "managed_workspace":{"workspace_id":values["job_id"]},
        "mounts":[{"type":"managed_workspace","source":"inputs","target":"/workspace/inputs","mode":"ro"}]}
    root, found, profile=service._guarded_input_binding(payload)
    assert root==tmp_path/".host_state"/PROFILE.owner and found==binding and profile==PROFILE
    wrong={"guarded_input_binding":binding|{"attempt_generation":8}}
    for altered in (wrong, {"labels":payload["labels"]|{PROFILE.owner_label:"other-signed-plugin"}},
                    {"labels":payload["labels"]|{PROFILE.job_label:str(uuid4())}},
                    {"mounts":[payload["mounts"][0]|{"mode":"rw"}]}):
        with pytest.raises(SecurityError):
            service._guarded_input_binding(payload|altered)
