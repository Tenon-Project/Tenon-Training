"""Idempotent non-destructive import of already authenticated legacy release mappings."""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone
from uuid import NAMESPACE_URL, uuid5

from src.plugin_sdk.data import CreateRecord, DataFilter, DataQuery, DataSort, RecordKey, UpdateRecord

from ..constants import RUNTIME_RELEASE_SIGNATURE_REF_PREFIX
from ..exceptions import WorkspaceConflictError
from .runtime_defaults import validate_runtime_defaults

ARCH_ALIASES = {"amd64": "x86_64", "x86_64": "x86_64", "aarch64": "arm64",
                "arm64": "arm64", "loong64": "loongarch64", "loongarch64": "loongarch64"}
# Matches WorkspaceAccessService._environment_settings's pre-migration global
# private editor fallback exactly. Existing reservations and volumes are not changed.
LEGACY_GLOBAL_RESOURCES = {
    "cpu_millicores": 2000, "memory_bytes": 4 << 30,
    "disk_bytes": 20 << 30, "idle_timeout_seconds": 1800,
}
IMPORT_REQUEST_ID = str(uuid5(NAMESPACE_URL, "training-workspace/environment/legacy-v1"))
_DIGEST = re.compile(r"^sha256:[a-f0-9]{64}$")
_HASH = re.compile(r"^[a-f0-9]{64}$")


def canonical_arch(arch):
    try:
        return ARCH_ALIASES[arch]
    except (KeyError, TypeError):
        raise WorkspaceConflictError("现有镜像包含未知架构")


def trusted_legacy(fields, arch=None, *, active_only=False):
    allowed = ("active",) if active_only else ("active", "deprecated")
    if (fields.get("rollout_state") not in allowed
            or fields.get("vulnerability_state") != "clean"
            or not fields.get("verified_at")
            or not _DIGEST.fullmatch(str(fields.get("image_digest", "")))
            or not _HASH.fullmatch(str(fields.get("attestation_hash") or ""))
            or not str(fields.get("signature_ref") or "").startswith(RUNTIME_RELEASE_SIGNATURE_REF_PREFIX)
            or not str(fields.get("sbom_ref") or "").startswith("minio-object://")
            or not str(fields.get("release_key_id") or "")
            or fields.get("origin") == "environment_builder"):
        return False
    architectures = fields.get("architectures_json")
    if type(architectures) is not list or not architectures:
        return False
    try:
        canonical = {canonical_arch(a) for a in architectures}
        validate_runtime_defaults(fields.get("runtime_defaults_json"))
    except Exception:
        return False
    return arch is None or canonical_arch(arch) in canonical


def _legacy_choices(source):
    candidates = source.repository("WorkspaceRuntimeTemplateVersion").list(DataQuery(
        filters=(DataFilter("rollout_state", "eq", "active"),),
        ordering=(DataSort("id"),), page_size=500,
    ))
    if candidates.total != len(candidates.records):
        raise WorkspaceConflictError("现有镜像过多，无法可靠迁移")
    choices = {}
    for row in candidates.records:
        fields = row.fields
        if fields.get("origin") == "environment_builder":
            continue
        if not trusted_legacy(fields, active_only=True):
            raise WorkspaceConflictError("现有启用镜像缺少有效验证记录，请先核验并修复旧版发行记录")
        for arch in {canonical_arch(item) for item in fields["architectures_json"]}:
            choices.setdefault(arch, []).append({"artifact_id": str(row.key.id),
                 "name": fields.get("name"), "version": fields.get("version"),
                 "image_digest": fields["image_digest"]})
    return [{"arch": arch, "artifacts": sorted(choice, key=lambda item:item["artifact_id"])}
            for arch, choice in sorted(choices.items())]


def _selection_hash(choices):
    return hashlib.sha256(json.dumps(choices, sort_keys=True, separators=(",", ":"),
                                     ensure_ascii=False).encode()).hexdigest()


def legacy_migration_status(data):
    """Show only verified candidate choices; no unauthenticated image accepted."""
    from ..repositories.environment import _head
    head = _head(data.repository("WorkspaceEnvHead"))
    if head is not None and head.fields.get("active_revision_id"):
        return {"state":"none", "candidates":[], "selection_hash":None, "message":None}
    try:
        choices = _legacy_choices(data)
    except WorkspaceConflictError as exc:
        return {"state":"blocked", "candidates":[], "selection_hash":None, "message":exc.message}
    return {"state":("none" if not choices else "choose" if any(len(i["artifacts"]) > 1 for i in choices) else "ready"),
            "candidates":choices, "selection_hash":_selection_hash(choices),
            "message":"请选择每种架构的原可信镜像；现有工作区及卷保持不变。" if any(len(i["artifacts"]) > 1 for i in choices) else None}


