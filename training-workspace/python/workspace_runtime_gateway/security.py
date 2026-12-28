"""Gateway 一次性运行时票据的解析与 ML-DSA-87 验签。

票据是带域分隔符签名的紧凑结构，验签成功后才解析声明并逐字段强校验：字段白名单、
时间窗与 TTL 上限、nonce 词形、scope 白名单、UUID 规范写法与 route_namespace 约束，
任何一项不合规都直接拒绝，避免把未受信任的请求带入代理数据面。
"""
from __future__ import annotations

import base64
import json
import re
import time
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.mldsa import MLDSA87PublicKey

from src.apps.core.runtime_control.gateway_tickets import (
    RUNTIME_TICKET_DOMAIN_SEPARATOR as DOMAIN_SEPARATOR,
    RUNTIME_TICKET_VERSION as TOKEN_VERSION,
)


class TicketValidationError(ValueError):
    """票据格式不合规、密钥不受信任或已失效。"""


# 票据的目标受众与解析体积上限，防止超大令牌占用请求路径资源。
TOKEN_AUDIENCE = "resource-gateway"
MAX_TOKEN_BYTES = 16384
MAX_PAYLOAD_BYTES = 4096

# 密钥 ID、nonce 与路由命名空间的词形约束。
_KEY_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
_NONCE = re.compile(r"^[A-Za-z0-9_-]{24,128}$")
_ALLOWED_SCOPES = frozenset({"ide.connect"})
# 票据声明的字段白名单；未知字段一律拒绝，route_namespace 是唯一可选字段。
_CLAIM_FIELDS = frozenset(
    {
        "schema_version",
        "aud",
        "iat",
        "nbf",
        "exp",
        "ticket_id",
        "nonce",
        "resource_id",
        "user_id",
        "lease_id",
        "fencing_epoch",
        "placement_version",
        "route_version",
        "scopes",
        "route_namespace",
    }
)
_OPTIONAL_CLAIM_FIELDS = frozenset({"route_namespace"})
_ROUTE_NAMESPACE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")


def _b64encode(value: bytes) -> str:
    """按 base64url 编码并去掉尾部填充。

    Args:
        value: 待编码字节。

    Returns:
        无填充的 base64url 字符串。
    """
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def _b64decode(value: str, *, label: str, maximum: int) -> bytes:
    """严格解码 base64url：词形、体积与规范写法三重校验。

    Args:
        value: 待解码的 base64url 字符串。
        label: 用于错误消息的字段名。
        maximum: 解码后的字节上限。

    Returns:
        解码后的字节。

    Raises:
        TicketValidationError: 词形非法、解码失败、超出上限或非规范编码。
    """
    if not value or not re.fullmatch(r"[A-Za-z0-9_-]+", value):
        raise TicketValidationError(f"ticket {label} is not base64url")
    try:
        decoded = base64.b64decode(
            value + "=" * (-len(value) % 4), altchars=b"-_", validate=True
        )
    except (ValueError, base64.binascii.Error) as exc:
        raise TicketValidationError(f"ticket {label} is not base64url") from exc
    if len(decoded) > maximum:
        raise TicketValidationError(f"ticket {label} is too large")
    if _b64encode(decoded) != value:
        raise TicketValidationError(f"ticket {label} is not canonical base64url")
    return decoded


def _canonical_json(payload: Mapping[str, object]) -> bytes:
    """把声明序列化为规范化 JSON：键排序、紧凑分隔符、禁止 NaN。

    Args:
        payload: 票据声明映射。

    Returns:
        ASCII 编码的规范化 JSON 字节。

    Raises:
        TicketValidationError: 声明不可序列化，或规范化后超过上限。
    """
    try:
        encoded = json.dumps(
            payload,
            ensure_ascii=True,
            allow_nan=False,
            separators=(",", ":"),
            sort_keys=True,
        ).encode("ascii")
    except (TypeError, ValueError, UnicodeEncodeError) as exc:
        raise TicketValidationError("ticket claims are not canonical JSON") from exc
    if len(encoded) > MAX_PAYLOAD_BYTES:
        raise TicketValidationError("ticket payload is too large")
    return encoded


