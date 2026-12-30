"""Durable, generation-fenced preparation of immutable runner dataset archives.

The scheduler only reads validated readiness and signs the bounded delivery plan.
All potentially O(files) object-store reads belong to the materialization lane,
never to GPU reservation or the single coalesced scheduling cycle.
"""
from __future__ import annotations

import hashlib
import re
import time
import uuid

from src.plugin_sdk import Log
from src.plugin_sdk.data import CreateRecord, DataFilter, DataQuery, DataSort, RecordKey, UpdateRecord
from src.plugin_sdk.errors import PluginConflictError

from ..exceptions import IDORError, NotFound, ValidationError
from ..repositories.datasets import stable_key
from . import dataset as ds

TASK_TYPE = "training_core.dataset_runner_archive"
QUEUE = "plugin-materialization"
MODEL = "DatasetRunnerArchive"
_QUEUE_LEASE = 120
_BUILD_LEASE = 300
_HEARTBEAT = 30
_MAX_REF_TTL = 3600
_GC_GRACE = _MAX_REF_TTL + 60  # signing/clock rounding margin
_GC_RECHECK = 86400
GC_TASK_TYPE = "training_core.dataset_runner_archive_gc"
GC_QUEUE = "plugin-cleanup"
_MAX_ATTEMPTS = 4
_HASH = re.compile(r"^[0-9a-f]{64}$")
_TOKEN = re.compile(r"^[0-9a-f]{32}$")


class DatasetArchivePending(Exception):
    """The authorized immutable archive is being prepared outside scheduling."""


class ArchiveSuperseded(Exception):
    """Claim was fenced out; its private unpublished objects must not be used."""


def _repo():
    return ds._data().repository(MODEL)


def _row(archive_id):
    return _repo().get(key=RecordKey(str(archive_id)))


def _identity(version):
    return {
        "project_id": str(version.project_id),
        "dataset_id": str(version.dataset_id),
        "dataset_version_id": str(version.id),
        "dataset_row_version": int(version.concurrency_version),
        "content_hash": str(version.content_hash),
    }


def _require_identity(row, version):
    expected = _identity(version)
    if any(row.fields.get(k) != v for k, v in expected.items()):
        raise IDORError("Dataset runner archive identity mismatch")


def _version(row):
    version = ds._repository().get("DatasetVersion", str(row.fields["dataset_version_id"]))
    if version is None:
        raise NotFound("Dataset version no longer exists")
    _require_identity(row, version)
    return version


def _archive_row(version):
    identity = _identity(version)
    if not _HASH.fullmatch(identity["content_hash"]):
        raise ds.RunnerDatasetIntegrityError("Dataset 版本内容摘要无效")
    # Only immutable identity fields participate in the idempotent create.
    # On a racing insertion, mutable state may already have changed.
    token = stable_key("dataset-runner-archive", *identity.values())
    repo = _repo()
    rows = repo.list(DataQuery(filters=(DataFilter("idempotency_key", "eq", token),), page_size=1))
    if rows.records:
        row = rows.records[0]
    else:
        try:
            row = repo.create(CreateRecord(identity), idempotency_key=token)
        except PluginConflictError:
            rows = repo.list(DataQuery(filters=(DataFilter("idempotency_key", "eq", token),), page_size=1))
            if not rows.records:
                raise
            row = rows.records[0]
    _require_identity(row, version)
    return row


def _notify(project_id):
    # Opaque invalidation only, actual visibility is re-authorized per pull.
    from .queue_realtime_stream import publish_queue_projects_update
    try:
        publish_queue_projects_update((project_id,))
    except Exception:
        pass


