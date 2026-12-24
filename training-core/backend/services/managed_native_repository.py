"""Native SCM lifecycle for the Training Core project owner."""

from __future__ import annotations

from ..exceptions import Conflict, Forbidden, NotFound, ValidationError
from ..managed_repository_contracts import canonical_id, positive
from .. import _require_plugin
from src.plugin_sdk.events import PluginEvent
from ..repositories.managed_repositories import ManagedRepositoryRepository
from ..dtos import ActorContext
from .managed_repository_access import authorize
from src.plugin_sdk.runtime import (
    get_actor_user_id,
    get_caller_plugin_id,
    get_invocation_delegation_id,
    get_invocation_project_ids,
)
from .scm_membership import project_scm_policy, ScmMembershipQuery, _membership_snapshot

MEMBER_TASK = "training_core.native_scm_member_sync"
PROJECT_TASK = "training_core.native_scm_project_sync"


def _current(plugin, actor_id, project_id, request):
    record = ManagedRepositoryRepository(plugin.ctx.data).get(request["operation_id"])
    if (
        record is None
        or record.project_id != project_id
        or record.execution_user_id != actor_id
        or record.generation != request["generation"]
        or record.version != request["claim_version"]
        or record.state not in {"running", "syncing"}
    ):
        raise Conflict(code="training.repository.operation_changed")
    authorize(plugin, ActorContext(user_id=actor_id), project_id, manage=True)
    return record, project_scm_policy(project_id, data=plugin.ctx.data)


def native_operation(payload):
    from src.plugin_sdk.errors import (
        PluginConflictError,
        PluginNotFoundError,
        PluginPermissionError,
        PluginUnavailableError,
        PluginValidationError,
    )
    from ..exceptions import TrainingCoreError

    try:
        if (
            get_caller_plugin_id() != "training-core"
            or not get_invocation_delegation_id()
        ):
            raise Forbidden("Core repository delegation required")
        fields = {"operation", "operation_id", "generation", "claim_version"}
        if (
            type(payload) is not dict
            or set(payload) != fields
            or payload["operation"]
            not in {
                "provision",
                "synchronize",
            }
        ):
            raise ValidationError("Repository operation differs")
        request = {
            "operation_id": canonical_id(payload["operation_id"]),
            "generation": positive(payload["generation"]),
            "claim_version": positive(payload["claim_version"]),
        }
        plugin = _require_plugin()
        record = ManagedRepositoryRepository(plugin.ctx.data).get(
            request["operation_id"]
        )
        if (
            record is None
            or get_actor_user_id(None) != record.execution_user_id
            or get_invocation_project_ids() != (record.project_id,)
        ):
            raise Forbidden("Repository delegation scope differs")
        return call(
            plugin,
            record.execution_user_id,
            record.project_id,
            payload["operation"],
            request,
        )
    except TrainingCoreError as error:
        kind = (
            PluginPermissionError
            if error.http_status in {401, 403}
            else PluginConflictError
            if error.http_status == 409
            else PluginNotFoundError
            if error.http_status == 404
            else PluginUnavailableError
            if error.http_status >= 500
            else PluginValidationError
        )
        raise kind(error.code, code=error.code) from error


def sync_identity(plugin, project_id, user_id, actor_id):
    current = _membership_snapshot(
        ScmMembershipQuery(project_id, user_id), managed=True
    )
    result = plugin.host_call_scm_provider(
        "training.membership.change", {**current, "actor_user_id": actor_id}
    )
    if (
        type(result) is not dict
        or set(result) != {"project_id", "user_id", "membership_version", "ignored"}
        or result.get("project_id") != project_id
        or result.get("user_id") != user_id
        or type(result.get("membership_version")) is not int
        or type(result.get("ignored")) is not bool
        or result["membership_version"] < current["membership_version"]
        or not result["ignored"]
        and result["membership_version"] != current["membership_version"]
    ):
        raise ValidationError("Membership synchronization response differs")


