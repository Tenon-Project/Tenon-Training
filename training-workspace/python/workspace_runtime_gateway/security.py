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
    """Raised when a Gateway ticket is malformed, untrusted, or no longer valid."""


TOKEN_AUDIENCE = "resource-gateway"
MAX_TOKEN_BYTES = 16384
MAX_PAYLOAD_BYTES = 4096

_KEY_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
_NONCE = re.compile(r"^[A-Za-z0-9_-]{24,128}$")
_ALLOWED_SCOPES = frozenset({"ide.connect"})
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
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def _b64decode(value: str, *, label: str, maximum: int) -> bytes:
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
    def reject_duplicates(pairs: list[tuple[str, object]]) -> dict[str, object]:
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
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise TicketValidationError(f"ticket {field} is invalid")
    return value


def _text(value: object, *, field: str, maximum: int = 255) -> str:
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
    schema_version: int
    aud: str
    iat: int
    nbf: int
    exp: int
    ticket_id: str
    nonce: str
    resource_id: str
    user_id: int
    lease_id: str
    fencing_epoch: int
    placement_version: int
    route_version: int
    scopes: tuple[str, ...]
    route_namespace: str | None = None

    @property
    def workspace_id(self) -> str:
        return self.resource_id

    def to_dict(self) -> dict[str, object]:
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
    if not isinstance(key_id, str) or not _KEY_ID.fullmatch(key_id):
        raise TicketValidationError("ticket key id is invalid")
    if not isinstance(encoded_payload, str):
        raise TicketValidationError("ticket payload encoding is invalid")
    return DOMAIN_SEPARATOR + f"{TOKEN_VERSION}.{key_id}.{encoded_payload}".encode("ascii")


def encode_ticket_claims(claims: Mapping[str, object], *, max_ttl_seconds: int = 60) -> str:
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
    ticket_signing_input(key_id, encoded_payload)
    if not isinstance(signature, bytes) or len(signature) != 4627:
        raise TicketValidationError("ticket signature has an invalid length")
    return f"{TOKEN_VERSION}.{key_id}.{encoded_payload}.{_b64encode(signature)}"


class GatewayTicketVerifier:
    def __init__(
        self,
        *,
        public_keys: Mapping[str, MLDSA87PublicKey],
        audience: str = TOKEN_AUDIENCE,
        max_ttl_seconds: int = 60,
    ) -> None:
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
