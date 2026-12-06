"""Project Secret HTTP views."""
from __future__ import annotations

from src.plugin_sdk.http import HttpRequest, JsonResponse

from ..exceptions import TrainingCoreError, ValidationError
from ..iso_datetime import parse_iso_datetime
from ..serializers import parse_json_object, parse_optional_str, parse_str
from ..services import secrets as secret_service
from ..schemas.project_secret_queries import ProjectSecretListQuery
from . import _helpers as H


def _parse_optional_datetime(body: dict, field: str):
    if field not in body:
        return None, False
    value = body.get(field)
    if value in (None, ''):
        return None, True
    parsed = parse_iso_datetime(value)
    if parsed is None:
        raise ValidationError(f'{field} 必须是 ISO datetime')
    return parsed, True


def list_secrets(request: HttpRequest, project_id) -> JsonResponse:
    try:
        actor = H.require_actor(request)
        query = ProjectSecretListQuery.parse(request)
        result = secret_service.list_secrets(actor, str(project_id), include_revoked=query.include_revoked)
        return H.paginated_response(result.get('items', []))
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def create_secret(request: HttpRequest, project_id) -> JsonResponse:
    try:
        actor = H.require_actor(request)
        body = H.parse_request_body(
            request,
            allowed={'name', 'value', 'description', 'metadata', 'expires_at'},
            required={'name', 'value'},
        )
        expires_at, _present = _parse_optional_datetime(body, 'expires_at')
        result = secret_service.create_secret(
            actor,
            str(project_id),
            name=parse_str(body['name'], 'name', max_length=160),
            value=parse_str(body['value'], 'value', max_length=65536),
            description=parse_optional_str(body, 'description', max_length=500) or '',
            metadata=parse_json_object(body.get('metadata'), 'metadata') if 'metadata' in body else {},
            expires_at=expires_at,
        )
        return H.json_response(result, status=201)
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def update_secret(request: HttpRequest, project_id, secret_id) -> JsonResponse:
    try:
        actor = H.require_actor(request)
        body = H.parse_request_body(
            request,
            allowed={'description', 'metadata', 'expires_at'},
        )
        expires_at, has_expires_at = _parse_optional_datetime(body, 'expires_at')
        kwargs = {
            'description': parse_optional_str(body, 'description', max_length=500),
            'metadata': parse_json_object(body.get('metadata'), 'metadata') if 'metadata' in body else None,
        }
        if has_expires_at:
            kwargs['expires_at'] = expires_at
        result = secret_service.update_secret(actor, str(project_id), str(secret_id), **kwargs)
        return H.json_response(result)
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def rotate_secret(request: HttpRequest, project_id, secret_id) -> JsonResponse:
    try:
        actor = H.require_actor(request)
        body = H.parse_request_body(
            request,
            allowed={'value', 'expires_at'},
            required={'value'},
        )
        expires_at, has_expires_at = _parse_optional_datetime(body, 'expires_at')
        kwargs = {'value': parse_str(body['value'], 'value', max_length=65536)}
        if has_expires_at:
            kwargs['expires_at'] = expires_at
        result = secret_service.rotate_secret(actor, str(project_id), str(secret_id), **kwargs)
        return H.json_response(result)
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def delete_secret(request: HttpRequest, project_id, secret_id) -> JsonResponse:
    try:
        actor = H.require_actor(request)
        if H.has_request_body(request):
            H.parse_request_body(request, allowed=set())
        return H.json_response(secret_service.delete_secret(actor, str(project_id), str(secret_id)))
    except TrainingCoreError as exc:
        return H.from_exception(exc)


__all__ = (
    'list_secrets',
    'create_secret',
    'update_secret',
    'rotate_secret',
    'delete_secret',
)
