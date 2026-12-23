"""Real managed-image admission + Guard apply/rollback over isolated Panel HTTP.

Only the queued frozen build job is seeded to reuse an independently built
artifact; the real Panel Worker must independently fetch the builder receipt,
verify the manifest and evidence, request host admission and persist the
artifact. The Guard, repository, TLS and live registry verification are not
mocked. This helper refuses any database other than the explicitly isolated
portable integration fixture's SQLite file.
"""
from __future__ import annotations

import hashlib
import json
import re
from copy import deepcopy
from uuid import UUID, uuid4

_PREFIX = "/api/plugins/training-workspace/admin/environment"
_MARKER = "MANAGED_E2E_JSON="
_ISOLATION = """
import os
from pathlib import Path
import django
from django.conf import settings
if os.environ.get('SM_E2E_SQLITE_PATH') != '/runtime-db/panel.sqlite3':
    raise RuntimeError('not an isolated panel fixture')
if (settings.DATABASES['default']['ENGINE'] != 'django.db.backends.sqlite3'
        or str(settings.DATABASES['default']['NAME']) != '/runtime-db/panel.sqlite3'):
    raise RuntimeError('refusing non-isolated database')
if not Path('/runtime-db/panel.sqlite3').is_file():
    raise RuntimeError('isolated fixture database missing')
django.setup()
"""


def _inside(docker, panel, source, payload=None):
    code = _ISOLATION + "\nimport json\nargs=" + repr(payload or {}) + "\n" + source
    result = docker("exec", panel, "python", "-c", code)
    matches = [line[len(_MARKER):] for line in result.splitlines() if line.startswith(_MARKER)]
    if len(matches) != 1:
        raise RuntimeError("isolated managed builder fixture did not return one evidence record")
    return json.loads(matches[0])


def _enqueue(docker, panel, task_type):
    return _inside(docker, panel, """
from src.apps.workers.task_queue import TaskQueue
from uuid import uuid4
TaskQueue.enqueue(queue='default', task_type=args['task_type'], payload={},
                  idempotency_key='isolated-managed-acceptance:' + str(uuid4()))
print('MANAGED_E2E_JSON=' + json.dumps({'queued': True}))
""", {"task_type": task_type})


