"""Review fixture for the venv runner's existing protected workload owner."""
import hashlib,json
import pytest
@pytest.fixture(autouse=True)
def protected_workload_operator_policy(monkeypatch):
    from node_agent.plugins import identity_policy
    raw=json.dumps({"schema":1,"release_sha256":"a"*64,"docker_profiles":[],
                "protected_workload_owners":["training-runner-venv"]}).encode()
    monkeypatch.setattr(identity_policy,"_policy",None)
    identity_policy.install_reviewed_identity_policy(identity_policy.parse_identity_policy(raw,
        expected_policy_sha256=hashlib.sha256(raw).hexdigest(),expected_release_sha256="a"*64))
