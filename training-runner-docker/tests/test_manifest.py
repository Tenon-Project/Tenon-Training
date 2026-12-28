"""Tests for training-runner-docker manifest validation."""

import importlib
import importlib.util
import os
from pathlib import Path
import sys
import pytest
import yaml

PLUGIN_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MANIFEST_PATH = os.path.join(PLUGIN_DIR, "plugin.yaml")
_BACKEND_PACKAGE_NAME = "training_runner_docker_manifest_test_backend"


@pytest.fixture(scope="module")
def raw_manifest():
    with open(MANIFEST_PATH, "r", encoding="utf-8") as f:
        return yaml.safe_load(f)


@pytest.fixture(scope="module")
def backend_module():
    """Load this plugin's backend under a unique package name.

    Both Runner test directories contain a top-level ``backend`` package.  A
    session-wide ``import backend`` therefore makes the effective manifest
    depend on collection order and can combine declarations from two plugins.
    """
    package_dir = Path(PLUGIN_DIR) / "backend"
    spec = importlib.util.spec_from_file_location(
        _BACKEND_PACKAGE_NAME,
        package_dir / "__init__.py",
        submodule_search_locations=[str(package_dir)],
    )
    if spec is None or spec.loader is None:
        raise RuntimeError("无法加载 Docker Runner backend 测试包")
    module = importlib.util.module_from_spec(spec)
    sys.modules[_BACKEND_PACKAGE_NAME] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(_BACKEND_PACKAGE_NAME, None)
        raise
    return module


@pytest.fixture(scope="module")
def manifest(raw_manifest, backend_module):
    from src.plugin_sdk.hook_registry import HookRegistry

    hook_defs = HookRegistry.collect(backend_module)
    return HookRegistry.merge_with_yaml(hook_defs, raw_manifest, raw_manifest["id"])


def test_manifest_id(manifest):
    assert manifest["id"] == "training-runner-docker"


def test_manifest_name(manifest):
    assert "Docker" in manifest["name"]


def test_manifest_version(manifest):
    assert manifest["version"] == "0.1.1"
    from backend.runner import TrainingRunnerDocker
    assert TrainingRunnerDocker.version == manifest["version"]


def test_api_version(manifest):
    assert manifest.get("api_version") == 2
    assert manifest.get("sdk_version") == "^3.0"


def test_auto_enable_false(manifest):
    assert manifest.get("auto_enable") is False


def test_runtime_profile(manifest):
    runtime = manifest.get("runtime", {})
    assert runtime.get("profile") != "trusted_builtin"


def test_provides_runner_kinds_contains_docker(manifest):
    kinds = manifest.get("provides_runner_kinds", [])
    assert "docker" in kinds, "provides_runner_kinds must include 'docker'"


def test_provides_runner_kinds_only_docker(manifest):
    kinds = manifest.get("provides_runner_kinds", [])
    assert kinds == ["docker"], f"Expected exactly ['docker'], got {kinds}"


def test_dependencies_include_training_core(manifest):
    deps = manifest.get("dependencies", [])
    dep_ids = [d["id"] if isinstance(d, dict) else d for d in deps]
    assert "training-core" in dep_ids


def test_dependencies_do_not_reference_retired_scheduler_plugin(manifest):
    """调度器并入 training-core 后，runner 不得再依赖被删除的插件。"""
    deps = manifest.get("dependencies", [])
    dep_ids = [d["id"] if isinstance(d, dict) else d for d in deps]
    assert "training-scheduler" not in dep_ids


def test_permissions_declared(manifest):
    perm_names = {p["permission"] for p in manifest.get("permissions", [])}
    required = {
        "node.command",
        "plugin.realtime.publish",
        "plugin.artifact.upload",
        "worker.handler",
        "worker.enqueue",
        "plugin.api",
        "plugin.api:training-core.training.secrets.resolve_for_job",
        "plugin.api:training-core.training.tracking.start_run_for_job",
        "plugin.api:training-core.training.logs.store_chunk",
        "setting.define",
        "setting.read",
        "event.subscribe",
        "event.publish",
        "audit.define",
        "audit.write",
    }
    missing = required - perm_names
    assert not missing, f"Missing permissions: {missing}"
    assert not {"cache.read", "cache.write"} & perm_names


def test_runner_discovery_does_not_request_obsolete_registration_api(manifest):
    """Runner 由 KIND/manifest 自动发现，不得保留不存在的主动注册权限。"""
    perm_names = {p["permission"] for p in manifest.get("permissions", [])}
    assert "plugin.api:training-scheduler.training.runner.register" not in perm_names
    assert "plugin.api:training-scheduler.training.runner.unregister" not in perm_names


