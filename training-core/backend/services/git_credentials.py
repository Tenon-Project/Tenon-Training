"""平台自有 Git 访问凭据：HTTPS 访问令牌与 SSH 公钥。

平台不向用户暴露底层代码托管服务的界面，因此用户不能去那里手工建凭据。
本模块提供自助入口：用户在本项目内创建用完即弃的访问令牌，或登记自己的
SSH 公钥。明文令牌只在创建响应里返回一次，库里只保存哈希与可辨识前缀。
"""

from __future__ import annotations

from src.plugin_sdk.optional_member import has_optional_member, read_optional_member
import base64
import binascii
import hashlib
import re
import secrets
import struct
from datetime import datetime, timedelta, timezone

from src.plugin_sdk.data import (
    CreateRecord,
    DataFilter,
    DataQuery,
    RecordKey,
    UpdateRecord,
)

from ..dtos import ActorContext
from ..exceptions import Forbidden, NotFound, ValidationError
from . import code_delivery as delivery

_TOKEN_PREFIX = 'smpgit'
_TOKEN_RANDOM_BYTES = 32
_DEFAULT_TTL_DAYS = 90
_MAX_TTL_DAYS = 365
_MAX_TOKENS_PER_USER = 20
_MAX_SSH_KEYS_PER_USER = 20
_ALLOWED_SCOPES = frozenset({'read', 'write'})
_SSH_KEY_TYPES = frozenset({'ssh-ed25519', 'ssh-rsa', 'ecdsa-sha2-nistp256'})
_TOKEN_RE = re.compile(r'^smpgit_[A-Za-z0-9_-]{43}$')
_TOKEN_HASH_RE = re.compile(r'^[0-9a-f]{64}$')

_TOKEN_FIELDS = (
    'id', 'user_id', 'project_id', 'name', 'scope', 'token_prefix',
    'expires_at', 'revoked_at', 'last_used_at', 'created_at', 'version',
)
_KEY_FIELDS = (
    'id', 'user_id', 'title', 'public_key', 'fingerprint', 'last_used_at',
    'created_at', 'version', 'sync_state', 'native_key_id',
)


def _now() -> datetime:
    """返回当前 UTC 时间。"""
    return datetime.now(timezone.utc)


def _as_datetime(value: object) -> datetime | None:
    """把字段值解析为时间。

    声明式数据层在不同后端上可能返回时间对象或 ISO 字符串，比较前统一解析。

    Args:
        value: 时间对象、ISO 字符串或空值。

    Returns:
        时间对象；无法解析时返回 None。
    """
    if value in (None, ''):
        return None
    if isinstance(value, datetime):
        return value
    try:
        return datetime.fromisoformat(str(value).replace('Z', '+00:00'))
    except ValueError:
        return None


def _token_store():
    """返回访问令牌的声明式仓储。"""
    return delivery._repository().git_token_store()


def _key_store():
    """返回 SSH 公钥的声明式仓储。"""
    return delivery._repository().git_ssh_key_store()


def _record_fields(row) -> dict[str, object]:
    """读取记录字段。

    Args:
        row: 记录对象。

    Returns:
        字段字典。
    """
    return read_optional_member(row, lambda member: member.fields, {}) or {}


def _record_id(row) -> str:
    """读取记录主键。

    Args:
        row: 记录对象。

    Returns:
        主键字符串。
    """
    key = read_optional_member(row, lambda member: member.key, None)
    return str(read_optional_member(key, lambda member: member.id, '') or '')


def _require_actor(actor: ActorContext) -> int:
    """校验调用身份可用。

    Args:
        actor: 调用身份。

    Returns:
        用户 ID。

    Raises:
        Forbidden: 匿名或系统身份。
    """
    if not isinstance(actor, ActorContext) or actor.is_anonymous or actor.is_service_actor:
        raise Forbidden('需要登录用户')
    return actor.user_id


def _hash_token(token: str) -> str:
    """计算令牌哈希。

    Args:
        token: 明文令牌。

    Returns:
        十六进制 SHA-256。
    """
    return hashlib.sha256(token.encode('utf-8')).hexdigest()