def accept_managed_builder(*, panel, worker, public_port, public_netloc, public_scheme,
                           authorization, docker, public_json, wait_until,
                           pool_id: str, job_id: str, image_digest: str,
                           repository: str, config: dict, recipe_hash: str,
                           actor_id: int = 501) -> str:
    """Return the real succeeded attempt ID for subsequent preview acceptance.

    `config` contains the exact frozen `code_server`, packages and scripts from
    the real prebuilt job plus requested architecture/resources. All changes
    target the caller's temporary Panel container and fixture database only.
    """
    build_id, arch, attempt = job_id.split(":")
    assert str(UUID(build_id)) == build_id and attempt == "1"
    assert arch in {"x86_64", "arm64", "loongarch64"} and config["architectures"] == [arch]
    assert re.fullmatch(r"sha256:[0-9a-f]{64}", image_digest)
    assert str(UUID(pool_id)) == pool_id
    recipe = {name: config[name] for name in ("code_server", "packages", "scripts")}
    canonical = json.dumps(recipe, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    assert hashlib.sha256(canonical.encode()).hexdigest() == recipe_hash
    if not worker:
        raise RuntimeError("isolated real Worker is required")

    # Load the exact operator-provisioned host policy (not plugin-supplied) and
    # place the matching credential into only the isolated plugin's secret vault.
    # No token contents are returned or emitted in logs/test arguments.
    _inside(docker, panel, """
from src.apps.core.runtime_control.models import RuntimePool
from src.apps.plugin.core.manager import plugin_manager
from src.apps.core.guard.models import GuardPolicyOverride
from src.apps.auth.service import is_super_admin_user
assert is_super_admin_user(args['actor_id']), 'fixture actor is not active super-admin'
assert RuntimePool.objects.filter(pk=args['pool_id']).exists(), 'fixture pool unavailable'
policy = json.loads(Path(settings.RUNTIME_MANAGED_IMAGE_POLICIES_FILE).read_text())['training-workspace']
assert policy['repository'] == args['repository'] and policy['pool_ids'] == [args['pool_id']], 'host policy scope differs'
assert policy['builder_origin'] == 'https://workspace-builder', 'fixture builder TLS origin differs'
assert Path(policy['ca_file']).is_file(), 'trusted builder CA missing'
token = Path(policy['token_file']).read_text().strip()
assert len(token) >= 32
plugin = plugin_manager.load_plugin('training-workspace').sdk_service
plugin.host_store_secret('environment','builder',token,metadata={'purpose':'isolated-real-builder-acceptance'})
kind='plugin:training-workspace/environment_change'
# Fixture-only confirmation policy keeps the genuine Guard confirmation/outbox
# path, without mutating any production approval configuration.
for risk in (1,2,3,4):
    GuardPolicyOverride.objects.update_or_create(kind_id=kind,risk=risk,defaults={'policy':{
        'outcome':'confirm','confirm_strength':'click','cooldown_seconds':0,'step_up_required':False}})
print('MANAGED_E2E_JSON='+json.dumps({'initialized':True}))
""", {"pool_id": pool_id, "repository": repository, "actor_id": actor_id})

    def api(path, method="GET", body=None, headers=None):
        status, payload, _ = public_json(public_port, path, host=public_netloc,
                                         scheme=public_scheme, method=method, body=body,
                                         headers={**authorization, **(headers or {})})
        return status, payload

    def snapshot():
        status, response = api(_PREFIX + "/draft")
        assert status == 200, f"environment draft HTTP {status}: {response.get('message')}"
        return response["data"]

    baseline = snapshot()
    if not baseline.get("active_revision_id"):
        _enqueue(docker, panel, "training_workspace.environment_legacy")
        wait_until(lambda: bool(snapshot().get("active_revision_id")), timeout=180,
                   label="isolated signed legacy baseline imported by Worker")
        baseline = snapshot()
    base_revision = baseline["active_revision_id"]

    def save(value):
        current = snapshot()
        status, result = api(_PREFIX + "/draft", "PUT", value,
                             {"If-Match": str(current["draft_seq"])})
        assert status == 200, f"save actual recipe HTTP {status}: {result.get('message')}"
        saved = result["data"]
        assert saved["draft_hash"]
        return saved

    saved = save(config)
    # Seed a queued attempt and frozen input only. It uses the exact externally
    # built job ID so the real builder can idempotently serve its result. The
    # application artifact, evidence, admission and succeeded state must all
    # come exclusively from the real Worker. No fake verified artifact.
    seeded = _inside(docker, panel, """
from src.apps.plugin.core.manager import plugin_manager
from src.apps.plugin.core.database import PluginModelRegistry
from uuid import uuid4, UUID
plugin=plugin_manager.load_plugin('training-workspace')
from importlib import import_module
recipe=import_module('plugins.training-workspace.backend.services.environment').EnvironmentRecipe.parse(args['config'])
assert recipe.digest == args['recipe_hash']
def model(name): return PluginModelRegistry.get('training-workspace', name)
head = model('WorkspaceEnvHead').objects.get(scope='global')
assert str(head.active_revision_id) == args['base_revision_id'] and head.draft_hash == args['draft_hash']
assert head.draft_json == args['config']
assert not model('WorkspaceEnvBuild').objects.filter(state='running').exists()
assert not model('WorkspaceEnvAttempt').objects.filter(builder_job_id=args['job_id']).exists()
assert not model('WorkspaceRuntimeTemplateVersion').objects.filter(image_digest=args['digest'],origin='environment_builder').exists()
bid=UUID(args['build_id'])
build=model('WorkspaceEnvBuild').objects.create(id=bid, base_revision_id=head.active_revision_id,
    draft_seq=head.draft_seq, input_json=args['config'], input_hash=head.draft_hash,
    architectures_json=[args['arch']], actor_id=args['actor_id'], state='running', request_id=uuid4(),
    idempotency_key='isolated-managed-build:'+str(bid))
attempt=model('WorkspaceEnvAttempt').objects.create(id=uuid4(), build_id=build.id, arch=args['arch'],
    attempt=1,state='queued',builder_job_id=args['job_id'],last_event_seq=0,stage='等待构建',
    idempotency_key=args['job_id'])
assert attempt.artifact_id is None and not attempt.image_digest
print('MANAGED_E2E_JSON='+json.dumps({'attempt_id':str(attempt.id)}))
""", {"base_revision_id": base_revision, "draft_hash": saved["draft_hash"], "config": config,
         "recipe_hash": recipe_hash, "build_id": build_id, "job_id": job_id, "arch": arch,
         "actor_id": actor_id, "digest": image_digest})
    attempt_id = seeded["attempt_id"]
    _enqueue(docker, panel, "training_workspace.environment")

    def built():
        status, result = api(_PREFIX + "/builds/" + build_id)
        assert status == 200, f"build detail HTTP {status}: {result.get('message')}"
        data = result["data"]
        if data["state"] in {"failed", "partial"}:
            raise RuntimeError("real managed Worker rejected builder evidence: " + str(data["attempts"][0].get("error")))
        if data["state"] != "succeeded":
            return False
        assert len(data["attempts"]) == 1 and data["attempts"][0]["digest"] == image_digest
        assert data["attempts"][0]["id"] == attempt_id
        return True

    wait_until(built, timeout=180, label="actual managed builder Worker admission")
    evidence = _inside(docker, panel, """
from src.apps.plugin.core.manager import plugin_manager
from src.apps.plugin.core.database import PluginModelRegistry
from src.apps.core.runtime_control.models import RuntimeManagedImageAdmission
plugin_manager.load_plugin('training-workspace')
row=RuntimeManagedImageAdmission.objects.get(owner_plugin_id='training-workspace',architecture=args['arch'],
    image_digest=args['digest'],repository=args['repository'],builder_job_id=args['job_id'],revoked_at__isnull=True)
assert row.recipe_hash == args['recipe_hash']
def model(name): return PluginModelRegistry.get('training-workspace', name)
attempt=model('WorkspaceEnvAttempt').objects.get(id=args['attempt_id'])
artifact=model('WorkspaceRuntimeTemplateVersion').objects.get(id=attempt.artifact_id)
assert attempt.state=='succeeded' and artifact.origin=='environment_builder' and artifact.image_digest==args['digest']
assert artifact.vulnerability_state=='clean' and artifact.verified_at and not artifact.signature_ref and not artifact.attestation_hash
assert all(ref.startswith('minio-object://') for ref in (artifact.scan_ref,artifact.sbom_ref,artifact.lock_ref))
print('MANAGED_E2E_JSON='+json.dumps({'artifact_id':str(artifact.id),'admission':True}))
""", {"arch": arch, "digest": image_digest, "job_id": job_id, "repository": repository,
         "recipe_hash": recipe_hash, "attempt_id": attempt_id})
    assert evidence["admission"]

    guard_ids = []

    def guarded(action, base, options):
        current = snapshot()
        command = {"action": action, "base_revision_id": base, "draft_hash": current["draft_hash"],
                   "request_id": str(uuid4()), "options": options}
        status, result = api(_PREFIX + "/changes", "POST", command,
                             {"Idempotency-Key": command["request_id"]})
        assert status == 202, f"Guard {action} HTTP {status}: {result.get('message')}"
        state = result["data"]
        assert state["state"] == "challenged" and state.get("guard_id"), f"Guard {action} did not yield confirmation"
        guard_ids.append(state["guard_id"])
        confirmed, response = api("/api/guard/confirm/" + state["guard_id"], "POST", {})
        assert confirmed == 200, f"Guard {action} confirm HTTP {confirmed}: {response.get('message')}"
        _enqueue(docker, panel, "guard.outbox.dispatch")
        finished = {}
        def terminal():
            code, report = api(_PREFIX + "/requests/" + command["request_id"])
            assert code in (200, 202), f"Guard request HTTP {code}"
            current_state = report["data"]
            if current_state["state"] == "failed":
                raise RuntimeError(f"actual Guard {action} failed: {current_state.get('error_code')}")
            if current_state["state"] == "succeeded":
                finished.update(current_state)
                return True
            return False
        wait_until(terminal, timeout=180, label=f"actual Guard {action} live image verification and commit")
        return finished["result_id"]

    applied = guarded("apply", base_revision, {"build_id": build_id, "accepted": [arch], "confirm_partial": False})
    active = snapshot()
    assert active["active_revision_id"] == applied
    assert any(t["arch"] == arch and t["image_digest"] == image_digest for t in active["targets"])
    assert active["history"][0]["resources"] == config["resources"]
    # Resource-only change and genuine rollback to a *managed* target both
    # require the live host verifier; no legacy-only shortcut counts here.
    resources_only = deepcopy(config)
    idle = resources_only["resources"]["idle_timeout_seconds"]
    resources_only["resources"]["idle_timeout_seconds"] = idle + 1 if idle < 86400 else idle - 1
    save(resources_only)
    revised = guarded("apply", applied, {"build_id": None, "accepted": [], "confirm_partial": False})
    assert snapshot()["history"][0]["resources"] == resources_only["resources"]
    restored = guarded("rollback", revised, {"target_id": applied})
    current = snapshot()
    assert current["active_revision_id"] == restored and current["history"][0]["resources"] == config["resources"]
    assert any(t["arch"] == arch and t["image_digest"] == image_digest for t in current["targets"])
    assert len(set(guard_ids)) == 3

    def guard_outbox_done():
        evidence = _inside(docker, panel, """
from src.apps.core.guard.models import GuardConfirmation, GuardOutbox
from src.apps.core.runtime_control.models import RuntimeManagedImageAdmission
confirmations=GuardConfirmation.objects.filter(id__in=args['guard_ids'],actor_user_id=args['actor_id'],
    status='succeeded',confirmed_at__isnull=False)
outboxes=GuardOutbox.objects.filter(guard_id__in=args['guard_ids'],action='confirm_execute',status='done')
assert RuntimeManagedImageAdmission.objects.filter(owner_plugin_id='training-workspace',architecture=args['arch'],
    image_digest=args['digest'],revoked_at__isnull=True).exists()
print('MANAGED_E2E_JSON='+json.dumps({'confirmed':confirmations.count(),'done':outboxes.count()}))
""", {"guard_ids": guard_ids, "actor_id": actor_id, "arch": arch, "digest": image_digest})
        return evidence == {"confirmed": 3, "done": 3}

    wait_until(guard_outbox_done, timeout=60, label="three genuine Guard confirmations and completed outbox entries")
    print(f"MANAGED_BUILDER_E2E actual_worker=verified digest={image_digest} arch={arch} "
          f"host_admission=true guard_apply=true resource_reuse=true managed_rollback=true attempt={attempt_id}")
    return attempt_id
