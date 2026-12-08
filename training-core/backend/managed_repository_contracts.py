from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID
from urllib.parse import urlsplit

from src.plugin_sdk.data import RecordDTO
from src.plugin_sdk.time import parse_datetime_value

from .exceptions import ValidationError
from .git_urls import validate_git_url


STATES = frozenset({'queued', 'running', 'syncing', 'completed', 'failed'})
AUDIT_EVENTS = frozenset({'training.code_repository.requested', 'training.code_repository.provisioned', 'training.code_repository.ready', 'training.code_repository.failed', 'training.code_repository.retry_requested'})
_NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,99}')
_KEY = re.compile(r'[A-Za-z0-9][A-Za-z0-9:._-]{0,127}')


def canonical_id(value: object) -> str:
    try:
        if type(value) is not str or str(UUID(value)) != value:
            raise ValueError
    except (TypeError, ValueError, AttributeError) as error:
        raise ValidationError(code='training.repository.invalid_identity') from error
    return value


def positive(value: object) -> int:
    if type(value) is not int or not 1 <= value < 2**63:
        raise ValidationError(code='training.repository.invalid_identity')
    return value


def repository_name(value: object) -> str:
    if type(value) is not str or _NAME.fullmatch(value) is None:
        raise ValidationError(code='training.repository.invalid_name')
    return value


def description(value: object) -> str:
    if type(value) is not str or len(value) > 500 or any(ord(char) < 32 and char not in '\n\t' for char in value):
        raise ValidationError(code='training.repository.invalid_description')
    return value


def instant(value: object) -> datetime:
    parsed = parse_datetime_value(value) if type(value) is str else value
    if type(parsed) is not datetime or parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValidationError(code='training.repository.invalid_state')
    return parsed


@dataclass(frozen=True)
class ManagedRepositoryCreate:
    project_id: str
    user_id: int
    name: str
    description: str
    idempotency_key: str

    def __post_init__(self) -> None:
        canonical_id(self.project_id)
        positive(self.user_id)
        repository_name(self.name)
        description(self.description)
        if type(self.idempotency_key) is not str or _KEY.fullmatch(self.idempotency_key) is None:
            raise ValidationError(code='training.repository.invalid_idempotency_key')

    @classmethod
    def parse(cls, payload: object, *, project_id: str, user_id: int, idempotency_key: str) -> 'ManagedRepositoryCreate':
        if type(payload) is not dict or set(payload) - {'name', 'description'} or 'name' not in payload:
            raise ValidationError(code='training.repository.invalid_fields')
        return cls(project_id, user_id, payload['name'], payload.get('description', ''), idempotency_key)


@dataclass(frozen=True)
class ManagedRepositoryTask:
    operation_id: str
    generation: int

    def __post_init__(self) -> None:
        canonical_id(self.operation_id)
        positive(self.generation)

    @classmethod
    def parse(cls, payload: object) -> 'ManagedRepositoryTask':
        if type(payload) is not dict or set(payload) != {'operation_id', 'generation'}:
            raise ValidationError(code='training.repository.invalid_fields')
        return cls(**payload)