def call(plugin, actor_id, project_id, api, payload):
    if api == "capabilities":
        return plugin.host_call_scm_provider(
            "repository.capabilities", {"project_id": project_id}
        )
    record, policy = _current(plugin, actor_id, project_id, payload)
    if api == "provision":
        if record.remote is not None:
            raise Conflict(code="training.repository.operation_changed")
        result = plugin.host_call_scm_provider(
            "training.repository.create",
            {
                "actor": {"user_id": actor_id},
                "project_id": project_id,
                "project_display_name": policy["project_name"][:100],
                "code_repository_id": record.repository_id,
                "repository_name": record.name,
                "description": record.description,
                "default_branch": "main",
            },
        )
        if (
            type(result) is not dict
            or result.get("project_id") != project_id
            or result.get("code_repository_id") != record.repository_id
            or result.get("owner_plugin_id") != "training-workspace"
            or result.get("state") != "active"
            or result.get("webhook_ready") is not True
            or result.get("default_branch") != "main"
        ):
            raise ValidationError(code="training.repository.invalid_remote")
        _current(plugin, actor_id, project_id, payload)
        from ..managed_repository_contracts import ManagedRepositoryRemote

        web_url = result.get("https_clone_url")
        if type(web_url) is not str or not web_url:
            raise ValidationError(code="training.repository.invalid_remote")
        return ManagedRepositoryRemote.parse({
            "project_id": project_id,
            "repository_id": record.repository_id,
            "url": result.get("ssh_clone_url"),
            "web_url": web_url,
            "default_branch": "main",
        }).payload()
    if api != "synchronize" or record.remote is None:
        raise Conflict(code="training.repository.operation_changed")
    expected = {member["user_id"]: member["role"] for member in policy["members"]}
    directory = plugin.host_call_scm_provider(
        "training.membership.directory", {"project_id": project_id}
    )
    if (
        type(directory) is not dict
        or directory.get("project_id") != project_id
        or type(directory.get("members")) is not list
    ):
        raise ValidationError("Membership directory differs")
    existing = set()
    for member in directory["members"]:
        if (
            type(member) is not dict
            or set(member) != {"user_id", "membership_version"}
            or type(member["user_id"]) is not int
            or member["user_id"] in existing
            or member["user_id"] < 1
            or type(member["membership_version"]) is not int
            or member["membership_version"] < 1
        ):
            raise ValidationError("Membership directory member differs")
        existing.add(member["user_id"])
    applied = {}
    total = None
    for page in range(1, 52):
        response = plugin.host_call_scm_provider(
            "training.membership.progress", {"project_id": project_id, "page": page}
        )
        if (
            type(response) is not dict
            or set(response) != {"project_id", "page", "total", "members"}
            or response.get("project_id") != project_id
            or response.get("page") != page
            or type(response["total"]) is not int
            or not 0 <= response["total"] <= 10001
            or total is not None
            and response["total"] != total
            or type(response["members"]) is not list
        ):
            raise ValidationError("Membership progress differs")
        total = response["total"]
        if len(response["members"]) != min(200, max(0, total - (page - 1) * 200)):
            raise ValidationError("Membership progress is incomplete")
        for member in response["members"]:
            if (
                type(member) is not dict
                or set(member)
                != {"user_id", "version", "synced_version", "role", "state"}
                or type(member["user_id"]) is not int
                or member["user_id"] < 1
                or member["user_id"] in applied
                or type(member["version"]) is not int
                or member["version"] < 1
                or type(member["synced_version"]) is not int
                or not 0 <= member["synced_version"] <= member["version"]
                or member["role"] not in {"admin", "read", "write", "removed"}
                or member["state"] not in {"pending", "synced", "failed"}
            ):
                raise ValidationError("Membership progress member differs")
            applied[member["user_id"]] = member
        if len(applied) == total:
            break
    if len(applied) != total:
        raise ValidationError("Membership progress is incomplete")
    for user_id in sorted(set(expected) | existing):
        row = applied.get(user_id)
        if (
            row is None
            or row["role"] != expected.get(user_id, "removed")
            or row["version"] < policy["membership_version"]
            or row["synced_version"] < row["version"]
            or row["state"] != "synced"
        ):
            plugin.host_enqueue_task(
                "default",
                MEMBER_TASK,
                {
                    "project_id": project_id,
                    "user_id": user_id,
                    "actor_user_id": actor_id,
                },
                idempotency_key=f"native-provision-member:{record.repository_id}:{user_id}:{policy['membership_version']}",
            )
    ready = set(expected) <= set(applied) and all(
        row["role"] == expected.get(user_id, "removed")
        and row["version"] >= policy["membership_version"]
        and row["synced_version"] >= row["version"]
        and row["state"] == "synced"
        for user_id, row in applied.items()
    )
    _, latest = _current(plugin, actor_id, project_id, payload)
    ready = ready and latest == policy
    return {
        "operation_id": record.id,
        "project_id": project_id,
        "repository_id": record.repository_id,
        "generation": record.generation,
        "membership_version": policy["membership_version"],
        "ready": ready,
    }


