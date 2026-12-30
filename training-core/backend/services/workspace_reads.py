"""工作区只读代理：为 training-workspace 提供经权限校验的资源读取视图。"""
from src.plugin_sdk.optional_member import read_optional_member
from src.plugin_sdk.errors import PluginPermissionError, PluginValidationError
from src.plugin_sdk.runtime import get_caller_plugin_id
from src.plugin_sdk.system.users import UserPermissionCheckResponse

from .. import _require_plugin
from ..managed_repository_contracts import canonical_id
from ..repositories.datasets import DatasetRepository
from ..repositories.job_queries import JobQueryRepository
from ..repositories.project_access import ProjectAccessRepository
from ._auth import actor_required
from .workspace_continuation import require_workspace_continuation

_PERMISSIONS = {
    "capacity": "training.scheduler.capacity.read",
    "experiments": "experiment.read", "environments": "env.read", "versions": "env.read",
    "datasets": "dataset.read", "revisions": "dataset.read", "jobs": "job.read",
    "project_jobs": "job.read", "job_detail": "job.read", "stdout": "job.read", "stderr": "job.read",
    "project_stream": "job.read", "job_log_stream": "job.read", "log_history": "job.read",
}
_SIZE = 25

# Canonical workspace wire semantics for the priority values presented by the
# Panel jobPriorityOptions() helper; unknown numeric priorities remain numeric.
_PRIORITY_KEYS = {0: "normal", 5: "high", 10: "urgent"}