def _iso(value: object) -> str | None:
    """把时间值序列化为 ISO 字符串。

    声明式数据层可能返回时间对象，也可能已序列化为字符串；两者都要正确透传，
    否则刚创建的对象在响应里会显示成 null。

    Args:
        value: 时间对象、ISO 字符串或空值。

    Returns:
        ISO 字符串；空值时返回 None。
    """
    if value in (None, ''):
        return None
    if has_optional_member(value, lambda member: member.isoformat):
        return value.isoformat()
    text = str(value).strip()
    return text or None


def _token_payload(
    fields: dict[str, object], *, record_id: str = '', include_token: str = '',
    created_fallback=None, expires_fallback=None,
) -> dict[str, object]:
    """把令牌行转换为响应字典。

    Args:
        fields: 令牌行字段。
        record_id: 记录主键；主键不随字段返回，需单独传入。
        include_token: 仅创建时返回的明文令牌。
        created_fallback: 创建时间兜底值。
        expires_fallback: 过期时间兜底值。

    Returns:
        响应字典。
    """
    payload = {
        'id': record_id,
        'name': str(fields.get('name') or ''),
        'scope': str(fields.get('scope') or 'read'),
        'token_prefix': str(fields.get('token_prefix') or ''),
        'expires_at': _iso(fields.get('expires_at') or expires_fallback),
        'revoked_at': _iso(fields.get('revoked_at')),
        'last_used_at': _iso(fields.get('last_used_at')),
        'created_at': _iso(fields.get('created_at') or created_fallback),
    }
    if include_token:
        payload['token'] = include_token
    return payload


def _key_payload(
    fields: dict[str, object], *, record_id: str = '', created_fallback=None,
) -> dict[str, object]:
    """把 SSH 公钥行转换为响应字典。

    Args:
        fields: 公钥行字段。
        record_id: 记录主键。
        created_fallback: 创建时间兜底值，用于 create 不回填该列的场景。

    Returns:
        响应字典。
    """
    created_at = fields.get('created_at') or created_fallback
    return {
        'id': record_id,
        'title': str(fields.get('title') or ''),
        'fingerprint': str(fields.get('fingerprint') or ''),
        'public_key': str(fields.get('public_key') or ''),
        'last_used_at': _iso(fields.get('last_used_at')),
        'created_at': _iso(created_at),
        'sync_state': str(fields.get('sync_state') or 'pending'),
    }


def probe_repository_access(actor: ActorContext, *, project_id: str, repository_id: str) -> dict[str, object]:
    """探测当前身份能否读取指定仓库的引用。

    令牌创建时只返回明文，无法预判它在远端是否真的可用（用户不存在、scope
    不匹配或仓库已归档）。这里用一次只读的分支查询做真实连通性检查，让用户
    建完令牌就能确认能不能 clone。

    Args:
        actor: 调用身份。
        project_id: 项目 ID。
        repository_id: 代码仓库 ID。

    Returns:
        含 ``ok`` 与 ``detail`` 的结果。
    """
    _require_actor(actor)
    delivery._require_member(actor, project_id)
    repository = delivery._repository().repository(repository_id)
    if repository is None or str(repository.project_id) != str(project_id):
        raise NotFound('代码仓库不存在')
    external_id = str(read_optional_member(repository, lambda member: member.external_id, '') or '')
    if not external_id:
        return {'ok': False, 'detail': '该仓库不是平台托管仓库，无法探测'}
    try:
        from .. import _get_plugin

        result = _get_plugin().host_call_scm_provider('repository.branches', {
            'code_repository_id': str(repository.id),
            'project_id': str(project_id),
            'actor': {'user_id': int(actor.user_id)},
        })
    except Exception as exc:  # noqa: BLE001 - 探测失败要如实返回而不是抛错
        return {'ok': False, 'detail': f'代码平台不可用: {type(exc).__name__}'}
    branches = ((result or {}) if isinstance(result, dict) else {}).get('branches')
    count = len(branches) if isinstance(branches, list) else 0
    if count == 0:
        return {'ok': False, 'detail': '仓库没有可用分支或当前身份无读取权限'}
    return {'ok': True, 'detail': f'可读取 {count} 个分支'}