def _decode_json(raw: bytes) -> dict[str, object]:
    """解析票据声明 JSON，拒绝重复字段并要求与规范化结果逐字一致。

    Args:
        raw: 原始 JSON 字节。

    Returns:
        解析出的声明字典。

    Raises:
        TicketValidationError: JSON 非法、含重复字段、顶层不是对象，或不是规范 JSON。
    """

    def reject_duplicates(pairs: list[tuple[str, object]]) -> dict[str, object]:
        """拒绝含重复键的对象构造结果。

        Args:
            pairs: json 解析器传入的键值对列表。

        Returns:
            无重复键的字典。

        Raises:
            TicketValidationError: 出现重复键。
        """
        result: dict[str, object] = {}
        for key, value in pairs:
            if key in result:
                raise TicketValidationError(f"ticket duplicate field: {key}")
            result[key] = value
        return result

    try:
        payload = json.loads(raw, object_pairs_hook=reject_duplicates)
    except TicketValidationError:
        raise
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise TicketValidationError("ticket payload is not valid JSON") from exc
    if not isinstance(payload, dict):
        raise TicketValidationError("ticket payload must be an object")
    if _canonical_json(payload) != raw:
        raise TicketValidationError("ticket payload is not canonical JSON")
    return payload


def _integer(value: object, *, field: str, minimum: int = 0) -> int:
    """校验声明中的整数字段，显式排除 bool 并要求不低于下界。

    Args:
        value: 待校验取值。
        field: 用于错误消息的字段名。
        minimum: 允许的最小值。

    Returns:
        原样返回的整数。

    Raises:
        TicketValidationError: 取值是 bool、类型不符或低于下界。
    """
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise TicketValidationError(f"ticket {field} is invalid")
    return value


def _text(value: object, *, field: str, maximum: int = 255) -> str:
    """校验声明中的文本字段：非空、无首尾空白、长度受限且不含控制字符。

    Args:
        value: 待校验取值。
        field: 用于错误消息的字段名。
        maximum: 允许的最大长度。

    Returns:
        原样返回的文本。

    Raises:
        TicketValidationError: 取值不满足任一约束。
    """
    if (
        not isinstance(value, str)
        or not value
        or value != value.strip()
        or len(value) > maximum
        or any(ord(character) < 32 or ord(character) == 127 for character in value)
    ):
        raise TicketValidationError(f"ticket {field} is invalid")
    return value


def _uuid(value: object, *, field: str) -> str:
    """校验声明中的 UUID 字段是规范的小写规范写法。

    Args:
        value: 待校验取值。
        field: 用于错误消息的字段名。

    Returns:
        规范写法的小写 UUID 字符串。

    Raises:
        TicketValidationError: 取值不是文本、无法解析或书写不规范。
    """
    text = _text(value, field=field, maximum=36)
    try:
        parsed = uuid.UUID(text)
    except (ValueError, AttributeError) as exc:
        raise TicketValidationError(f"ticket {field} must be a UUID") from exc
    if str(parsed) != text.lower():
        raise TicketValidationError(f"ticket {field} must use canonical UUID form")
    return str(parsed)


