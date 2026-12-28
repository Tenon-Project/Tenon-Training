"""有界、经校验的 Runner 受保护产物分块；不暴露直链或原始字节的 DB 载荷。"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import re
from collections.abc import Mapping

from src.plugin_sdk.data import (
    CreateRecord,
    DataFilter,
    DataQuery,
    DataSort,
    RecordKey,
    UpdateRecord,
)
from ..exceptions import Conflict, Forbidden, ValidationError
from ..reliable_log_keys import uuid_text, digest_text, bounded_int, HANDLE

PROTOCOL = "guarded_chunk_v1"
CHUNK_LIMIT = 512 * 1024
ARTIFACT_LIMIT = 1024**3
MAX_PARTS = ARTIFACT_LIMIT // CHUNK_LIMIT + 1
MAX_OUTPUTS = 128
ARTIFACT_INTENT = "training.job.guarded_artifact.write_intent"
_FIELDS = ("aggregate_id", "project_id", "event_type", "payload_json", "published")
_PREFIX = re.compile(
    r"guarded/jobs/([^/]+)/executions/([^/]+)/artifacts/([a-f0-9]{32})/([0-9]{3})/(.+)"
)
_TRANSFER = re.compile(r"[a-f0-9]{32}")


def hash_bytes(data):
    """计算字节的 SHA-256 十六进制摘要。"""
    return hashlib.sha256(data).hexdigest()


def canonical_json(value):
    """序列化为规范 JSON：键排序、紧凑分隔、ASCII 且禁 NaN。"""
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False
    ).encode("ascii")


def transfer_text(value):
    """校验并返回规范格式的受保护传输标识。"""
    if type(value) is not str or _TRANSFER.fullmatch(value) is None:
        raise ValidationError("invalid guarded transfer")
    return value


def _prefix(job, handle, transfer, index):
    """构造受保护产物的公共键前缀；校验 handle 与序号边界。"""
    if type(handle) is not str or HANDLE.fullmatch(handle) is None:
        raise ValidationError("invalid guarded dispatch")
    return f"guarded/jobs/{uuid_text(job)}/executions/{handle}/artifacts/{transfer_text(transfer)}/{bounded_int(index, upper=MAX_OUTPUTS - 1):03d}/"


def artifact_chunk_key(job, handle, transfer, index, offset, digest):
    """构造产物分块对象键（偏移 20 位零填充 + 摘要）。"""
    return f"{_prefix(job, handle, transfer, index)}{bounded_int(offset, upper=ARTIFACT_LIMIT - 1):020d}-{digest_text(digest)}.bin"


def artifact_manifest_key(
    job, handle, transfer, index, full_digest, full_size, digest, size
):
    """构造产物清单对象键（含整包摘要/大小与清单摘要/大小）。"""
    return f"{_prefix(job, handle, transfer, index)}manifest-{digest_text(full_digest)}-{bounded_int(full_size, upper=ARTIFACT_LIMIT)}-{digest_text(digest)}-{bounded_int(size, lower=1, upper=CHUNK_LIMIT)}.json"


def parse_artifact_key(key):
    """解析受保护产物对象键并做规范形式回验。

    只接受分块或清单两类键，且必须与构造函数产出逐字符一致，防止
    非规范键绕过校验。

    Args:
        key: 对象键。

    Returns:
        ``(job, handle, transfer, index, kind, offset, digest, size)`` 八元组。

    Raises:
        ValidationError: 键格式非法或规范回验失败。
    """
    match = _PREFIX.fullmatch(key) if type(key) is str else None
    if match is None:
        raise ValidationError("invalid guarded artifact key")
    job, handle, transfer, raw_index, suffix = match.groups()
    index = int(raw_index)
    if m := re.fullmatch(r"([0-9]{20})-([a-f0-9]{64})\.bin", suffix):
        offset = int(m[1])
        digest = m[2]
        if key != artifact_chunk_key(job, handle, transfer, index, offset, digest):
            raise ValidationError("noncanonical guarded artifact part")
        return job, handle, transfer, index, "chunk", offset, digest, None
    if m := re.fullmatch(
        r"manifest-([a-f0-9]{64})-([0-9]+)-([a-f0-9]{64})-([0-9]+)\.json", suffix
    ):
        full, full_size, digest, size = m[1], int(m[2]), m[3], int(m[4])
        if key != artifact_manifest_key(
            job, handle, transfer, index, full, full_size, digest, size
        ):
            raise ValidationError("noncanonical guarded artifact manifest")
        return job, handle, transfer, index, "manifest", None, digest, size
    raise ValidationError("invalid guarded artifact object")


def decode_chunk(body_b64, digest):
    """解码并校验 base64 产物分块：限长、规范编码且摘要匹配。"""
    if type(body_b64) is not str or len(body_b64) > ((CHUNK_LIMIT + 2) // 3) * 4:
        raise ValidationError("artifact chunk exceeds transfer limit")
    try:
        raw = base64.b64decode(body_b64, validate=True)
    except (ValueError, binascii.Error):
        raise ValidationError("invalid artifact chunk") from None
    if (
        not 1 <= len(raw) <= CHUNK_LIMIT
        or base64.b64encode(raw).decode("ascii") != body_b64
        or hash_bytes(raw) != digest_text(digest)
    ):
        raise ValidationError("artifact chunk digest or length mismatch")
    return raw


def intent_payload(
    *,
    job,
    project,
    experiment,
    attempt,
    handle,
    node,
    transfer,
    index,
    key,
    digest,
    size,
    kind,
    offset=None,
):
    """构造受保护产物写入意图载荷；键与身份字段逐项核对。

    Args:
        job: 任务 UUID。
        project: 项目 UUID。
        experiment: 实验 UUID。
        attempt: 执行尝试 UUID。
        handle: 执行 handle。
        node: 节点 UUID。
        transfer: 传输标识。
        index: 产物序号。
        key: 对象键。
        digest: 内容摘要。
        size: 内容大小。
        kind: 对象类型（``chunk`` / ``manifest``）。
        offset: 分块偏移（清单类型时为 None）。

    Returns:
        意图载荷字典。

    Raises:
        Forbidden: 键身份与字段不匹配。
        ValidationError: UUID 或序号非法。
    """
    job, project, experiment, attempt, node = map(
        uuid_text, (job, project, experiment, attempt, node)
    )
    j, h, t, i, k, o, d, known = parse_artifact_key(key)
    if (
        (j, h, t, i, k, o, d) != (job, handle, transfer, index, kind, offset, digest)
        or known is not None
        and known != size
    ):
        raise Forbidden("guarded artifact intent identity mismatch")
    bounded_int(size, lower=1, upper=CHUNK_LIMIT)
    return {
        "job_id": job,
        "project_id": project,
        "experiment_id": experiment,
        "attempt_id": attempt,
        "exec_handle_id": handle,
        "node_uuid": node,
        "transfer_id": transfer,
        "index": index,
        "key": key,
        "digest": digest,
        "size": size,
        "kind": kind,
        "offset": offset,
        "status": "pending",
    }


def validate_intent(row, *, job, project):
    """校验 outbox 意图行的字段、归属与事件类型并返回载荷。

    Args:
        row: outbox 意图记录。
        job: 任务 UUID。
        project: 项目 UUID。

    Returns:
        意图载荷字典。

    Raises:
        Forbidden: 意图字段、归属或状态非法。
    """
    p = row.fields["payload_json"]
    if (
        type(p) is not dict
        or set(p)
        != {
            "job_id",
            "project_id",
            "experiment_id",
            "attempt_id",
            "exec_handle_id",
            "node_uuid",
            "transfer_id",
            "index",
            "key",
            "digest",
            "size",
            "kind",
            "offset",
            "status",
        }
        or str(row.fields["aggregate_id"]) != job
        or str(row.fields["project_id"]) != project
        or row.fields["event_type"] != ARTIFACT_INTENT
        or row.fields["published"] is not True
        or p["job_id"] != job
        or p["project_id"] != project
        or p["status"] not in ("pending", "committed", "retired")
    ):
        raise Forbidden("guarded artifact durable intent invalid")
    expected = intent_payload(
        job=job,
        project=project,
        experiment=p["experiment_id"],
        attempt=p["attempt_id"],
        handle=p["exec_handle_id"],
        node=p["node_uuid"],
        transfer=p["transfer_id"],
        index=p["index"],
        key=p["key"],
        digest=p["digest"],
        size=p["size"],
        kind=p["kind"],
        offset=p["offset"],
    )
    if {**expected, "status": p["status"]} != p:
        raise Forbidden("guarded artifact intent fields invalid")
    return p


def _identity(p):
    """按身份字段计算意图的幂等键。"""
    return "artifact-guarded:" + hash_bytes(
        "\0".join(
            map(
                str,
                (
                    p["job_id"],
                    p["attempt_id"],
                    p["transfer_id"],
                    p["index"],
                    p["kind"],
                    p["offset"],
                ),
            )
        ).encode()
    )


def _row(repo, p):
    """按幂等键读取既有意图行并校验与当前载荷精确一致。"""
    result = repo.list(
        DataQuery(
            filters=(DataFilter("idempotency_key", "eq", _identity(p)),),
            page_size=1,
            select=_FIELDS,
        )
    )
    if result.total == 0:
        return None
    if result.total != 1 or len(result.records) != 1:
        raise Conflict("guarded artifact claim identity ambiguous")
    row = result.records[0]
    old = validate_intent(row, job=p["job_id"], project=p["project_id"])
    if {**old, "status": "pending"} != p:
        raise Conflict("guarded artifact chunk replay conflicts with exact receipt")
    return row


def rows_for_job(data, job, project):
    """分页扫描任务全部意图行并逐行校验归属。

    扫描完整性以总数恒定为准；不完整或越界时抛冲突，防止基于
    残缺数据做清理判定。

    Args:
        data: 数据客户端。
        job: 任务 UUID。
        project: 项目 UUID。

    Returns:
        ``(行, 意图载荷)`` 元组列表。

    Raises:
        Conflict: 扫描不完整或超出上限。
    """
    repo = data.repository("JobOutboxEvent")
    result = []
    expected = None
    for page in range(1, (MAX_PARTS * MAX_OUTPUTS + MAX_OUTPUTS) // 500 + 3):
        rows = repo.list(
            DataQuery(
                filters=(
                    DataFilter("aggregate_id", "eq", job),
                    DataFilter("event_type", "eq", ARTIFACT_INTENT),
                ),
                select=_FIELDS,
                page=page,
                page_size=500,
                ordering=(DataSort("created_at"), DataSort("id")),
            )
        )
        if expected is None:
            expected = rows.total
        if rows.total != expected or expected > MAX_PARTS * MAX_OUTPUTS + MAX_OUTPUTS:
            raise Conflict("guarded artifact intent scan incomplete")
        result.extend(rows.records)
        if len(result) == expected:
            return tuple(
                (row, validate_intent(row, job=job, project=project)) for row in result
            )
        if not rows.records or len(result) > expected:
            break
    raise Conflict("guarded artifact intent scan incomplete")


def output_rows(data, p):
    """列出同一传输（attempt+transfer+index）内的全部意图行。

    传输范围内实验、执行 handle 或节点漂移时抛 Forbidden。

    Args:
        data: 数据客户端。
        p: 基准意图载荷。

    Returns:
        ``(行, 意图载荷)`` 元组列表。

    Raises:
        Forbidden: 传输范围漂移。
    """
    result = []
    for row, claim in rows_for_job(data, p["job_id"], p["project_id"]):
        if (claim["attempt_id"], claim["transfer_id"], claim["index"]) == (
            p["attempt_id"],
            p["transfer_id"],
            p["index"],
        ):
            if any(
                claim[k] != p[k]
                for k in ("experiment_id", "exec_handle_id", "node_uuid")
            ):
                raise Forbidden("guarded artifact transfer scope drift")
            result.append((row, claim))
    return result


def _contiguous(parts, *, allow_pending=False):
    """校验分块链从 0 起连续、大小有界且总和不超上限，返回总偏移。

    非末块必须是固定分块大小；默认要求全部分块已提交。
    """
    offset = 0
    for p in sorted(parts, key=lambda x: x["offset"]):
        if (
            p["kind"] != "chunk"
            or p["offset"] != offset
            or p["size"] > CHUNK_LIMIT
            or p["status"] != "committed"
            and not allow_pending
        ):
            raise Conflict("artifact chunk chain incomplete")
        offset += p["size"]
        if offset > ARTIFACT_LIMIT:
            raise Conflict("artifact exceeds total limit")
    return offset


def reserve(transaction, p, *, cursor=None):
    """在存储副作用之前登记写入意图（调用方已持有 Job+Attempt CAS 栅栏）。

    Args:
        transaction: 当前事务。
        p: 意图载荷。
        cursor: 可选续传游标（``next_offset`` / ``last_size``）。

    Returns:
        既有或新建的意图记录。

    Raises:
        Conflict: 意图已退役、偏移不连续或分块大小不符。
    """
    repo = transaction.repository("JobOutboxEvent")
    existing = _row(repo, p)
    if existing is not None:
        if existing.fields["payload_json"]["status"] == "retired":
            raise Conflict("guarded artifact receipt retired")
        return existing
    if p["kind"] == "chunk":
        if cursor is None:
            parts = [
                item
                for _, item in output_rows(transaction, p)
                if item["kind"] == "chunk"
            ]
            expected = _contiguous(parts)
            last_size = parts[-1]["size"] if parts else 0
        else:
            expected = bounded_int(cursor["next_offset"], upper=ARTIFACT_LIMIT)
            last_size = bounded_int(cursor["last_size"], upper=CHUNK_LIMIT)
        if expected != p["offset"] or p["offset"] + p["size"] > ARTIFACT_LIMIT:
            raise Conflict("artifact chunk offset not contiguous")
        if expected and last_size != CHUNK_LIMIT:
            raise Conflict("non-final artifact chunk must have fixed size")
    return repo.create(
        CreateRecord(
            {
                "aggregate_id": p["job_id"],
                "project_id": p["project_id"],
                "event_type": ARTIFACT_INTENT,
                "payload_json": p,
                "published": True,
            }
        ),
        idempotency_key=_identity(p),
        select=_FIELDS,
    )


def commit(transaction, p):
    """把意图状态从 pending 提交为 committed（CAS 更新）。

    Args:
        transaction: 当前事务。
        p: 意图载荷。

    Returns:
        本次是否发生状态翻转；已提交时返回 False。

    Raises:
        Conflict: 意图已不存在或已退役。
    """
    repo = transaction.repository("JobOutboxEvent")
    row = _row(repo, p)
    if row is None or row.fields["payload_json"]["status"] == "retired":
        raise Conflict("guarded artifact claim no longer active")
    if row.fields["payload_json"]["status"] != "committed":
        repo.update(
            row.key,
            UpdateRecord({"payload_json": {**p, "status": "committed"}}),
            expected_version=row.version,
            select=_FIELDS,
        )

        return True
    return False


def write_verified(storage, p, raw):
    """把内容写入不可变存储并确认提交回执。

    Args:
        storage: 不可变对象存储客户端。
        p: 意图载荷。
        raw: 内容字节。

    Raises:
        ValidationError: 内容与声明的摘要或大小不符。
        Conflict: 存储未确认提交。
    """
    if (
        type(raw) is not bytes
        or len(raw) != p["size"]
        or hash_bytes(raw) != p["digest"]
    ):
        raise ValidationError("guarded artifact content mismatch")
    outcome = storage.write_immutable(p["key"], raw, expected_sha256=p["digest"])
    if (
        not isinstance(outcome, Mapping)
        or outcome.get("status") not in ("committed", "exists_same")
        or outcome.get("sha256") != p["digest"]
        or outcome.get("size_bytes") != p["size"]
    ):
        raise Conflict("guarded artifact object not committed")


def build_manifest(data, storage, base, *, full_digest, full_size):
    """按已提交意图逐块回读校验并构建产物清单载荷。

    从存储回读每个分块并核对摘要，累计整包摘要后与声明值比对；
    不做整文件内存分配。

    Args:
        data: 数据客户端。
        storage: 不可变对象存储客户端。
        base: 基准意图载荷。
        full_digest: 整包 SHA-256。
        full_size: 整包字节数。

    Returns:
        ``(清单意图载荷, 清单规范字节)`` 二元组。

    Raises:
        Conflict: 分块不连续、回读校验或整包摘要失败。
    """
    digest_text(full_digest)
    bounded_int(full_size, upper=ARTIFACT_LIMIT)
    parts = sorted(
        (p for _, p in output_rows(data, base) if p["kind"] == "chunk"),
        key=lambda p: p["offset"],
    )
    if _contiguous(parts) != full_size:
        raise Conflict("artifact declared size disagrees with committed chunks")
    full = hashlib.sha256()
    for p in parts:
        raw = storage.read_immutable(
            p["key"], expected_sha256=p["digest"], expected_size=p["size"]
        )
        if (
            type(raw) is not bytes
            or len(raw) != p["size"]
            or hash_bytes(raw) != p["digest"]
        ):
            raise Conflict("guarded artifact read verification failed")
        full.update(raw)
    if full.hexdigest() != full_digest:
        raise Conflict("artifact whole-file digest mismatch")
    manifest = {
        k: base[k]
        for k in (
            "job_id",
            "project_id",
            "experiment_id",
            "attempt_id",
            "exec_handle_id",
            "node_uuid",
            "transfer_id",
            "index",
        )
    }
    manifest.update(
        version=1,
        sha256=full_digest,
        size_bytes=full_size,
        parts=[
            {"offset": p["offset"], "sha256": p["digest"], "size": p["size"]}
            for p in parts
        ],
    )
    raw = canonical_json(manifest)
    md = hash_bytes(raw)
    key = artifact_manifest_key(
        base["job_id"],
        base["exec_handle_id"],
        base["transfer_id"],
        base["index"],
        full_digest,
        full_size,
        md,
        len(raw),
    )
    p = intent_payload(
        job=base["job_id"],
        project=base["project_id"],
        experiment=base["experiment_id"],
        attempt=base["attempt_id"],
        handle=base["exec_handle_id"],
        node=base["node_uuid"],
        transfer=base["transfer_id"],
        index=base["index"],
        key=key,
        digest=md,
        size=len(raw),
        kind="manifest",
    )
    return p, raw


def manifest_from_key(storage, key, *, job, project, full_digest, full_size):
    """按键读取并全面校验产物清单（身份、规范形式与分块链）。

    Args:
        storage: 不可变对象存储客户端。
        key: 清单对象键。
        job: 任务 UUID。
        project: 项目 UUID。
        full_digest: 整包 SHA-256。
        full_size: 整包字节数。

    Returns:
        已校验的清单字典。

    Raises:
        Forbidden: 键身份或清单 schema/身份不匹配。
        Conflict: 对象校验或分块偏移非法。
    """
    j, h, t, i, k, o, d, n = parse_artifact_key(key)
    if (j, k) != (job, "manifest") or n is None:
        raise Forbidden("guarded artifact manifest ownership mismatch")
    raw = storage.read_immutable(key, expected_sha256=d, expected_size=n)
    if type(raw) is not bytes or len(raw) != n or hash_bytes(raw) != d:
        raise Conflict("guarded artifact manifest verification failed")
    try:
        m = json.loads(raw)
    except ValueError:
        raise Conflict("guarded artifact manifest invalid") from None
    expected_keys = {
        "job_id",
        "project_id",
        "experiment_id",
        "attempt_id",
        "exec_handle_id",
        "node_uuid",
        "transfer_id",
        "index",
        "version",
        "sha256",
        "size_bytes",
        "parts",
    }
    if (
        type(m) is not dict
        or set(m) != expected_keys
        or canonical_json(m) != raw
        or m["version"] != 1
        or (
            m["job_id"],
            m["project_id"],
            m["exec_handle_id"],
            m["transfer_id"],
            m["index"],
            m["sha256"],
            m["size_bytes"],
        )
        != (job, project, h, t, i, full_digest, full_size)
        or key != artifact_manifest_key(j, h, t, i, full_digest, full_size, d, n)
        or type(m["parts"]) is not list
        or len(m["parts"]) > MAX_PARTS
    ):
        raise Forbidden("guarded artifact manifest schema/identity mismatch")
    for field in ("experiment_id", "attempt_id", "node_uuid"):
        uuid_text(m[field])
    offset = 0
    for idx, p in enumerate(m["parts"]):
        if (
            type(p) is not dict
            or set(p) != {"offset", "sha256", "size"}
            or p["offset"] != offset
            or bounded_int(p["size"], lower=1, upper=CHUNK_LIMIT) != p["size"]
            or idx + 1 < len(m["parts"])
            and p["size"] != CHUNK_LIMIT
        ):
            raise Conflict("guarded artifact manifest part offset invalid")
        digest_text(p["sha256"])
        offset += p["size"]
    if offset != full_size:
        raise Conflict("guarded artifact manifest total invalid")
    return m


def iter_artifact(storage, key, *, job, project, full_digest, full_size):
    """按清单逐块产出已校验的产物字节，最后核对整包摘要。

    Args:
        storage: 不可变对象存储客户端。
        key: 清单对象键。
        job: 任务 UUID。
        project: 项目 UUID。
        full_digest: 整包 SHA-256。
        full_size: 整包字节数。

    Yields:
        逐块产出的字节块。

    Raises:
        Conflict: 分块或整包摘要校验失败。
    """
    m = manifest_from_key(
        storage,
        key,
        job=job,
        project=project,
        full_digest=full_digest,
        full_size=full_size,
    )
    digest = hashlib.sha256()
    for p in m["parts"]:
        part = artifact_chunk_key(
            job,
            m["exec_handle_id"],
            m["transfer_id"],
            m["index"],
            p["offset"],
            p["sha256"],
        )
        raw = storage.read_immutable(
            part, expected_sha256=p["sha256"], expected_size=p["size"]
        )
        if (
            type(raw) is not bytes
            or len(raw) != p["size"]
            or hash_bytes(raw) != p["sha256"]
        ):
            raise Conflict("guarded artifact part mismatch")
        digest.update(raw)
        yield raw
    if digest.hexdigest() != full_digest:
        raise Conflict("guarded artifact full digest mismatch")


def purge_guarded_artifacts_for_job(transaction, *, project_id, job_id, state, version,
                                    deleting_job_ids: frozenset[str] = frozenset()):
    """清理已结束任务的受保护产物：同事务 CAS + 独立引用证明 + 持久精确墓碑。

    校验任务状态与版本、尝试清理状态、意图归属与登记一致性后，对无
    引用证明的产物组登记墓碑并退役意图；有引用（检查点保留等）的组
    原样保留。

    Args:
        transaction: 当前事务。
        project_id: 项目 UUID。
        job_id: 任务 UUID。
        state: 任务终态。
        version: 任务 CAS 版本号。
        deleting_job_ids: 同批删除的任务集合。

    Returns:
        更新后的任务版本号。

    Raises:
        Conflict: 任务非终态、CAS 冲突或清理未就绪。
        Forbidden: 实验、键或登记归属不匹配。
    """
    from .job_deletion import protected_reference, _rows
    from ..repositories.reliable_output_retention import _enqueue_tombstone, _TERMINAL
    from src.plugin_sdk.time import system_now

    job, project = uuid_text(str(job_id)), uuid_text(str(project_id))
    intents = rows_for_job(transaction, job, project)
    artifacts = _rows(
        transaction,
        "TrainingArtifact",
        filters=(DataFilter("job_id", "eq", job),),
        fields=(
            "project_id",
            "object_key",
            "source",
            "deleted",
            "metadata_json",
            "size_bytes",
            "sha256",
        ),
    )
    guarded_rows = [
        r for r in artifacts if str(r.fields["object_key"]).startswith("guarded/")
    ]
    if not intents and not guarded_rows:
        return version
    if state not in _TERMINAL:
        raise Conflict("guarded artifact task not terminal")
    repo = transaction.repository("TrainingJob")
    current = repo.get(
        key=RecordKey(job), select=("project_id", "state", "experiment_id")
    )
    if (
        current is None
        or current.version != version
        or str(current.fields["project_id"]) != project
        or current.fields["state"] != state
    ):
        raise Conflict("guarded artifact purge job CAS conflict")
    locked = repo.update(
        current.key,
        UpdateRecord({"state": state}),
        expected_version=version,
        select=("state",),
    )
    attempts = _rows(
        transaction,
        "TrainingJobAttempt",
        filters=(DataFilter("job_id", "eq", job),),
        fields=("project_id", "artifact_cleanup_pending", "state"),
    )
    if any(
        str(row.fields["project_id"]) != project
        or row.fields["artifact_cleanup_pending"]
        or row.fields["state"] not in _TERMINAL | {"killed"}
        for row in attempts
    ):
        raise Conflict("guarded artifact execution cleanup not settled")
    by_key = {}
    groups = {}
    for row, p in intents:
        if (
            p["experiment_id"] != str(current.fields["experiment_id"])
            or p["key"] in by_key
        ):
            raise Forbidden(
                "guarded artifact intent experiment or key ownership mismatch"
            )
        by_key[p["key"]] = (row, p)
        groups.setdefault(
            (p["exec_handle_id"], p["transfer_id"], p["index"]), []
        ).append((row, p))
    preserved = set()
    artifact_repo = transaction.repository("TrainingArtifact")
    checkpoint_repo = transaction.repository("Checkpoint")
    for artifact in guarded_rows:
        fields = artifact.fields
        key = fields["object_key"]
        artifact_id = str(artifact.key.id)
        if (
            str(fields["project_id"]) != project
            or fields["source"] != "runner"
            or parse_artifact_key(key)[0] != job
        ):
            raise Forbidden("guarded artifact registration ownership mismatch")
        exact = by_key.get(key)
        if (
            exact is None
            or exact[1]["kind"] != "manifest"
            or exact[1]["status"] != "committed"
        ):
            raise Conflict("guarded artifact manifest durable proof missing")
        p = exact[1]
        group = (p["exec_handle_id"], p["transfer_id"], p["index"])
        if key != artifact_manifest_key(
            job,
            p["exec_handle_id"],
            p["transfer_id"],
            p["index"],
            fields["sha256"],
            fields["size_bytes"],
            p["digest"],
            p["size"],
        ):
            raise Conflict("guarded artifact registration digest or size mismatch")
        if (
            fields["metadata_json"].get("guarded_protocol") != PROTOCOL
            or fields["metadata_json"].get("attempt_id") != p["attempt_id"]
        ):
            raise Conflict("guarded artifact registration does not bind transfer")
        checkpoints = _rows(
            transaction,
            "Checkpoint",
            filters=(DataFilter("artifact_id", "eq", artifact_id),),
            fields=("project_id", "job_id"),
        )
        if any(str(r.fields["project_id"]) != project or str(r.fields["job_id"]) != job for r in checkpoints):
            raise Conflict("检查点与受保护产物归属不一致")
        # 所有创建引用的路径都必须在自己的事务里 CAS 这条产物行。
        # 下方的 mark-deleted CAS 会栅栏并发引用写入方：若它先赢得
        # 竞争，本事务的意图登记将随回滚一并失效。
        if protected_reference(
            transaction,
            project_id=project,
            job_id=job,
            object_key=key,
            artifact_id=artifact_id,
            checkpoint_ids=tuple(str(r.key.id) for r in checkpoints),
            deleting_job_ids=deleting_job_ids,
        ):
            preserved.add(group)
            continue
        if not fields["deleted"]:
            artifact_repo.update(
                artifact.key,
                UpdateRecord({"deleted": True, "deleted_at": system_now()}),
                expected_version=artifact.version,
            )
        for checkpoint in checkpoints:
            if str(checkpoint.fields["job_id"]) == job:
                checkpoint_repo.delete(
                    checkpoint.key, expected_version=checkpoint.version
                )
    outbox = transaction.repository("JobOutboxEvent")
    for group, items in groups.items():
        if group in preserved:
            continue
        for row, p in items:
            _enqueue_tombstone(
                transaction,
                project=project,
                job=job,
                item={
                    "key": p["key"],
                    "digest": p["digest"],
                    "size": p["size"],
                    "kind": "artifact",
                    "source_id": str(row.key.id),
                },
            )
            if p["status"] != "retired":
                outbox.update(
                    row.key,
                    UpdateRecord({"payload_json": {**p, "status": "retired"}}),
                    expected_version=row.version,
                    select=_FIELDS,
                )
    return locked.version
