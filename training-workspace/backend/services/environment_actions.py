import re
from uuid import UUID

from ..exceptions import WorkspaceConflictError, WorkspaceValidationError
from ..environment_guard_contract import guard_kind_for_action
from ..repositories.environment import EnvironmentRepository
from ..repositories.environment_build import EnvironmentBuildRepository


def _uuid(value):
    try:
        if type(value) is str and str(UUID(value)) == value:
            return value
    except ValueError:
        pass
    raise WorkspaceValidationError("请求标识无效")


def validate_action(payload):
    if set(payload) != {"action", "request_id", "draft_hash", "base_revision_id", "options"}:
        raise WorkspaceValidationError("操作字段无效")
    _uuid(payload["request_id"])
    if payload["base_revision_id"] is not None:
        _uuid(payload["base_revision_id"])
    if not isinstance(payload["draft_hash"], str) or not re.fullmatch("[a-f0-9]{64}", payload["draft_hash"]):
        raise WorkspaceValidationError("草稿校验值无效")
    keys = {"build": set(), "apply": {"build_id", "accepted", "confirm_partial"},
            "retry": {"build_id", "arch", "number"}, "rollback": {"target_id"},
            "legacy_import": {"targets"}}
    action = payload["action"]
    opts = payload["options"]
    if type(action) is not str or action not in keys or type(opts) is not dict or set(opts) != keys[action]:
        raise WorkspaceValidationError("操作参数无效")
    if action == "rollback":
        _uuid(opts["target_id"])
    if action == "legacy_import":
        targets = opts["targets"]
        if (payload["base_revision_id"] is not None or type(targets) is not dict or not targets
                or not set(targets) <= {"x86_64", "arm64", "loongarch64"}):
            raise WorkspaceValidationError("旧版架构选择无效")
        for artifact_id in targets.values():
            _uuid(artifact_id)
    if action == "retry":
        _uuid(opts["build_id"])
        if type(opts["number"]) is not int or opts["number"] < 1 or opts["arch"] not in ("arm64", "loongarch64", "x86_64"):
            raise WorkspaceValidationError("重试参数无效")
    if action == "apply":
        if opts["build_id"] is not None:
            _uuid(opts["build_id"])
        if (type(opts["confirm_partial"]) is not bool or type(opts["accepted"]) is not list
                or any(a not in ("arm64", "loongarch64", "x86_64") for a in opts["accepted"])
                or len(set(opts["accepted"])) != len(opts["accepted"])):
            raise WorkspaceValidationError("确认架构无效")


def guard_kind_for_payload(payload):
    validate_action(payload)
    return guard_kind_for_action(payload["action"])


def execute_change(data, actor_id, payload):
    validate_action(payload)
    env = EnvironmentRepository(data)
    jobs = EnvironmentBuildRepository(data)
    common = dict(actor_id=actor_id, request_id=payload["request_id"],
                  base_revision_id=payload["base_revision_id"], expected_hash=payload["draft_hash"])
    opts = payload["options"]
    action = payload["action"]
    if action == "legacy_import":
        from .environment_legacy import seed_legacy_environment
        revision = seed_legacy_environment(data, actor_id, selected=opts["targets"],
                                           expected_selection_hash=payload["draft_hash"])
        if not revision:
            raise WorkspaceConflictError("无可迁移的已验证镜像")
        return revision
    if action == "build":
        return jobs.start(**common)
    if action == "apply":
        return env.apply_verified(**common, **opts)
    if action == "rollback":
        return env.rollback(**common, **opts)
    current = env.read()
    if (current["draft_hash"] != payload["draft_hash"]
            or current["active_revision_id"] != payload["base_revision_id"]):
        raise WorkspaceConflictError("草稿或生效版本已变化，请重新确认")
    return jobs.retry(**opts, expected_hash=payload["draft_hash"])