def _enqueue_due(row, *, now=None):
    now = int(time.time()) if now is None else int(now)
    if row.fields["state"] not in {"queued", "building"} or int(row.fields["claim_until"]) > now:
        return
    if int(row.fields["attempts"]) >= _MAX_ATTEMPTS:
        try:
            row = _repo().update(row.key, UpdateRecord({
                **_orphan_fields(row, now=now),
                "state": "failed", "claim_until": 0, "error_code": "unavailable",
            }), expected_version=row.version)
            _notify(str(row.fields["project_id"]))
        except PluginConflictError:
            pass
        return
    # An enqueue lease is also version-fenced. A process dying before enqueue,
    # or an unresolved old WorkerExecution, cannot prevent a new generation
    # once it expires. Neither an old worker nor a lost reply can publish ready.
    try:
        row = _repo().update(row.key, UpdateRecord({
            "state": "queued", "claim_until": now + _QUEUE_LEASE,
        }), expected_version=row.version)
    except PluginConflictError:
        return
    try:
        ds._storage_plugin().host_enqueue_task(
            QUEUE, TASK_TYPE,
            {"archive_id": str(row.key.id), "expected_version": row.version,
             "expected_attempt": int(row.fields["attempts"])},
            # Refreshing an enqueue lease while the delivery waits behind other
            # archives must not replace/invalidate that still-valid delivery.
            # Only a new build attempt has a new coalesce scope.
            # Worker receipts are delivery-generation-specific; an earlier
            # terminal failure may never permanently poison this build attempt.
            idempotency_key=f"dataset-runner-archive:{row.key.id}:{row.version}",
            coalesce_key=f"archive:{row.key.id}:{row.fields['attempts']}",
        )
    except Exception as exc:
        Log.warning(f"[dataset-runner-archive] enqueue awaits lease recovery: {type(exc).__name__}")
    _notify(str(row.fields["project_id"]))


def _private_root(row):
    dataset_id = str(uuid.UUID(str(row.fields["dataset_id"])))
    archive_id = str(uuid.UUID(str(row.key.id)))
    digest = str(row.fields["content_hash"])
    if not _HASH.fullmatch(digest):
        raise ValidationError("invalid archive digest")
    return f"runner-archives/{dataset_id}/{digest}/warmup/{archive_id}/"


def _generation_key(row, token):
    if not _TOKEN.fullmatch(token):
        raise ValidationError("invalid archive claim token")
    return _private_root(row) + token + "/index.json"


def _index_key(version, row):
    _require_identity(row, version)
    return _generation_key(row, str(row.fields["claim_token"]))


def _published_tokens(row):
    tokens = row.fields["published_tokens_json"]
    if (type(tokens) is not list or len(tokens) > _MAX_ATTEMPTS
            or any(type(token) is not str or not _TOKEN.fullmatch(token) for token in tokens)
            or len(set(tokens)) != len(tokens)):
        raise ds.RunnerDatasetIntegrityError("归档发布历史无效")
    return list(tokens)


def _orphan_fields(row, *, now):
    # The old token becomes irreversibly fenced by the same optimistic update
    # that records it. Never adopt/delete a prior published generation here:
    # already issued runner URLs may still be valid.
    token = str(row.fields["claim_token"])
    tokens = list(row.fields["orphan_tokens_json"])
    if (_TOKEN.fullmatch(token) and row.fields["index_key"] != _generation_key(row, token)
            and token not in _published_tokens(row) and token not in tokens):
        tokens.append(token)
    old_due = int(row.fields["gc_due_at"])
    return {"orphan_tokens_json": tokens, "gc_due_at": min(old_due or now + _GC_GRACE,
                                                           now + _GC_GRACE)}


