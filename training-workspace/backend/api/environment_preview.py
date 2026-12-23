"""Administrator routes for the isolated test environment."""
from datetime import datetime, timezone
import json

from ..exceptions import TrainingWorkspaceError, WorkspaceForbidden, WorkspaceConflictError, WorkspaceProtocolError, WorkspaceValidationError
from ..runtime_host import workspace_runtime_host
from ..services.environment_preview import PreviewRepository, _date, canonical_id
from ..services.ide_public_endpoint import workspace_ide_public_endpoint
from . import _helpers as H


def _admin(request):
    actor = H.require_actor(request)
    if not actor.is_superuser:
        raise WorkspaceForbidden("仅系统管理员可以预览工作区环境")
    if request.GET:
        raise WorkspaceValidationError("不支持查询参数")
    return actor


def previews(request):
    try:
        actor = _admin(request)
        plugin = H.plugin_service()
        repo = PreviewRepository(plugin.ctx.data)
        if request.method == "GET":
            return H.success(repo.list(actor.user_id))
        fields = {"attempt_id", "request_id"}
        payload = H.parse_body(request, allowed=fields, required=fields)
        result = repo.create(actor.user_id, **payload, now=datetime.now(timezone.utc))
        _audit(plugin, actor.user_id, "preview_requested", result["id"], result["attempt_id"])
        return H.success(result, status=202)
    except TrainingWorkspaceError as error:
        return H.failure(error)


def preview(request, preview_id):
    try:
        actor = _admin(request)
        plugin = H.plugin_service()
        repo = PreviewRepository(plugin.ctx.data)
        if request.method == "GET":
            return H.success(repo.view(actor.user_id, str(preview_id)))
        H.parse_body(request, allowed=set())
        result = repo.stop(actor.user_id, str(preview_id))
        _audit(plugin, actor.user_id, "preview_stop_requested", result["id"], result["attempt_id"])
        return H.success(result, status=202)
    except TrainingWorkspaceError as error:
        return H.failure(error)


def ticket(request, preview_id):
    try:
        actor = _admin(request)
        H.parse_body(request, allowed=set())
        plugin = H.plugin_service()
        row = PreviewRepository(plugin.ctx.data).owned(actor.user_id, str(preview_id))
        fields = row.fields
        now = datetime.now(timezone.utc)
        if fields["state"] != "running" or _date(fields["expires_at"]) <= now:
            raise WorkspaceConflictError("预览未运行或已过期")
        rid = canonical_id(fields["runtime_resource_id"])
        runtime = workspace_runtime_host(plugin)
        lease = runtime.resolve_runtime_lease(rid)
        if (type(lease) is not dict or lease.get("workspace_id") != rid or lease.get("active") is not True
                or lease.get("lease_id") != fields["lease_id"]
                or _date(lease.get("expires_at")) <= now):
            raise WorkspaceConflictError("预览运行时租约无效")
        try:
            endpoint = workspace_ide_public_endpoint(plugin, ingress_headers=request.headers,
                                                      require_trusted_ingress=True)
        except ValueError as error:
            raise WorkspaceProtocolError("预览入口配置无效") from error
        value = runtime.issue_ticket({"workspace_id": rid, "user_id": actor.user_id, "route_namespace": rid})
        if (type(value) is not dict or set(value) != {"ticket", "expires_at", "workspace_id"}
                or value["workspace_id"] != rid or type(value["ticket"]) is not str
                or not value["ticket"].startswith("wrt2.") or type(value["expires_at"]) is not int):
            raise WorkspaceProtocolError("预览入口票据无效")
        _audit(plugin, actor.user_id, "preview_ticket_issued", str(preview_id), fields["attempt_id"])
        response = H.success({
            **value, "session_exchange_url": endpoint.session_exchange_url_for(rid, project_id=rid),
            "ide_url": endpoint.ide_url_for(rid, project_id=rid),
        })
        response["Cache-Control"] = "no-store, max-age=0"
        response["Pragma"] = "no-cache"
        return response
    except TrainingWorkspaceError as error:
        return H.failure(error)

def _audit(plugin, actor_id, operation, preview_id, attempt_id):
    # A durable row already records user/time and the start/stop lifecycle.
    # This explicit administrator audit never stores a ticket or a capability.
    plugin.write_audit(actor_id, f"training.workspace.environment.{operation}", "TrainingWorkspace",
                       json.dumps({"preview_id": preview_id, "attempt_id": attempt_id},
                                  separators=(",", ":")))
