"""Conservative managed-image reclamation plan.

Distribution manifest deletion is digest-wide, not scoped to the builder's
attempt tag. Until a trusted per-tag deletion capability exists, classify only;
do not revoke registry/Runtime references or delete any actual image.
"""
from __future__ import annotations

from src.plugin_sdk.data import DataQuery, DataSort

from ..exceptions import WorkspaceConflictError


def _all(data, name, *, page_size=100, maximum=10000):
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
    """Return a bounded, snapshot-consistent *advisory* result; no mutation.

    Roots include the latest three successful revisions, active pointer and
    inherited targets regardless of source age; all workspace bindings,
    non-deleted workspaces, in-flight operations, open previews, recovery
    records and retryable builds. A managed artifact with a digest shared by
    any protected or non-owned artifact is itself protected.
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
        raw = row.fields.get(field)
        return str(raw) if raw else None
    active_ids = {value(row, "active_revision_id") for row in heads}
    retained_ids = active_ids | {str(r.key.id) for r in sorted(
        revisions, key=lambda item: item.fields["seq"], reverse=True)[:3]}
    protected = set()
    by_id = {str(row.key.id): row for row in images}
    reasons = {}
    def pin(identifier, reason):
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
        # Conservative: preserve bindings even if workspace was concurrently
        # removed (repair/recovery can still depend on the historical record).
        pin(value(row, "current_template_id"), "workspace-binding")
        pin(value(row, "target_template_id"), "workspace-binding")
    for row in operations:
        # A failed start can retain a placement/lease pending cleanup; keeping
        # its pin is safer than inferring absence from an operation terminal flag.
        unresolved = (row.fields.get("state") == "failed" and row.fields.get("kind") == "start"
                      and row.fields.get("runtime_start_cleanup_state") not in ("done", "complete", "completed", "resolved"))
        if row.fields.get("state") not in ("succeeded", "failed", "cancelled") or unresolved:
            pin(value(row, "artifact_id"), "in-flight-operation")
            # Operations stored before the additive migration may contain the pin
            # in their result/request snapshot instead.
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