@dataclass(frozen=True)
class GatewayTicketClaims:
    """验签通过后的票据声明，含身份、租约、乐观并发四元组与授权范围。"""

    # 声明结构版本，当前仅支持 1。
    schema_version: int
    # 目标受众，必须与 Gateway 配置一致。
    aud: str
    # 签发时间、生效时间与过期时间的 Unix 秒。
    iat: int
    nbf: int
    exp: int
    # 票据标识与防重放 nonce。
    ticket_id: str
    nonce: str
    # 目标工作区（资源 ID）与最终用户 ID。
    resource_id: str
    user_id: int
    # 租约标识与 fencing epoch，配合 placement_version、spec 版本构成并发控制依据。
    lease_id: str
    fencing_epoch: int
    placement_version: int
    # 路由版本与授权 scope；route_namespace 绑定项目路由命名空间，可为空。
    route_version: int
    scopes: tuple[str, ...]
    route_namespace: str | None = None

    @property
    def workspace_id(self) -> str:
        """票据目标工作区 ID，等价于 resource_id。"""
        return self.resource_id

    def to_dict(self) -> dict[str, object]:
        """把声明转回可序列化的字典，仅在 route_namespace 非空时带上该字段。

        Returns:
            用于重新规范化编码的声明字典。
        """
        result = {
            "schema_version": self.schema_version,
            "aud": self.aud,
            "iat": self.iat,
            "nbf": self.nbf,
            "exp": self.exp,
            "ticket_id": self.ticket_id,
            "nonce": self.nonce,
            "resource_id": self.resource_id,
            "user_id": self.user_id,
            "lease_id": self.lease_id,
            "fencing_epoch": self.fencing_epoch,
            "placement_version": self.placement_version,
            "route_version": self.route_version,
            "scopes": list(self.scopes),
        }
        if self.route_namespace is not None:
            result["route_namespace"] = self.route_namespace
        return result


def parse_ticket_claims(
    value: object,
    *,
    audience: str,
    max_ttl_seconds: int,
    now: int | None,
) -> GatewayTicketClaims:
    """逐字段校验票据声明，返回不可变的声明对象。

    校验内容包括字段白名单与必填项、结构版本、受众一致性、时间窗与 TTL 上限、
    nonce 词形、scope 白名单与去重，以及 route_namespace 的词形。

    Args:
        value: 待校验的声明映射。
        audience: 期望的目标受众。
        max_ttl_seconds: 允许的声明 TTL 上限。
        now: 用于判定生效与过期的当前 Unix 秒；为 None 时跳过时效判定。

    Returns:
        校验通过的声明对象。

    Raises:
        TicketValidationError: 声明不是对象、字段越界、时效不符或取值不合规。
    """
    if not isinstance(value, Mapping):
        raise TicketValidationError("ticket claims must be an object")
    payload = dict(value)
    unknown = sorted(set(payload) - _CLAIM_FIELDS)
    if unknown:
        raise TicketValidationError(f"ticket unknown field: {unknown[0]}")
    missing = sorted((_CLAIM_FIELDS - _OPTIONAL_CLAIM_FIELDS) - set(payload))
    if missing:
        raise TicketValidationError(f"ticket missing field: {missing[0]}")

    schema_version = _integer(payload["schema_version"], field="schema_version")
    if schema_version != 1:
        raise TicketValidationError("ticket schema_version is unsupported")
    claim_audience = _text(payload["aud"], field="aud", maximum=64)
    if claim_audience != audience:
        raise TicketValidationError("ticket audience does not match")
    iat = _integer(payload["iat"], field="iat")
    nbf = _integer(payload["nbf"], field="nbf")
    exp = _integer(payload["exp"], field="exp")
    if exp <= iat or exp <= nbf:
        raise TicketValidationError("ticket expiry is invalid")
    if exp - iat > max_ttl_seconds:
        raise TicketValidationError("ticket TTL exceeds the configured maximum")
    if nbf < iat - 5 or nbf > iat + 5:
        raise TicketValidationError("ticket nbf is outside the issuance window")
    if now is not None:
        if now < nbf:
            raise TicketValidationError("ticket is not active yet")
        if now >= exp:
            raise TicketValidationError("ticket has expired")

    nonce = _text(payload["nonce"], field="nonce", maximum=128)
    if not _NONCE.fullmatch(nonce):
        raise TicketValidationError("ticket nonce is invalid")
    scopes_value = payload["scopes"]
    if not isinstance(scopes_value, Sequence) or isinstance(
        scopes_value, (str, bytes, bytearray)
    ):
        raise TicketValidationError("ticket scopes must be an array")
    scopes = tuple(_text(item, field="scope", maximum=64) for item in scopes_value)
    if not scopes or len(scopes) != len(set(scopes)) or any(
        scope not in _ALLOWED_SCOPES for scope in scopes
    ):
        raise TicketValidationError("ticket scope is not allowed")
    route_namespace = payload.get("route_namespace")
    if route_namespace is not None and (
        not isinstance(route_namespace, str)
        or not _ROUTE_NAMESPACE.fullmatch(route_namespace)
    ):
        raise TicketValidationError("ticket route_namespace is invalid")

    return GatewayTicketClaims(
        schema_version=schema_version,
        aud=claim_audience,
        iat=iat,
        nbf=nbf,
        exp=exp,
        ticket_id=_uuid(payload["ticket_id"], field="ticket_id"),
        nonce=nonce,
        resource_id=_uuid(payload["resource_id"], field="resource_id"),
        user_id=_integer(payload["user_id"], field="user_id", minimum=1),
        lease_id=_uuid(payload["lease_id"], field="lease_id"),
        fencing_epoch=_integer(payload["fencing_epoch"], field="fencing_epoch", minimum=1),
        placement_version=_integer(
            payload["placement_version"], field="placement_version", minimum=1
        ),
        route_version=_integer(payload["route_version"], field="route_version", minimum=1),
        scopes=scopes,
        route_namespace=route_namespace,
    )