def list_tokens(actor: ActorContext) -> dict[str, object]:
    """列出当前用户的有效访问令牌。

    Args:
        actor: 调用身份。

    Returns:
        令牌列表；不含明文。
    """
    user_id = _require_actor(actor)
    rows = _token_store().list(DataQuery(
        filters=(DataFilter('user_id', 'eq', user_id),),
        page_size=200,
        select=_TOKEN_FIELDS,
    )).records
    now = _now()
    active = []
    for row in rows:
        fields = _record_fields(row)
        if fields.get('revoked_at') is not None:
            continue
        expires_at = _as_datetime(fields.get('expires_at'))
        if expires_at is not None and expires_at <= now:
            continue
        active.append(_token_payload(fields, record_id=_record_id(row)))
    result = {'list': active}
    try:
        from .. import _get_plugin
        identity = _get_plugin().host_call_scm_provider(
            'training.credential.git_identity', {'actor': {'user_id': user_id}},
        )
    except Exception:
        identity = None
    if (type(identity) is dict and set(identity) == {'name', 'email'}
            and identity.get('name') == f'sm-u-{user_id}' and isinstance(identity.get('email'), str)
            and 0 < len(identity['email']) <= 254 and identity['email'].count('@') == 1
            and not any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in identity['email'])):
        result['git_identity'] = identity
    return result


def create_token(
    actor: ActorContext,
    *,
    project_id: str,
    name: str,
    scope: str = 'read',
    ttl_days: int = _DEFAULT_TTL_DAYS,
) -> dict[str, object]:
    """创建访问令牌并返回一次性明文。

    Args:
        actor: 调用身份。
        project_id: 令牌绑定的项目。
        name: 用户可读名称。
        scope: ``read`` 或 ``write``。
        ttl_days: 有效天数。

    Returns:
        含 ``token`` 明文的响应；明文不落库。

    Raises:
        ValidationError: 参数非法。
        Forbidden: 不是项目成员。
    """
    user_id = _require_actor(actor)
    label = str(name or '').strip()
    if not label or len(label) > 100:
        raise ValidationError('name 必填且不超过 100 字符')
    normalized_scope = str(scope or 'read').strip().lower()
    if normalized_scope not in _ALLOWED_SCOPES:
        raise ValidationError('scope 必须是 read 或 write')
    days = int(ttl_days)
    if days < 1 or days > _MAX_TTL_DAYS:
        raise ValidationError(f'ttl_days 必须在 1..{_MAX_TTL_DAYS}')
    delivery._project_or_404(str(project_id))
    delivery._require_member(actor, str(project_id))
    if normalized_scope == "write":
        from ..repositories.project_access import ProjectAccessRepository
        if not ProjectAccessRepository(delivery._data()).can_edit_code(str(project_id),user_id=user_id):
            raise Forbidden("没有项目代码写入权限")
    existing = _token_store().list(DataQuery(
        filters=(
            DataFilter('user_id', 'eq', user_id),
            DataFilter('revoked_at', 'is_null', True),
        ),
        page_size=_MAX_TOKENS_PER_USER + 1,
        select=('id',),
    )).records
    if len(existing) >= _MAX_TOKENS_PER_USER:
        raise ValidationError(f'访问令牌最多 {_MAX_TOKENS_PER_USER} 个，请先吊销不用的令牌')
    token = f'{_TOKEN_PREFIX}_{secrets.token_urlsafe(_TOKEN_RANDOM_BYTES)}'
    now = _now()
    created = _token_store().create(CreateRecord({
        'user_id': user_id,
        'project_id': str(project_id),
        'name': label,
        'scope': normalized_scope,
        'token_hash': _hash_token(token),
        'token_prefix': token[:12],
        'expires_at': now + timedelta(days=days),
        'revoked_at': None,
        'last_used_at': None,
    }), idempotency_key=f'git-access-token:{user_id}:{_hash_token(token)}',
        select=_TOKEN_FIELDS)
    # 数据层的 create 不回填 auto_now_add 列，也不保证返回刚写入的时间列；
    # 用本次请求计算出的值兜底，保证刚创建的对象字段完整可读。
    return _token_payload(
        _record_fields(created), record_id=_record_id(created), include_token=token,
        created_fallback=now, expires_fallback=now + timedelta(days=days),
    )