def _claim(archive_id, expected_version, expected_attempt, now):
    # Delayed delivery may predate a refreshed enqueue lease. It is still
    # entitled to claim the same immutable archive attempt, but never a later
    # attempt. The actual current row version fences concurrent claimers.
    for _ in range(8):
        row = _row(archive_id)
        if (row is None or row.fields["state"] != "queued"
                or int(row.fields["attempts"]) != expected_attempt
                or expected_attempt >= _MAX_ATTEMPTS):
            return None
        if row.version < expected_version:
            raise PluginConflictError("归档入队版本尚未可见", retry_after=1)
        try:
            return _repo().update(row.key, UpdateRecord({
                **_orphan_fields(row, now=now),
                "state": "building", "claim_token": uuid.uuid4().hex,
                "claim_until": now + _BUILD_LEASE, "attempts": int(row.fields["attempts"]) + 1,
                "error_code": "",
            }), expected_version=row.version)
        except PluginConflictError:
            # The scheduler may refresh this same queued attempt just before
            # our CAS. Re-read rather than ACK a still-unclaimed attempt.
            continue
    current = _row(archive_id)
    if (current is None or current.fields["state"] != "queued"
            or int(current.fields["attempts"]) != expected_attempt):
        return None
    # WorkerRuntime sees retryable SDK error, never a fake successful ACK.
    raise PluginConflictError("归档认领存在并发更新，稍后重试", retry_after=1)


def _clear_prefix(storage, prefix):
    for item in storage.list(prefix) or ():
        key = ds._storage_relative_key(str(item.key))
        if key.startswith(prefix):
            storage.delete(key)
    # Incomplete deletion or uncertain response must be revisited.
    return not any(ds._storage_relative_key(str(item.key)).startswith(prefix)
                   for item in (storage.list(prefix) or ()))


def enqueue_gc(payload):
    if payload != {}:
        raise ValidationError("invalid dataset archive GC payload")
    # Periodic scheduler lane performs only a short enqueue. All storage I/O
    # for reclamation is handled in a separate cleanup lane.
    ds._storage_plugin().host_enqueue_task(GC_QUEUE, GC_TASK_TYPE, {},
                                          coalesce_key="dataset-runner-archive-gc")
    return {"status": "enqueued"}


def sweep_gc(payload, *, now=None):
    if payload != {}:
        raise ValidationError("invalid dataset archive GC payload")
    now = int(time.time()) if now is None else int(now)
    storage = ds._sdk_storage(ds._storage_plugin())
    query = DataQuery(filters=(DataFilter("gc_due_at", "gt", 0),
                               DataFilter("gc_due_at", "lte", now)),
                      ordering=(DataSort("gc_due_at"), DataSort("id")), page_size=20)
    counts = {"checked": 0, "orphans": 0, "retired": 0}
    for row in _repo().list(query).records:
        counts["checked"] += 1
        try:
            source = ds._repository().get("DatasetVersion", str(row.fields["dataset_version_id"]))
            if source is None:
                if row.fields["state"] != "retired":
                    # A transactionally missing immutable source can no longer
                    # be authorized for a dispatch. Fence all active work first.
                    _repo().update(row.key, UpdateRecord({
                        "state": "retired", "claim_until": 0,
                        "gc_due_at": now + _GC_GRACE,
                    }), expected_version=row.version)
                    continue
                # Never clean canonical/other version prefixes. The retained
                # tombstone keeps checking in case of a late stale writer.
                if _clear_prefix(storage, _private_root(row)):
                    counts["retired"] += 1
            elif row.fields["state"] != "retired":
                _require_identity(row, source)
                if row.fields["state"] in {"queued", "building"} and int(row.fields["claim_until"]) > now:
                    continue  # GC must not fence a legitimate active worker
                published_tokens = _published_tokens(row)
                for token in row.fields["orphan_tokens_json"]:
                    if token in published_tokens:
                        continue  # durable publication always wins over orphan bookkeeping
                    key = _generation_key(row, token)
                    if key == row.fields["index_key"]:
                        continue
                    if _clear_prefix(storage, key.rsplit("/index.json", 1)[0] + "/"):
                        counts["orphans"] += 1
            # Do not drop known orphan tokens. A stalled old worker may
            # resume after its lease expired. Recheck daily until source GC.
            _repo().update(row.key, UpdateRecord({"gc_due_at": now + _GC_RECHECK}),
                           expected_version=row.version)
        except PluginConflictError:
            # Concurrent worker is renewing/publishing; revisit its new row.
            continue
        except Exception as exc:
            Log.warning(f"[dataset-runner-archive] GC retry needed: {type(exc).__name__}")
    return counts