def member_worker(plugin, payload):
    if type(payload) is not dict or set(payload) != {
        "project_id",
        "user_id",
        "actor_user_id",
    }:
        raise ValidationError("Membership sync payload differs")
    project_id = canonical_id(payload["project_id"])
    user_id, actor_id = positive(payload["user_id"]), positive(payload["actor_user_id"])
    try:
        sync_identity(plugin, project_id, user_id, actor_id)
    except NotFound:
        # No managed repository yet; the provisioning workflow syncs the full policy.
        return {"status": "unbound"}
    return {"status": "queued"}


def project_worker(plugin, payload):
    if type(payload) is not dict or set(payload) != {"project_id", "actor_user_id"}:
        raise ValidationError("Project sync payload differs")
    project_id, actor_id = (
        canonical_id(payload["project_id"]),
        positive(payload["actor_user_id"]),
    )
    try:
        directory = plugin.host_call_scm_provider(
            "training.membership.directory", {"project_id": project_id}
        )
    except KeyError:
        raise
    except LookupError:
        return {"status": "unbound"}
    if (
        type(directory) is not dict
        or directory.get("project_id") != project_id
        or type(directory.get("members")) is not list
    ):
        raise ValidationError("Membership directory differs")
    for member in directory["members"]:
        user_id = positive(member["user_id"])
        plugin.host_enqueue_task(
            "default",
            MEMBER_TASK,
            {"project_id": project_id, "user_id": user_id, "actor_user_id": actor_id},
            idempotency_key=f"native-member-delete:{project_id}:{user_id}",
        )
    return {"status": "queued"}


def membership_event(event):
    if type(event) is not PluginEvent or event.source_plugin != "training-core":
        raise Forbidden("Trusted Training Core event required")
    data = event.data
    if event.name == "training.project.deleted":
        if type(data) is not dict or set(data) != {
            "project_id",
            "name",
            "approval_id",
            "actor_user_id",
        }:
            raise ValidationError("Project deletion event differs")
        project_id, actor_id = (
            canonical_id(data["project_id"]),
            positive(data["actor_user_id"]),
        )
        _require_plugin().host_enqueue_task(
            "default",
            PROJECT_TASK,
            {"project_id": project_id, "actor_user_id": actor_id},
            idempotency_key=f"native-project-delete:{project_id}",
        )
        return
    if event.name not in {
        "training.project.member.added",
        "training.project.member.role_changed",
        "training.project.member.removed",
    }:
        raise ValidationError("Membership event differs")
    fields = {"project_id", "user_id", "admin_user_id"}
    if event.name != "training.project.member.removed":
        fields |= {"role", "previous_role"}
    if type(data) is not dict or set(data) != fields:
        raise ValidationError("Membership event fields differ")
    if "role" in data and (
        data["role"] not in {"owner", "admin", "developer", "viewer"}
        or data["previous_role"] not in {None, "owner", "admin", "developer", "viewer"}
    ):
        raise ValidationError("Membership event role differs")
    project_id, user_id, actor_id = (
        canonical_id(data["project_id"]),
        positive(data["user_id"]),
        positive(data["admin_user_id"]),
    )
    current = _membership_snapshot(
        ScmMembershipQuery(project_id, user_id), managed=False
    )
    _require_plugin().host_enqueue_task(
        "default",
        MEMBER_TASK,
        {"project_id": project_id, "user_id": user_id, "actor_user_id": actor_id},
        idempotency_key=f"native-member:{project_id}:{user_id}:{current['membership_version']}",
    )