def revoke_token(actor: ActorContext, *, token_id: str) -> dict[str, object]:
    """吊销当前用户的访问令牌。

    Args:
        actor: 调用身份。
        token_id: 令牌记录 ID。

    Returns:
        吊销后的令牌摘要。

    Raises:
        NotFound: 令牌不存在或不属于当前用户。
    """
    user_id = _require_actor(actor)
    row = _token_store().get(key=RecordKey(str(token_id)), select=_TOKEN_FIELDS)
    if row is None:
        raise NotFound('访问令牌不存在')
    fields = _record_fields(row)
    if int(fields.get('user_id') or 0) != user_id:
        raise NotFound('访问令牌不存在')
    if fields.get('revoked_at') is None:
        updated = _token_store().update(
            RecordKey(str(token_id)),
            UpdateRecord({'revoked_at': _now()}),
            expected_version=read_optional_member(row, lambda member: member.version, None),
            select=_TOKEN_FIELDS,
        )
        fields = _record_fields(updated)
    return _token_payload(fields, record_id=str(token_id))


def verify_token(token: str) -> dict[str, object] | None:
    """按明文令牌解析出可用凭据。

    只接受未吊销且未过期的令牌；命中后异步更新 ``last_used_at`` 由调用方
    决定是否需要，因此这里不写库，保持只读语义。

    Args:
        token: 明文令牌。

    Returns:
        含 ``user_id`` / ``project_id`` / ``scope`` 的字典；无效时返回 None。
    """
    value = str(token or '').strip()
    if not _TOKEN_RE.fullmatch(value):
        return None
    digest = _hash_token(value)
    if not _TOKEN_HASH_RE.fullmatch(digest):
        return None
    rows = _token_store().list(DataQuery(
        filters=(DataFilter('token_hash', 'eq', digest),),
        page_size=1,
        select=_TOKEN_FIELDS,
    )).records
    if not rows:
        return None
    fields = _record_fields(rows[0])
    if fields.get('revoked_at') is not None:
        return None
    expires_at = _as_datetime(fields.get('expires_at'))
    if expires_at is None or expires_at.tzinfo is None or expires_at <= _now():
        return None
    return {
        'user_id': int(fields.get('user_id') or 0),
        'project_id': str(fields.get('project_id') or ''),
        'scope': str(fields.get('scope') or 'read'),
    }


def ssh_fingerprint(public_key: str) -> str:
    """计算 OpenSSH 公钥的 SHA256 指纹。

    Args:
        public_key: OpenSSH 格式公钥文本。

    Returns:
        ``SHA256:<base64>`` 形式的指纹。

    Raises:
        ValidationError: 公钥格式非法或类型不支持。
    """
    text = str(public_key or '').strip()
    fields = text.split()
    if len(fields) not in {2, 3}:
        raise ValidationError('public_key 必须是 OpenSSH 公钥文本')
    key_type = fields[0]
    if key_type not in _SSH_KEY_TYPES:
        raise ValidationError(f'不支持的密钥类型: {key_type}')
    try:
        decoded = base64.b64decode(fields[1], validate=True)
    except (ValueError, binascii.Error) as exc:
        raise ValidationError('public_key 不是合法的 base64 公钥') from exc
    try:
        algorithm_size = struct.unpack('>I', decoded[:4])[0]
        algorithm = decoded[4:4 + algorithm_size]
    except (IndexError, struct.error) as exc:
        raise ValidationError('public_key 结构非法') from exc
    if algorithm.decode('ascii', errors='replace') != key_type:
        raise ValidationError('public_key 类型与内容不一致')
    digest = hashlib.sha256(decoded).digest()
    return 'SHA256:' + base64.b64encode(digest).decode('ascii').rstrip('=')