@actor_required()
def workspace_read(actor, *, project_id, workspace_id, query, runtime_binding=None):
    """按查询类型为工作区读者返回受限的资源列表、详情或日志流票据。

    Args:
        actor: 当前操作者身份。
        project_id: 项目 ID。
        workspace_id: 工作区 ID。
        query: 查询字典（``kind``/``page`` 及可选 ``id`` 等）。
        runtime_binding: 工作区运行时绑定（流票据必需）。

    Returns:
        查询结果字典（列表、详情、日志块或流票据）。

    Raises:
        PluginPermissionError: 调用方插件、权限或归属校验失败。
        PluginValidationError: 查询字段非法。
    """
    if get_caller_plugin_id() != "training-workspace":
        raise PluginPermissionError("training.workspace_reader_denied")
    project = canonical_id(project_id)
    workspace = canonical_id(workspace_id)
    if type(query) is not dict or type(query.get("kind")) is not str or query["kind"] not in _PERMISSIONS:
        raise PluginValidationError("training.workspace_query_invalid")
    kind = query["kind"]
    fields = {"kind", "page"}
    if kind in {"versions", "revisions", "job_detail", "stdout", "stderr", "job_log_stream", "log_history"}:
        fields.add("id")
    if kind == "log_history":
        fields.update({"after_seq", "offset"})
        if type(query.get("after_seq")) is not int or not -2 <= query["after_seq"] <= 2**31-1 or type(query.get("offset")) is not int or not 0 <= query["offset"] <= 2**21:
            raise PluginValidationError("training.workspace_query_invalid")
    if set(query) != fields or type(query["page"]) is not int or not 1 <= query["page"] <= 10000:
        raise PluginValidationError("training.workspace_query_invalid")
    page = query["page"]
    parent = canonical_id(query["id"]) if "id" in fields else None
    require_workspace_continuation(actor, project, write=False)
    plugin = _require_plugin()
    permission = "plugin.training-core." + _PERMISSIONS[kind]
    check = plugin.ctx.users.check_permission(user_id=actor.user_id, permissions=(permission,))
    if type(check) is not UserPermissionCheckResponse or check.allowed is not True:
        raise PluginPermissionError("training.workspace_reader_denied")
    from . import dataset, envpreset, experiment, job_query, log_ingest

    def stream_ticket(local, metadata):
        """签发绑定工作区运行时的实时流订阅票据。"""
        from .view_realtime_stream import _ensure_stream
        if type(runtime_binding) is not dict or runtime_binding.get("workspace_id") != workspace:
            raise PluginPermissionError("training.workspace_reader_denied")
        _ensure_stream(plugin, local, owner_user_id=actor.user_id, metadata=metadata, shared=True)
        ticket = plugin.host_issue_stream_subscription_ticket(
            local, {"user_id": actor.user_id, "is_superuser": actor.is_superuser},
            workspace_binding=runtime_binding,
        )
        return {"url": str(ticket.url), "stream_id": local}

    if kind == "project_stream":
        return stream_ticket(f"projects/{project}/telemetry", {"project_id": project, "stream": "project"})

    if kind == "capacity":
        from src.plugin_sdk.data import RecordKey
        from ..scheduler.services.plugin_apis_v3 import api_cluster_capacity

        from ..resource_pool_bindings import stored_pool_bindings
        current = plugin.ctx.data.repository("Project").get(
            key=RecordKey(project), select=("default_resource_pool_slug", "default_resource_pool_name", "default_resource_pools_json"),
        )
        if current is None:
            raise PluginPermissionError("training.workspace_reader_denied")
        bindings = stored_pool_bindings(current.fields.get("default_resource_pools_json"), str(current.fields["default_resource_pool_slug"] or ""), str(current.fields.get("default_resource_pool_name") or ""))
        slugs = tuple(binding.slug for binding in bindings)
        snapshot = api_cluster_capacity(
            {"user_id": actor.user_id, "permissions": (_PERMISSIONS[kind],)},
            project_scoped=True, **({"project_pool_slugs": list(slugs)} if len(slugs) > 1 else {"project_pool_slug": slugs[0] if slugs else ""}),
        )
        return {"by_node": [
            {
                "node_uuid": node.node_uuid, "node_name": node.node_name, "cpu_model": node.cpu_model,
                "cpu_architecture": node.cpu_architecture,
                "cpu_count": node.cpu_count, "memory_bytes": node.memory_bytes,
                "free_cpu_count": node.free_cpu_count, "free_memory_bytes": node.free_memory_bytes,
                "devices": [
                    {"vendor": device.vendor, "model": device.model,
                     "memory_gb": device.memory_gb, "busy": device.busy}
                    for device in node.devices
                ],
            }
            for node in snapshot.by_node
        ]}

    if kind in {"job_detail", "stdout", "stderr", "job_log_stream", "log_history"}:
        job = job_query.get_job(actor, parent)
        if str(job.project_id) != project:
            raise PluginPermissionError("training.workspace_reader_denied")
        if kind == "job_log_stream":
            return stream_ticket(f"jobs/{parent}/all", {"job_id": parent, "stream": "all"})
        if kind == "log_history":
            # Offset inside a row avoids losing large chunks to the bounded IPC frame.
            # -2 means start from a bounded recent history, then use forward cursors.
            seq, offset = query["after_seq"], query["offset"]
            history = log_ingest.read_job_log_history(
                actor, parent, stream="all", limit=8 if seq == -2 else 1,
                max_bytes=log_ingest.MAX_LOG_CHUNK_READ_BYTES,
                after_seq=None if seq == -2 else seq,
            )
            chunks = history["chunks"]
            if seq == -2:
                # First response samples the recent window, then forward-resume from its oldest row.
                if not chunks:
                    return {"state": job.state, "chunk": None, "more": False}
                seq = chunks[0]["seq"] - 1
                offset = 0
                row = chunks[0]
            elif chunks:
                row = chunks[0]
            else:
                return {"state": job.state, "chunk": None, "more": False}
            value = row["text"]
            part = value[offset:offset+16000]
            done = offset + len(part) >= len(value)
            return {"state": job.state, "chunk": {"seq": row["seq"], "stream": row["stream"],
                    "text": part, "offset": offset, "next_offset": offset + len(part), "done": done},
                    "more": not done or (len(chunks) > 1 if query["after_seq"] == -2 else history["has_more"])}
        if kind == "job_detail":
            # Restrict to non-secret job metadata. The full DTO may contain
            # environment values, arguments, secret references and runner handles.
            request = job.gpu_request_json if type(job.gpu_request_json) is dict else {}
            count = request.get("count")
            compute = request.get("kind")
            allocations = (job_query.job_gpu_allocation_summaries(job, data=plugin.ctx.data)
                           if read_optional_member(job, lambda member: member.assigned_gpu_alloc_ids, ()) or compute == "gpu" else [])
            current = [item for item in allocations if item["state"] in {"active", "reserved"}]
            groups = {}
            for item in current or allocations:
                model = str(item["model"] or item["vendor"] or "").strip()[:256]
                groups[model] = groups.get(model, 0) + 1
            priority_key = _PRIORITY_KEYS.get(job.priority)
            return {
                "id": str(job.id), "name": str(job.name or job.id)[:200], "state": str(job.state)[:64],
                "entrypoint": str(job.entrypoint or "")[:1024], "priority": job.priority,
                "priority_key": priority_key,
                "gpu_count": count if type(count) is int and 0 <= count <= 4096 else None,
                "gpu_models": [{"model": model, "count": count} for model, count in groups.items()],
                "gpu_request_model": str(request.get("model") or "").strip()[:256],

                "compute": compute if compute in ("cpu", "gpu") else "",
                "submitted_at": job.submitted_at.isoformat() if job.submitted_at else None,
                "started_at": job.started_at.isoformat() if job.started_at else None,
                "finished_at": job.finished_at.isoformat() if job.finished_at else None,
                "exit_code": job.exit_code,
            }
        history = log_ingest.read_job_log_history(actor, parent, stream=kind, limit=8,
                                                   max_bytes=log_ingest.MAX_LOG_CHUNK_READ_BYTES)
        return {"state": job.state, "text": "".join(chunk["text"] for chunk in history["chunks"])[-16000:]}
    if kind == "datasets":
        result = DatasetRepository(plugin.ctx.data).dataset_page(project, page=page, page_size=_SIZE, active_only=True)
    elif kind == "experiments":
        result = experiment.list_experiments(actor, project, page=page, page_size=_SIZE)
    elif kind == "environments":
        result = envpreset.list_presets(actor, project, page=page, page_size=_SIZE, archived=False)
    elif kind == "versions":
        result = envpreset.list_preset_versions(actor, parent, project_id=project, page=page, page_size=_SIZE)
    elif kind == "revisions":
        result = dataset.list_dataset_version_page(actor, parent, expected_project_id=project,
                                                   page=page, page_size=_SIZE)
    else:
        result = JobQueryRepository(plugin.ctx.data).list(
            project_id=project, source_workspace_id=workspace if kind == "jobs" else None,
            page=page, page_size=_SIZE,
        )
    rows, total = result.records, result.total
    items = []
    for row in rows:
        if str(row.project_id) != project:
            raise PluginPermissionError("training.workspace_reader_denied")
        label = str(row.version) if kind in {"versions", "revisions"} else row.name
        items.append({"id": str(row.id), "label": str(label or row.id)[:200],
                      "state": row.state if kind in {"jobs", "project_jobs"} else "",
                      **({"environment_kind": row.kind} if kind == "versions" else {})})
    result = {"items": items, "more": total > page * _SIZE}
    if kind in {"jobs", "project_jobs"}:
        # Project identity comes from the same delegated workspace scope as the rows,
        # never from the query or any browser-provided project identifier.
        result["project"] = {"id": project, "name": ProjectAccessRepository(plugin.ctx.data).name(project)[:200]}
    return result
