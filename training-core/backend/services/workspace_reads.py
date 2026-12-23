from src.plugin_sdk.errors import PluginPermissionError, PluginValidationError
from src.plugin_sdk.runtime import get_caller_plugin_id
from src.plugin_sdk.system.users import UserPermissionCheckResponse

from .. import _require_plugin
from ..managed_repository_contracts import canonical_id
from ..repositories.datasets import DatasetRepository
from ..repositories.job_queries import JobQueryRepository
from ._auth import actor_required
from .workspace_continuation import require_workspace_continuation

_PERMISSIONS = {
    "capacity": "training.scheduler.capacity.read",
    "experiments": "experiment.read", "environments": "env.read", "versions": "env.read",
    "datasets": "dataset.read", "revisions": "dataset.read", "jobs": "job.read",
    "project_jobs": "job.read", "job_detail": "job.read", "stdout": "job.read", "stderr": "job.read",
}
_SIZE = 25


@actor_required()
def workspace_read(actor, *, project_id, workspace_id, query):
    if get_caller_plugin_id() != "training-workspace":
        raise PluginPermissionError("training.workspace_reader_denied")
    project = canonical_id(project_id)
    workspace = canonical_id(workspace_id)
    if type(query) is not dict or type(query.get("kind")) is not str or query["kind"] not in _PERMISSIONS:
        raise PluginValidationError("training.workspace_query_invalid")
    kind = query["kind"]
    fields = {"kind", "page"}
    if kind in {"versions", "revisions", "job_detail", "stdout", "stderr"}:
        fields.add("id")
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

    if kind == "capacity":
        from src.plugin_sdk.data import RecordKey
        from ..scheduler.services.plugin_apis_v3 import api_cluster_capacity

        current = plugin.ctx.data.repository("Project").get(
            key=RecordKey(project), select=("default_resource_pool_slug",),
        )
        if current is None:
            raise PluginPermissionError("training.workspace_reader_denied")
        snapshot = api_cluster_capacity(
            {"user_id": actor.user_id, "permissions": (_PERMISSIONS[kind],)},
            project_scoped=True, project_pool_slug=str(current.fields["default_resource_pool_slug"] or "").strip(),
        )
        return {"by_node": [
            {
                "node_uuid": node.node_uuid, "node_name": node.node_name, "cpu_model": node.cpu_model,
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

    if kind in {"job_detail", "stdout", "stderr"}:
        job = job_query.get_job(actor, parent)
        if str(job.project_id) != project:
            raise PluginPermissionError("training.workspace_reader_denied")
        if kind == "job_detail":
            # Restrict to non-secret job metadata. The full DTO may contain
            # environment values, arguments, secret references and runner handles.
            request = job.gpu_request_json if type(job.gpu_request_json) is dict else {}
            count = request.get("count")
            compute = request.get("kind")
            return {
                "id": str(job.id), "name": str(job.name or job.id)[:200], "state": str(job.state)[:64],
                "entrypoint": str(job.entrypoint or "")[:1024], "priority": job.priority,
                "gpu_count": count if type(count) is int and 0 <= count <= 4096 else None,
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
        result = DatasetRepository(plugin.ctx.data).active_page(project, page=page, page_size=_SIZE)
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
    return {"items": items, "more": total > page * _SIZE}
