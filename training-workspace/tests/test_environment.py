import pytest


def config():
    return {
        "code_server": "4.150.0", "architectures": ["arm64", "loongarch64"],
        "packages": [{"kind": "pip", "name": "numpy", "version": None}],
        "scripts": {"build": "", "startup": "", "timeout_seconds": 60},
        "resources": {"cpu_millicores": 2000, "memory_bytes": 8 << 30,
                      "disk_bytes": 20 << 30, "idle_timeout_seconds": 1800},
    }


def test_partial_publish():
    from backend.services.environment import (
        AppliedEnvironment, EnvironmentRecipe, EnvironmentResources, EnvironmentTarget,
        WorkspaceConflictError,
    )
    recipe = EnvironmentRecipe.parse(config())
    old = AppliedEnvironment("41", EnvironmentResources(1000, 4 << 30, 16 << 30, 900),
                             (EnvironmentTarget("loongarch64", "old", "41"),))
    args = dict(base_revision_id="41", revision_id="42", recipe=recipe,
                verified_artifacts={"arm64": "new"}, accepted_architectures=["arm64"],
                confirm_partial=True)
    for patch in ({"base_revision_id": "40"}, {"confirm_partial": False},
                  {"accepted_architectures": []}, {"verified_artifacts": {}}):
        with pytest.raises(WorkspaceConflictError):
            old.publish(**(args | patch))
    current = old.publish(**args)
    assert current.resolve("loongarch64") == (old.targets[0], recipe.resources)
    assert current.resolve("arm64")[0].artifact_id == "new"
    assert old.resources.memory_bytes == 4 << 30
    with pytest.raises(WorkspaceConflictError):
        current.resolve("x86_64")


def test_resource_change_reuses_recipe():
    from backend.services.environment import EnvironmentRecipe
    raw = config()
    first = EnvironmentRecipe.parse(raw)
    raw["resources"]["memory_bytes"] *= 2
    assert EnvironmentRecipe.parse(raw).digest == first.digest
    raw["scripts"]["startup"] = "true"
    assert EnvironmentRecipe.parse(raw).digest != first.digest


@pytest.mark.parametrize("patch", [
    {"unknown": True}, {"architectures": []}, {"architectures": ["arm64", "arm64"]},
    {"scripts": {"build": "", "startup": "", "timeout_seconds": False}},
    {"resources": dict(config()["resources"], disk_bytes=4097)},
    {"packages": [{"kind": "npm", "name": "--prefix", "version": None}]},
    {"packages": [{"kind": "pip", "name": n, "version": None} for n in ("a_b", "A-b")]},
])
def test_reject_invalid_environment(patch):
    from backend.services.environment import EnvironmentRecipe, WorkspaceValidationError
    with pytest.raises(WorkspaceValidationError):
        EnvironmentRecipe.parse(config() | patch)


def test_draft_save_conflict(monkeypatch):
    import test_v3_lifecycle as lifecycle
    from backend.repositories.environment import EnvironmentRepository, WorkspaceConflictError

    monkeypatch.setattr(lifecycle, "_LIFECYCLE_MODELS", ("WorkspaceEnvHead",))
    repo = EnvironmentRepository(lifecycle._host().context().data)
    assert repo.read()["draft_seq"] == 0
    saved = repo.save(1, 0, config())
    assert saved["draft_seq"] == 1
    assert repo.save(1, 0, config()) == saved
    changed = config() | {"code_server": "4.151.0"}
    with pytest.raises(WorkspaceConflictError):
        repo.save(2, 0, changed)
    assert repo.save(2, 1, changed)["draft_seq"] == 2
    assert repo.read()["draft"] == changed


