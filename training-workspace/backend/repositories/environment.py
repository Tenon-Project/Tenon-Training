from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone

from src.plugin_sdk.data import CreateRecord, DataClient, DataFilter, DataQuery, DataSort, RecordKey, UpdateRecord

from ..exceptions import WorkspaceConflictError, WorkspaceNotFound
from ..services.environment import AppliedEnvironment, EnvironmentRecipe, EnvironmentResources, EnvironmentTarget, verify_image_manifest


def _head(repo):
    rows = repo.list(DataQuery(filters=(DataFilter("scope", "eq", "global"),), page=1, page_size=1))
    return rows.records[0] if rows.records else None


def _draft(row):
    if row is None:
        return {"draft_seq": 0, "draft": None, "draft_hash": "", "active_revision_id": None}
    return {
        "draft_seq": row.fields["draft_seq"],
        "draft": row.fields["draft_json"] or None,
        "draft_hash": row.fields["draft_hash"],
        "active_revision_id": row.fields.get("active_revision_id"),
    }


class EnvironmentRepository:
    def __init__(self, data: DataClient):
        self.data = data

    def read(self):
        return _draft(_head(self.data.repository("WorkspaceEnvHead")))

    def history(self):
        rows = self.data.repository("WorkspaceEnvRevision").list(DataQuery(
            ordering=(DataSort("seq", "desc"),), page_size=3,
        ))
        return tuple({
            "id": str(row.key.id), "seq": row.fields["seq"], "kind": row.fields["kind"],
            "applied_at": row.fields["applied_at"], "actor_id": row.fields["actor_id"],
            "resources": row.fields["config_json"]["resources"],
            "code_server": row.fields["config_json"]["code_server"],
        } for row in rows.records)

    @staticmethod
    def _resolve(source, revision_id):
        revision = source.repository("WorkspaceEnvRevision").get(key=RecordKey(revision_id))
        if revision is None:
            raise WorkspaceConflictError("环境版本不存在")
        rows = source.repository("WorkspaceEnvTarget").list(DataQuery(
            filters=(DataFilter("revision_id", "eq", revision_id),), page_size=3,
        ))
        if not rows.records or rows.total != len(rows.records):
            raise WorkspaceConflictError("架构映射不完整")
        return AppliedEnvironment(str(revision_id),
            EnvironmentResources.parse(revision.fields["config_json"]["resources"]),
            tuple(EnvironmentTarget(row.fields["arch"], str(row.fields["artifact_id"]),
                                    str(row.fields["source_revision_id"])) for row in rows.records))

    def current(self):
        head = self.read()
        if not head["active_revision_id"]:
            return None
        return self._resolve(self.data, head["active_revision_id"])

    def current_details(self):
        """Admin-facing exact active mapping and resource-only eligibility."""
        current = self.current()
        if current is None:
            return {"targets": [], "active_recipe_hash": None, "resource_only": False}
        head = self.read()
        revision = self.data.repository("WorkspaceEnvRevision").get(key=RecordKey(current.revision_id))
        try:
            active_recipe = EnvironmentRecipe.parse(revision.fields["config_json"])
        except Exception:
            active_recipe = None  # signed import lacks any exact recipe
        try:
            draft_recipe = EnvironmentRecipe.parse(head["draft"])
        except Exception:
            draft_recipe = None
        resource_only = bool(active_recipe and draft_recipe
            and active_recipe.digest == draft_recipe.digest
            and active_recipe.architectures == draft_recipe.architectures
            and active_recipe.resources != draft_recipe.resources)
        return {"targets": self._target_details(current), "active_recipe_hash": active_recipe.digest if active_recipe else None,
                "resource_only": resource_only}

    def _target_details(self, snapshot):
        targets = []
        for target in snapshot.targets:
            # Display the immutable pin even when a later scan blocks this artifact.
            # Admission still revalidates the artifact and source at actual start.
            rows = self.data.repository("WorkspaceEnvTarget").list(DataQuery(filters=(
                DataFilter("revision_id", "eq", snapshot.revision_id),
                DataFilter("arch", "eq", target.arch),
            ), page_size=1)).records
            digest = rows[0].fields.get("image_digest") if rows else None
            if not digest:
                try:
                    digest = self._target_digest(self.data, target)
                except WorkspaceConflictError:
                    digest = None
            source = self.data.repository("WorkspaceEnvRevision").get(key=RecordKey(target.source_revision_id))
            targets.append({"arch": target.arch, "artifact_id": target.artifact_id,
                            "source_revision_id": target.source_revision_id, "image_digest": digest,
                            "source_revision_seq": source.fields["seq"] if source else None,
                            "source_code_server": source.fields["config_json"].get("code_server") if source else None})
        return targets

    def revision_details(self, revision_id):
        recent = self.history()
        if not any(row["id"] == revision_id for row in recent):
            raise WorkspaceNotFound("环境版本不存在或已超出历史保留范围")
        row = self.data.repository("WorkspaceEnvRevision").get(key=RecordKey(revision_id))
        if row is None:
            raise WorkspaceNotFound("环境版本不存在")
        fields = row.fields
        snapshot = self._resolve(self.data, revision_id)
        return {"id":revision_id,"seq":fields["seq"],"kind":fields["kind"],
                "config":fields["config_json"],"config_hash":fields["config_hash"],
                "active_revision_id":self.read()["active_revision_id"],
                "targets":self._target_details(snapshot)}

    def artifact_digest(self, artifact_id, arch):
        """Resolve a published historical pin for in-flight starts, never arbitrary builds.

        A target references its immutable originating revision. History retention
        is an admin display limit, not a license to discard pins still needed by
        an architecture, running workspace or unresolved operation.
        """
        rows = self.data.repository("WorkspaceEnvTarget").list(DataQuery(filters=(
            DataFilter("artifact_id", "eq", artifact_id),
            DataFilter("arch", "eq", arch),
        ), page_size=1)).records
        if not rows:
            raise WorkspaceConflictError("镜像未应用于任何环境版本")
        row = rows[0]
        return self._target_digest(self.data, EnvironmentTarget(arch, artifact_id,
                                                   str(row.fields["source_revision_id"])))

    def published_digest(self, artifact_id, architectures):
        current = self.current()
        if current is None:
            raise WorkspaceConflictError("尚未应用工作区环境")
        for target in current.targets:
            if target.artifact_id != artifact_id or target.arch not in architectures:
                continue
            return self._target_digest(self.data, target)
        raise WorkspaceConflictError("当前环境没有匹配的已校验构建记录")

    def finish_build_attempt(self, *, attempt_id, builder_job_id, artifact_id, expected_digest, manifest):
        digest = verify_image_manifest(expected_digest, manifest)
        with self.data.transaction() as tx:
            attempts = tx.repository("WorkspaceEnvAttempt")
            row = attempts.get(key=RecordKey(attempt_id))
            if not row or not builder_job_id or row.fields.get("builder_job_id") != builder_job_id:
                raise WorkspaceConflictError("构建任务不匹配")
            if row.fields["state"] == "succeeded" and row.fields.get("image_digest") == digest and row.fields.get("artifact_id") == artifact_id:
                return digest
            if row.fields["state"] != "verifying":
                raise WorkspaceConflictError("构建任务不在校验阶段")
            artifact = tx.repository("WorkspaceRuntimeTemplateVersion").get(key=RecordKey(artifact_id))
            if (not artifact or artifact.fields["image_digest"] != digest
                    or row.fields["arch"] not in artifact.fields["architectures_json"]
                    or artifact.fields["vulnerability_state"] != "clean"
                    or artifact.fields.get("origin") != "environment_builder"
                    or not artifact.fields.get("verified_at")
                    or any(not artifact.fields.get(name) for name in ("recipe_hash", "scan_ref", "lock_ref", "sbom_ref", "startup_digest", "base_image_digest"))
                    or artifact.fields["rollout_state"] == "blocked"):
                raise WorkspaceConflictError("构建产物不可用")
            attempts.update(row.key, UpdateRecord({
                "state": "succeeded", "image_digest": digest, "artifact_id": artifact_id,
                "finished_at": datetime.now(timezone.utc),
            }), expected_version=row.version)
            return digest

    def apply_verified(self, *, actor_id, request_id, build_id, expected_hash,
                       base_revision_id, accepted, confirm_partial):
        with self.data.transaction() as tx:
            revisions = tx.repository("WorkspaceEnvRevision")
            existing = revisions.list(DataQuery(
                filters=(DataFilter("request_id", "eq", request_id),), page_size=1,
            ))
            if existing.records:
                previous = existing.records[0]
                if (previous.fields["actor_id"] != actor_id or previous.fields["config_hash"] != expected_hash
                        or previous.fields.get("build_id") != build_id):
                    raise WorkspaceConflictError("应用请求与已处理内容不一致")
                return str(previous.key.id)
            heads = tx.repository("WorkspaceEnvHead")
            head = _head(heads)
            if head is None or head.fields["draft_hash"] != expected_hash or head.fields.get("active_revision_id") != base_revision_id:
                raise WorkspaceConflictError("应用前配置已更新，请重新确认")
            draft = head.fields["draft_json"]
            recipe = EnvironmentRecipe.parse(draft)
            seq = 1
            artifacts = {}
            current = AppliedEnvironment("", recipe.resources, ())
            if base_revision_id:
                current = self._resolve(tx, base_revision_id)
                parent = revisions.get(key=RecordKey(base_revision_id))
                seq = parent.fields["seq"] + 1
            if build_id is None:
                if (not base_revision_id or accepted or
                        EnvironmentRecipe.parse(parent.fields["config_json"]).digest != recipe.digest
                        or parent.fields["config_json"]["architectures"] != draft["architectures"]):
                    raise WorkspaceConflictError("开发环境已变更，请重新构建")
                if current.resources == recipe.resources:
                    raise WorkspaceConflictError("资源配置没有变化")
            else:
                build = tx.repository("WorkspaceEnvBuild").get(key=RecordKey(build_id))
                if not build or build.fields["state"] not in ("partial", "succeeded"):
                    raise WorkspaceConflictError("构建结果不适用于当前配置")
                if build.fields["input_hash"] != expected_hash:
                    # Supplement a previously failed architecture without
                    # overwriting resource changes made since its build.
                    frozen = EnvironmentRecipe.parse(build.fields["input_json"])
                    if frozen.digest != recipe.digest or frozen.architectures != recipe.architectures:
                        raise WorkspaceConflictError("构建配方已变化，请重新构建")
                attempts = tx.repository("WorkspaceEnvAttempt").list(DataQuery(
                    filters=(DataFilter("build_id", "eq", build_id),), page_size=100,
                ))
                if attempts.total != len(attempts.records):
                    raise WorkspaceConflictError("构建尝试次数过多，请重新构建")
                latest = {}
                for attempt in attempts.records:
                    arch = attempt.fields["arch"]
                    if arch not in latest or latest[arch]["attempt"] < attempt.fields["attempt"]:
                        latest[arch] = attempt.fields
                if set(latest) != set(recipe.architectures):
                    raise WorkspaceConflictError("构建架构与草稿不一致")
                artifacts = {a: item["artifact_id"] for a, item in latest.items() if item["state"] == "succeeded"}
                active_artifacts = {item.arch: item.artifact_id for item in current.targets}
                if (artifacts and base_revision_id and current.resources == recipe.resources
                        and all(active_artifacts.get(arch) == artifact for arch, artifact in artifacts.items())
                        and EnvironmentRecipe.parse(parent.fields["config_json"]).digest == recipe.digest):
                    raise WorkspaceConflictError("所选镜像和资源配置已经生效")
                for arch, artifact in artifacts.items():
                    row = tx.repository("WorkspaceRuntimeTemplateVersion").get(key=RecordKey(artifact))
                    if not row or arch not in row.fields["architectures_json"] or row.fields["rollout_state"] == "blocked":
                        raise WorkspaceConflictError("镜像不可用")
                    digest = latest[arch].get("image_digest")
                    if (type(digest) is not str or not re.fullmatch(r"sha256:[0-9a-f]{64}", digest)
                            or row.fields["image_digest"] != digest or row.fields["vulnerability_state"] != "clean"):
                        raise WorkspaceConflictError("构建镜像摘要或扫描结果无效")
                    if (row.fields.get("origin") != "environment_builder"
                            or row.fields.get("recipe_hash") != recipe.digest or not row.fields.get("verified_at")
                            or any(not row.fields.get(name) for name in ("scan_ref", "lock_ref", "sbom_ref", "startup_digest", "base_image_digest"))):
                        raise WorkspaceConflictError("构建产物来源证据不完整")
                    if row.fields["rollout_state"] == "draft":
                        if row.fields.get("origin") != "environment_builder":
                            raise WorkspaceConflictError("构建镜像不是已校验的受管产物")
                        tx.repository("WorkspaceRuntimeTemplateVersion").update(row.key, UpdateRecord({
                            "rollout_state": "active", "published_at": datetime.now(timezone.utc),
                        }), expected_version=row.version)
            revision = revisions.create(CreateRecord({
                "seq": seq, "parent_id": base_revision_id, "build_id": build_id,
                "kind": "apply" if build_id else "resources", "config_json": draft,
                "config_hash": expected_hash, "actor_id": actor_id, "request_id": request_id,
                "applied_at": datetime.now(timezone.utc),
            }), idempotency_key="revision:" + request_id)
            rid = str(revision.key.id)
            targets = current.targets
            if build_id:
                targets = current.publish(
                    base_revision_id=base_revision_id or "", revision_id=rid, recipe=recipe,
                    verified_artifacts=artifacts, accepted_architectures=accepted,
                    confirm_partial=confirm_partial,
                ).targets
            for item in targets:
                artifact = tx.repository("WorkspaceRuntimeTemplateVersion").get(key=RecordKey(item.artifact_id))
                if (not artifact or artifact.fields["vulnerability_state"] != "clean"
                        or artifact.fields["rollout_state"] == "blocked"):
                    raise WorkspaceConflictError("架构镜像不可用")
                # Pin the digest in every immutable revision, including
                # inherited architectures and pure resource adjustments.
                selected_digest = latest[item.arch]["image_digest"] if item.arch in artifacts else self._target_digest(tx, item)
                if artifact.fields["image_digest"] != selected_digest:
                    raise WorkspaceConflictError("架构镜像摘要已变化")
                tx.repository("WorkspaceEnvTarget").create(CreateRecord({
                    "revision_id": rid, "arch": item.arch, "artifact_id": item.artifact_id,
                    "source_revision_id": item.source_revision_id,
                    "image_digest": selected_digest,
                    "selection": "built" if item.arch in artifacts else "inherited" if build_id else "reused",
                }), idempotency_key=f"target:{rid}:{item.arch}")
            heads.update(head.key, UpdateRecord({"active_revision_id": rid}), expected_version=head.version)
            return rid

    def rollback(self, *, actor_id, request_id, base_revision_id, target_id, expected_hash):
        with self.data.transaction() as tx:
            revisions = tx.repository("WorkspaceEnvRevision")
            rows = revisions.list(DataQuery(ordering=(DataSort("seq", "desc"),), page_size=3)).records
            heads = tx.repository("WorkspaceEnvHead")
            head = _head(heads)
            if not head or not rows:
                raise WorkspaceConflictError("没有可回滚的版本")
            if (rows[0].fields["request_id"] == request_id and rows[0].fields.get("rollback_from_id") == target_id
                    and rows[0].fields["actor_id"] == actor_id):
                return str(rows[0].key.id)
            target = next((r for r in rows[1:] if str(r.key.id) == target_id), None)
            if (not target or head.fields["active_revision_id"] != base_revision_id
                    or head.fields["draft_hash"] != expected_hash or str(rows[0].key.id) != base_revision_id):
                raise WorkspaceConflictError("版本已变化，请刷新后重试")
            snapshot = self._resolve(tx, target_id)
            for item in snapshot.targets:
                artifact = tx.repository("WorkspaceRuntimeTemplateVersion").get(key=RecordKey(item.artifact_id))
                if (not artifact or artifact.fields["vulnerability_state"] != "clean"
                        or artifact.fields["rollout_state"] == "blocked"
                        or artifact.fields["image_digest"] != self._target_digest(tx, item)):
                    raise WorkspaceConflictError("回滚镜像不可用")
            fields = target.fields
            revision = revisions.create(CreateRecord({
                "seq": rows[0].fields["seq"] + 1, "parent_id": base_revision_id,
                "kind": "rollback", "rollback_from_id": target_id, "config_json": fields["config_json"],
                "config_hash": fields["config_hash"], "actor_id": actor_id, "request_id": request_id,
                "applied_at": datetime.now(timezone.utc),
            }), idempotency_key="revision:" + request_id)
            rid = str(revision.key.id)
            for item in snapshot.targets:
                tx.repository("WorkspaceEnvTarget").create(CreateRecord({
                    "revision_id": rid, "arch": item.arch, "artifact_id": item.artifact_id,
                    "source_revision_id": item.source_revision_id, "selection": "reused",
                    "image_digest": self._target_digest(tx, item),
                }), idempotency_key=f"target:{rid}:{item.arch}")
            heads.update(head.key, UpdateRecord({
                "active_revision_id": rid,
                "draft_json": fields["config_json"] if fields["config_json"].get("code_server") else {},
                "draft_hash": fields["config_hash"],
                "draft_seq": head.fields["draft_seq"] + 1, "updated_by": actor_id,
            }), expected_version=head.version)
            return rid

    @staticmethod
    def _target_digest(tx, target):
        source = tx.repository("WorkspaceEnvRevision").get(key=RecordKey(target.source_revision_id))
        artifact = tx.repository("WorkspaceRuntimeTemplateVersion").get(key=RecordKey(target.artifact_id))
        source_pins = tx.repository("WorkspaceEnvTarget").list(DataQuery(filters=(
            DataFilter("revision_id", "eq", target.source_revision_id),
            DataFilter("arch", "eq", target.arch),
            DataFilter("artifact_id", "eq", target.artifact_id),
        ), page_size=1)).records
        pinned = source_pins[0].fields.get("image_digest") if source_pins else None
        if not source or not source_pins or not artifact:
            raise WorkspaceConflictError("构建来源不可用")
        if source.fields.get("kind") == "import":
            from ..services.environment_legacy import trusted_legacy
            if (not trusted_legacy(artifact.fields, target.arch)
                    or not pinned or artifact.fields["image_digest"] != pinned):
                raise WorkspaceConflictError("旧版签名镜像不可用或摘要变化")
            return pinned
        if not source.fields.get("build_id"):
            raise WorkspaceConflictError("构建来源不可用")
        rows = tx.repository("WorkspaceEnvAttempt").list(DataQuery(filters=(
            DataFilter("build_id", "eq", source.fields["build_id"]),
            DataFilter("arch", "eq", target.arch),
            DataFilter("artifact_id", "eq", target.artifact_id),
            DataFilter("state", "eq", "succeeded"),
        ), page_size=1))
        digest = rows.records[0].fields.get("image_digest") if rows.records else None
        if (type(digest) is not str or not re.fullmatch(r"sha256:[0-9a-f]{64}", digest)
                or (pinned and pinned != digest)
                or artifact.fields.get("image_digest") != digest
                or artifact.fields.get("vulnerability_state") != "clean"
                or artifact.fields.get("rollout_state") == "blocked"
                or target.arch not in artifact.fields.get("architectures_json", [])
                or not artifact.fields.get("verified_at")
                or not str(artifact.fields.get("sbom_ref") or "").startswith("minio-object://")):
            raise WorkspaceConflictError("当前环境没有匹配的已校验构建记录")
        return digest

    def save(self, actor_id, expected, config):
        EnvironmentRecipe.parse(config)
        encoded = json.dumps(config, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        digest = hashlib.sha256(encoded.encode()).hexdigest()
        with self.data.transaction() as tx:
            repo = tx.repository("WorkspaceEnvHead")
            row = _head(repo)
            previous = _draft(row)
            if previous["draft_hash"] == digest:
                return previous
            if previous["draft_seq"] != expected:
                raise WorkspaceConflictError("环境草稿已被修改，请刷新后重试")
            fields = {"draft_hash": digest, "draft_seq": expected + 1,
                      "updated_by": actor_id, "draft_json": config}
            if row is None:
                result = repo.create(CreateRecord({"scope": "global", **fields}),
                                     idempotency_key="workspace-env:global")
            else:
                result = repo.update(row.key, UpdateRecord(fields), expected_version=row.version)
            if result.fields["draft_hash"] != digest:
                raise WorkspaceConflictError("环境草稿已被修改，请刷新后重试")
            return _draft(result)
