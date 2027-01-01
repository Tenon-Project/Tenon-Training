"""永久终态任务删除与受控范围的持久产物回收。

数据库事务移除任务与用户可见的任务记录并写入存储清理事实。Outbox
在标记 published *之前*消费这些事实，因此对象存储失败可重试。归属
不明、共享或独立登记的资产一律保留，不做猜测。
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from datetime import timedelta
from decimal import Decimal
from uuid import UUID, uuid4

from src.plugin_sdk.data import (
    CreateRecord,
    DataFilter,
    DataPredicate,
    DataQuery,
    NamedQueryRequest,
    ScalarResultDTO,
    RecordKey,
    UpdateRecord,
)
from src.plugin_sdk.time import system_now
from src.plugin_sdk.errors import PluginNotFoundError

from ..exceptions import Conflict, Forbidden, NotFound
from ..repositories.project_authorization import ProjectAuthorizationRepository
from ..repositories.deletion_batches import scan_jobs, scan_rows
from ..dtos import ActorContext

GC_EVENT = "training.job.storage_cleanup_requested"
DELETE_EVENT = "training.job.deleted"
EXTERNAL_WRITE_RESERVED = "training.job.external_write.reserved"
EXTERNAL_WRITE_CANCELLED = "training.job.external_write.cancelled"
EXTERNAL_WRITE_PENDING = "training.job.external_write.pending"
EXTERNAL_WRITE_CLOSED = "training.job.external_write.closed"
EXTERNAL_WRITE_ISSUED = "training.job.external_write.presign_issued"
EXTERNAL_WRITE_FACTS = frozenset(
    {
        EXTERNAL_WRITE_RESERVED,
        EXTERNAL_WRITE_CANCELLED,
        EXTERNAL_WRITE_PENDING,
        EXTERNAL_WRITE_CLOSED,
        EXTERNAL_WRITE_ISSUED,
    }
)
_WRITE_KINDS = {
    "log": "log",
    "sdk_presign": "artifact",
    "runner_presign": "artifact",
    "runner_artifact": "artifact",
    "tensorboard_presign": "tensorboard",
    "archive_write": "archive",
}
_PRESIGN_SECONDS = {
    "sdk_presign": 900,
    "runner_presign": 600,
    "tensorboard_presign": 600,
}
PERMISSION = "plugin.training-core.job.delete"
TERMINAL = frozenset({"completed", "failed", "cancelled", "preempted"})
_MAX_ROWS = 20_000


def _uuid(value: object) -> str:
    """尽力把值解析为规范 UUID 文本；失败返回空串。"""
    try:
        return str(UUID(str(value)))
    except (ValueError, TypeError, AttributeError):
        return ""


def _rows(data, model: str, *, filters=(), fields=(), page_size=500, limit=_MAX_ROWS):
    """分页扫描模型全部行；总数超限或扫描无法完成时抛 Conflict。"""
    repository = data.repository(model)
    result = []
    for page_number in range(1, limit + 2):
        page = repository.list(
            DataQuery(
                filters=tuple(filters),
                select=tuple(fields),
                page=page_number,
                page_size=page_size,
            )
        )
        if page.total > limit:
            # 删除调用方不得把被截断的引用扫描当作独占所有权的证明。
            raise Conflict("关联资源数量超过安全删除检查上限")
        if len(page.records) != min(page_size, page.total - len(result)):
            raise Conflict("关联资源检查无法完成")
        result.extend(page.records)
        if len(result) == page.total:
            return tuple(result)
    raise Conflict("关联资源检查无法完成")


def _exists(data, model, *filters, select):
    """判断模型在给定条件下是否存在至少一行。"""
    return bool(
        data.repository(model)
        .list(DataQuery(filters=filters, select=select, page_size=1))
        .records
    )


def owned_key(
    key: object, *, project_id: str, job_id: str, experiment_id: str, kind: str
) -> bool:
    """判断对象键是否归属当前任务/项目的指定类型命名空间。

    Args:
        key: 对象键。
        project_id: 项目 ID。
        job_id: 任务 ID。
        experiment_id: 实验 ID。
        kind: ``artifact`` / ``log`` / ``tensorboard`` / ``archive`` 等。

    Returns:
        归属成立返回 True；键非法或不归属返回 False。
    """
    if (
        type(key) is not str
        or not key
        or len(key) > 500
        or "\\" in key
        or any(ord(c) < 32 for c in key)
    ):
        return False
    parts = key.split("/")
    if any(part in ("", ".", "..") for part in parts):
        return False
    if kind in ("artifact", "retention", "unregistered_artifact"):
        return (
            len(parts) >= 5
            and parts[:3] == ["artifacts", project_id, job_id]
            and bool(_uuid(parts[3]))
        )
    if kind == "log":
        return (
            len(parts) >= 5
            and parts[:2] == ["jobs", job_id]
            and parts[2] == "executions"
        )
    if kind == "tensorboard":
        return (
            len(parts) == 3
            and parts[:2] == ["tb-events", job_id]
            and parts[2].startswith("events.out.tfevents.")
        )
    if kind == "archive":
        return len(parts) >= 4 and parts[:3] == ["archives", experiment_id, job_id]
    return False


def reserved_job_key(key: object) -> tuple[str, str] | None:
    """返回显式 ``artifacts/<project>/<job>`` 命名空间的 (项目, 任务)，否则 None。"""
    if type(key) is not str:
        return None
    parts = key.split("/")
    if (
        len(parts) >= 5
        and parts[0] == "artifacts"
        and _uuid(parts[1]) == parts[1]
        and _uuid(parts[2]) == parts[2]
    ):
        return parts[1], parts[2]
    return None


def scoped_reference_keys(value: object) -> tuple[str, ...]:
    """从原始引用或对象存储 URI 中识别任务专属键。

    不做网络或 URL 解引用；不确定的历史引用原样保留。
    """
    if not isinstance(value, str) or len(value) > 4096:
        return ()
    from urllib.parse import unquote, urlsplit

    try:
        path = unquote(urlsplit(value).path)
    except (ValueError, UnicodeError):
        return ()
    parts = [part for part in path.split("/") if part]
    results = []
    for index, part in enumerate(parts):
        if part == "guarded":
            candidate = "/".join(parts[index:])
            try:
                from .guarded_artifacts import parse_artifact_key

                if parse_artifact_key(candidate)[4] == "manifest":
                    results.append(candidate)
            except Exception:
                pass
            continue
        if index and parts[index - 1] == "guarded":
            continue
        suffix = parts[index:]
        key = "/".join(suffix)
        if (
            part == "artifacts"
            and len(suffix) >= 5
            and _uuid(suffix[1])
            and _uuid(suffix[2])
        ):
            results.append(key)
        elif (
            part == "jobs"
            and len(suffix) >= 5
            and suffix[2] == "executions"
            and _uuid(suffix[1])
        ):
            results.append(key)
        elif part == "archives" and len(suffix) >= 4 and _uuid(suffix[2]):
            results.append(key)
    return tuple(dict.fromkeys(results))


def scoped_owner_job(key: object) -> str | None:
    """从引用中推导其归属的任务 UUID；无法推导时返回 None。"""
    for candidate in scoped_reference_keys(key):
        parts = candidate.split("/")
        return _uuid(
            parts[2] if parts[0] in ("artifacts", "archives", "guarded") else parts[1]
        )
    return None


def _reference_strings(value: object, *, depth=0):
    """深度遍历嵌套结构，产出其中全部字符串；深度超限抛 Conflict。"""
    if depth > 64:
        raise Conflict("对象引用嵌套超过安全检查上限")
    if isinstance(value, Mapping):
        for item in value.values():
            yield from _reference_strings(item, depth=depth + 1)
    elif isinstance(value, (tuple, list)):
        for item in value:
            yield from _reference_strings(item, depth=depth + 1)
    elif isinstance(value, str):
        yield value


def touch_cache_references(transaction, project_id: str, *values: object) -> None:
    """栅栏嵌套缓存引用，覆盖 s3:// 形式与 UUID 引用。

    对每个识别出的任务专属键与产物 ID 触碰产物版本，使并发删除与
    本写入互相排斥。
    """
    repo = transaction.repository("TrainingArtifact")
    identifiers = set()
    examined = 0
    for value in values:
        for item in _reference_strings(value):
            examined += 1
            if examined > _MAX_ROWS:
                raise Conflict("缓存引用超过安全检查上限")
            for key in scoped_reference_keys(item):
                records = _rows(
                    transaction,
                    "TrainingArtifact",
                    filters=(
                        DataFilter("object_key", "eq", key),
                        DataFilter("deleted", "eq", False),
                    ),
                    fields=("project_id",),
                )
                if not records:
                    raise Conflict("任务专属缓存对象没有可见产物引用")
                identifiers.update(str(row.key.id) for row in records)
            identifier = _uuid(item)
            if identifier:
                artifact = repo.get(
                    key=RecordKey(identifier), select=("project_id", "deleted")
                )
                if artifact is not None:
                    identifiers.add(identifier)
    for identifier in sorted(identifiers):
        touch_artifact_reference(transaction, identifier, project_id)


def assert_experiment_scope(
    data, *, project_id: str, experiment_id: str | None
) -> None:
    """校验实验存在且属于当前项目。"""
    if experiment_id:
        row = data.repository("Experiment").get(
            key=RecordKey(str(experiment_id)), select=("project_id",)
        )
        if row is None or str(row.fields["project_id"]) != str(project_id):
            raise Conflict("实验不存在或项目归属不一致")


def touch_project_scope(
    data,
    *,
    project_id: str,
    experiment_id: str | None = None,
    expected_version: int | None = None,
    deletion_approval_id: str = "",
) -> int:
    """用项目版本 CAS 串行化独立的范围创建与项目/实验删除。

    实验的当前声明模型没有更新操作；其所属项目的版本是所有范围
    写入方的公共锁。取得该锁之后再检查实验存在性。不要在任务或
    产物锁之后再取项目锁，避免与删除路径形成反向加锁顺序。
    """
    projects = data.repository("Project")
    row = projects.get(key=RecordKey(str(project_id)), select=("membership_version",))
    if row is None or expected_version is not None and row.version != expected_version:
        raise Conflict("项目不存在或已被并发修改")
    try:
        updated = projects.update(
            row.key,
            UpdateRecord({"membership_version": row.fields["membership_version"]}),
            expected_version=row.version,
        )
    except PluginNotFoundError:
        raise Conflict("项目已被并发删除") from None
    from .project_deletion_saga import assert_no_pending_intent
    assert_no_pending_intent(data, project_id, approval_id=deletion_approval_id)
    assert_experiment_scope(data, project_id=project_id, experiment_id=experiment_id)
    return updated.version


def touch_job(data, job_id: str, project_id: str, *, dispatch_source: str | None = None) -> None:
    """用任务版本 CAS 串行化新的归属数据写入与任务永久删除。"""
    repository = data.repository("TrainingJob")
    row = repository.get(key=RecordKey(job_id), select=("project_id", "state", "runner_exec_handle") if dispatch_source is not None else ("project_id", "state"))
    if row is None or str(row.fields["project_id"]) != project_id:
        raise Conflict("来源任务不存在")
    try:
        updated = repository.update(
            row.key,
            UpdateRecord({"state": row.fields["state"]}),
            expected_version=row.version,
        )
        if dispatch_source is not None:
            from ..repositories.dispatch_ledger import record_advance
            record_advance(data,job_id=job_id,handle=str(row.fields.get('runner_exec_handle') or ''),
                           previous=row.version,updated=updated.version,source=dispatch_source)
    except PluginNotFoundError:
        raise Conflict("来源任务已被并发删除") from None


def reserve_external_write(
    data,
    *,
    job_id: str,
    project_id: str,
    object_key: str,
    kind: str,
    experiment_id: str = "",
) -> str:
    """在使用外部端口前提交一条任务范围的写入声明。

    宿主的数据事务明确禁止对象存储调用。待确认声明是持久栅栏（不是
    有时限的猜测）；若外部请求或最终元数据事务结果不确定，必须保持
    待确认并阻断破坏性删除，直到完成调查。
    """
    if kind not in _WRITE_KINDS or not owned_key(
        object_key,
        project_id=project_id,
        job_id=job_id,
        experiment_id=experiment_id,
        kind=_WRITE_KINDS[kind],
    ):
        raise Conflict("外部写入类型或对象无效")
    identifier = str(uuid4())
    with data.transaction() as transaction:
        touch_job(transaction, job_id, project_id)
        if kind == "archive_write":
            job = transaction.repository("TrainingJob").get(
                key=RecordKey(job_id), select=("experiment_id",)
            )
            if job is None or str(job.fields["experiment_id"]) != experiment_id:
                raise Conflict("归档对象实验归属无效")
        claim = transaction.repository("JobOutboxEvent").create(
            CreateRecord(
                {
                    "aggregate_id": job_id,
                    "project_id": project_id,
                    "event_type": EXTERNAL_WRITE_RESERVED,
                    "payload_json": {
                        "claim_id": identifier,
                        "job_id": job_id,
                        "project_id": project_id,
                        "object_key": object_key,
                        "kind": kind,
                        "experiment_id": experiment_id,
                    },
                    "published": True,
                }
            ),
            idempotency_key=f"job-external-write:{identifier}",
        )
        return str(claim.key.id)


def _write_claim(repository, claim_id: str, job_id: str, project_id: str):
    """读取外部写入声明并校验归属与对象有效性。

    Args:
        repository: outbox 仓储。
        claim_id: 声明记录 ID。
        job_id: 任务 ID。
        project_id: 项目 ID。

    Returns:
        ``(声明记录, 载荷字典)`` 二元组。

    Raises:
        Conflict: 声明不存在、归属或对象无效。
    """
    claim = repository.get(
        key=RecordKey(claim_id),
        select=("aggregate_id", "project_id", "event_type", "payload_json"),
    )
    if (
        claim is None
        or str(claim.fields.get("aggregate_id")) != job_id
        or str(claim.fields.get("project_id")) != project_id
    ):
        raise Conflict("外部写入保留记录归属无效")
    payload = claim.fields.get("payload_json") or {}
    kind = payload.get("kind")
    if (
        payload.get("job_id") != job_id
        or payload.get("project_id") != project_id
        or kind not in _WRITE_KINDS
        or not owned_key(
            payload.get("object_key"),
            project_id=project_id,
            job_id=job_id,
            experiment_id=str(payload.get("experiment_id") or ""),
            kind=_WRITE_KINDS[kind],
        )
    ):
        raise Conflict("外部写入保留记录对象无效")
    return claim, dict(payload)


def begin_external_write(data, claim_id: str, *, job_id: str, project_id: str) -> None:
    """外部副作用前的最后一道持久栅栏：把声明从 reserved 翻转为 pending。

    已保留但从未启动的操作可被证明可取消；已启动的操作不能仅凭
    时间流逝或对象缺失就判定可回收。
    """
    with data.transaction() as transaction:
        touch_job(transaction, job_id, project_id)
        repo = transaction.repository("JobOutboxEvent")
        claim, payload = _write_claim(repo, claim_id, job_id, project_id)
        if claim.fields["event_type"] != EXTERNAL_WRITE_RESERVED:
            raise Conflict("外部写入已取消或启动，不能再次执行")
        payload["started_at"] = system_now().isoformat()
        repo.update(
            claim.key,
            UpdateRecord(
                {"event_type": EXTERNAL_WRITE_PENDING, "payload_json": payload}
            ),
            expected_version=claim.version,
        )


def close_external_write(
    transaction, claim_id: str, *, job_id: str, project_id: str, issued=False
):
    """关闭外部写入声明：预签发类记为 issued 并算出安全时间，普通类记 closed。

    Args:
        transaction: 当前事务。
        claim_id: 声明记录 ID。
        job_id: 任务 ID。
        project_id: 项目 ID。
        issued: 是否为预签发类写入。

    Raises:
        Conflict: 声明状态或关闭方式不匹配。
    """
    repository = transaction.repository("JobOutboxEvent")
    claim, payload = _write_claim(repository, claim_id, job_id, project_id)
    if claim.fields["event_type"] in (EXTERNAL_WRITE_CLOSED, EXTERNAL_WRITE_ISSUED):
        if (claim.fields["event_type"] == EXTERNAL_WRITE_ISSUED) != bool(issued):
            raise Conflict("外部写入保留记录关闭方式不匹配")
        return
    if claim.fields["event_type"] != EXTERNAL_WRITE_PENDING:
        raise Conflict("外部写入未启动或已取消")
    kind = payload["kind"]
    if bool(issued) != (kind in _PRESIGN_SECONDS):
        raise Conflict("外部写入保留记录关闭类型无效")
    payload["closed_at"] = system_now().isoformat()
    if issued:
        payload["safe_after"] = (
            system_now() + timedelta(seconds=_PRESIGN_SECONDS[kind])
        ).isoformat()
    repository.update(
        claim.key,
        UpdateRecord(
            {
                "event_type": EXTERNAL_WRITE_ISSUED
                if issued
                else EXTERNAL_WRITE_CLOSED,
                "payload_json": payload,
            }
        ),
        expected_version=claim.version,
    )


def cancel_unstarted_writes(transaction, *, job_id: str, project_id: str) -> None:
    """取消任务全部未启动的外部写入声明。

    要求调用方已持有 TrainingJob 的锁/CAS。已取消的声明不会有外部
    调用跨过，因为 begin 使用同一把锁。
    """
    repo = transaction.repository("JobOutboxEvent")
    for row in _rows(
        transaction,
        "JobOutboxEvent",
        filters=(
            DataFilter("aggregate_id", "eq", job_id),
            DataFilter("event_type", "eq", EXTERNAL_WRITE_RESERVED),
        ),
        fields=("event_type",),
    ):
        claim, payload = _write_claim(repo, str(row.key.id), job_id, project_id)
        if claim.fields["event_type"] != EXTERNAL_WRITE_RESERVED:
            raise Conflict("外部写入状态已改变")
        payload["cancelled_at"] = system_now().isoformat()
        repo.update(
            claim.key,
            UpdateRecord(
                {"event_type": EXTERNAL_WRITE_CANCELLED, "payload_json": payload}
            ),
            expected_version=claim.version,
        )


def touch_artifact_reference(data, artifact_id: str, project_id: str) -> None:
    """引用写入方在自己的事务里触碰产物版本。

    并发删除要么看到已提交的引用，要么在产物版本上冲突并回滚全部
    墓碑与 GC 意图。
    """
    repository = data.repository("TrainingArtifact")
    row = repository.get(
        key=RecordKey(str(artifact_id)),
        select=("project_id", "deleted", "metadata_json"),
    )
    if (
        row is None
        or row.fields["deleted"]
        or str(row.fields["project_id"]) != str(project_id)
    ):
        raise Conflict("来源产物不存在或已删除")
    try:
        repository.update(
            row.key,
            UpdateRecord({"metadata_json": dict(row.fields["metadata_json"] or {})}),
            expected_version=row.version,
        )
    except PluginNotFoundError:
        raise Conflict("来源产物已被并发删除") from None


def touch_guarded_object_reference(data, artifact_id, project_id, object_key):
    """触碰受保护对象键对应的产物版本；键必须与来源产物精确一致。"""
    if not isinstance(object_key, str) or not object_key.startswith("guarded/"):
        return
    row = data.repository("TrainingArtifact").get(
        key=RecordKey(str(artifact_id)), select=("project_id", "object_key", "deleted")
    )
    if (
        row is None
        or row.fields["deleted"]
        or str(row.fields["project_id"]) != str(project_id)
        or row.fields["object_key"] != object_key
    ):
        raise Conflict("guarded object key does not match exact source artifact")
    touch_artifact_reference(data, str(artifact_id), str(project_id))


def touch_submission_references(
    data, values: Mapping[str, object], project_id: str
) -> None:
    """触碰任务提交引用的产物版本：复现包输入、恢复检查点与受保护缓存。"""
    bundle = values.get("repro_bundle_json") or {}
    ids = {
        str(item["artifact_id"])
        for item in bundle.get("artifact_inputs", [])
        if isinstance(item, Mapping)
    }
    checkpoint_id = values.get("resume_checkpoint_id")
    if checkpoint_id:
        checkpoint = data.repository("Checkpoint").get(
            key=RecordKey(str(checkpoint_id)), select=("artifact_id", "project_id")
        )
        if checkpoint is None or str(checkpoint.fields["project_id"]) != str(
            project_id
        ):
            raise Conflict("恢复检查点不存在")
        ids.add(str(checkpoint.fields["artifact_id"]))
    for reference in sorted(ids):
        touch_artifact_reference(data, reference, str(project_id))
    guarded_refs = tuple(
        item
        for item in _reference_strings(bundle)
        if any(k.startswith("guarded/") for k in scoped_reference_keys(item))
    )
    if guarded_refs:
        touch_cache_references(data, str(project_id), guarded_refs)


def _matches(value: object, references: set[str]) -> bool:
    """递归判断嵌套值是否引用了给定的键或 ID 集合。"""
    if isinstance(value, Mapping):
        return any(_matches(item, references) for item in value.values())
    if isinstance(value, (tuple, list)):
        return any(_matches(item, references) for item in value)
    return isinstance(value, str) and (
        value in references
        or bool(set(scoped_reference_keys(value)) & references)
        or any(value.endswith("/" + key) for key in references if "/" in key)
    )


def protected_reference(
    data,
    *,
    project_id: str,
    job_id: str,
    object_key: str,
    artifact_id: str = "",
    checkpoint_ids=(),
    deleting_job_ids: frozenset[str] = frozenset(),
) -> bool:
    """检查独立引用，而不只是同名行。

    已注册模型可能直接引用对象键（即使没有 artifact_id），共享的
    Tracking 运行、续训任务与流水线可能引用 ID。扫描不完整或超限
    时抛错，调用方随后选择保留而不是删除。
    """
    related = _rows(
        data,
        "TrainingArtifact",
        filters=(DataFilter("object_key", "eq", object_key),),
        fields=("job_id", "project_id", "source", "deleted"),
    )
    artifact_ids = {str(row.key.id) for row in related}
    if artifact_id:
        artifact_ids.add(artifact_id)
    if any(
        str(row.fields["project_id"]) != project_id
        or str(row.fields["job_id"]) != job_id
        or (not row.fields["deleted"] and str(row.key.id) != artifact_id)
        for row in related
    ):
        return True
    references = {
        object_key,
        *artifact_ids,
        *(str(value) for value in checkpoint_ids),
    } - {""}
    # 历史模型版本总是绑定训练产物；正常模型注册会校验项目范围。
    # 当前已注册模型也可能持有原始对象键。
    for row in _rows(data, "ModelVersion", fields=("artifact_id",)):
        if str(row.fields.get("artifact_id") or "") in artifact_ids:
            return True
    for row in _rows(
        data, "RegisteredModelVersion", fields=("source_artifact_id", "object_key")
    ):
        if (
            str(row.fields.get("source_artifact_id") or "") in artifact_ids
            or row.fields.get("object_key") == object_key
        ):
            return True
    for row in _rows(
        data,
        "ModelSignature",
        fields=("examples_artifact_id",),
        page_size=1,
        limit=2000,
    ):
        if str(row.fields.get("examples_artifact_id") or "") in artifact_ids:
            return True
    for art_id in artifact_ids:
        for row in _rows(
            data,
            "TrackingArtifactRef",
            filters=(DataFilter("artifact_id", "eq", art_id),),
            fields=("run_id",),
        ):
            # Tracking 是独立的保留域：source 与 job_id 用户可写，
            # 原始样本会镜像到外部遥测。即使同任务的 run 也可能被
            # 独立注册或共享。在该域证明独占所有权并原子关闭全部
            # 异步写入方之前，不移除被引用的产物。
            return True

    for art_id in artifact_ids:
        count = data.repository("ProfilerTraceSummary").query_named(
            NamedQueryRequest(
                name="profiler_artifact_reference_count",
                filters=DataPredicate.all_of(
                    DataFilter("trace_artifact_id", "eq", art_id)
                ),
                parameters={"owner_id": job_id, "scope_id": project_id},
            )
        )
        if (
            type(count) is not ScalarResultDTO
            or count.name != "profiler_artifact_reference_count"
            or type(count.value) is not int
            or count.value < 0
        ):
            raise Conflict("独立 profiler 引用检查未完成")
        if count.value:
            return True
    for row in scan_jobs(
        data, fields=("project_id", "resume_checkpoint_id", "repro_bundle_json")
    ):
        if (str(row.fields["project_id"]) == project_id and str(row.key.id) in deleting_job_ids):
            continue
        if str(row.key.id) != job_id and (
            _matches(str(row.fields.get("resume_checkpoint_id") or ""), references)
            or _matches(row.fields.get("repro_bundle_json"), references)
        ):
            return True
    for row in _rows(
        data,
        "PipelineCacheEntry",
        fields=("job_id", "artifact_uri", "cache_value_json"),
    ):
        if _matches(row.fields.get("artifact_uri"), references) or _matches(
            row.fields.get("cache_value_json"), references
        ):
            return True
    for row in _rows(
        data,
        "TensorBoardEventFile",
        filters=(DataFilter("object_key", "eq", object_key),),
        fields=("job_id",),
        page_size=200,
    ):
        # TensorBoard 事件文件有自己保留的 Tracking/遥测生命周期，
        # 包括同任务内的引用。
        return True
    return False


def assert_scope_independent_assets(
    data, *, project_id: str, experiment_id: str | None = None, include_assets: bool = False,
    approved_workspace_scope: tuple = (),
):
    """不销毁独立持久资源所需的父级范围。

    单任务删除可以让独立 run 或模型保留在既有项目/实验中；父级
    移除不能使它们变得不可访问。
    """
    project = DataFilter("project_id", "eq", project_id)
    if experiment_id is None:
        assert_project_quiescent(data, project_id, approved_workspace_scope=approved_workspace_scope)
    if experiment_id is not None:
        experiment = DataFilter("experiment_id", "eq", experiment_id)
        for model in ("TrackingRun", "ExperimentReport"):
            if _exists(data, model, project, experiment, select=("id",)):
                raise Conflict("实验仍有独立 Tracking 运行或报告，请先迁移或保留实验")
        for model in ("ModelVersion", "RunSavedView"):
            for row in _rows(
                data,
                model,
                filters=(project,),
                fields=("experiment_id",),
                page_size=200,
            ):
                if str(row.fields.get("experiment_id") or "") == experiment_id:
                    raise Conflict("实验仍有独立模型或视图，请先迁移或保留实验")
    elif include_assets:
        for model, field, allowed, message in (
            ("TrackingRun", "status", {"finished", "completed", "failed", "cancelled", "killed"}, "请先结束项目中的运行记录"),
            ("PipelineRun", "state", {"completed", "failed", "cancelled"}, "请先停止项目中的流水线"),
            ("TensorBoardSession", "status", {"stopped", "failed", "expired", "archived"}, "请先停止项目中的 TensorBoard 会话"),
        ):
            for row in _rows(data, model, filters=(project,), fields=(field,), page_size=100):
                if row.fields[field] not in allowed:
                    raise Conflict(message)
    else:
        for model in (
            "TrackingRun",
            "RegisteredModel",
            "RegisteredModelVersion",
            "ModelVersion",
            "RunSavedView",
            "RunComparisonSet",
            "ExperimentReport",
            "Pipeline",
            "TensorBoardEventFile",
        ):
            if _exists(data, model, project, select=("project_id",)):
                raise Conflict("项目仍有独立运行、注册资产或报告，请先迁移或保留项目")


def assert_project_quiescent(data, project_id: str, *, approved_workspace_scope: tuple = ()) -> None:
    """删除项目前拒绝活跃的导入与未回收的存储。"""
    project = DataFilter("project_id", "eq", project_id)
    workspace_owners = {item["id"]: item["owner_user_id"] for item in approved_workspace_scope}
    for model in ("StorageReservation", "StorageAllocation"):
        for row in _rows(data, model, filters=(project, DataFilter("state", "eq", "active")),
                         fields=("owner_plugin_id", "workspace_id", "user_id")):
            fields = row.fields
            if (fields["owner_plugin_id"] != "training-workspace"
                    or workspace_owners.get(str(fields["workspace_id"])) != fields["user_id"]):
                raise Conflict("项目仍有未纳入本次审批范围的工作区存储，须先完成回收")
    if _exists(data, "ManagedCodeRepositoryOperation", project,
               DataFilter("state", "in", ("queued", "running", "syncing")), select=("state",)):
        raise Conflict("项目仓库正在开通或同步，请等待相关操作结束")
    if _exists(data, "CodeSnapshot", project,
               DataFilter("status", "in", ("pending", "running")), select=("status",)):
        raise Conflict("项目代码快照仍在准备，请等待相关任务结束")
    if _exists(data, "DatasetImportJob", project,
               DataFilter("state", "in", ("queued", "running")), select=("state",)):
        raise Conflict("请先取消或等待项目中的数据集导入")
    if _exists(data, "DatasetExternalImportLease", project,
               DataFilter("status", "in", ("issuing", "issued", "finalizing")), select=("status",)):
        raise Conflict("请先取消或等待项目中的外部数据集导入")
    jobs = scan_jobs(data, ("state", "actual_gpu_hours", "reserved_gpu_hours"), (project,))
    job_map = {str(job.key.id): job for job in jobs}
    for attempt in scan_rows(data, "TrainingJobAttempt", filters=(project,),
                         fields=("state", "artifact_cleanup_pending", "job_id",
                                 "runner_exec_handle", "runner_resource_id",
                                 "assigned_node_uuids_json", "assigned_gpu_alloc_ids_json",
                                 "artifact_delivery_json")):
        fields = attempt.fields
        if fields["artifact_cleanup_pending"]:
            raise Conflict("项目训练执行或产物清理尚未完成，请等待任务回收")
        if fields["state"] not in TERMINAL | {"killed"}:
            parent = job_map.get(str(fields["job_id"]))
            # 历史从未派发的尝试不拥有任何执行或存储。
            if not (fields["state"] == "running" and parent is not None
                    and parent.fields["state"] in TERMINAL
                    and parent.fields["actual_gpu_hours"] is not None
                    and parent.fields["reserved_gpu_hours"] is not None
                    and Decimal(str(parent.fields["reserved_gpu_hours"])) == 0
                    and fields["runner_exec_handle"] == ""
                    and fields["runner_resource_id"] == ""
                    and fields["assigned_node_uuids_json"] == []
                    and fields["assigned_gpu_alloc_ids_json"] == []
                    and fields["artifact_delivery_json"] == {}):
                raise Conflict("项目训练执行或产物清理尚未完成，请等待任务回收")
    job_ids = tuple(job_map)
    for start in range(0, len(job_ids), 200):
        batch = job_ids[start:start + 200]
        for attempt in scan_rows(data, "TrainingJobAttempt", filters=(DataFilter("job_id", "in", batch),),
                             fields=("project_id",)):
            if str(attempt.fields["project_id"]) != project_id:
                raise Conflict("项目训练尝试归属不一致")
        for model, owner, conditions, field in (
            ("QueueEntry", "job_id", DataFilter("state", "in", ("waiting", "allocating", "ready", "dispatched")), "state"),
            ("GpuAllocation", "job_id", DataFilter("state", "in", ("reserved", "active")), "state"),
            ("NodeComputeReservation", "job_id", DataFilter("active", "eq", True), "active"),
            ("GangRendezvousPortLease", "owner_job_id", DataFilter("state", "eq", "active"), "state"),
        ):
            if _exists(data, model, DataFilter(owner, "in", batch), conditions, select=(field,)):
                raise Conflict("项目训练资源尚未释放，请等待任务回收")


def delete_project_assets(data, project_id: str):
    """级联删除项目的全部派生资产行，返回各模型删除计数。"""
    project = DataFilter("project_id", "eq", project_id)

    def remove(model, owner, field, size=100):
        """按归属过滤批量删除模型行并返回删除计数。"""
        repository = data.repository(model)
        rows = _rows(data, model, filters=(owner,), fields=(field,), page_size=size)
        for row in rows:
            if str(row.fields[field]) != str(owner.value):
                raise Conflict("项目资产归属不一致")
            repository.delete(row.key, expected_version=row.version)
        return len(rows)

    for run in _rows(data, "PipelineRun", filters=(project,), fields=("project_id",)):
        remove("PipelineStepRun", DataFilter("pipeline_run_id", "eq", str(run.key.id)), "pipeline_run_id")
    for pipeline in _rows(data, "Pipeline", filters=(project,), fields=("project_id",)):
        for model in ("PipelineConditional", "PipelineEdge", "PipelineStep"):
            remove(model, DataFilter("pipeline_id", "eq", str(pipeline.key.id)), "pipeline_id")
    counts = {}
    for model in (
        "PipelineStepContract", "PipelineCacheEntry", "PipelineRun", "Pipeline",
        "ModelPromotionRequest", "ModelAlias", "ModelSignature", "ModelCard",
        "RegisteredModelVersion", "RegisteredModel", "EvaluationResult", "ModelVersion",
        "RunSavedView", "RunComparisonSet", "ExperimentReport",
        "TensorBoardProxyGrant", "TensorBoardSession", "ProfilerTraceSummary", "TensorBoardEventFile",
        "TrainingUnifiedTimelineEvent", "TrackingTokenGrant", "TrackingIngestBatch",
        "TrackingParam", "TrackingTag", "TrackingMetricSample", "TrackingMetricAgg",
        "TrackingArtifactRef", "TrackingInputDataset", "TrackingRun",
    ):
        count = remove(model, project, "project_id", 1 if model in {"ModelSignature", "ModelCard"} else 100)
        if count:
            counts[model] = count
    return counts


def retire_project_artifacts(data, project_id: str, job_ids: frozenset[str]):
    """标记删除项目内指定任务集合的产物行及其检查点。

    遇到独立/共享产物或受保护引用时抛 Conflict，阻止范围删除。
    """
    artifacts = data.repository("TrainingArtifact")
    for row in _rows(
        data, "TrainingArtifact",
        filters=(DataFilter("project_id", "eq", project_id), DataFilter("deleted", "eq", False)),
        fields=("object_key", "job_id"),
    ):
        job_id = str(row.fields["job_id"])
        key = str(row.fields["object_key"])
        if job_id not in job_ids or key.startswith("guarded/"):
            raise Conflict("仍有独立或共享产物，不能永久删除所属范围")
        checkpoints = _rows(
            data, "Checkpoint", filters=(DataFilter("artifact_id", "eq", str(row.key.id)),),
            fields=("project_id", "job_id"),
        )
        if any(str(c.fields["project_id"]) != project_id or str(c.fields["job_id"]) != job_id
               for c in checkpoints) or protected_reference(
            data, project_id=project_id, job_id=job_id, object_key=key,
            artifact_id=str(row.key.id), checkpoint_ids=tuple(str(c.key.id) for c in checkpoints),
            deleting_job_ids=job_ids,
        ):
            raise Conflict("仍有共享产物，不能永久删除项目")
        artifacts.update(row.key, UpdateRecord({"deleted": True, "deleted_at": system_now()}),
                         expected_version=row.version, select=("deleted",))
        for checkpoint in checkpoints:
            data.repository("Checkpoint").delete(checkpoint.key, expected_version=checkpoint.version)


def assert_scope_no_retained_artifacts(
    data, *, project_id: str, experiment_id: str | None = None
):
    """断言范围内没有未删除的训练产物行。"""
    for item in _rows(
        data,
        "TrainingArtifact",
        filters=(
            DataFilter("project_id", "eq", project_id),
            DataFilter("deleted", "eq", False),
        ),
        fields=("experiment_id",),
    ):
        if experiment_id is None or str(item.fields["experiment_id"]) == experiment_id:
            raise Conflict("仍有独立或共享产物，不能永久删除所属范围")


def assert_reclaimed(
    data,
    *,
    job_id: str,
    project_id: str,
    state: str,
    runner_handle: str,
    actual_gpu_hours=None,
    reserved_gpu_hours=0,
) -> None:
    """断言任务的全部资源与执行已可信回收，否则抛 Conflict。

    覆盖：终态与用量结算、外部写入声明、调度队列、存储/GPU/CPU/
    分布式租约、训练尝试清理、运行环境回收证明。
    """
    if state not in TERMINAL:
        raise Conflict("只能永久删除已结束任务")
    if actual_gpu_hours is None and (
        runner_handle or float(reserved_gpu_hours or 0) > 0
    ):
        raise Conflict("任务用量尚未完成终态结算")
    # 历史直签 URL 无法单独吊销，仅凭过期也不证明此前放行的
    # PUT/compose 已终止。具体的不确定任务专属外部写入保持阻断。
    for claim in _rows(
        data,
        "JobOutboxEvent",
        filters=(
            DataFilter("aggregate_id", "eq", job_id),
            DataFilter(
                "event_type", "in", (EXTERNAL_WRITE_PENDING, EXTERNAL_WRITE_ISSUED)
            ),
        ),
        fields=("project_id", "payload_json"),
    ):
        if str(claim.fields["project_id"]) != project_id:
            raise Conflict("任务外部写入归属无效")
        payload = claim.fields["payload_json"]
        # 显式的独立 TensorBoard/Tracking 引用是保留项，不从调用方
        # 提供的任意 source/job 标签推断。
        if payload.get("kind") == "tensorboard_presign" and _exists(
            data,
            "TensorBoardEventFile",
            DataFilter("object_key", "eq", payload.get("object_key")),
            select=("job_id",),
        ):
            continue
        if payload.get("kind") == "sdk_presign":
            artifact_rows = _rows(
                data,
                "TrainingArtifact",
                filters=(DataFilter("object_key", "eq", payload.get("object_key")),),
                fields=("source", "job_id"),
            )
            if any(
                row.fields["source"] == "sdk"
                and _exists(
                    data,
                    "TrackingArtifactRef",
                    DataFilter("artifact_id", "eq", str(row.key.id)),
                    select=("run_id",),
                )
                for row in artifact_rows
            ):
                continue
        raise Conflict("历史外部上传尚无可信终止证明，任务清理保持待确认")
    if _exists(
        data,
        "QueueEntry",
        DataFilter("job_id", "eq", job_id),
        DataFilter("state", "in", ("waiting", "allocating", "ready", "dispatched")),
        select=("state",),
    ):
        raise Conflict("任务调度队列尚未关闭")
    for model in ("StorageReservation", "StorageAllocation"):
        if _exists(
            data,
            model,
            DataFilter("workspace_id", "eq", job_id),
            DataFilter("project_id", "eq", project_id),
            DataFilter("state", "eq", "active"),
            select=("state",),
        ):
            raise Conflict("任务存储资源尚未释放")
    archive_claims = (
        data.repository("ExperimentArchiveClaim")
        .list(
            DataQuery(
                filters=(DataFilter("job_id", "eq", job_id),),
                select=("state",),
                page_size=1,
            )
        )
        .records
    )
    if any(value.fields["state"] == "running" for value in archive_claims):
        raise Conflict("任务归档写入尚未结束")
    if _exists(
        data,
        "GpuAllocation",
        DataFilter("job_id", "eq", job_id),
        DataFilter("state", "in", ("reserved", "active")),
        select=("state",),
    ):
        raise Conflict("任务 GPU 资源尚未释放")
    if _exists(
        data,
        "NodeComputeReservation",
        DataFilter("job_id", "eq", job_id),
        DataFilter("active", "eq", True),
        select=("active",),
    ):
        raise Conflict("任务 CPU 或内存资源尚未释放")
    if _exists(
        data,
        "GangRendezvousPortLease",
        DataFilter("owner_job_id", "eq", job_id),
        DataFilter("state", "eq", "active"),
        select=("state",),
    ):
        raise Conflict("任务分布式运行租约尚未释放")
    attempts = _rows(
        data,
        "TrainingJobAttempt",
        filters=(DataFilter("job_id", "eq", job_id),),
        fields=(
            "project_id",
            "runner_exec_handle",
            "runner_resource_id",
            "runner_kind",
            "state",
            "artifact_cleanup_pending",
            "artifact_delivery_json",
            "assigned_node_uuids_json",
        ),
    )
    if any(
        row.fields["artifact_cleanup_pending"]
        or row.fields["state"] not in TERMINAL | {"killed"}
        for row in attempts
    ):
        raise Conflict("训练执行或产物回收尚未完成")
    if any(
        (row.fields.get("artifact_delivery_json") or {}).get("transfer_id")
        and (row.fields.get("artifact_delivery_json") or {}).get("guarded_protocol")
        != "guarded_chunk_v1"
        for row in attempts
    ):
        raise Conflict("历史任务存在未能证明终止的直接产物上传")

    # 每个具体执行都要求实际清理成功；历史回执缺失不能作为
    # 已回收的证据。
    handles = {
        str(row.fields["runner_exec_handle"]): row
        for row in attempts
        if row.fields["runner_exec_handle"]
    }
    if runner_handle and runner_handle not in handles:
        raise Conflict("任务的运行环境回收记录缺失")
    if handles:
        receipts = _rows(
            data,
            "JobOutboxEvent",
            filters=(
                DataFilter("aggregate_id", "eq", job_id),
                DataFilter(
                    "event_type",
                    "in",
                    (
                        "training.observed.runner.cleanup.completed",
                        "training.observed.runner.cleanup.failed",
                        "training.observed.runner.cleanup.completed.verified",
                        "training.observed.runner.cleanup.failed.verified",
                    ),
                ),
            ),
            fields=("event_type", "payload_json", "created_at"),
        )
        for handle, attempt in handles.items():
            candidates = [
                item
                for item in receipts
                if item.fields["payload_json"].get("exec_handle_id") == handle
                and item.fields["payload_json"].get("job_id") == job_id
                and item.fields["payload_json"].get("project_id") == project_id
                and item.fields["payload_json"].get("runner_kind")
                == attempt.fields["runner_kind"]
                and item.fields["payload_json"].get("source_plugin")
                == "training-runner-" + attempt.fields["runner_kind"]
                and item.fields["payload_json"].get("node_uuid")
                in attempt.fields["assigned_node_uuids_json"]
            ]
            latest = max(
                candidates,
                key=lambda item: (
                    int(item.fields["payload_json"].get("ts") or 0),
                    item.fields["event_type"].endswith(".verified"),
                    item.fields["created_at"],
                    str(item.key.id),
                ),
                default=None,
            )
            verified = (
                latest is not None
                and latest.fields["event_type"]
                == "training.observed.runner.cleanup.completed.verified"
                and latest.fields["payload_json"].get("verified_source_plugin")
                == "training-runner-" + attempt.fields["runner_kind"]
            )
            # V5b 门控采集已结算并清除了已认证的清理标记，且与
            # 匹配的旧式回执一致，可作为历史佐证。
            delivery = attempt.fields.get("artifact_delivery_json") or {}
            corroborated = (
                latest is not None
                and latest.fields["event_type"]
                == "training.observed.runner.cleanup.completed"
                and bool(delivery.get("process_terminal"))
                and isinstance(delivery.get("results"), Mapping)
                and not attempt.fields["artifact_cleanup_pending"]
            )
            if (
                latest is None
                or not (verified or corroborated)
                or latest.fields["payload_json"].get("retain_artifacts") is not False
            ):
                raise Conflict("任务运行环境尚无完整回收证明")


def _cleanup_intent(
    transaction,
    *,
    project_id,
    experiment_id,
    job_id,
    object_key,
    kind,
    actor_user_id,
    artifact_id="",
    claim_id="",
):
    """为任务专属对象登记存储清理 GC 意图；键不归属时返回 False。"""
    if not owned_key(
        object_key,
        project_id=project_id,
        experiment_id=experiment_id,
        job_id=job_id,
        kind=kind,
    ):
        return False
    key = hashlib.sha256(
        f"{project_id}\0{job_id}\0{kind}\0{object_key}".encode()
    ).hexdigest()
    transaction.repository("JobOutboxEvent").create(
        CreateRecord(
            {
                "aggregate_id": job_id,
                "project_id": project_id,
                "event_type": GC_EVENT,
                "payload_json": {
                    "job_id": job_id,
                    "project_id": project_id,
                    "experiment_id": experiment_id,
                    "object_key": object_key,
                    "kind": kind,
                    "artifact_id": artifact_id,
                    "actor_user_id": actor_user_id,
                    "claim_id": claim_id,
                },
                "published": False,
            }
        ),
        idempotency_key=f"job-storage-cleanup:{key}",
    )
    return True


def assert_no_unverified_job_owned_legacy(data, job_id, project_id):
    """断言任务名下不存在无可信销毁证明的历史直链资产。"""
    # 不把泛化的历史行当作可安全销毁的证明。它们包括无栅栏的
    # 历史直链与延迟宿主写入。
    for artifact in _rows(
        data,
        "TrainingArtifact",
        filters=(DataFilter("job_id", "eq", job_id),),
        fields=("project_id", "source", "object_key", "deleted"),
    ):
        if str(artifact.fields["project_id"]) != project_id:
            raise Conflict("产物与任务项目不一致")
        if str(artifact.fields["object_key"]).startswith("guarded/"):
            continue
        if artifact.fields["source"] == "runner":
            raise Conflict("历史 Runner 产物无可信外部写入终止证明")
        # SDK/注册/独立 Tracking 资产保留，绝不销毁。
    for model, key_field in (
        ("TrainingJobLogChunk", "object_key"),
        ("ExperimentArchive", "bundle_object_key"),
    ):
        for row in scan_rows(
            data,
            model,
            filters=(DataFilter("job_id", "eq", job_id),),
            fields=(key_field,),
        ):
            key=str(row.fields[key_field])
            if model=="TrainingJobLogChunk" and key.startswith("business-log:"):
                # 精确索引/回执将在同一删除事务的可靠清理中核验。
                continue
            if not key.startswith("guarded/"):
                raise Conflict("历史日志或归档缺少保护存储证明，任务清理保持待确认")


def delete_job_rows(
    transaction, job, *, project_id, experiment_id, actor_user_id, approval_id
):
    """单任务永久逻辑删除；字节销毁由 outbox 异步执行。"""
    from ..repositories.reliable_output_retention import purge_reliable_output_for_job
    from .guarded_artifacts import purge_guarded_artifacts_for_job

    job_id = str(job.key.id)
    if (
        str(job.fields["project_id"]) != project_id
        or str(job.fields["experiment_id"]) != experiment_id
    ):
        raise Conflict("任务资源归属已改变")
    touch_job(transaction, job_id, project_id)
    job = transaction.repository("TrainingJob").get(
        key=RecordKey(job_id), select=_JOB_FIELDS
    )
    assert_reclaimed(
        transaction,
        job_id=job_id,
        project_id=project_id,
        state=job.fields["state"],
        runner_handle=str(job.fields.get("runner_exec_handle") or ""),
        actual_gpu_hours=job.fields.get("actual_gpu_hours"),
        reserved_gpu_hours=job.fields.get("reserved_gpu_hours"),
    )
    cancel_unstarted_writes(transaction, job_id=job_id, project_id=project_id)
    assert_no_unverified_job_owned_legacy(transaction, job_id, project_id)
    version = purge_reliable_output_for_job(
        transaction,
        project_id=project_id,
        job_id=job_id,
        state=job.fields["state"],
        version=job.version,
    )
    version = purge_guarded_artifacts_for_job(
        transaction,
        project_id=project_id,
        job_id=job_id,
        state=job.fields["state"],
        version=version,
    )
    from ..repositories.deletion_batches import delete_unversioned
    for model in ("TrainingJobMetric", "TrainingJobLogChunk"):
        delete_unversioned(transaction.repository(model),
                           (DataFilter("job_id", "eq", job_id),), ("job_id",))
    retained = _rows(
        transaction,
        "TrackingRun",
        filters=(DataFilter("job_id", "eq", job_id),),
        fields=("project_id", "experiment_id"),
    )
    if any(
        str(r.fields["project_id"]) != project_id
        or str(r.fields["experiment_id"]) != experiment_id
        for r in retained
    ):
        raise Conflict("Tracking 运行与任务归属不一致")
    preserved = len(
        [
            r
            for r in _rows(
                transaction,
                "TrainingArtifact",
                filters=(
                    DataFilter("job_id", "eq", job_id),
                    DataFilter("deleted", "eq", False),
                ),
                fields=("id",),
            )
        ]
    )
    transaction.repository("JobOutboxEvent").create(
        CreateRecord(
            {
                "aggregate_id": job_id,
                "project_id": project_id,
                "event_type": DELETE_EVENT,
                "payload_json": {
                    "job_id": job_id,
                    "project_id": project_id,
                    "experiment_id": experiment_id,
                    "approval_id": approval_id,
                    "actor_user_id": actor_user_id,
                    "preserved_references": preserved,
                    "retained_tracking_runs": len(retained),
                    "tracking_retention_reason": "independent_domain",
                },
                "published": False,
            }
        ),
        idempotency_key=f"job-deleted:{job_id}",
    )
    transaction.repository("TrainingJob").delete(job.key, expected_version=version)
    return preserved


def consume_storage_cleanup(plugin, record):
    """历史对象清理入口：需要可信外部写入终止凭证，不执行通用删除。"""
    raise Conflict("历史对象清理保持待确认，需可信外部写入终止凭证，不执行通用删除")


_JOB_FIELDS = (
    "id",
    "project_id",
    "experiment_id",
    "state",
    "runner_exec_handle",
    "name",
    "actual_gpu_hours",
    "reserved_gpu_hours",
)


def _plugin():
    """返回当前插件实例。"""
    from .. import _get_plugin

    return _get_plugin()


def _authorize(actor: ActorContext, project_id: str, *, data) -> bool:
    """校验调用者的任务删除权限；超管路径返回 True。

    Raises:
        Forbidden: 匿名、服务身份、缺删除权限或需要项目管理员。
    """
    if actor.is_anonymous or actor.is_service_actor:
        raise Forbidden("需要明确的任务删除权限")
    check = _plugin().ctx.users.check_permission(
        user_id=actor.user_id, permissions=(PERMISSION,)
    )
    if check.allowed is not True:
        raise Forbidden("需要明确的任务删除权限")
    if not ProjectAuthorizationRepository(data).is_admin(
        project_id, user_id=actor.user_id
    ):
        # 审批里保存的超管标记不是当前权限。
        try:
            profile = _plugin().ctx.users.get_current_profile()
        except Exception:
            raise Forbidden("需要项目管理员权限") from None
        if profile.user_id != actor.user_id or profile.is_superuser is not True:
            raise Forbidden("需要项目管理员权限")
        return True
    return False


def _require_delete_count_capability(data) -> None:
    """要求已批准的精确关联计数权限，防止删除路径被降级绕过。"""
    if data.repository("ProfilerTraceSummary").has_restricted_named_query("profiler_artifact_reference_count") is not True:
        raise Forbidden("任务删除缺少已批准的精确关联计数权限")


def job_delete_eligibility(actor: ActorContext, job_id: str, *, data=None) -> tuple[bool, str]:
    """评估当前身份能否永久删除该任务。

    Args:
        actor: 调用身份。
        job_id: 任务 ID。
        data: 数据客户端；缺省取插件实例。

    Returns:
        ``(是否可删, 不可删原因)``；不可删时原因为空串或提示。
    """
    data = data or _plugin().ctx.data
    try:
        job = data.repository("TrainingJob").get(key=RecordKey(job_id), select=_JOB_FIELDS)
        if job is None or job.fields["state"] not in TERMINAL:
            return False, ""
        project_id = str(job.fields["project_id"])
        _authorize(actor, project_id, data=data)
        _require_delete_count_capability(data)
    except Exception:
        # 不向缺少用户/宿主能力的调用方暴露细节。
        return False, ""
    try:
        assert_reclaimed(
            data, job_id=job_id, project_id=project_id, state=job.fields["state"],
            runner_handle=str(job.fields.get("runner_exec_handle") or ""),
            actual_gpu_hours=job.fields.get("actual_gpu_hours"),
            reserved_gpu_hours=job.fields.get("reserved_gpu_hours"),
        )
        assert_no_unverified_job_owned_legacy(data, job_id, project_id)
        return True, ""
    except Conflict as exc:
        return False, exc.message
    except Exception:
        return False, "无法核实任务资源回收状态，请稍后重试"


def can_delete_job(actor: ActorContext, job_id: str, *, data=None) -> bool:
    """当前身份是否可永久删除该任务。"""
    return job_delete_eligibility(actor, job_id, data=data)[0]


def _storage_pending(data, job_id, project_id):
    """判断任务是否还有未发布的受保护清理墓碑事件。"""
    from ..repositories.reliable_output_retention import BUSINESS_OUTPUT_DELETE_EVENT, GUARDED_PURGE_EVENT

    return _exists(
        data,
        "JobOutboxEvent",
        DataFilter("aggregate_id", "eq", job_id),
        DataFilter("project_id", "eq", project_id),
        DataFilter("event_type", "in", (GUARDED_PURGE_EVENT,BUSINESS_OUTPUT_DELETE_EVENT)),
        DataFilter("published", "eq", False),
        select=("event_type",),
    )


def _approved_delete(actor, job_id, project_id, approval_id, *, data):
    """审批通过后的任务永久删除：事务内复核权限并栅栏并发。"""
    # 宿主用户权限/profile 能力被有意禁止在数据事务内调用。进入
    # 事务前先检查当前权限，进入后在事务内复核项目成员身份。
    current_superuser = _authorize(actor, project_id, data=data)
    _require_delete_count_capability(data)
    with data.transaction() as transaction:
        job = transaction.repository("TrainingJob").get(
            key=RecordKey(job_id), select=_JOB_FIELDS
        )
        if job is None:
            events = _rows(
                transaction,
                "JobOutboxEvent",
                filters=(
                    DataFilter("aggregate_id", "eq", job_id),
                    DataFilter("event_type", "eq", DELETE_EVENT),
                    DataFilter("project_id", "eq", project_id),
                ),
                fields=("payload_json",),
            )
            if any(
                e.fields["payload_json"].get("approval_id") == approval_id
                for e in events
            ):
                return {
                    "deleted": True,
                    "state": "already_deleted",
                    "job_id": job_id,
                    "storage_cleanup_pending": _storage_pending(
                        transaction, job_id, project_id
                    ),
                    "approval_id": approval_id,
                }
            raise NotFound("训练任务不存在")
        if str(job.fields["project_id"]) != project_id:
            raise Forbidden("任务与审批项目不一致")
        # 项目成员编辑会推进同一项目版本。先读成员资格再 CAS 项目
        # 行，在声明式数据事务内栅栏并发的角色或归属变更。
        projects = transaction.repository("Project")
        project = projects.get(
            key=RecordKey(project_id), select=("membership_version",)
        )
        if project is None:
            raise NotFound("训练项目不存在")
        if not current_superuser and not ProjectAuthorizationRepository(
            transaction
        ).is_admin(project_id, user_id=actor.user_id):
            raise Forbidden("需要项目管理员权限")
        projects.update(
            project.key,
            UpdateRecord({"membership_version": project.fields["membership_version"]}),
            expected_version=project.version,
        )
        preserved = delete_job_rows(
            transaction,
            job,
            project_id=project_id,
            experiment_id=str(job.fields["experiment_id"]),
            actor_user_id=actor.user_id,
            approval_id=approval_id,
        )
    return {
        "deleted": True,
        "state": "deleted",
        "job_id": job_id,
        "approval_id": approval_id,
        "preserved_references": preserved,
        "storage_cleanup_pending": _storage_pending(data, job_id, project_id),
    }


def request_job_delete(
    actor: ActorContext, job_id: str, *, approval_token: str = ""
) -> dict:
    """申请永久删除训练任务：先走审批门控，再执行删除。

    Args:
        actor: 调用身份。
        job_id: 任务 ID。
        approval_token: 审批幂等令牌；缺省按任务派生。

    Returns:
        删除结果字典；待审批时含 ``approval_id``。
    """
    data = _plugin().ctx.data
    job = data.repository("TrainingJob").get(key=RecordKey(job_id), select=_JOB_FIELDS)
    if job is None:
        events = _rows(
            data,
            "JobOutboxEvent",
            filters=(
                DataFilter("aggregate_id", "eq", job_id),
                DataFilter("event_type", "eq", DELETE_EVENT),
            ),
            fields=("project_id", "payload_json"),
        )
        if events:
            event = events[0]
            _authorize(actor, str(event.fields["project_id"]), data=data)
            return {
                "deleted": True,
                "state": "already_deleted",
                "job_id": job_id,
                "storage_cleanup_pending": _storage_pending(
                    data, job_id, str(event.fields["project_id"])
                ),
                "approval_id": event.fields["payload_json"].get("approval_id"),
            }
        raise NotFound("训练任务不存在")
    project_id = str(job.fields["project_id"])
    _authorize(actor, project_id, data=data)
    _require_delete_count_capability(data)
    assert_reclaimed(
        data,
        job_id=job_id,
        project_id=project_id,
        state=job.fields["state"],
        runner_handle=str(job.fields.get("runner_exec_handle") or ""),
        actual_gpu_hours=job.fields.get("actual_gpu_hours"),
        reserved_gpu_hours=job.fields.get("reserved_gpu_hours"),
    )
    assert_no_unverified_job_owned_legacy(data, job_id, project_id)
    from .approval_gate import request_approval, STATUS_PENDING

    display_name = "".join(ch if ord(ch) >= 32 else " " for ch in str(job.fields["name"]))[:500]
    decision = request_approval(
        operation="training.delete.job",
        resource_id=job_id,
        requester_user_id=actor.user_id,
        reason=f"永久删除训练任务 {display_name}",
        urgency="high",
        idempotency_token=approval_token or f"delete-job:{job_id}",
        pending_context={
            "job_id": job_id,
            "project_id": project_id,
            "resource_name": display_name,
            "actor_is_superuser": actor.is_superuser,
        },
    )
    if not decision.approved:
        return {
            "deleted": False,
            "state": "pending_approval"
            if decision.status == STATUS_PENDING
            else decision.status,
            "job_id": job_id,
            "approval_id": decision.approval_id,
        }
    return _approved_delete(actor, job_id, project_id, decision.approval_id, data=data)