def test_published_targets_follow_global_resources(monkeypatch):
    import hashlib
    from backend.exceptions import WorkspaceConflictError
    import test_v3_lifecycle as lifecycle
    from test_v3_image_rollout import _template_row
    from uuid import uuid4
    from backend.repositories.environment import EnvironmentRepository

    names = tuple("WorkspaceEnv" + s for s in ("Head", "Revision", "Target", "Build", "Attempt"))
    monkeypatch.setattr(lifecycle, "_LIFECYCLE_MODELS", names + ("WorkspaceRuntimeTemplateVersion",))
    host = lifecycle._host()
    repo = EnvironmentRepository(host.context().data)
    draft = repo.save(1, 0, config())
    models = host.gateway.declared_v3_models
    build, artifact = str(uuid4()), str(uuid4())
    row = _template_row(template_id=artifact, version=1, state="active")
    row["architectures_json"] = ["arm64"]
    manifest = b'{"schemaVersion":2,"layers":[]}'
    row["image_digest"] = "sha256:" + hashlib.sha256(manifest).hexdigest()
    from backend.services.environment import EnvironmentRecipe
    row.update(signature_ref="", release_key_id="", attestation_hash=None, origin="environment_builder",
               recipe_hash=EnvironmentRecipe.parse(config()).digest, scan_ref="minio-object://bucket/scan",
               lock_ref="minio-object://bucket/lock", startup_digest="sha256:"+ "a"*64,
               base_image_digest="sha256:"+"b"*64)
    models["WorkspaceRuntimeTemplateVersion"].rows.append(row)
    models["WorkspaceEnvBuild"].rows.append({
        "id": build, "input_hash": draft["draft_hash"], "state": "partial", "version": 1,
    })
    attempt_id = str(uuid4())
    for arch in ("arm64", "loongarch64"):
        models["WorkspaceEnvAttempt"].rows.append({
            "id": attempt_id if arch == "arm64" else str(uuid4()), "version": 1,
            "builder_job_id": "build-1", "build_id": build, "attempt": 1, "arch": arch,
            "state": "verifying" if arch == "arm64" else "failed",
        })
    result = dict(attempt_id=attempt_id, builder_job_id="build-1", artifact_id=artifact,
                  expected_digest=row["image_digest"])
    with pytest.raises(WorkspaceConflictError):
        repo.finish_build_attempt(**result, manifest=manifest + b" ")
    assert repo.finish_build_attempt(**result, manifest=manifest) == row["image_digest"]
    assert repo.finish_build_attempt(**result, manifest=manifest) == row["image_digest"]
    args = dict(actor_id=1, request_id=str(uuid4()), build_id=build, expected_hash=draft["draft_hash"],
                base_revision_id=None, accepted=["arm64"], confirm_partial=True)
    rid = repo.apply_verified(**args)
    assert repo.apply_verified(**args) == rid
    for seq in (2, 3, 4):
        raw = config()
        raw["resources"]["cpu_millicores"] = seq * 2000
        draft = repo.save(1, seq - 1, raw)
        rid = repo.apply_verified(actor_id=1, request_id=str(uuid4()), build_id=None,
                                  expected_hash=draft["draft_hash"], base_revision_id=rid,
                                  accepted=[], confirm_partial=False)
    target, resources = repo.current().resolve("arm64")
    assert resources.cpu_millicores == 8000
    assert target.artifact_id == artifact
    assert repo.published_digest(artifact, ["arm64"]) == row["image_digest"]
    with pytest.raises(WorkspaceConflictError):
        repo.published_digest(artifact, ["loongarch64"])
    assert [item["seq"] for item in repo.history()] == [4, 3, 2]
    rollback = dict(actor_id=1, request_id=str(uuid4()), base_revision_id=rid,
                    target_id=repo.history()[-1]["id"], expected_hash=draft["draft_hash"])
    restored = repo.rollback(**rollback)
    assert repo.rollback(**rollback) == restored
    assert repo.current().resources.cpu_millicores == 4000
    assert repo.current().resolve("arm64")[0].artifact_id == artifact


