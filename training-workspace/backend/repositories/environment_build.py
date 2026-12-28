"""工作区环境镜像构建仓储：管理构建任务与各架构尝试的生命周期。

构建以幂等键固化请求，重试仅在草稿未变且当前架构尝试失败时允许，
成功后经扫描校验才登记为运行时模板版本草稿。
"""
from datetime import datetime, timezone
import re
from src.plugin_sdk.data import CreateRecord, DataFilter, DataQuery, DataSort, RecordKey, UpdateRecord

from ..exceptions import WorkspaceConflictError, WorkspaceNotFound
from ..services.environment import EnvironmentRecipe, verify_image_manifest
from ..services.runtime_defaults import validate_runtime_defaults
from .environment import _head


def _attempts(source, build_id):
    """按架构归并出每个架构的最新一次构建尝试。"""
    page = source.repository("WorkspaceEnvAttempt").list(DataQuery(
        filters=(DataFilter("build_id", "eq", build_id),), page_size=100,
    ))
    if page.total > len(page.records):
        raise WorkspaceConflictError("请重新创建构建任务")
    result = {}
    for row in page.records:
        arch = row.fields["arch"]
        if arch not in result or result[arch].fields["attempt"] < row.fields["attempt"]:
            result[arch] = row
    return result


def _enqueue(tx, bid, arch, number):
    """在事务内登记一条构建尝试，以构建、架构与序号组合作幂等键。"""
    key = f"{bid}:{arch}:{number}"
    tx.repository("WorkspaceEnvAttempt").create(CreateRecord({
        "build_id": bid, "arch": arch, "attempt": number, "state": "queued",
        "builder_job_id": key, "last_event_seq": 0, "stage": "等待构建",
    }), idempotency_key=key)


