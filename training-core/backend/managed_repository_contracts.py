"""项目托管代码仓库的冻结契约 DTO 与入参校验。

所有跨层传入托管仓库的数据都必须经此处的类型化解析器校验，未知字段一律拒绝。
"""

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
    """校验值为规范形式的 UUID 字符串。

    Raises:
        ValidationError: 非字符串或不是规范 UUID 文本。
    """
    try:
        if type(value) is not str or str(UUID(value)) != value:
            raise ValueError
    except (TypeError, ValueError, AttributeError) as error:
        raise ValidationError(code='training.repository.invalid_identity') from error
    return value


def positive(value: object) -> int:
    """校验值为 64 位有符号范围内的正整数。

    Raises:
        ValidationError: 非整数或超出范围。
    """
    if type(value) is not int or not 1 <= value < 2**63:
        raise ValidationError(code='training.repository.invalid_identity')
    return value


def repository_name(value: object) -> str:
    """校验仓库名格式。

    Raises:
        ValidationError: 非字符串或不符合命名规则。
    """
    if type(value) is not str or _NAME.fullmatch(value) is None:
        raise ValidationError(code='training.repository.invalid_name')
    return value


def description(value: object) -> str:
    """校验描述文本长度与控制字符。

    Raises:
        ValidationError: 超过 500 字符或含非法控制字符。
    """
    if type(value) is not str or len(value) > 500 or any(ord(char) < 32 and char not in '\n\t' for char in value):
        raise ValidationError(code='training.repository.invalid_description')
    return value


def instant(value: object) -> datetime:
    """解析并校验带时区的时间值。

    Raises:
        ValidationError: 无法解析或结果不带时区偏移。
    """
    parsed = parse_datetime_value(value) if type(value) is str else value
    if type(parsed) is not datetime or parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValidationError(code='training.repository.invalid_state')
    return parsed


@dataclass(frozen=True)
class ManagedRepositoryCreate:
    """创建托管仓库的请求契约。

    Attributes:
        project_id: 目标项目 ID。
        user_id: 发起人用户 ID。
        name: 仓库名。
        description: 仓库描述。
        idempotency_key: 幂等键。
    """

    project_id: str
    user_id: int
    name: str
    description: str
    idempotency_key: str

    def __post_init__(self) -> None:
        """逐字段校验，任一字段非法即拒绝构造。"""
        canonical_id(self.project_id)
        positive(self.user_id)
        repository_name(self.name)
        description(self.description)
        if type(self.idempotency_key) is not str or _KEY.fullmatch(self.idempotency_key) is None:
            raise ValidationError(code='training.repository.invalid_idempotency_key')

    @classmethod
    def parse(cls, payload: object, *, project_id: str, user_id: int, idempotency_key: str) -> 'ManagedRepositoryCreate':
        """从请求体解析创建契约，拒绝未知字段。"""
        if type(payload) is not dict or set(payload) - {'name', 'description'} or 'name' not in payload:
            raise ValidationError(code='training.repository.invalid_fields')
        return cls(project_id, user_id, payload['name'], payload.get('description', ''), idempotency_key)


@dataclass(frozen=True)
class ManagedRepositoryTask:
    """托管仓库异步任务的派发契约。

    Attributes:
        operation_id: 仓库操作 ID。
        generation: 操作世代号，用于拒绝过期派发。
    """

    operation_id: str
    generation: int

    def __post_init__(self) -> None:
        """校验操作 ID 与世代号。"""
        canonical_id(self.operation_id)
        positive(self.generation)

    @classmethod
    def parse(cls, payload: object) -> 'ManagedRepositoryTask':
        """从任务载荷解析派发契约，字段必须精确匹配。"""
        if type(payload) is not dict or set(payload) != {'operation_id', 'generation'}:
            raise ValidationError(code='training.repository.invalid_fields')
        return cls(**payload)


@dataclass(frozen=True)
class ManagedRepositoryRemote:
    """托管仓库的远端信息契约。

    Attributes:
        project_id: 所属项目 ID。
        repository_id: 仓库 ID。
        url: 仓库克隆地址。
        default_branch: 默认分支，当前固定为 main。
        web_url: 底层代码托管服务的网页入口。平台不向用户暴露该服务，因此该值可缺省；
            即便上游传入也不会下发给前端，只为兼容旧版调用方而保留字段。
    """

    project_id: str
    repository_id: str
    url: str
    default_branch: str
    #: 底层代码托管服务的网页入口。平台不向用户暴露该服务，因此该值可缺省；
    #: 即便上游传入也不会下发给前端，只为兼容旧版调用方而保留字段。
    web_url: str = ''

    def __post_init__(self) -> None:
        """校验标识、克隆地址、网页入口与默认分支。"""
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
        """从上游载荷解析远端信息，拒绝缺失字段与未知字段。"""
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
        """序列化为可跨进程传递的远端信息字典。"""
        return {'project_id': self.project_id, 'repository_id': self.repository_id, 'url': self.url,
            'web_url': self.web_url, 'default_branch': self.default_branch}


@dataclass(frozen=True)
class ManagedRepositoryOperation:
    """托管仓库操作的完整领域视图。

    Attributes:
        id: 操作 ID。
        project_id: 所属项目 ID。
        repository_id: 关联仓库 ID。
        name: 仓库名。
        description: 仓库描述。
        requested_by_user_id: 发起人用户 ID。
        execution_user_id: 执行身份用户 ID。
        state: 操作状态，取值见 ``STATES``。
        attempts: 已尝试次数。
        error_code: 失败错误码。
        remote: 远端信息；尚未创建时为空。
        version: 乐观锁版本号。
        generation: 操作世代号。
        updated_at: 最近更新时间。
    """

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
        """从数据层记录构造操作视图，逐字段校验一致性。

        Raises:
            ValidationError: 记录类型不符、状态/版本/计数/错误码非法，
                或远端信息与记录标识不一致。
        """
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
        """输出面向前端的公开字段，已就绪的排队态对外呈现为 syncing。"""
        return {'id': self.id, 'project_id': self.project_id, 'repository_id': self.repository_id,
            'name': self.name, 'state': 'syncing' if self.state == 'queued' and self.remote is not None else self.state,
            'error_code': self.error_code, 'version': self.version, 'attempts': self.attempts,
            'updated_at': self.updated_at.isoformat()}