def ticket_signing_input(key_id: str, encoded_payload: str) -> bytes:
    """构造票据的签名输入：域分隔符加「版本.密钥 ID.载荷」，防跨域重放。

    Args:
        key_id: 签名密钥 ID。
        encoded_payload: base64url 编码的声明载荷。

    Returns:
        待签名的字节串。

    Raises:
        TicketValidationError: 密钥 ID 词形非法或载荷编码不是字符串。
    """
    if not isinstance(key_id, str) or not _KEY_ID.fullmatch(key_id):
        raise TicketValidationError("ticket key id is invalid")
    if not isinstance(encoded_payload, str):
        raise TicketValidationError("ticket payload encoding is invalid")
    return DOMAIN_SEPARATOR + f"{TOKEN_VERSION}.{key_id}.{encoded_payload}".encode("ascii")


def encode_ticket_claims(claims: Mapping[str, object], *, max_ttl_seconds: int = 60) -> str:
    """校验声明后编码为 base64url 的规范化载荷，供签发方组装票据。

    Args:
        claims: 待编码的声明映射。
        max_ttl_seconds: 允许的声明 TTL 上限。

    Returns:
        base64url 编码的声明载荷。

    Raises:
        TicketValidationError: 受众缺失或声明校验不通过。
    """
    audience = claims.get("aud")
    if not isinstance(audience, str):
        raise TicketValidationError("ticket audience is invalid")
    parsed = parse_ticket_claims(
        claims,
        audience=audience,
        max_ttl_seconds=max_ttl_seconds,
        now=None,
    )
    return _b64encode(_canonical_json(parsed.to_dict()))


def assemble_signed_ticket(key_id: str, encoded_payload: str, signature: bytes) -> str:
    """把密钥 ID、载荷与 ML-DSA-87 签名组装成完整票据字符串。

    Args:
        key_id: 签名密钥 ID。
        encoded_payload: base64url 编码的声明载荷。
        signature: 4627 字节的 ML-DSA-87 签名。

    Returns:
        「版本.密钥 ID.载荷.签名」形式的票据字符串。

    Raises:
        TicketValidationError: 密钥 ID 或载荷非法，或签名长度不符。
    """
    ticket_signing_input(key_id, encoded_payload)
    if not isinstance(signature, bytes) or len(signature) != 4627:
        raise TicketValidationError("ticket signature has an invalid length")
    return f"{TOKEN_VERSION}.{key_id}.{encoded_payload}.{_b64encode(signature)}"


