"""Host-level registration regression for training plugin contributions."""
from uuid import uuid4

import pytest


@pytest.mark.django_db(transaction=True)
def test_training_connector_host_registration_and_capabilities(monkeypatch):
    from src.apps.plugin.core.manager import PermissionNotApprovedError, PluginManager, plugin_manager
    from src.apps.plugin.core.registry import PluginRegistry
    from src.apps.plugin.core.loader import PluginLoader
    from src.apps.plugin.core.event_bus import EventBus

    # Other unit tests reset class singletons. The imported manager object stays
    # alive, so bind fresh isolated runtime components for this integration test.
    # The loader and manager must register into the *same* real registry.
    for cls, attribute in ((PluginRegistry, "_registry"), (PluginLoader, "_loader"), (EventBus, "_event_bus")):
        monkeypatch.setattr(cls, "_instance", None)
        monkeypatch.setattr(plugin_manager, attribute, cls())
    monkeypatch.setattr(PluginManager, "_instance", plugin_manager)
    assert plugin_manager.registry is PluginRegistry()
    # Isolate the process-wide Guard registry as well: earlier tests may register
    # the same plugin in a different loader. Restore it on test teardown.
    from src.apps.core.guard import registry as guard_registry
    monkeypatch.setattr(guard_registry, "_default_registry", None)
    from src.apps.plugin.permissions import get_manifest_approval_ids
    from src.apps.plugin.core.database import PluginModelRegistry
    from src.apps.workers.task_queue import get_handler, get_handler_owner
    from src.apps.plugin.core.invocation import InvocationContextManager, create_invocation_context
    from src.apps.plugin.core.definitions import is_registered_audit_action
    from src.apps.user_manager.models import User
    from src.apps.message.models import UserMessage
    from src.plugin_sdk.cache_namespace import CacheKey
    from src.plugin_sdk.runtime import bind_plugin, bind_context
    from src.plugin_sdk.errors import PluginPermissionError
    from src.tests.plugin_modules import resolve_plugin_dir
    from src.util.passwordUtils import encrypt_password

    enabled = []

    def enable(plugin_id):
        path = resolve_plugin_dir(plugin_id)
        manifest = plugin_manager._loader.load_manifest(str(path))
        record = plugin_manager._sync_manifest_to_db(manifest, path.name, sandbox_disabled=False)
        record.approved_permissions = get_manifest_approval_ids(manifest)
        record.status = "enabled"
        record.save(update_fields=["approved_permissions", "status", "updated_at"])
        try:
            adapter = plugin_manager.load_plugin(plugin_id)
        except PermissionNotApprovedError as exc:
            record.refresh_from_db()
            declared = get_manifest_approval_ids(record.manifest)
            assert set(exc.unapproved) <= set(declared)
            record.approved_permissions = declared
            record.status = "enabled"
            record.save(update_fields=["approved_permissions", "status", "updated_at"])
            adapter = plugin_manager.load_plugin(plugin_id)
        enabled.append(plugin_id)
        assert adapter is not None
        assert plugin_manager.registry.get_plugin(plugin_id) is adapter
        record.refresh_from_db()
        assert record.status == "enabled" and not record.error_message
        assert not record.sandbox_disabled
        assert set(record.approved_permissions) <= set(get_manifest_approval_ids(record.manifest))
        print("HOST_LOADED", plugin_id, flush=True)
        return adapter

    try:
        core = enable("training-core")
        cvat = enable("training-cvat")
        workspace = enable("training-workspace")
        from src.apps.plugin.core.realtime_stream_policy import StreamPolicyError
        core_policy = plugin_manager.registry.get_stream_authorization("training-core")
        workspace_policy = plugin_manager.registry.get_stream_authorization("training-workspace")
        project = str(uuid4())
        matched = core_policy.resolve(f"projects/{project}/telemetry", has_binding=True)
        assert matched.api_name == "training.project.telemetry.authorized"
        assert dict(matched.api_kwargs) == {"project_id": project}
        assert matched.lease_owner_plugin_id == "training-workspace"
        assert workspace_policy.resolve("admin/workspaces/telemetry").host_superuser
        with pytest.raises(StreamPolicyError):
            core_policy.resolve(f"experiments/{project}/telemetry", has_binding=True)
        from importlib import import_module
        from src.apps.plugin.core.definitions import PluginDefinitionError, update_plugin_settings
        from src.apps.plugin.models import PluginSettingDefinition
        from src.apps.setting.models import Settings

        key = "plugin.training-core.hf_endpoint_base"
        definition = PluginSettingDefinition.objects.get(key=key, active=True)
        assert {item["value"] for item in definition.ui["options"]} == {"", "https://huggingface.co", "https://hf-mirror.com"}
        assert definition.use_verify
        assert {"setting.define", "setting.read"} <= core.context.capability_set.permissions
        assert "setting.write" not in core.context.capability_set.permissions
        sources = import_module("plugins.training-core.backend.services.dataset_sources")
        errors = import_module("plugins.training-core.backend.exceptions")

        def unexpected_http(**kwargs):
            raise AssertionError("source construction must not access the network")

        with bind_plugin(core), bind_context(core._bound_sdk_context()):
            assert core.sdk_service.get_setting("hf_endpoint_base", "missing") == ""
            assert core.sdk_service.get_setting("plugin.training-workspace.max_workspaces_per_user", "blocked") == "blocked"
            with pytest.raises((PermissionError, PluginPermissionError)):
                core.sdk_service.set_setting("hf_endpoint_base", "https://hf-mirror.com")
            assert sources.build_source("hf", http=unexpected_http)._base_url == "https://huggingface.co"
            for value in ("https://huggingface.co", "https://hf-mirror.com", ""):
                update_plugin_settings({"plugin.training-core": {"hf_endpoint_base": value}})
                assert sources.build_source("hf", http=unexpected_http)._base_url == (value or "https://huggingface.co")
            for value in ("http://huggingface.co", "https://example.test", "https://huggingface.co/", "https://huggingface.co\n"):
                with pytest.raises(PluginDefinitionError):
                    update_plugin_settings({"plugin.training-core": {"hf_endpoint_base": value}})
            Settings.objects.filter(key=key).update(value="https://example.test")
            with pytest.raises(errors.ValidationError):
                sources.build_source("hf", http=unexpected_http)
            assert sources.build_source("modelscope", http=unexpected_http)._base_url == "https://www.modelscope.cn"
            update_plugin_settings({"plugin.training-core": {"hf_endpoint_base": ""}})
        print("HOST_HF_SETTINGS_OK", flush=True)
        components = plugin_manager.registry.get_all_frontend_components()["training-cvat"]
        widgets = {item["component_name"]: item for item in components if item["component_type"] == "widget"}
        assert set(widgets) == {"CvatProjectSettings", "CvatDatasetSourceProvider"}
        assert widgets["CvatProjectSettings"]["required_permission"] == "plugin.training-cvat.connection.read"
        assert widgets["CvatDatasetSourceProvider"]["required_permission"] == "plugin.training-cvat.import.read"
        assert widgets["CvatProjectSettings"]["props"]["training_project_settings_group"] == "cvat-connections"
        assert widgets["CvatDatasetSourceProvider"]["props"]["dataset_detail_import_source"] == "cvat"
        for handler in ("export", "poll", "import", "notify"):
            task = "training_cvat." + handler
            assert get_handler(task) is not None and get_handler_owner(task) == "training-cvat"
        assert PluginModelRegistry.get("training-cvat", "CvatImportRun") is not None
        assert PluginModelRegistry.get("training-core", "DatasetImportJob") is not None
        assert is_registered_audit_action("training-workspace", "training.workspace.connection_unstable", "TrainingWorkspace")
        ws_capabilities = workspace.context.capability_set
        traffic = next(grant for grant in ws_capabilities.cache_namespaces if grant.name == "traffic_alerts")
        assert traffic.operations == {"get", "add", "delete"}
        assert traffic.default_ttl_seconds == traffic.max_ttl_seconds == 600
        key = CacheKey({"workspace_id": str(uuid4()), "slot": "traffic_limited"})
        cache = workspace._bound_sdk_context().cache.namespace("traffic_alerts")
        assert cache.add(key=key, value="test-nonce", ttl_seconds=600)
        assert not cache.add(key=key, value="repeat", ttl_seconds=600)
        assert cache.get(key=key) == "test-nonce"
        cache.delete(key=key)
        assert cache.get(key=key) is None
        with pytest.raises(PluginPermissionError):
            cache.set(key=key, value="forbidden", ttl_seconds=1)
        print("HOST_CACHE_OK", flush=True)

        suffix = uuid4().hex[:8]
        password, salt = encrypt_password("IsolatedHostRegistration@2026")
        recipient = User.objects.create(userName="cvat-recipient-"+suffix, realName="CVAT test recipient",
            email=suffix+"@example.test", disable=False, isNewUser=False, password=password, passwordSalt=salt)
        other_password, other_salt = encrypt_password("IsolatedNonrecipient@2026")
        other = User.objects.create(userName="cvat-other-"+suffix, realName="CVAT nonrecipient",
            email="other-"+suffix+"@example.test", disable=False, isNewUser=False, password=other_password, passwordSalt=other_salt)
        for terminal, level in (("completed", "success"), ("failed", "error")):
            variables={"dataset_name": "host registration test", "version": "v1"}
            if terminal == "failed": variables["error_summary"]="safe validation summary"
            key=f"cvat-import-terminal:{uuid4()}"
            link_url=f"/plugins/training-cvat/projects/{uuid4()}/imports/{uuid4()}"
            invocation=create_invocation_context(caller_plugin_id="training-cvat", target_plugin_id="training-cvat",
                capability="plugin.worker", callable_name="training_cvat.notify", actor_user_id=recipient.id)
            with InvocationContextManager(invocation), bind_plugin(cvat), bind_context(cvat._bound_sdk_context()):
                for _ in range(2):
                    cvat.sdk_service.host_send_notification([recipient.id], category="import", template_key="import_"+terminal,
                        variables=variables, level=level, idempotency_key=key,
                        link_url=link_url)
        messages=UserMessage.objects.filter(user=recipient).select_related("message")
        assert messages.count()==2
        assert not UserMessage.objects.filter(user=other).exists()
        print("HOST_NOTIFICATION_OK", flush=True)
    finally:
        for plugin_id in reversed(enabled):
            plugin_manager.unload_plugin(plugin_id)
            assert plugin_manager.registry.get_stream_authorization(plugin_id) is None
