import json
from types import SimpleNamespace

import pytest
from django.test import RequestFactory


@pytest.mark.parametrize("verb", ["GET", "PUT"])
@pytest.mark.parametrize("user_id", [0, 2])
def test_draft_admin_only(verb, user_id):
    from backend.api.environment import environment_draft
    request = RequestFactory().generic(verb, "/admin/environment/draft")
    request.context = None
    request.jwt_payload = SimpleNamespace(user_id=user_id, username="user", is_superuser=False)
    request.data = {"is_superuser": True}
    response = environment_draft(request)
    assert response.status_code == 403
    assert "draft" not in json.loads(response.content)


def test_admin_draft_roundtrip(monkeypatch):
    import test_v3_lifecycle as lifecycle
    from test_environment import config
    from backend.api.environment import environment_draft, H
    monkeypatch.setattr(lifecycle, "_LIFECYCLE_MODELS", ("WorkspaceEnvHead", "WorkspaceEnvRevision", "WorkspaceEnvBuild", "WorkspaceRuntimeTemplateVersion"))
    plugin = SimpleNamespace(ctx=lifecycle._host().context())
    monkeypatch.setattr(H, "plugin_service", lambda: plugin)
    request = RequestFactory().put("/admin/environment/draft", HTTP_IF_MATCH='"0"')
    request.context = None
    request.jwt_payload = SimpleNamespace(user_id=1, username="admin", is_superuser=True)
    request.data = config()
    assert environment_draft(request).status_code == 200
    request.data["code_server"] = "4.152.0"
    assert environment_draft(request).status_code == 409
    request.method = "GET"
    assert json.loads(environment_draft(request).content)["data"]["draft"] == config()
