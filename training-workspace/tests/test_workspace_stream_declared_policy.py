"""Verify the global invalidation stream is explicitly host-admin guarded."""
from pathlib import Path
import pytest
import yaml
from src.apps.plugin.core.realtime_stream_policy import compile_stream_policies, StreamPolicyError

def test_workspace_global_telemetry_has_exact_host_admin_rule():
    manifest = yaml.safe_load((Path(__file__).resolve().parents[1] / "plugin.yaml").read_text())
    policies = compile_stream_policies(manifest["id"], manifest["stream_authorization"],
                                       allowed_api_names=frozenset(), allowed_lease_owners=frozenset())
    match = policies.resolve("admin/workspaces/telemetry")
    assert match.host_superuser and match.api_name is None and match.api_kwargs == ()
    assert policies.resolve("admin/workspaces/telemetry/other") is None
    with pytest.raises(StreamPolicyError):
        policies.resolve("admin/workspaces/telemetry", has_binding=True)