@pytest.mark.parametrize("fresh", [False, True, "invalid-profile"])
def test_build_dispatch_and_recovery(monkeypatch, fresh):
    import hashlib
    import json
    from types import SimpleNamespace
    from uuid import uuid4
    from test_v3_lifecycle import _host
    from test_v3_image_rollout import _template_row, _runtime_defaults
    from backend.repositories.environment import EnvironmentRepository
    from backend.repositories.environment_build import EnvironmentBuildRepository
    from backend.services.environment_worker import reconcile
    from backend.services.environment_actions import execute_change

    host = _host()
    data = host.context().data
    if not fresh:
        host.gateway.declared_v3_models["WorkspaceRuntimeTemplateVersion"].rows.append(
            _template_row(template_id=str(uuid4()), version=1, state="active"))
    env = EnvironmentRepository(data)
    draft = env.save(1, 0, config())
    command = dict(action="build", options={}, draft_hash=draft["draft_hash"],
                   base_revision_id=None, request_id=str(uuid4()))
    bid = execute_change(data, 1, command)
    assert execute_change(data, 1, command) == bid

    def send(**kwargs):
        job = kwargs["url"].split("/")[-1]
        arch = job.split(":")[1]
        raw = json.dumps({"schemaVersion": 2, "mediaType": "application/vnd.oci.image.manifest.v1+json",
                          "config": {"digest": "sha256:" + "b"*64}, "layers": [{"digest": "sha256:" + "c"*64}]})
        from backend.services.environment import EnvironmentRecipe
        digest = "sha256:" + hashlib.sha256(raw.encode()).hexdigest()
        evidence = "minio-object://bucket/workspace/builds/" + digest[7:] + "/"
        ok = arch == "arm64" or job.endswith(":2")
        result = dict(job_id=job, arch=arch, state="succeeded" if ok else "failed",
                      stage="已完成" if ok else "构建失败", event_seq=2,
                      recipe_hash=EnvironmentRecipe.parse(config()).digest, manifest=raw, digest=digest,
                      scan="clean", sbom_ref=evidence + "sbom.json", scan_ref=evidence + "scan.json",
                      lock_ref=evidence + "packages.json", extension_digest="sha256:"+"a"*64,
                      startup_digest="sha256:" + hashlib.sha256(b"").hexdigest(),
                      base_digest="sha256:" + "d"*64, registry_repository="registry.test/workspace/environment",
                      image_ref="registry.test/workspace/environment@" + digest)
        if fresh:
            result["runtime_profile"] = {"runtime_defaults_json": _runtime_defaults() if fresh is True else {},
                "config_schema_version": 1, "volume_schema_version": 1, "min_protocol_version": 1,
                "min_gateway_version": "1.0.0", "min_agent_version": "1.0.0"}
        return SimpleNamespace(status_code=200, text=json.dumps(result))

    monkeypatch.setattr("backend.services.environment_worker.workspace_runtime_host", lambda _plugin: SimpleNamespace(
        admit_runtime_image=lambda payload: {"admitted": True, "image_digest": payload["image_digest"],
          "architecture": payload["arch"], "repository": "registry.test/workspace/environment"}))
    plugin = SimpleNamespace(ctx=SimpleNamespace(data=data), host_authenticated_http_request=send)
    from datetime import datetime, timezone
    for task in host.gateway.declared_v3_models["WorkspaceEnvAttempt"].rows:
        task["created_at"] = datetime.now(timezone.utc)
    reconcile(plugin, {})
    jobs = EnvironmentBuildRepository(data)
    if fresh == "invalid-profile":
        assert jobs.latest()["state"] == "failed"
        assert any("可信运行参数" in (item["error"] or "") for item in jobs.latest()["attempts"])
        assert not host.gateway.declared_v3_models["WorkspaceRuntimeTemplateVersion"].rows
        return
    assert jobs.latest()["state"] == "partial", jobs.latest()
    first_revision = execute_change(data, 1, dict(command, action="apply", request_id=str(uuid4()),
                                 options=dict(build_id=bid, accepted=["arm64"], confirm_partial=True)))
    assert env.current().resolve("arm64")[1].memory_bytes == 8 << 30
    changed = config()
    changed["resources"]["cpu_millicores"] = 6000
    current_draft = env.save(1, draft["draft_seq"], changed)
    resource_revision = execute_change(data, 1, dict(command, action="apply", request_id=str(uuid4()),
        draft_hash=current_draft["draft_hash"], base_revision_id=first_revision,
        options=dict(build_id=None, accepted=[], confirm_partial=False)))
    jobs.retry(bid, "loongarch64", 1, current_draft["draft_hash"])
    assert len(jobs.tasks(bid)) == 1
    assert jobs.latest(draft=changed)["applies_to_draft"]
    for task in host.gateway.declared_v3_models["WorkspaceEnvAttempt"].rows:
        if task["state"] == "queued":
            task["created_at"] = datetime.now(timezone.utc)
    reconcile(plugin, {})
    assert jobs.latest()["state"] == "succeeded"
    supplement = dict(command, action="apply", request_id=str(uuid4()),
        draft_hash=current_draft["draft_hash"], base_revision_id=resource_revision,
        options=dict(build_id=bid, accepted=["arm64", "loongarch64"], confirm_partial=False))
    final_revision = execute_change(data, 1, supplement)
    assert env.current().resolve("loongarch64")[1].cpu_millicores == 6000
    assert env.current().resolve("arm64")[1].cpu_millicores == 6000
    from backend.exceptions import WorkspaceConflictError
    with pytest.raises(WorkspaceConflictError):
        execute_change(data, 1, dict(supplement, request_id=str(uuid4()), base_revision_id=final_revision))


@pytest.mark.parametrize("kind,pin,valid", [
    ("system", "2.43.0-1ubuntu7.3", True),
    ("system", "1:2.43.0-1ubuntu7.3+build~noble", True),
    ("system", "1:-unsafe", False), ("system", "1:2:3", False),
    ("system", "1:2/../foo", False), ("system", "1:2=3", False),
    ("system", "1:2 " , False), ("system", "1:" + "2"*127, False),
    ("pip", "1:2.0", False), ("npm", "1:2.0", False),
    ("extension", "1:2.0", False),
])
def test_system_only_epoch_pin_format(kind, pin, valid):
    from backend.services.environment import EnvironmentRecipe, WorkspaceValidationError
    name = "libstdc++6" if kind == "system" else "vendor.pkg"
    raw = config() | {"packages": [{"kind": kind, "name": name, "version": pin}]}
    if valid:
        EnvironmentRecipe.parse(raw)
    else:
        with pytest.raises(WorkspaceValidationError):
            EnvironmentRecipe.parse(raw)