def seed_legacy_environment(data, actor_id, *, selected=None, expected_selection_hash=None):
    """Retain pre-existing image IDs and artifacts, invent no unavailable recipe."""
    from ..repositories.environment import _head
    if type(actor_id) is not int or actor_id <= 0:
        raise WorkspaceConflictError("迁移缺少审计身份")
    with data.transaction() as tx:
        heads = tx.repository("WorkspaceEnvHead")
        head = _head(heads)
        if head is not None and head.fields.get("active_revision_id"):
            if selected is not None:
                raise WorkspaceConflictError("旧版环境已经导入，请刷新")
            return str(head.fields["active_revision_id"])
        revisions = tx.repository("WorkspaceEnvRevision")
        if revisions.list(DataQuery(page_size=1)).total:
            raise WorkspaceConflictError("环境版本与生效指针不一致，请先修复")
        choices = _legacy_choices(tx)
        targets = {}
        if selected is not None:
            if (type(selected) is not dict or set(selected) != {item["arch"] for item in choices}
                    or expected_selection_hash != _selection_hash(choices)):
                raise WorkspaceConflictError("迁移候选已变化，请重新确认")
        for choice in choices:
            arch = choice["arch"]
            artifacts = choice["artifacts"]
            if selected is None:
                if len(artifacts) != 1:
                    raise WorkspaceConflictError(f"架构 {arch} 存在多个现有可信候选，请先消除歧义")
                artifact = artifacts[0]
            else:
                artifact = next((item for item in artifacts if item["artifact_id"] == selected[arch]), None)
                if artifact is None:
                    raise WorkspaceConflictError("所选旧版发行未通过验证")
            targets[arch] = (artifact["artifact_id"], artifact["image_digest"])
        if not targets:
            return None
        # Old release records do not encode code-server semver or package/script
        # recipe. Null means unavailable, never a guessed/default installation.
        configuration = {"code_server": None, "packages": None, "scripts": None,
                         "resources": dict(LEGACY_GLOBAL_RESOURCES),
                         "architectures": sorted(targets)}
        digest = hashlib.sha256(json.dumps(configuration, sort_keys=True, separators=(",", ":"),
                                           ensure_ascii=False).encode()).hexdigest()
        row = revisions.create(CreateRecord({
            "seq": 1, "kind": "import", "config_json": configuration,
            "config_hash": digest, "actor_id": actor_id, "request_id": IMPORT_REQUEST_ID,
            "applied_at": datetime.now(timezone.utc),
        }), idempotency_key="revision:"+IMPORT_REQUEST_ID)
        rid = str(row.key.id)
        target_repo = tx.repository("WorkspaceEnvTarget")
        for arch, (artifact, image_digest) in sorted(targets.items()):
            target_repo.create(CreateRecord({
                "revision_id": rid, "arch": arch, "artifact_id": artifact,
                "source_revision_id": rid, "selection": "imported", "image_digest": image_digest,
            }), idempotency_key=f"target:{rid}:{arch}")
        if head is None:
            created = heads.create(CreateRecord({
                "scope": "global", "active_revision_id": rid, "updated_by": actor_id,
                "draft_seq": 0, "draft_json": {}, "draft_hash": digest,
            }), idempotency_key="workspace-env:global")
            if str(created.fields.get("active_revision_id")) != rid:
                raise WorkspaceConflictError("迁移过程中环境草稿已更新，请重试")
        else:
            heads.update(head.key, UpdateRecord({"active_revision_id": rid}),
                         expected_version=head.version)
        return rid


def reconcile_legacy(plugin, payload):
    if payload != {}:
        raise ValueError("legacy environment worker expects an empty payload")
    from ..repositories.environment import EnvironmentRepository
    data = plugin.ctx.data
    if EnvironmentRepository(data).read()["active_revision_id"]:
        return {"status": "current"}
    actor = int(plugin.host_get_system_audit_user_id())
    try:
        revision = seed_legacy_environment(data, actor)
    except WorkspaceConflictError as error:
        # Do not modify ambiguous records; administrative endpoint will surface
        # the exact conflict on a subsequent change attempt.
        return {"status": "blocked", "message": error.message}
    if revision:
        plugin.write_audit(actor, "training.workspace.environment.imported",
                           "TrainingWorkspace", json.dumps({"revision_id": revision}))
    return {"status": "imported" if revision else "empty", "revision_id": revision}
