"""Runtime availability follows enabled, actually registered runners."""
from types import SimpleNamespace

import pytest
from django.test import Client

import training_core_test_factories as F
from training_core_test_security import bootstrap_super_admin


@pytest.mark.django_db(transaction=True)
def test_envpreset_http_uses_live_runner_registration(monkeypatch):
    from src.apps.plugin.core.registry import PluginRegistry
    from src.apps.plugin.models import Plugin

    user, token = bootstrap_super_admin(username="runner-availability")
    project = F.make_project(owner_user_id=user.id)
    version = F.make_env_preset_version(project_id=project.id, created_by_id=user.id)
    registry = PluginRegistry()
    original = registry.get_all_plugins
    registered = {
        "mock-registered-docker": SimpleNamespace(KIND="docker"),
        "mock-registered-venv": SimpleNamespace(KIND="venv"),
    }
    Plugin.objects.create(name="mock-registered-docker", status="disabled")
    Plugin.objects.create(name="mock-registered-venv", status="disabled")
    # Enabled database rows alone must not be confused with registered runtime instances.
    Plugin.objects.create(name="mock-unregistered", status="enabled")
    monkeypatch.setattr(PluginRegistry, "get_all_plugins", lambda self: {
        **{key: value for key, value in original().items() if key not in {
            "training-runner-docker", "training-runner-venv",
        }},
        **registered,
    })
    client = Client()
    headers = {"HTTP_AUTHORIZATION": f"Bearer {token}"}
    base = f"/api/plugins/training-core/projects/{project.id}/env-presets"
    version_url = f"/api/plugins/training-core/env-presets/{version.preset_id}/versions/create"

    def listing():
        response = client.get(base, **headers)
        assert response.status_code == 200, response.content
        return response.json()["data"]

    def create(kind):
        return client.post(
            base + "/create",
            {"name": f"NEW-{kind}", "kind": kind, "spec_json": {"image": "example:1"}},
            content_type="application/json", HTTP_IDEMPOTENCY_KEY=f"runner-{kind}", **headers,
        )

    def modify(kind):
        return client.post(
            version_url, {"kind": kind, "spec_json": {"image": "example:2"}},
            content_type="application/json", HTTP_IDEMPOTENCY_KEY=f"version-{kind}", **headers,
        )

    assert listing()["available_runner_kinds"] == []
    # Previously created presets remain readable even with all runners disabled.
    assert any(row["id"] == str(version.preset_id) for row in listing()["list"])
    assert create("docker").status_code == 400
    assert create("venv").status_code == 400
    assert modify("docker").status_code == 400

    Plugin.objects.filter(name="mock-registered-docker").update(status="enabled")
    assert listing()["available_runner_kinds"] == ["docker"]
    assert create("venv").status_code == 400
    assert create("docker").status_code == 201

    registered.pop("mock-registered-docker")
    assert listing()["available_runner_kinds"] == []
    assert modify("docker").status_code == 400