@dataclass(frozen=True)
class ManagedRepositoryRemote:
    project_id: str
    repository_id: str
    url: str
    default_branch: str
    #: 底层代码托管服务的网页入口。平台不向用户暴露该服务，因此该值可缺省；
    #: 即便上游传入也不会下发给前端，只为兼容旧版调用方而保留字段。
    web_url: str = ''

    def __post_init__(self) -> None:
        canonical_id(self.project_id)
        canonical_id(self.repository_id)
        if type(self.url) is not str or not self.url or len(self.url) > 500:
            raise ValidationError(code='training.repository.invalid_remote')
        try:
            if validate_git_url(self.url, allow_loopback_ssh=True) != self.url:
                raise ValidationError(code='training.repository.invalid_remote')
        except ValidationError as error:
            raise ValidationError(code='training.repository.invalid_remote') from error
        if self.web_url:
            if type(self.web_url) is not str or len(self.web_url) > 500:
                raise ValidationError(code='training.repository.invalid_remote')
            try:
                if validate_git_url(self.web_url) != self.web_url:
                    raise ValidationError(code='training.repository.invalid_remote')
            except ValidationError as error:
                raise ValidationError(code='training.repository.invalid_remote') from error
            if urlsplit(self.web_url).scheme not in {'http', 'https'}:
                raise ValidationError(code='training.repository.invalid_remote')
        if type(self.default_branch) is not str or self.default_branch != 'main':
            raise ValidationError(code='training.repository.invalid_remote')

    @classmethod
    def parse(cls, payload: object) -> 'ManagedRepositoryRemote':
        fields = {'project_id', 'repository_id', 'url', 'default_branch'}
        if type(payload) is not dict or not fields.issubset(set(payload)):
            raise ValidationError(code='training.repository.invalid_remote')
        if set(payload) - fields - {'web_url'}:
            raise ValidationError(code='training.repository.invalid_remote')
        return cls(
            project_id=payload['project_id'],
            repository_id=payload['repository_id'],
            url=payload['url'],
            default_branch=payload['default_branch'],
            web_url=str(payload.get('web_url') or ''),
        )

    def payload(self) -> dict[str, object]:
        return {'project_id': self.project_id, 'repository_id': self.repository_id, 'url': self.url,
            'web_url': self.web_url, 'default_branch': self.default_branch}


@dataclass(frozen=True)
class ManagedRepositoryOperation:
    id: str
    project_id: str
    repository_id: str
    name: str
    description: str
    requested_by_user_id: int
    execution_user_id: int
    state: str
    attempts: int
    error_code: str
    remote: ManagedRepositoryRemote | None
    version: int
    generation: int
    updated_at: datetime

    @classmethod
    def from_record(cls, record: RecordDTO) -> 'ManagedRepositoryOperation':
        if type(record) is not RecordDTO or record.relations:
            raise ValidationError(code='training.repository.invalid_state')
        fields = record.fields
        if type(fields['state']) is not str or fields['state'] not in STATES or type(fields['version']) is not int or fields['version'] != record.version:
            raise ValidationError(code='training.repository.invalid_state')
        name = repository_name(fields['repository_name'])
        if fields['repository_slug'] != name.lower() or type(fields['attempts']) is not int or not 0 <= fields['attempts'] <= 1000:
            raise ValidationError(code='training.repository.invalid_state')
        if type(fields['error_code']) is not str or len(fields['error_code']) > 64 or re.fullmatch(r'[a-z0-9._-]*', fields['error_code']) is None:
            raise ValidationError(code='training.repository.invalid_state')
        remote_payload = fields['remote_json']
        if type(remote_payload) is not dict:
            raise ValidationError(code='training.repository.invalid_remote')
        remote = ManagedRepositoryRemote.parse(remote_payload) if remote_payload else None
        if fields['state'] in {'syncing', 'completed'} and remote is None:
            raise ValidationError(code='training.repository.invalid_state')
        project_id = canonical_id(fields['project_id'])
        repository_id = canonical_id(fields['repository_id'])
        if remote is not None and (remote.project_id != project_id or remote.repository_id != repository_id):
            raise ValidationError(code='training.repository.invalid_remote')
        return cls(canonical_id(record.key.id), project_id, repository_id, name, description(fields['description']),
            positive(fields['requested_by_user_id']), positive(fields['execution_user_id']), fields['state'], fields['attempts'],
            fields['error_code'], remote, positive(record.version), positive(fields['generation']), instant(fields['updated_at']))

    def public(self) -> dict[str, object]:
        return {'id': self.id, 'project_id': self.project_id, 'repository_id': self.repository_id,
            'name': self.name, 'state': 'syncing' if self.state == 'queued' and self.remote is not None else self.state,
            'error_code': self.error_code, 'version': self.version, 'attempts': self.attempts,
            'updated_at': self.updated_at.isoformat()}