def _exact_file_rows(version):
    repository = ds._repository()
    filters = (DataFilter("version_id", "eq", version.id),)
    count = repository.count("DatasetFile", filters)
    if not 0 < count <= ds._RUNNER_DATASET_MAX_FILES:
        raise ds.RunnerDatasetLimitError("Dataset 文件数超过训练下发限额")
    rows = repository.all("DatasetFile", filters, ordering=(DataSort("path"), DataSort("id")),
                          maximum=ds._RUNNER_DATASET_MAX_FILES)
    if len(rows) != count or any(row.version_id != version.id for row in rows):
        raise ds.RunnerDatasetIntegrityError("Dataset 版本文件索引不完整或归属不匹配")
    return rows


def worker(payload):
    if (type(payload) is not dict or set(payload) != {"archive_id", "expected_version", "expected_attempt"}
            or type(payload["archive_id"]) is not str
            or type(payload["expected_version"]) is not int
            or payload["expected_version"] < 0
            or type(payload["expected_attempt"]) is not int
            or not 0 <= payload["expected_attempt"] < _MAX_ATTEMPTS):
        raise ValidationError("invalid archive worker identity")
    archive_id = str(uuid.UUID(payload["archive_id"]))
    if archive_id != payload["archive_id"]:
        raise ValidationError("invalid archive worker identity")
    row = _claim(archive_id, payload["expected_version"], payload["expected_attempt"], int(time.time()))
    if row is None:
        return {"status": "superseded"}
    storage = ds._sdk_storage(ds._storage_plugin())
    version = None
    index_key = ""
    last_renewed = time.monotonic()

    def heartbeat():
        nonlocal row, last_renewed
        if time.monotonic() - last_renewed < _HEARTBEAT:
            return
        try:
            row = _repo().update(row.key, UpdateRecord({"claim_until": int(time.time()) + _BUILD_LEASE}),
                                 expected_version=row.version)
        except PluginConflictError as exc:
            raise ArchiveSuperseded() from exc
        last_renewed = time.monotonic()

    try:
        version = _version(row)
        rows = _exact_file_rows(version)
        facts, logical_size, manifest_digest = ds._runner_dataset_rows(version, rows)
        ds._verify_native_runner_manifest(storage, version, facts, logical_size)
        canonical = ds._tar_archive_key(version)
        expected = (version, len(rows), manifest_digest)
        volumes = ds._read_tar_volume_index(storage, canonical, expected=expected)
        # Adoption of a legacy index is allowed only after validating the actual
        # existing volume bytes. Header size and a claimed hash are not proof.
        if volumes is not None:
            for volume in volumes:
                heartbeat()
                if storage.sha256(volume["object_key"]) != volume["sha256"]:
                    volumes = None
                    break
        if volumes is None:
            index_key = _index_key(version, row)
            volumes = ds._build_tar_volumes(storage, version, rows, index_key, manifest_digest,
                                           progress=heartbeat)
        else:
            index_key = canonical
        heartbeat()
        # Verify the complete written index again and persist its digest so
        # dispatch cannot trust an edited index with matching identity fields.
        body = storage.read(index_key, max_bytes=ds._RUNNER_DATASET_MANIFEST_BYTES)
        index_digest = hashlib.sha256(body).hexdigest()
        verified = ds._read_tar_volume_index(storage, index_key, expected=expected,
                                              expected_index_digest=index_digest)
        if not verified:
            raise ds.RunnerDatasetIntegrityError("归档索引未完整核验")
        _version(row)
        # Publication history and the selected index become durable in the
        # same CAS. A later invalid-index reset or lost response cannot erase
        # the evidence that an old generation may have been signed.
        history = _published_tokens(row)
        token = str(row.fields["claim_token"])
        if index_key == _generation_key(row, token) and token not in history:
            if len(history) >= _MAX_ATTEMPTS:
                raise ds.RunnerDatasetIntegrityError("归档发布代际超过限制")
            history.append(token)
        row = _repo().update(row.key, UpdateRecord({
            "published_tokens_json": history,
            "state": "ready", "index_key": index_key, "file_count": len(rows),
            "logical_size": logical_size, "manifest_sha256": manifest_digest,
            "index_sha256": index_digest, "claim_until": 0, "error_code": "",
        }), expected_version=row.version)
        _notify(str(row.fields["project_id"]))
        from ..scheduler.services.scheduler_wakeup import wake_execution_cycle
        wake_execution_cycle(ds._storage_plugin())
        return {"status": "ready", "file_count": len(rows)}
    except (PluginConflictError, ArchiveSuperseded):
        return {"status": "superseded"}
    except Exception as exc:
        terminal = isinstance(exc, (ds.RunnerDatasetIntegrityError, ds.RunnerDatasetLimitError,
                                    IDORError, NotFound)) or int(row.fields["attempts"]) >= _MAX_ATTEMPTS
        code = ("integrity" if isinstance(exc, ds.RunnerDatasetIntegrityError) else
                "limit" if isinstance(exc, ds.RunnerDatasetLimitError) else
                "unavailable")
        try:
            row = _repo().update(row.key, UpdateRecord({
                **_orphan_fields(row, now=int(time.time())),
                "state": "failed" if terminal else "queued",
                "claim_until": 0 if terminal else int(time.time()) + 10,
                "error_code": code,
            }), expected_version=row.version)
            _notify(str(row.fields["project_id"]))
        except PluginConflictError:
            pass
        Log.warning(f"[dataset-runner-archive] build failed: {type(exc).__name__}")
        return {"status": "failed" if terminal else "queued", "error_code": code}
    # Never delete a private generation in this worker: after an uncertain
    # CAS response, another reader may already have signed its URL even if a
    # later generation is now selected. Only durable fenced orphan GC may
    # remove unpublished tokens, or source retirement after max URL expiry.