def _native_key_call(actor,row,operation):
    """调用宿主 SCM 提供方同步用户在原生平台的 SSH 公钥。

    Args:
        actor: 调用身份。
        row: SSH 公钥记录。
        operation: ``ensure`` / ``revoke`` / ``status`` 之一。

    Returns:
        宿主返回的同步结果字典。
    """
    from .. import _get_plugin
    fields=_record_fields(row)
    payload={"actor":{"user_id":_require_actor(actor)},"key_id":_record_id(row),
             "fingerprint":str(fields.get("fingerprint") or "")}
    if operation=="ensure":payload["public_key"]=str(fields.get("public_key") or "")
    if operation=="revoke":payload["native_key_id"]=fields.get("native_key_id")
    return _get_plugin().host_call_scm_provider(f"training.credential.user_ssh.{operation}",payload)


def sync_ssh_key(actor: ActorContext,*,key_id: str):
    """把单条 SSH 公钥记录同步到原生平台并推进同步状态机。

    ``pending``/``conflict`` 先 CAS 抢占为 ``syncing`` 再发起 ensure，
    避免并发重复创建；``syncing`` 只查询 status。宿主结果未知时保持
    原状态不重试，防止在途操作被重复创建或误删。

    Args:
        actor: 调用身份。
        key_id: 公钥记录 ID。

    Returns:
        同步后的公钥摘要。

    Raises:
        NotFound: 公钥不存在或不属于当前用户。
    """
    user=_require_actor(actor)
    store=_key_store()
    row=store.get(key=RecordKey(str(key_id)),select=_KEY_FIELDS)
    if row is None or int(_record_fields(row).get("user_id") or 0)!=user:
        raise NotFound("SSH 公钥不存在")
    state=str(_record_fields(row).get("sync_state") or "pending")
    if state in {"active","external","revoking"}:
        return _key_payload(_record_fields(row),record_id=str(key_id))
    # 任何外部密钥创建之前先落一条持久声明；其它重试只允许读回，
    # 不允许并发执行原生创建。
    if state in {"pending", "conflict"}:
        try:
            row=store.update(RecordKey(str(key_id)),UpdateRecord({"sync_state":"syncing"}),
                expected_version=row.version,select=_KEY_FIELDS)
        except Exception:
            row=store.get(key=RecordKey(str(key_id)),select=_KEY_FIELDS)
            return _key_payload(_record_fields(row),record_id=str(key_id))
        operation="ensure"
    elif state=="syncing":
        operation="status"
    else:
        return _key_payload(_record_fields(row),record_id=str(key_id))
    try:
        result=_native_key_call(actor,row,operation)
    except Exception:
        # 远端结果未知时保持原状态，不重试创建，也不删除可能仍在
        # 途的原生密钥。
        return _key_payload(_record_fields(row),record_id=str(key_id))
    if result == {"conflict": True}:
        updated = store.update(RecordKey(str(key_id)), UpdateRecord({"sync_state": "conflict"}), expected_version=row.version, select=_KEY_FIELDS)
        return _key_payload(_record_fields(updated), record_id=str(key_id))
    if (type(result) is not dict or type(result.get("native_key_id")) is not int
            or result["native_key_id"]<=0 or type(result.get("managed")) is not bool):
        return _key_payload(_record_fields(row),record_id=str(key_id))
    updated=store.update(RecordKey(str(key_id)),UpdateRecord({"sync_state":"active" if result["managed"] else "external",
            "native_key_id":result["native_key_id"]}),expected_version=row.version,select=_KEY_FIELDS)
    return _key_payload(_record_fields(updated),record_id=str(key_id))


def list_ssh_keys(actor: ActorContext) -> dict[str, object]:
    """列出当前用户的 SSH 公钥。

    Args:
        actor: 调用身份。

    Returns:
        公钥列表。
    """
    user_id = _require_actor(actor)
    rows = _key_store().list(DataQuery(
        filters=(DataFilter('user_id', 'eq', user_id),),
        page_size=200,
        select=_KEY_FIELDS,
    )).records
    return {'list': [_key_payload(_record_fields(row), record_id=_record_id(row)) for row in rows]}


