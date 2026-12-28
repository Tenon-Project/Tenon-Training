"""旧协议兼容测试使用的独立宿主操作员政策（仅测试夹具）。"""
import hashlib,json
from node_agent.plugins.managed_docker_identity import ManagedDockerIdentityProfile
from node_agent.plugins import identity_policy

PROFILE = ManagedDockerIdentityProfile(
    owner="training-runner-docker", owner_label="sm.training.plugin",
    job_label="sm.training.job_id", project_label="sm.training.project_id",
    execution_label="sm.training.exec_handle_id", generation_label="sm.training.attempt_generation",
    container_name_prefix="sm-train-", log_capacity_config_key="training_docker_log_max_size_mib",
)
def reviewed_fixture_policy():
    from dataclasses import asdict
    raw=json.dumps({"schema":1,"release_sha256":"a"*64,"docker_profiles":[asdict(PROFILE)],
             "protected_workload_owners":[]}).encode()
    return identity_policy.parse_identity_policy(raw, expected_policy_sha256=hashlib.sha256(raw).hexdigest(),
                                                expected_release_sha256="a"*64)
