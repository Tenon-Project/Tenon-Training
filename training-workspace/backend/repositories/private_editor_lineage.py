"""稳定保留的私有编辑器创建血缘；绝不回收存储身份标识。"""
from __future__ import annotations

from base64 import urlsafe_b64encode
from uuid import NAMESPACE_URL, UUID, uuid5

from src.plugin_sdk.data import DataFilter, DataQuery, DataSort, PageDTO, RecordDTO

KEY_PREFIX = "private-editor-lineage-v2:"
_PAGE_SIZE = 500
_MAX_RECORDS = 10_000


def _pages(source, filters, select):
    """按页遍历查询结果，校验分页一致性与记录唯一性后逐条产出。"""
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
    """校验字符串为规范 UUID 文本，非法时抛错。"""
    if type(value) is not str or str(UUID(value)) != value:
        raise ValueError("private editor lineage identity is invalid")
    return value


def _compact_uuid(value: str) -> str:
    """将 UUID 压缩为 URL 安全、无填充的 Base64 文本（保留全部 128 位）。"""
    # URL-safe, unpadded encoding retains all 128 UUID bits; both repository
    # and generation remain unique under the public workspace name limit.
    return urlsafe_b64encode(UUID(value).bytes).decode("ascii").rstrip("=")


def private_editor_v2_record(row: RecordDTO) -> bool:
    """判断工作区记录是否携带 v2 血缘幂等键标记。"""
    key = row.fields.get("idempotency_key")
    return isinstance(key, str) and key.startswith("workspace:" + KEY_PREFIX)


def private_editor_create_identity(data, *, project_id: str, owner_user_id: int,
                                   repository_id: str) -> tuple[str, str, tuple[RecordDTO, ...]]:
    """按确定性顺序读取已保留的精确仓库血缘。

    同一生成输入总是得到同一幂等键；每个已提交的工作区都会永久
    延长输入链。带版本命名空间不会与旧计数键冲突，即使旧清理
    已删除旧记录。

    Args:
        data: 宿主数据网关。
        project_id: 项目 ID。
        owner_user_id: 所有者用户 ID。
        repository_id: 代码仓库 ID。

    Returns:
        ``(幂等键, 仓库名前缀, 血缘记录元组)`` 三元组。

    Raises:
        ValueError: 身份、作用域或血缘数据无效时抛出。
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
