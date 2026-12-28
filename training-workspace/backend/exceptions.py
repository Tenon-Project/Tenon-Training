from __future__ import annotations


class TrainingWorkspaceError(Exception):
    code = "training_workspace.error"
    http_status = 400

    def __init__(self, message: str = "") -> None:
        super().__init__(message)
        self.message = str(message or self.code)


class WorkspaceValidationError(TrainingWorkspaceError):
    code = "training_workspace.validation_error"


class WorkspaceForbidden(TrainingWorkspaceError):
    code = "training_workspace.forbidden"
    http_status = 403


class WorkspaceNotFound(TrainingWorkspaceError):
    code = "training_workspace.not_found"
    http_status = 404


class WorkspaceConflictError(TrainingWorkspaceError):
    code = "training_workspace.conflict"
    http_status = 409


class WorkspaceRunningLimitReached(WorkspaceConflictError):
    code = 'training_workspace.running_limit_reached'

    def __init__(self) -> None:
        super().__init__('running workspace limit reached')


RUNTIME_START_FAILURE_CODES = frozenset({
    'runtime_pool_capacity_unavailable', 'runtime_pool_missing', 'runtime_pool_down',
    'runtime_pool_draining', 'runtime_pool_placement_unavailable',
})


def runtime_start_failure(value: object) -> dict[str, object]:
    """Validate the public, aggregate-only host failure contract."""
    if not isinstance(value, dict) or set(value) != {'code', 'details'} or type(value['code']) is not str or value['code'] not in RUNTIME_START_FAILURE_CODES:
        raise ValueError('runtime start failure code is invalid')
    details = value['details']
    if not isinstance(details, dict) or not set(details) <= {'requested', 'available', 'scope', 'dimensions'}:
        raise ValueError('runtime start failure details are invalid')
    result = {}
    resource_fields = {'cpu_millicores', 'memory_bytes', 'disk_bytes'}
    if 'requested' in details:
        requested = details['requested']
        if not isinstance(requested, dict) or set(requested) != resource_fields or any(type(v) is not int or not 0 < v <= 2**53 - 1 for v in requested.values()):
            raise ValueError('runtime requested resources are invalid')
        result['requested'] = dict(requested)
    if {'available', 'scope', 'dimensions'} & set(details):
        if (value['code'] != 'runtime_pool_capacity_unavailable' or 'requested' not in result
                or not {'available', 'scope', 'dimensions'} <= set(details)):
            raise ValueError('runtime capacity availability is incomplete')
        available = details['available']; scope = details['scope']; dimensions = details['dimensions']
        if (not isinstance(available, dict) or set(available) != resource_fields | {'running_slots', 'starting_slots'}
                or any(type(v) is not int or not 0 <= v <= 2**53 - 1 for v in available.values())
                or type(scope) is not str or scope not in {'pool', 'eligible_hosts'} or not isinstance(dimensions, list)
                or any(type(item) is not str or item not in {'cpu', 'memory', 'disk', 'running_slots', 'starting_slots'} for item in dimensions)
                or len(dimensions) != len(set(dimensions))):
            raise ValueError('runtime available resources are invalid')
        result.update(available=dict(available), scope=scope, dimensions=list(dimensions))
    return {'code': value['code'], 'details': result}


class WorkspaceRuntimeStartUnavailable(WorkspaceConflictError):
    def __init__(self, failure: object) -> None:
        self.failure = runtime_start_failure(failure)
        self.code = 'training_workspace.' + self.failure['code']
        self.details = self.failure['details']
        super().__init__({
            'runtime_pool_capacity_unavailable': 'Runtime pool resources are temporarily insufficient',
            'runtime_pool_missing': 'Runtime pool is not configured or enabled',
            'runtime_pool_down': 'Runtime pool is unavailable',
            'runtime_pool_draining': 'Runtime pool is draining',
            'runtime_pool_placement_unavailable': 'No compatible runtime host is currently available',
        }[self.failure['code']])


class WorkspaceStopIntentStale(WorkspaceConflictError):
    code = 'training_workspace.stop_intent_stale'

    def __init__(self) -> None:
        super().__init__('Workspace stop confirmation is stale. Refresh and confirm again.')


class WorkspaceStorageQuotaExceeded(WorkspaceConflictError):
    code = "training_workspace.storage_quota_exceeded"
    message_text = "Workspace storage quota is insufficient"

    def __init__(self, *, requested_bytes: int | None = None,
                 remaining_bytes: int | None = None, scope: str | None = None) -> None:
        super().__init__(self.message_text)
        self.details: dict[str, object] = {}
        if type(requested_bytes) is int and 0 < requested_bytes <= 2**53 - 1:
            self.details["requested_bytes"] = requested_bytes
        if (type(remaining_bytes) is int and 0 <= remaining_bytes <= 2**53 - 1
                and scope in {"user", "project"}):
            self.details.update(remaining_bytes=remaining_bytes, scope=scope)


class WorkspaceStorageQuotaUnavailable(WorkspaceStorageQuotaExceeded):
    code = "training_workspace.storage_quota_unavailable"


class WorkspaceStorageQuotaUnconfigured(WorkspaceStorageQuotaExceeded):
    code = 'training_workspace.storage_quota_unconfigured'
    message_text = 'Workspace storage quota is not configured'


class WorkspaceCodeAccessPending(WorkspaceConflictError):
    """代码访问策略尚未由成员同步任务应用，属瞬态等待而非终态冲突。"""

    code = "training_workspace.code_access_pending"


class WorkspaceRepositoryMismatch(WorkspaceConflictError):
    code = 'training_workspace.repository_mismatch'


class WorkspaceRepositorySelectionRequired(WorkspaceConflictError):
    code = 'training_workspace.repository_selection_required'


class WorkspaceRepositoryUnavailable(WorkspaceConflictError):
    code = 'training_workspace.repository_unavailable'


class WorkspaceProtocolError(TrainingWorkspaceError):
    code = "training_workspace.protocol_error"
    http_status = 502


class WorkspaceDependencyUnavailable(TrainingWorkspaceError):
    code = "training_workspace.dependency_unavailable"
    http_status = 503


__all__ = [
    "TrainingWorkspaceError",
    "WorkspaceCodeAccessPending",
    "WorkspaceConflictError",
    "WorkspaceStorageQuotaExceeded",
    "WorkspaceStorageQuotaUnavailable",
    "WorkspaceStorageQuotaUnconfigured",
    "WorkspaceRepositoryMismatch",
    "WorkspaceRepositorySelectionRequired",
    "WorkspaceRepositoryUnavailable",
    "WorkspaceDependencyUnavailable",
    "WorkspaceForbidden",
    "WorkspaceNotFound",
    "WorkspaceProtocolError",
    "WorkspaceValidationError",
]
