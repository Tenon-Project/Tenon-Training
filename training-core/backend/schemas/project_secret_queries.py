from dataclasses import dataclass

from src.plugin_sdk.http import HttpRequest

from ..exceptions import UnknownFieldError, ValidationError


@dataclass(frozen=True, slots=True)
class ProjectSecretListQuery:
    include_revoked: bool = False

    @classmethod
    def parse(cls, request: HttpRequest) -> 'ProjectSecretListQuery':
        unknown = set(request.GET.keys()) - {'include_revoked'}
        if unknown:
            raise UnknownFieldError(unknown)
        values = request.GET.getlist('include_revoked')
        if len(values) > 1:
            raise ValidationError('include_revoked 只能提供一次')
        if not values:
            return cls()
        value = values[0].strip().lower()
        if value not in {'1', 'true', 'yes', '0', 'false', 'no'}:
            raise ValidationError('include_revoked 必须是布尔值')
        return cls(include_revoked=value in {'1', 'true', 'yes'})
