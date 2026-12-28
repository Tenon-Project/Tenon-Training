"""Install exact isolated host policy before the domain-specific Node tests."""
import pytest

@pytest.fixture(autouse=True)
def managed_docker_operator_policy(monkeypatch):
    from node_agent.plugins import identity_policy
    from runner_docker_host_policy_fixture import reviewed_fixture_policy
    monkeypatch.setattr(identity_policy,"_policy",None)
    identity_policy.install_reviewed_identity_policy(reviewed_fixture_policy())