def build_ready_refs(actor, version_ids, *, project_id: str, expires_seconds=600):
    """Authorize all versions, request missing warmups, and return only ready refs.

    The large-file path does not load DatasetFile rows or read individual blobs.
    A pending archive is not a failed dispatch and never reserves a GPU.
    """
    from ._auth import _assert_actor_authorized
    from ..repositories.project_management import ProjectManagementRepository

    service_actor = _assert_actor_authorized(actor, allow_observer=False)
    if not project_id or not 60 <= expires_seconds <= _MAX_REF_TTL:
        raise ValidationError("invalid dataset archive dispatch scope")
    repository = ds._repository()
    selected = []
    seen = set()
    total_files = 0
    # All project/version bindings and total file cap must pass BEFORE enqueuing
    # any materialization, so invalid multisource requests have no side effect.
    for raw_id in version_ids or ():
        version = repository.get("DatasetVersion", str(raw_id))
        if version is None:
            raise NotFound("Dataset 版本不存在")
        if version.project_id != str(project_id) or not (
            service_actor or actor.is_superuser or
            ProjectManagementRepository(ds._data()).member(version.project_id, actor.user_id)
        ):
            raise IDORError("Dataset 版本不属于任务项目或无权读取")
        if version.id in seen:
            raise ds.RunnerDatasetIntegrityError("Dataset 版本不能重复")
        seen.add(version.id)
        count = repository.count("DatasetFile", (DataFilter("version_id", "eq", version.id),))
        if not count or count > ds._RUNNER_DATASET_MAX_FILES - total_files:
            raise ds.RunnerDatasetLimitError("Dataset 文件数超过训练下发限额")
        total_files += count
        selected.append((version, count))
    if not selected:
        return []
    storage = ds._sdk_storage(ds._storage_plugin())
    ready = {}
    ready_volumes = {}
    ready_rows = {}
    small = []
    logical_size = 0
    delivered_size = 0
    pending = False
    for version, count in selected:
        if count <= ds._RUNNER_TAR_FILE_THRESHOLD:
            small.append(version.id)
            continue
        try:
            row = _archive_row(version)
        except PluginConflictError as exc:
            if not exc.retryable:
                raise
            pending = True
            continue
        fields = row.fields
        if fields["state"] == "failed":
            if fields["error_code"] == "limit":
                raise ds.RunnerDatasetLimitError("Dataset 归档准备达到训练下发限额")
            raise ds.RunnerDatasetIntegrityError("Dataset 归档准备失败，请检查数据集版本")
        if fields["state"] != "ready":
            pending = True
            _enqueue_due(row)
            continue
        digest = fields["manifest_sha256"]
        index_digest = fields["index_sha256"]
        key = fields["index_key"]
        valid_key = key == ds._tar_archive_key(version) or key == _index_key(version, row)
        volumes = (ds._read_tar_volume_index(storage, key, expected=(version, count, digest),
                                              expected_index_digest=index_digest)
                   if valid_key and _HASH.fullmatch(digest) and _HASH.fullmatch(index_digest)
                   and fields["file_count"] == count else None)
        if not volumes:
            # Invalid/corrupt cache never dispatches. Preserve the old ready
            # generation for any existing presigned downloads; rebuild privately.
            pending = True
            try:
                row = _repo().update(row.key, UpdateRecord({
                    "state": "queued", "claim_until": 0, "error_code": "",
                }), expected_version=row.version)
                _enqueue_due(row)
            except PluginConflictError:
                pass
            continue
        logical_size += int(fields["logical_size"])
        delivered_size += sum(item["size_bytes"] for item in volumes)
        ready_volumes[version.id] = volumes
        ready_rows[version.id] = row
    if pending:
        raise DatasetArchivePending("正在准备数据集归档")
    for version, _count in selected:
        if version.id not in ready_volumes:
            continue
        volumes = ready_volumes[version.id]
        ready[version.id] = {
            "version_id": str(version.id), "content_hash": str(version.content_hash),
            "archive_format": "tar", "files": [],
            "volumes": [
                {**{k: item[k] for k in ("volume_index", "object_key_hint", "size_bytes", "sha256")},
                 "presigned_url": str(storage.presigned_get(key=item["object_key"],
                     expires_seconds=expires_seconds, absolute=True))}
                for item in volumes
            ],
        }
    counts = {version.id: count for version, count in selected}
    for ref in ds.build_runner_dataset_refs(actor, small, project_id=project_id,
                                            expires_seconds=expires_seconds, allow_tar_materialization=False):
        sizes = sum(item["size_bytes"] for item in ref.get("files", ()))
        if ref.get("archive_format") or len(ref.get("files", ())) != counts.get(ref["version_id"]):
            # A small version changed after the bounded count. Never tolerate
            # a hidden synchronous large tar creation through this branch.
            raise ds.RunnerDatasetIntegrityError("Dataset 文件索引在下发期间变化")
        logical_size += sizes
        delivered_size += sizes
        ready[ref["version_id"]] = ref
    if max(logical_size, delivered_size) > ds._RUNNER_DATASET_MAX_BYTES:
        raise ds.RunnerDatasetLimitError("Dataset 文件总大小超过训练下发限额")
    for version, _count in selected:
        # All URLs have already been signed. Reconfirm the immutable source
        # and the selected, published ready generation before returning them.
        # If concurrent invalidation/retirement won, no new URL escapes.
        previous = ready_rows.get(version.id)
        if previous is not None:
            current = _row(previous.key.id)
            if (current is None or current.fields["state"] != "ready"
                    or current.fields["index_key"] != previous.fields["index_key"]
                    or current.fields["index_sha256"] != previous.fields["index_sha256"]):
                raise DatasetArchivePending("正在准备数据集归档")
        latest = repository.get("DatasetVersion", version.id)
        if latest is None or _identity(latest) != _identity(version):
            raise ds.RunnerDatasetIntegrityError("Dataset 版本在下发期间变化")
    return [ready[version.id] for version, _ in selected]
