"""工作区环境配置仓储：维护全局草稿头、版本历史与各架构镜像固定。

每个版本都固化不可变摘要，回滚与应用均以请求标识做幂等，
摘要校验贯穿来源版本、构建产物与当前生效映射三处。
"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone

from src.plugin_sdk.data import CreateRecord, DataClient, DataFilter, DataQuery, DataSort, RecordKey, UpdateRecord

from ..exceptions import WorkspaceConflictError, WorkspaceNotFound
from ..services.environment import AppliedEnvironment, EnvironmentRecipe, EnvironmentResources, EnvironmentTarget, verify_image_manifest


def _head(repo):
    """取出全局作用域的环境草稿头记录，不存在时返回 None。"""
    rows = repo.list(DataQuery(filters=(DataFilter("scope", "eq", "global"),), page=1, page_size=1))
    return rows.records[0] if rows.records else None


def _draft(row):
    """把草稿头记录投影为对外草稿视图；记录缺失时给出空草稿形态。"""
    if row is None:
        return {"draft_seq": 0, "draft": None, "draft_hash": "", "active_revision_id": None}
    return {
        "draft_seq": row.fields["draft_seq"],
        "draft": row.fields["draft_json"] or None,
        "draft_hash": row.fields["draft_hash"],
        "active_revision_id": row.fields.get("active_revision_id"),
    }


class EnvironmentRepository:
    """环境配置仓储，封装草稿读写、版本解析、应用与回滚。"""

    def __init__(self, data: DataClient):
        """绑定数据客户端。"""
        self.data = data

    def read(self):
        """读取当前全局草稿及其生效版本标识。"""
        return _draft(_head(self.data.repository("WorkspaceEnvHead")))

    def history(self):
        """返回最近三个环境版本的摘要，供历史对比展示。"""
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
        """把版本记录与其架构映射解析为已应用环境快照。

        Args:
            source: 数据客户端或事务句柄。
            revision_id: 环境版本标识。

        Returns:
            含版本标识、资源配置与各架构目标的快照。

        Raises:
            WorkspaceConflictError: 版本不存在或架构映射不完整时抛出。
        """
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
        """返回当前生效的环境快照；尚未应用任何版本时返回 None。"""
        head = self.read()
        if not head["active_revision_id"]:
            return None
        return self._resolve(self.data, head["active_revision_id"])

    def current_details(self):
        """返回管理员视角的精确生效映射，并判断是否仅为资源调整。"""
        current = self.current()
        if current is None:
            return {"targets": [], "active_recipe_hash": None, "resource_only": False}
        head = self.read()
        revision = self.data.repository("WorkspaceEnvRevision").get(key=RecordKey(current.revision_id))
        try:
            active_recipe = EnvironmentRecipe.parse(revision.fields["config_json"])
        except Exception:
            active_recipe = None  # 签名导入不带任何精确配方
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
        """展开快照中各架构目标的明细，含镜像摘要与来源版本信息。"""
        targets = []
        for target in snapshot.targets:
            # 即使后续扫描拦截了该产物，也要展示其不可变固定摘要。
            # 实际启动时准入仍会重新校验产物与来源。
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
        """返回指定环境版本的完整配置与架构目标明细。

        Args:
            revision_id: 环境版本标识。

        Returns:
            含序号、类型、配置、摘要与架构目标的字典。

        Raises:
            WorkspaceNotFound: 版本不存在或已超出历史保留范围时抛出。
        """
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
        """为在途启动解析已发布的历史固定摘要，绝不接受任意构建产物。

        目标引用其不可变的来源版本。历史保留只是管理员展示上限，
        不构成丢弃某架构、运行中工作区或未决操作所需固定的许可。

        Args:
            artifact_id: 运行时模板版本标识。
            arch: 目标架构。

        Returns:
            该架构对应的镜像摘要。

        Raises:
            WorkspaceConflictError: 镜像未应用于任何版本或来源不可用时抛出。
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
        """在当前生效环境中匹配指定架构的已校验镜像摘要。

        Args:
            artifact_id: 运行时模板版本标识。
            architectures: 允许的架构集合。

        Returns:
            匹配到的镜像摘要。

        Raises:
            WorkspaceConflictError: 尚未应用环境或无匹配记录时抛出。
        """
        current = self.current()
        if current is None:
            raise WorkspaceConflictError("尚未应用工作区环境")
        for target in current.targets:
            if target.artifact_id != artifact_id or target.arch not in architectures:
                continue
            return self._target_digest(self.data, target)
        raise WorkspaceConflictError("当前环境没有匹配的已校验构建记录")

    def finish_build_attempt(self, *, attempt_id, builder_job_id, artifact_id, expected_digest, manifest):
        """校验清单与产物证据后把构建尝试结算为成功，返回确认后的摘要。

        Args:
            attempt_id: 构建尝试标识。
            builder_job_id: 构建器任务标识，须与记录一致。
            artifact_id: 产物标识。
            expected_digest: 期望的镜像摘要。
            manifest: 镜像清单原文。

        Returns:
            经清单校验确认的镜像摘要。

        Raises:
            WorkspaceConflictError: 构建任务不匹配、不在校验阶段或产物不可用时抛出。
        """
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
        """把已校验的构建产物或纯资源调整应用为新的环境版本。

        Args:
            actor_id: 发起应用的管理员标识。
            request_id: 请求标识，用作幂等键。
            build_id: 构建标识；为 None 表示仅调整资源。
            expected_hash: 期望的草稿摘要。
            base_revision_id: 作为父版本的生效版本标识。
            accepted: 部分应用时接受的架构集合。
            confirm_partial: 是否确认接受部分应用。

        Returns:
            新建或复用的环境版本标识。

        Raises:
            WorkspaceConflictError: 请求内容不一致、配置已更新、构建结果不适用、
                镜像摘要或来源证据无效时抛出。
        """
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
                    # 为先前失败的架构补做构建，
                    # 同时不覆盖其构建之后发生的资源调整。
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
                # 在每个不可变版本中固定摘要，
                # 继承而来的架构与纯资源调整同样适用。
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
        """回滚到最近三个版本内的目标版本，并同步草稿与生效指针。

        Args:
            actor_id: 发起回滚的管理员标识。
            request_id: 请求标识，用作幂等键。
            base_revision_id: 当前生效版本标识。
            target_id: 回滚目标版本标识。
            expected_hash: 期望的草稿摘要。

        Returns:
            新建或复用的回滚版本标识。

        Raises:
            WorkspaceConflictError: 无可回滚版本、版本已变化或回滚镜像不可用时抛出。
        """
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
        """解析架构目标的可信镜像摘要，交叉校验来源版本、构建记录与产物。

        Args:
            tx: 已开启的数据事务。
            target: 待解析的架构目标。

        Returns:
            该目标的可信镜像摘要。

        Raises:
            WorkspaceConflictError: 来源不可用、旧版签名镜像失效、
                构建记录缺失或产物证据不完整时抛出。
        """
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
        """保存环境草稿，按草稿序号做乐观并发控制；摘要未变时幂等返回。

        Args:
            actor_id: 发起保存的管理员标识。
            expected: 客户端持有的草稿序号。
            config: 新的草稿配置。

        Returns:
            保存后的草稿视图。

        Raises:
            WorkspaceConflictError: 草稿序号不匹配或写入后摘要不符时抛出。
        """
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
