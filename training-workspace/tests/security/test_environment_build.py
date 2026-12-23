"""Security regressions for the managed build/API trust boundary."""
import hashlib
import json
from types import SimpleNamespace
from uuid import uuid4

import pytest
from django.test import RequestFactory

def _receipt():
    from backend.services.environment import EnvironmentRecipe
    from test_environment import config

    recipe = EnvironmentRecipe.parse(config())
    job = str(uuid4()) + ":arm64:1"
    task = SimpleNamespace(fields={"builder_job_id": job, "arch": "arm64", "last_event_seq": 2})
    manifest = json.dumps({"schemaVersion": 2, "mediaType": "application/vnd.oci.image.manifest.v1+json",
                           "config": {"digest": "sha256:" + "a"*64}, "layers": [{"digest": "sha256:" + "b"*64}]})
    digest = "sha256:" + hashlib.sha256(manifest.encode()).hexdigest()
    refs = "minio-object://evidence/workspace/builds/" + digest[7:] + "/"
    result = {"job_id": job, "arch": "arm64", "event_seq": 4, "recipe_hash": recipe.digest,
              "stage": "已完成", "state": "succeeded", "digest": digest, "manifest": manifest,
              "registry_repository": "registry.test/tenon/ide", "image_ref": "registry.test/tenon/ide@" + digest,
              "base_digest": "sha256:" + "c"*64, "extension_digest": "sha256:" + "d"*64,
              "startup_digest": "sha256:" + hashlib.sha256(b"").hexdigest(), "scan": "clean",
              "sbom_ref": refs + "sbom.json", "scan_ref": refs + "scan.json", "lock_ref": refs + "packages.json"}
    return task, recipe, result


@pytest.mark.parametrize("field,value", [
    ("job_id", "wrong"), ("arch", "x86_64"), ("recipe_hash", "a"*64),
    ("event_seq", 1), ("state", "building"), ("scan", "dirty"),
    ("digest", "sha256:"+ "f"*64), ("manifest", "{}"),
    ("image_ref", "evil.test/tenon/ide:latest"),
    ("scan_ref", "minio-object://evidence/workspace/builds/different/scan.json"),
    ("lock_ref", "https://evil.test/secret"), ("startup_digest", "sha256:"+"e"*64),
])
def test_builder_receipt_rejects_cross_scope_tamper_and_unscanned_artifacts(field, value):
    from backend.services.environment_worker import verify_receipt, WorkspaceConflictError
    task, recipe, result = _receipt()
    assert verify_receipt(task, recipe, result) == result["digest"]
    with pytest.raises(WorkspaceConflictError):
        verify_receipt(task, recipe, result | {field: value})


def _request(url, admin):
    request = RequestFactory().get(url)
    request.context = None
    request.jwt_payload = SimpleNamespace(user_id=1, username="user", is_superuser=admin)
    return request


@pytest.mark.parametrize("endpoint", ["logs", "catalog", "detail"])
def test_build_feedback_enforces_system_admin_before_dependencies(monkeypatch, endpoint):
    from backend.api import environment_build as api
    monkeypatch.setattr(api.H, "plugin_service", lambda: pytest.fail("nonadmin reached build service"))
    if endpoint == "logs":
        response = api.environment_build_logs(_request("/?arch=arm64&attempt=1&cursor=0", False), str(uuid4()))
    elif endpoint == "detail":
        response = api.environment_build_detail(_request("/", False), str(uuid4()))
    else:
        response = api.environment_catalog(_request("/", False))
    assert response.status_code == 403


@pytest.mark.parametrize("query", [
    "arch=arm64&attempt=1&cursor=0&cursor=2",
    "arch=arm64&attempt=1&cursor=../../",
    "arch=arm64&attempt=1&cursor=129",
    "arch=arm64&attempt=-1&cursor=0",
    "arch=amd64&attempt=1&cursor=0",
])
def test_build_log_rejects_duplicate_unbounded_and_unknown_selectors(monkeypatch, query):
    from backend.api import environment_build as api
    monkeypatch.setattr(api.H, "plugin_service", lambda: pytest.fail("invalid query reached build service"))
    response = api.environment_build_logs(_request("/?" + query, True), str(uuid4()))
    assert response.status_code == 400


def test_build_logs_do_not_return_script_or_secret_text(monkeypatch):
    from backend.api import environment_build as api
    bid = str(uuid4())
    job = bid + ":arm64:1"
    row = SimpleNamespace(fields={"builder_job_id": job, "state": "building"})
    monkeypatch.setattr(api.H, "plugin_service", lambda: SimpleNamespace(ctx=SimpleNamespace(data=None)))
    monkeypatch.setattr(api, "EnvironmentBuildRepository",
                        lambda _data: SimpleNamespace(attempt=lambda *_args: row))
    monkeypatch.setattr(api, "builder_request", lambda *args, **kwargs: SimpleNamespace(
        status_code=200, text=json.dumps({"job_id": job, "lines": ["Bearer super-secret"], "next_cursor": 1, "done": False})))
    response = api.environment_build_logs(_request("/?arch=arm64&attempt=1&cursor=0", True), bid)
    assert response.status_code == 502
    assert b"super-secret" not in response.content


def test_unknown_build_detail_returns_not_found(monkeypatch):
    from backend.api import environment_build as api
    from test_v3_lifecycle import _host
    monkeypatch.setattr(api.H, "plugin_service", lambda: SimpleNamespace(ctx=_host().context()))
    response = api.environment_build_detail(_request("/", True), str(uuid4()))
    assert response.status_code == 404


def test_catalog_filter_preserves_only_curated_versions(monkeypatch):
    from backend.api import environment_build as api
    monkeypatch.setattr(api.H, "plugin_service", lambda: SimpleNamespace())
    calls = []
    def builder(*_args, **kwargs):
        calls.append(kwargs)
        return SimpleNamespace(status_code=200, text=json.dumps({"architectures":{
            "arm64":["4.150.0","4.128.0"], "loongarch64":[], "x86_64":["4.150.0"]}}))
    monkeypatch.setattr(api, "builder_request", builder)
    response = api.environment_catalog(_request("/?arch=arm64&kind=code_server&q=4.15&page=1", True))
    assert response.status_code == 200
    assert json.loads(response.content)["data"]["items"] == [{"arch":"arm64","version":"4.150.0"}]
    assert calls == [{"method":"GET","path":"/catalog"}]