class GatewayTicketVerifier:
    """按密钥环验签并校验时效的 Gateway 票据校验器。"""

    def __init__(
        self,
        *,
        public_keys: Mapping[str, MLDSA87PublicKey],
        audience: str = TOKEN_AUDIENCE,
        max_ttl_seconds: int = 60,
    ) -> None:
        """复制并冻结公钥环，校验受众与 TTL 上限。

        Args:
            public_keys: 密钥 ID 到 ML-DSA-87 公钥的映射，至少一个条目。
            audience: 期望的目标受众。
            max_ttl_seconds: 允许的声明 TTL 上限，取值 1 到 300 秒。

        Raises:
            TicketValidationError: 密钥环为空、密钥 ID 词形非法或 TTL 上限越界。
            TypeError: 密钥环含非 ML-DSA-87 的公钥。
        """
        if not public_keys:
            raise TicketValidationError("at least one ticket public key is required")
        copied: dict[str, MLDSA87PublicKey] = {}
        for key_id, public_key in public_keys.items():
            if not isinstance(key_id, str) or not _KEY_ID.fullmatch(key_id):
                raise TicketValidationError("ticket key id is invalid")
            if not isinstance(public_key, MLDSA87PublicKey):
                raise TypeError("ticket key ring may contain ML-DSA-87 public keys only")
            copied[key_id] = public_key
        if not isinstance(max_ttl_seconds, int) or isinstance(max_ttl_seconds, bool):
            raise TicketValidationError("max_ttl_seconds is invalid")
        if not 1 <= max_ttl_seconds <= 300:
            raise TicketValidationError("max_ttl_seconds is outside the allowed range")
        self._public_keys = MappingProxyType(copied)
        self._audience = _text(audience, field="audience", maximum=64)
        self._max_ttl_seconds = max_ttl_seconds

    def verify(self, token: str, *, now: int | None = None) -> GatewayTicketClaims:
        """验签并校验时效，返回可信的票据声明。

        先做体积与结构检查，再按密钥 ID 取公钥验签，最后才解析声明并校验字段与时效，
        确保未受信任的字节不会进入声明解析路径。

        Args:
            token: 完整票据字符串。
            now: 用于时效判定的当前 Unix 秒；缺省取 time.time()。

        Returns:
            验签与时效校验均通过的声明对象。

        Raises:
            TicketValidationError: 令牌超限、版本或结构不符、密钥未知、签名长度或
                验签失败、载荷非法，或声明时效与字段不合规。
        """
        if not isinstance(token, str) or len(token.encode("utf-8")) > MAX_TOKEN_BYTES:
            raise TicketValidationError("ticket is malformed")
        parts = token.split(".")
        if len(parts) != 4 or parts[0] != TOKEN_VERSION:
            raise TicketValidationError("ticket version or structure is invalid")
        _, key_id, encoded_payload, encoded_signature = parts
        if not _KEY_ID.fullmatch(key_id):
            raise TicketValidationError("ticket key id is invalid")
        public_key = self._public_keys.get(key_id)
        if public_key is None:
            raise TicketValidationError("ticket uses an unknown key")
        raw_payload = _b64decode(
            encoded_payload, label="payload", maximum=MAX_PAYLOAD_BYTES
        )
        signature = _b64decode(encoded_signature, label="signature", maximum=4627)
        if len(signature) != 4627:
            raise TicketValidationError("ticket signature has an invalid length")
        try:
            public_key.verify(signature, ticket_signing_input(key_id, encoded_payload))
        except InvalidSignature as exc:
            raise TicketValidationError("ticket signature verification failed") from exc
        payload = _decode_json(raw_payload)
        current_time = int(time.time()) if now is None else _integer(now, field="now")
        return parse_ticket_claims(
            payload,
            audience=self._audience,
            max_ttl_seconds=self._max_ttl_seconds,
            now=current_time,
        )