def add_ssh_key(
    actor: ActorContext,
    *,
    title: str,
    public_key: str,
) -> dict[str, object]:
    """登记 SSH 公钥。

    Args:
        actor: 调用身份。
        title: 用户可读名称。
        public_key: OpenSSH 公钥文本。

    Returns:
        登记后的公钥摘要。

    Raises:
        ValidationError: 参数非法或公钥重复。
    """
    user_id = _require_actor(actor)
    label = str(title or '').strip()
    if not label or len(label) > 100:
        raise ValidationError('title 必填且不超过 100 字符')
    text = str(public_key or '').strip()
    fingerprint = ssh_fingerprint(text)
    existing = _key_store().list(DataQuery(
        filters=(DataFilter('user_id', 'eq', user_id),),
        page_size=_MAX_SSH_KEYS_PER_USER + 1,
        select=('id', 'fingerprint'),
    )).records
    if any(str(_record_fields(row).get('fingerprint') or '') == fingerprint for row in existing):
        raise ValidationError('该公钥已登记')
    if len(existing) >= _MAX_SSH_KEYS_PER_USER:
        raise ValidationError(f'SSH 公钥最多 {_MAX_SSH_KEYS_PER_USER} 个，请先删除不用的公钥')
    created = _key_store().create(CreateRecord({
        'user_id': user_id,
        'title': label,
        'public_key': text,
        'fingerprint': fingerprint,
        'last_used_at': None,
        'sync_state':'pending',
        'native_key_id':None,
    }), idempotency_key=f'git-ssh-key:{user_id}:{fingerprint}', select=_KEY_FIELDS)
    return sync_ssh_key(actor,key_id=_record_id(created))


def delete_ssh_key(actor: ActorContext, *, key_id: str) -> dict[str, object]:
    """删除当前用户的 SSH 公钥。

    Args:
        actor: 调用身份。
        key_id: 公钥记录 ID。

    Returns:
        被删除公钥的摘要。

    Raises:
        NotFound: 公钥不存在或不属于当前用户。
    """
    user_id = _require_actor(actor)
    row = _key_store().get(key=RecordKey(str(key_id)), select=_KEY_FIELDS)
    if row is None:
        raise NotFound('SSH 公钥不存在')
    fields = _record_fields(row)
    if int(fields.get('user_id') or 0) != user_id:
        raise NotFound('SSH 公钥不存在')
    state=str(fields.get("sync_state") or "pending")
    if state=="syncing":
        raise Forbidden("SSH 公钥同步尚未确认，请先重试同步检查")
    if state=="external":
        raise Forbidden("该公钥由代码平台其他入口管理，不能从这里撤销原有公钥")
    store=_key_store()
    if state!="revoking":
        row=store.update(RecordKey(str(key_id)),UpdateRecord({"sync_state":"revoking"}),
                         expected_version=row.version,select=_KEY_FIELDS)
    try:
        result=_native_key_call(actor,row,"revoke")
    except Exception:
        return _key_payload(_record_fields(row),record_id=str(key_id))
    if result=={"revoked":False,"external":True}:
        row=store.update(RecordKey(str(key_id)),UpdateRecord({"sync_state":"external"}),
                         expected_version=row.version,select=_KEY_FIELDS)
        return _key_payload(_record_fields(row),record_id=str(key_id))
    if result!={"revoked":True}:
        return _key_payload(_record_fields(row),record_id=str(key_id))
    store.delete(RecordKey(str(key_id)),expected_version=row.version)
    return {**_key_payload(_record_fields(row),record_id=str(key_id)),"sync_state":"revoked"}


__all__ = (
    'add_ssh_key',
    'create_token',
    'delete_ssh_key',
    'list_ssh_keys',
    'list_tokens',
    'revoke_token',
    'ssh_fingerprint',
    'verify_token',
)