class EnvironmentBuildRepository:
    """环境构建仓储，封装构建创建、重试、进度推进与结果登记。"""

    def __init__(self, data):
        """绑定数据客户端。"""
        self.data = data

    def latest(self, *, draft=None):
        """返回最近一次构建的摘要，并标注是否仍适用于当前草稿。"""
        rows = self.data.repository("WorkspaceEnvBuild").list(DataQuery(
            ordering=(DataSort("created_at", "desc"),), page_size=1,
        )).records
        if not rows:
            return None
        return self._summary(rows[0], draft)

    def detail(self, build_id, *, draft=None):
        """返回指定构建的摘要与各架构尝试明细。

        Args:
            build_id: 构建标识。
            draft: 可选的当前草稿配置，用于判断构建是否仍然适用。

        Returns:
            构建摘要字典。

        Raises:
            WorkspaceNotFound: 构建不存在时抛出。
        """
        build = self.data.repository("WorkspaceEnvBuild").get(key=RecordKey(build_id))
        if build is None:
            raise WorkspaceNotFound("构建不存在")
        return self._summary(build, draft)

    def _summary(self, build, draft):
        """把构建记录与其架构尝试投影为对外摘要。"""
        bid = str(build.key.id)
        recipe = EnvironmentRecipe.parse(build.fields["input_json"])
        current = EnvironmentRecipe.parse(draft) if draft is not None else None
        return {"id": bid, "state": build.fields["state"], "draft_hash": build.fields["input_hash"],
                "recipe_hash": recipe.digest, "architectures": list(recipe.architectures),
                "applies_to_draft": bool(current and current.digest == recipe.digest and current.architectures == recipe.architectures),
                "attempts": [{"id": str(row.key.id), "arch": arch, "state": row.fields["state"],
                              "attempt": row.fields["attempt"], "digest": row.fields.get("image_digest"),
                              "stage": row.fields.get("stage", ""), "log_cursor": row.fields.get("last_event_seq", 0),
                              "error": row.fields.get("error_summary")} for arch, row in _attempts(self.data, bid).items()]}

    def attempt(self, build_id, arch, number):
        """取出指定构建、架构与序号的构建尝试记录。

        Args:
            build_id: 构建标识。
            arch: 目标架构。
            number: 尝试序号。

        Returns:
            对应的尝试记录。

        Raises:
            WorkspaceNotFound: 尝试不存在、不唯一或分页不完整时抛出。
        """
        records = self.data.repository("WorkspaceEnvAttempt").list(DataQuery(
            filters=(DataFilter("build_id", "eq", build_id), DataFilter("arch", "eq", arch)),
            page_size=100,
        ))
        matching = [r for r in records.records if r.fields["attempt"] == number]
        if len(matching) != 1 or records.total != len(records.records):
            raise WorkspaceNotFound("构建尝试不存在")
        return matching[0]

    def start(self, *, actor_id, request_id, expected_hash, base_revision_id):
        """按请求标识开启一次构建；重复请求在内容一致时幂等返回同一构建。

        Args:
            actor_id: 发起构建的管理员标识。
            request_id: 请求标识，用作幂等键。
            expected_hash: 期望的草稿摘要，与当前草稿头不符则拒绝。
            base_revision_id: 期望的生效版本标识。

        Returns:
            新建或复用的构建标识。

        Raises:
            WorkspaceConflictError: 请求内容不一致、草稿已变更或已有构建在运行时抛出。
        """
        with self.data.transaction() as tx:
            heads = tx.repository("WorkspaceEnvHead")
            head = _head(heads)
            builds = tx.repository("WorkspaceEnvBuild")
            existing = builds.list(DataQuery(filters=(DataFilter("request_id", "eq", request_id),), page_size=1))
            if existing.records:
                previous = existing.records[0]
                if (previous.fields["actor_id"] != actor_id or previous.fields["input_hash"] != expected_hash
                        or previous.fields.get("base_revision_id") != base_revision_id):
                    raise WorkspaceConflictError("构建请求内容不一致")
                return str(previous.key.id)
            if not head or head.fields["draft_hash"] != expected_hash or head.fields.get("active_revision_id") != base_revision_id:
                raise WorkspaceConflictError("草稿已变更")
            if builds.list(DataQuery(filters=(DataFilter("state", "eq", "running"),), page_size=1)).total:
                raise WorkspaceConflictError("已有构建任务正在运行")
            config = head.fields["draft_json"]
            recipe = EnvironmentRecipe.parse(config)
            heads.update(head.key, UpdateRecord({"updated_by": actor_id}), expected_version=head.version)
            row = builds.create(CreateRecord({
                "base_revision_id": base_revision_id, "input_json": config, "input_hash": expected_hash,
                "draft_seq": head.fields["draft_seq"], "architectures_json": list(recipe.architectures),
                "actor_id": actor_id, "state": "running", "request_id": request_id,
            }), idempotency_key="build:" + request_id)
            bid = str(row.key.id)
            for arch in recipe.architectures:
                _enqueue(tx, bid, arch, 1)
            return bid

    def retry(self, build_id, arch, number, expected_hash):
        """重试指定架构的失败构建尝试，草稿变化或其他构建在跑时拒绝。

        Args:
            build_id: 构建标识。
            arch: 目标架构。
            number: 失败尝试的序号，将据此登记下一序号。
            expected_hash: 期望的草稿摘要。

        Returns:
            构建标识。

        Raises:
            WorkspaceConflictError: 前置条件不满足、草稿已变化或已有其他构建在运行时抛出。
        """
        with self.data.transaction() as tx:
            builds = tx.repository("WorkspaceEnvBuild")
            heads = tx.repository("WorkspaceEnvHead")
            head = _head(heads)
            build = builds.get(key=RecordKey(build_id))
            attempt = _attempts(tx, build_id).get(arch)
            if (not head or head.fields["draft_hash"] != expected_hash or not build or not attempt
                    or attempt.fields["state"] != "failed" or attempt.fields["attempt"] != number or number >= 30):
                raise WorkspaceConflictError("无法重试该构建")
            current = EnvironmentRecipe.parse(head.fields["draft_json"])
            frozen = EnvironmentRecipe.parse(build.fields["input_json"])
            if current.digest != frozen.digest or current.architectures != frozen.architectures:
                raise WorkspaceConflictError("开发环境已变化，请重新构建")
            running = builds.list(DataQuery(filters=(DataFilter("state", "eq", "running"),), page_size=10))
            if any(str(row.key.id) != build_id for row in running.records):
                raise WorkspaceConflictError("已有其他构建正在运行")
            heads.update(head.key, UpdateRecord({"updated_by": head.fields["updated_by"]}), expected_version=head.version)
            _enqueue(tx, build_id, arch, number + 1)
            builds.update(build.key, UpdateRecord({"state": "running", "finished_at": None}), expected_version=build.version)
        return build_id

    def pending(self):
        """列出仍在运行中的构建记录。"""
        return self.data.repository("WorkspaceEnvBuild").list(DataQuery(
            filters=(DataFilter("state", "eq", "running"),), page_size=10,
        )).records

    def tasks(self, build_id):
        """列出该构建下仍处于排队、构建或校验中的架构尝试。"""
        return tuple(r for r in _attempts(self.data, build_id).values() if r.fields["state"] in ("queued", "building", "verifying"))

    def progress(self, task, state, message="", *, stage="", event_seq=None, error_code=None, log_ref=None):
        """推进构建尝试的进度；字段全部相同时跳过写入避免无谓版本递增。

        Args:
            task: 构建尝试记录。
            state: 目标状态。
            message: 错误摘要，截断到 500 字符。
            stage: 当前阶段名，截断到 128 字符。
            event_seq: 已消费的日志事件序号，只增不减。
            error_code: 错误码。
            log_ref: 日志引用标识。

        Returns:
            更新后的尝试记录；无变化时原样返回入参记录。
        """
        fields = {
            "state": state, "error_summary": message[:500], "stage": stage[:128],
            "error_code": error_code,
            "finished_at": datetime.now(timezone.utc) if state == "failed" else None,
        }
        if event_seq is not None:
            fields["last_event_seq"] = max(event_seq, task.fields.get("last_event_seq", 0))
        if log_ref is not None:
            fields["log_ref"] = log_ref
        if all(task.fields.get(k) == value for k, value in fields.items()):
            return task
        return self.data.repository("WorkspaceEnvAttempt").update(task.key, UpdateRecord(fields), expected_version=task.version)

    def aggregate(self, build):
        """在各架构尝试全部终结后汇总构建状态；部分失败记为 partial。"""
        states = [r.fields["state"] for r in _attempts(self.data, str(build.key.id)).values()]
        if not states or not set(states) <= {"failed", "succeeded"}:
            return
        state = "partial" if len(set(states)) > 1 else states[0]
        self.data.repository("WorkspaceEnvBuild").update(build.key, UpdateRecord({
            "state": state, "finished_at": datetime.now(timezone.utc),
        }), expected_version=build.version)

    def complete(self, task, result):
        """校验镜像清单与扫描结论后，把构建产物登记为运行时模板版本草稿。

        Args:
            task: 处于校验中的构建尝试记录。
            result: 构建服务返回的结果，含摘要、清单、扫描结论与各制品引用。

        Raises:
            WorkspaceConflictError: 构建标识不一致、扫描未通过、制品引用
                非对象存储形式，或缺少可信运行参数时抛出。
        """
        digest = verify_image_manifest(result["digest"], result["manifest"].encode("utf-8"))
        if result["arch"] != task.fields["arch"] or result["job_id"] != task.fields["builder_job_id"]:
            raise WorkspaceConflictError("构建标识不一致")
        if (task.fields["state"] != "verifying" or result["scan"] != "clean"
                or not all(str(result.get(name, "")).startswith("minio-object://")
                           for name in ("sbom_ref", "scan_ref", "lock_ref"))):
            raise WorkspaceConflictError("镜像扫描未通过")
        with self.data.transaction() as tx:
            repo = tx.repository("WorkspaceRuntimeTemplateVersion")
            base = repo.list(DataQuery(filters=(
                DataFilter("rollout_state", "eq", "active"), DataFilter("vulnerability_state", "eq", "clean"),
                DataFilter("attestation_hash", "is_null", False),
            ), ordering=(DataSort("version", "desc"),), page_size=1)).records
            profile_fields = ("runtime_defaults_json", "config_schema_version", "volume_schema_version",
                              "min_gateway_version", "min_agent_version", "min_protocol_version")
            if base:
                source = base[0].fields
                inherited = {k: source[k] for k in profile_fields}
            else:
                # 全新安装需要运维方显式提供的运行参数档案。
                # 绝不臆造网络、身份或兼容性默认值，也不引入新的发布签名服务。
                profile = result.get("runtime_profile")
                if type(profile) is not dict or set(profile) != set(profile_fields):
                    raise WorkspaceConflictError("没有旧版可信运行参数；请配置构建服务 runtime_profile")
                inherited = dict(profile)
                try:
                    inherited["runtime_defaults_json"] = validate_runtime_defaults(profile["runtime_defaults_json"])
                    if (any(type(profile[name]) is not int or profile[name] != 1 for name in
                            ("config_schema_version", "volume_schema_version", "min_protocol_version"))
                            or any(type(profile[name]) is not str or not re.fullmatch(r"[0-9]{1,6}(?:\.[0-9]{1,6}){2}", profile[name])
                                   for name in ("min_gateway_version", "min_agent_version"))):
                        raise ValueError()
                except Exception as error:
                    raise WorkspaceConflictError("构建服务的可信运行参数或兼容版本无效") from error
            now = datetime.now(timezone.utc)
            artifact = repo.create(CreateRecord({
                **inherited, "name": "environment-" + str(task.key.id), "version": 1,
                "image_digest": digest, "extension_digest": result["extension_digest"],
                "architectures_json": [task.fields["arch"]], "verified_at": now, "sbom_ref": result["sbom_ref"],
                "rollout_state": "draft", "vulnerability_state": "clean", "signature_ref": "",
                "template_definition_json": {}, "release_key_id": "", "attestation_hash": None,
                "origin": "environment_builder", "recipe_hash": result["recipe_hash"],
                "base_image_digest": result["base_digest"], "lock_ref": result["lock_ref"],
                "scan_ref": result["scan_ref"], "startup_digest": result["startup_digest"],
            }), idempotency_key="artifact:" + str(task.key.id))
            tx.repository("WorkspaceEnvAttempt").update(task.key, UpdateRecord({
                "image_digest": digest, "artifact_id": str(artifact.key.id), "state": "succeeded",
                "finished_at": now, "error_summary": "", "stage": "已完成", "error_code": None,
                "last_event_seq": result["event_seq"],
                "log_ref": result.get("log_ref") or "builder-job://" + task.fields["builder_job_id"],
            }), expected_version=task.version)
