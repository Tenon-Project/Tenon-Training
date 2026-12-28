"""Host-owner authorization for source mutation ports; real migrated grants."""
from types import SimpleNamespace

import pytest
from django.db import OperationalError

from src.apps.plugin.core.sdk_adapter import PluginCapabilityGateway
from src.apps.plugin.core.source_mutation_policy import require_source_mutation_owner
from src.apps.plugin.models import PluginSourceMutationGrant


pytestmark = pytest.mark.django_db

OWNER = "training-core"
PORTS = (
    ("edit_text", "source_edit.commit_git", "plugin.source.edit.commit", "Invalid code edit request"),
    ("add_files", "source_add.commit_git", "plugin.source.add.commit", "Invalid code upload request"),
)


@pytest.fixture(autouse=True)
def _real_migration_grants(db):
    from src.apps.plugin.tests.host_grant_policy_support import install_test_policy
    PluginSourceMutationGrant.objects.all().delete()
    install_test_policy(source=[{"owner_plugin_id": "training-core", "operation": op} for op in ("edit_text", "add_files")])
    assert set(PluginSourceMutationGrant.objects.values_list("owner_plugin_id", "operation")) == {
        (OWNER, "edit_text"), (OWNER, "add_files"),
    }


def _gateway(owner, permissions):
    plugin = SimpleNamespace(plugin_id=owner, context=SimpleNamespace(
        capability_set=None, permissions=frozenset(permissions)))
    return PluginCapabilityGateway(plugin, {})


@pytest.mark.parametrize("operation,method,permission,error", PORTS)
def test_migrated_source_owner_and_existing_permission_both_required(operation, method, permission, error):
    # Same permission declaration from another plugin grants no ownership.
    with pytest.raises(PermissionError, match="host owner grant"):
        _gateway("unapproved-scm-plugin", {permission}).call(method, {})
    with pytest.raises(PermissionError):
        _gateway(OWNER, set()).call(method, {})
    gateway = _gateway(OWNER, {permission})
    # Owner reaches the unchanged strict request validation; no Git or secret
    # IO takes place before this check.
    with pytest.raises(ValueError, match=error):
        gateway.call(method, {})
    PluginSourceMutationGrant.objects.filter(owner_plugin_id=OWNER, operation=operation).delete()
    with pytest.raises(PermissionError, match="host owner grant"):
        gateway.call(method, {})


def test_host_can_allocate_only_one_exact_source_operation_to_another_owner():
    assert set(PluginSourceMutationGrant.objects.values_list("owner_plugin_id", "operation")) == {
        (OWNER, "edit_text"), (OWNER, "add_files"),
    }
    approved = "host-reviewed-editor"
    PluginSourceMutationGrant.objects.create(owner_plugin_id=approved, operation="edit_text")
    gateway = _gateway(approved, {"plugin.source.edit.commit", "plugin.source.add.commit"})
    with pytest.raises(ValueError, match="Invalid code edit request"):
        gateway.call("source_edit.commit_git", {})
    with pytest.raises(PermissionError, match="host owner grant"):
        gateway.call("source_add.commit_git", {})
    with pytest.raises(PermissionError, match="Invalid source mutation grant"):
        require_source_mutation_owner(approved, "edit_text:any")
    with pytest.raises(PermissionError, match="host owner grant"):
        require_source_mutation_owner(approved + ":suffix", "edit_text")


def test_host_owner_database_failure_is_closed(monkeypatch):
    def unavailable(**_):
        raise OperationalError("database not available")
    monkeypatch.setattr(PluginSourceMutationGrant.objects, "filter", unavailable)
    with pytest.raises(PermissionError, match="host grant unavailable"):
        _gateway(OWNER, {"plugin.source.add.commit"}).call("source_add.commit_git", {})
