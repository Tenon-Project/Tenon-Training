"""Stable, retained private-editor create lineage; never recycle storage identities."""
from __future__ import annotations

from base64 import urlsafe_b64encode
from uuid import NAMESPACE_URL, UUID, uuid5

from src.plugin_sdk.data import DataFilter, DataQuery, DataSort, PageDTO, RecordDTO

KEY_PREFIX = "private-editor-lineage-v2:"
_PAGE_SIZE = 500
_MAX_RECORDS = 10_000


def _pages(source, filters, select):
    seen: set[str] = set()
    total = None
    page_number = 1
    while True:
        page = source.list(DataQuery(
            filters=filters, ordering=(DataSort("id"),), page=page_number,
            page_size=_PAGE_SIZE, select=select,
        ))
        if (type(page) is not PageDTO or page.page != page_number
                or page.total > _MAX_RECORDS or page.total < 0
                or total is not None and total != page.total
                or len(page.records) != min(_PAGE_SIZE, page.total - len(seen))):
            raise ValueError("private editor lineage query is invalid")
        total = page.total
        for record in page.records:
            if type(record) is not RecordDTO or str(record.key.id) in seen:
                raise ValueError("private editor lineage query is invalid")
            seen.add(str(record.key.id))
            yield record
        if len(seen) == total:
            return
        page_number += 1


def _uuid(value):
    if type(value) is not str or str(UUID(value)) != value:
        raise ValueError("private editor lineage identity is invalid")
    return value


def _compact_uuid(value: str) -> str:
    # URL-safe, unpadded encoding retains all 128 UUID bits; both repository
    # and generation remain unique under the public workspace name limit.
    return urlsafe_b64encode(UUID(value).bytes).decode("ascii").rstrip("=")


def private_editor_v2_record(row: RecordDTO) -> bool:
    key = row.fields.get("idempotency_key")
    return isinstance(key, str) and key.startswith("workspace:" + KEY_PREFIX)


def private_editor_create_identity(data, *, project_id: str, owner_user_id: int,
                                   repository_id: str) -> tuple[str, str, tuple[RecordDTO, ...]]:
    """Read the retained, exact repository lineage in deterministic order.

    The same generation always yields the same key; each committed workspace
    permanently extends the input. The versioned namespace cannot collide with
    the legacy count-based keys, even where old cleanup removed old records.
    """
    project_id, repository_id = _uuid(project_id), _uuid(repository_id)
    if type(owner_user_id) is not int or owner_user_id < 1:
        raise ValueError("private editor lineage owner is invalid")
    base = f"private-editor-{owner_user_id}"
    repository_name_prefix = f"{base}-v2-{_compact_uuid(repository_id)}-"
    scopes = (DataFilter("project_id", "eq", project_id), DataFilter("owner_user_id", "eq", owner_user_id))
    rows = []
    for row in _pages(data.repository("Workspace"), scopes,
                      ("project_id", "owner_user_id", "name", "state", "deleted_at", "resource_class", "idempotency_key")):
        fs = row.fields
        if fs.get("project_id") != project_id or fs.get("owner_user_id") != owner_user_id:
            raise ValueError("private editor lineage scope differs")
        name = fs.get("name")
        if fs.get("resource_class") == "private-editor-default" and isinstance(name, str) and (name == base or name.startswith(base + "-")):
            rows.append(row)
    bindings = {}
    for binding in _pages(data.repository("WorkspaceGitBinding"),
            (DataFilter("project_id", "eq", project_id), DataFilter("code_repository_id", "eq", repository_id)),
            ("workspace_id", "project_id", "code_repository_id")):
        fields = binding.fields
        wid = _uuid(fields.get("workspace_id"))
        if fields.get("project_id") != project_id or fields.get("code_repository_id") != repository_id or wid in bindings:
            raise ValueError("private editor lineage repository differs")
        bindings[wid] = binding
    lineage = []
    for row in rows:
        wid = _uuid(str(row.key.id))
        name = row.fields["name"]
        if wid in bindings:
            if private_editor_v2_record(row) and not name.startswith(repository_name_prefix):
                raise ValueError("private editor lineage repository name differs")
            lineage.append(row)
            continue
        # A retained v2 workspace claiming this repository must have its exact
        # Git binding. For legacy default-name rows, use the authoritative
        # binding (or create receipt if a historic partial cleanup removed it).
        if private_editor_v2_record(row):
            if name.startswith(repository_name_prefix):
                raise ValueError("private editor lineage Git binding is unavailable")
            continue
        if name != base and name != f"{base}-{repository_id}":
            continue
        binding = data.repository("WorkspaceGitBinding").list(DataQuery(
            filters=(DataFilter("workspace_id", "eq", wid),), page_size=1,
            select=("workspace_id", "project_id", "code_repository_id"),
        ))
        if type(binding) is not PageDTO or binding.total > 1 or len(binding.records) != binding.total:
            raise ValueError("private editor lineage Git binding is invalid")
        if binding.records:
            fields = binding.records[0].fields
            if fields.get("workspace_id") != wid or fields.get("project_id") != project_id:
                raise ValueError("private editor lineage Git binding scope differs")
            if _uuid(fields.get("code_repository_id")) == repository_id:
                raise ValueError("private editor lineage changed")
            continue
        create = data.repository("WorkspaceOperation").list(DataQuery(filters=(
            DataFilter("workspace_id", "eq", wid), DataFilter("kind", "eq", "create"),
        ), page_size=1, select=("request_json", "actor_user_id")))
        if (type(create) is not PageDTO or create.total != 1 or len(create.records) != 1
                or create.records[0].fields.get("actor_user_id") != owner_user_id):
            raise ValueError("private editor legacy lineage is unavailable")
        request = create.records[0].fields.get("request_json")
        if not isinstance(request, dict) or request.get("project_id") != project_id:
            raise ValueError("private editor legacy lineage is invalid")
        prior_repo = _uuid(request.get("code_repository_id"))
        if prior_repo == repository_id:
            lineage.append(row)
    lineage.sort(key=lambda row: str(row.key.id))
    anchor = ",".join(str(row.key.id) for row in lineage) or "initial"
    identity = str(uuid5(NAMESPACE_URL, f"training-workspace/private-editor/v2/{project_id}/{owner_user_id}/{repository_id}/{anchor}"))
    return KEY_PREFIX + identity, repository_name_prefix + _compact_uuid(identity), tuple(lineage)
