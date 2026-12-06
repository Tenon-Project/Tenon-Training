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
    "WorkspaceConflictError",
    "WorkspaceRepositoryMismatch",
    "WorkspaceRepositorySelectionRequired",
    "WorkspaceRepositoryUnavailable",
    "WorkspaceDependencyUnavailable",
    "WorkspaceForbidden",
    "WorkspaceNotFound",
    "WorkspaceProtocolError",
    "WorkspaceValidationError",
]
