"""保守的受管镜像回收规划。

发行清单的删除是按摘要（digest）整体生效的，无法限定在构建器的单次尝试标签上。
在具备可信的按标签删除能力之前，本模块只做分类：不吊销注册表或运行时引用，
也不删除任何实际镜像。
"""
from __future__ import annotations

from src.plugin_sdk.data import DataQuery, DataSort

from ..exceptions import WorkspaceConflictError


def _all(data, name, *, page_size=100, maximum=10000):
    """在单个事务内完整分页读取某仓储的全部记录。

    Args:
        data: 事务对象，提供 repository 入口。
        name: 仓储名称。
        page_size: 每页记录数。
        maximum: 允许读取的最大记录数上限。

    Returns:
        按 id 排序的完整记录列表。

    Raises:
        WorkspaceConflictError: 分页期间总数或页码发生变化、结果出现重复、
            或记录数超过上限导致读取不完整时抛出。
    """
    repo = data.repository(name)
    page_index = 1
    total = None
    records = []
    while True:
        page = repo.list(DataQuery(ordering=(DataSort("id"),),
                                   page=page_index, page_size=page_size))
        if total is None:
            total = page.total
        if page.total != total or page.page != page_index or total > maximum:
            raise WorkspaceConflictError("镜像引用数量或状态变化，暂停回收规划")
        records.extend(page.records)
        if len(records) == total:
            if len({str(row.key.id) for row in records}) != total:
                raise WorkspaceConflictError("镜像引用查询结果重复，暂停回收规划")
            return records
        if not page.records or len(records) >= total:
            raise WorkspaceConflictError("镜像引用查询不完整，暂停回收规划")
        page_index += 1


def image_reclamation_plan(data):
    """返回有界且快照一致的**咨询性**回收结果，不做任何变更。

    保护根包括最近三个成功版本、当前生效指针以及不受来源年龄限制的继承目标，
    外加全部工作区绑定、未删除的工作区、进行中的操作、未关闭的预览、恢复记录
    与可重试构建。若某个受管制品的摘要同时被受保护或非受管制品共享，则该制品
    自身也受保护。

    Args:
        data: 插件数据网关对象，用于开启只读一致性事务。

    Returns:
        含 candidates（仅标注为候选，附阻塞原因）、protected（制品到保护原因
        的映射）与 physical_reclamation（固定为 not_supported）的字典。
    """
    with data.transaction() as tx:
        images = _all(tx, "WorkspaceRuntimeTemplateVersion")
        revisions = _all(tx, "WorkspaceEnvRevision")
        heads = _all(tx, "WorkspaceEnvHead")
        targets = _all(tx, "WorkspaceEnvTarget")
        builds = _all(tx, "WorkspaceEnvBuild")
        attempts = _all(tx, "WorkspaceEnvAttempt")
        previews = _all(tx, "WorkspaceEnvPreview")
        workspaces = _all(tx, "Workspace")
        bindings = _all(tx, "WorkspaceImageBinding")
        operations = _all(tx, "WorkspaceOperation")
        recoveries = _all(tx, "WorkspaceRecoveryPoint")
    def value(row, field):
        """读取行字段并转为字符串（空值返回 None）。"""
        raw = row.fields.get(field)
        return str(raw) if raw else None
    active_ids = {value(row, "active_revision_id") for row in heads}
    retained_ids = active_ids | {str(r.key.id) for r in sorted(
        revisions, key=lambda item: item.fields["seq"], reverse=True)[:3]}
    protected = set()
    by_id = {str(row.key.id): row for row in images}
    reasons = {}
    def pin(identifier, reason):
        """将制品标记为受保护并记录保护原因。"""
        if identifier is not None:
            protected.add(identifier)
            reasons.setdefault(identifier, set()).add(reason)
    for row in images:
        if row.fields.get("origin") != "environment_builder":
            pin(str(row.key.id), "legacy-or-external")
    for target in targets:
        if value(target, "revision_id") in retained_ids:
            pin(value(target, "artifact_id"), "retained-or-active-architecture")
    for row in workspaces:
        if row.fields.get("state") != "deleted":
            pin(value(row, "runtime_template_version_id"), "workspace")
    for row in bindings:
        # 保守处理：即使工作区已被并发删除，仍保留绑定关系
        # （修复与恢复流程可能仍依赖这条历史记录）。
        pin(value(row, "current_template_id"), "workspace-binding")
        pin(value(row, "target_template_id"), "workspace-binding")
    for row in operations:
        # 启动失败可能仍残留待清理的 placement/lease；
        # 保留其 pin 比依据操作终态标志推断「不存在」更安全。
        unresolved = (row.fields.get("state") == "failed" and row.fields.get("kind") == "start"
                      and row.fields.get("runtime_start_cleanup_state") not in ("done", "complete", "completed", "resolved"))
        if row.fields.get("state") not in ("succeeded", "failed", "cancelled") or unresolved:
            pin(value(row, "artifact_id"), "in-flight-operation")
            # 增量迁移之前落库的操作，其 pin 可能藏在请求/结果快照里。
            for document in (row.fields.get("request_json"), row.fields.get("result_json"),
                             row.fields.get("resource_snapshot_json")):
                if isinstance(document, dict):
                    for k in ("artifact_id", "runtime_template_version_id", "template_id"):
                        raw = document.get(k)
                        if isinstance(raw, str) and raw in by_id:
                            pin(raw, "in-flight-operation")
    for row in recoveries:
        if not row.fields.get("deleted_at"):
            pin(value(row, "source_template_id"), "recovery-point")
            pin(value(row, "target_template_id"), "recovery-point")
    live_preview_attempts = {value(row, "attempt_id") for row in previews
                             if row.fields.get("state") not in ("deleted", "closed")}
    draft_hashes = {row.fields.get("draft_hash") for row in heads}
    live_builds = {str(row.key.id) for row in builds
                   if row.fields.get("state") == "running"
                   or row.fields.get("input_hash") in draft_hashes}
    for attempt in attempts:
        if str(attempt.key.id) in live_preview_attempts:
            pin(value(attempt, "artifact_id"), "preview")
        if value(attempt, "build_id") in live_builds:
            pin(value(attempt, "artifact_id"), "building-or-retryable-draft")
    pinned_digests = {by_id[i].fields.get("image_digest") for i in protected if i in by_id}
    candidates = []
    for identifier, artifact in by_id.items():
        if identifier in protected:
            continue
        digest = artifact.fields.get("image_digest")
        if not digest or digest in pinned_digests:
            pin(identifier, "shared-or-unknown-digest")
            continue
        candidates.append({"artifact_id": identifier, "digest": digest,
                           "status": "candidate_only",
                           "blocked_reason": "registry_owned_tag_delete_not_supported"})
    return {"candidates": candidates,
            "protected": {k: sorted(v) for k, v in reasons.items()},
            "physical_reclamation": "not_supported"}
