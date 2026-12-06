from __future__ import annotations


class TrainingCvatError(Exception):
    code = 'training_cvat.error'
    http_status = 400

    def __init__(self, message: str = '', *, code: str = '', http_status: int = 0):
        super().__init__(message)
        self.message = str(message or '')
        if code:
            self.code = code
        if http_status:
            self.http_status = int(http_status)

    def to_envelope(self) -> dict[str, object]:
        return {'code': self.code, 'message': self.message or self.code}


class CvatValidationError(TrainingCvatError):
    code = 'training_cvat.validation_error'


class CvatNotFound(TrainingCvatError):
    code = 'training_cvat.not_found'
    http_status = 404


class CvatForbidden(TrainingCvatError):
    code = 'training_cvat.forbidden'
    http_status = 403


class CvatConflict(TrainingCvatError):
    code = 'training_cvat.conflict'
    http_status = 409


class CvatProtocolError(TrainingCvatError):
    code = 'training_cvat.protocol_error'
    http_status = 502


class CvatUpstreamUnavailable(TrainingCvatError):
    code = 'training_cvat.upstream_unavailable'
    http_status = 503


__all__ = (
    'CvatConflict',
    'CvatForbidden',
    'CvatNotFound',
    'CvatProtocolError',
    'CvatUpstreamUnavailable',
    'CvatValidationError',
    'TrainingCvatError',
)