def test_audit_actions_declared(manifest):
    actions = {a["action"] for a in manifest.get("audit_actions", [])}
    expected = {
        "runner.docker.prepare",
        "runner.docker.launch",
        "runner.docker.signal",
        "runner.docker.cleanup",
        "runner.docker.state_change",
        "runner.docker.log_flushed",
    }
    missing = expected - actions
    assert not missing, f"Missing audit actions: {missing}"


def test_migrated_business_sections_not_kept_in_yaml(raw_manifest, manifest):
    for key in ("events", "audit_actions", "scheduler_jobs"):
        assert key not in raw_manifest
        assert manifest.get(key)


def test_events_subscribes_to_scheduler_dispatch(manifest):
    events = manifest.get("events", [])
    names = {e["name"] for e in events if isinstance(e, dict)}
    assert "training.scheduler.job.dispatched" in names
    assert "training.scheduler.job.cancel_requested" in names


def test_plugin_apis_declared(manifest):
    apis = {item["name"] for item in manifest.get("plugin_apis", [])}
    assert "training.runner.cleanup.replay" in apis
    assert "training.runner.dispatch.v3" in apis


def test_v3_dispatch_hook_is_registered_to_local_handler(manifest, backend_module):
    api = next(
        item
        for item in manifest["plugin_apis"]
        if item["name"] == "training.runner.dispatch.v3"
    )
    assert callable(api["handler"])
    assert api["handler"].__name__ == "dispatch_runner_v3"
    assert api["handler"].__module__ == f"{backend_module.__name__}.hooks"


def test_v3_dispatch_cache_namespace_contract_is_exact(raw_manifest):
    namespace = next(
        item
        for item in raw_manifest["cache_namespaces"]
        if item["name"] == "dispatch_state"
    )
    assert namespace == {
        "name": "dispatch_state",
        "operations": ["get", "set", "add", "delete"],
        "key_fields": [
            {"name": "dispatch_id", "type": "str", "max_length": 64},
        ],
        "default_ttl_seconds": 604800,
        "max_ttl_seconds": 604800,
        "max_value_bytes": 16384,
        "loss_tolerance": "recoverable",
        "recovery": "reprobe_from_node",
        "sensitive": False,
    }


def test_v3_dispatch_uses_sdk_sandbox_boundaries_only(raw_manifest):
    assert raw_manifest.get("disable_sandbox", False) is False
    for relative_path in (
        "backend/services/dispatch_v3.py",
        "backend/services/state_cache.py",
    ):
        source = (Path(PLUGIN_DIR) / relative_path).read_text(encoding="utf-8")
        assert "import redis" not in source
        assert "from redis" not in source
        assert "from apps." not in source
        assert "from plugins." not in source


def test_cleanup_replay_payload_rejects_unknown_fields(backend_module):
    hooks = importlib.import_module(f"{backend_module.__name__}.hooks")

    with pytest.raises(ValueError, match="unknown cleanup replay fields"):
        hooks._parse_cleanup_replay_payload({
            "job_id": "job-1",
            "node_uuid": "node-1",
            "container_id": "container-1",
            "surprise": True,
        })


def test_event_handlers_match_runner_class_methods(manifest):
    events = manifest.get("events", [])
    handlers = {
        e["handler"].__name__ if callable(e.get("handler")) else e.get("handler")
        for e in events
        if isinstance(e, dict)
    }
    assert "on_scheduler_job_dispatched" in handlers
    assert "on_scheduler_job_cancel_requested" in handlers


def test_scheduler_job_declared(manifest):
    jobs = manifest.get("scheduler_jobs", [])
    assert jobs == [{
        "id": "runner-docker-monitor-tick",
        "schedule": {"interval_seconds": 1},
        "task_type": "training_runner_docker.monitor_tick",
        "payload": {},
    }, {
        "id": "runner-docker-artifact-recovery",
        "schedule": {"interval_seconds": 30},
        "task_type": "training_runner_docker.recover_artifact_cleanup",
        "payload": {},
        "single_instance": True,
    }]


def test_icon_is_docker(manifest):
    icon = manifest.get("icon", {})
    assert icon.get("value") == "mdi-docker"


def test_icon_background(manifest):
    icon = manifest.get("icon", {})
    assert icon.get("background") == "#2496ED"


def test_i18n_zh_cn(manifest):
    i18n = manifest.get("i18n", {})
    zh = i18n.get("zh-CN", {})
    assert "Docker" in zh.get("name", "")


def test_i18n_en(manifest):
    i18n = manifest.get("i18n", {})
    en = i18n.get("en", {})
    assert "Docker" in en.get("name", "")
