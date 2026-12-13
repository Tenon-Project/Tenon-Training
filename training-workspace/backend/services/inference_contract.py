"""Workspace BYOK provider and extension-artifact input contracts.

The control plane stores only these validated descriptors.  Credentials are
separate SecretRefs and are intentionally absent from this module.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from types import MappingProxyType
from typing import Mapping
from urllib.parse import urlsplit


# 显示名称：放开 slug 限制（2026-12-13 用户裁决），仅保留最小边界——
# 去除首尾空白后非空、无控制字符、长度有界，允许空格与中文；
# 出站策略名（egress_policy）是网络策略标识符，仍保持 slug 格式。
_DISPLAY_NAME = re.compile(r"[^\x00-\x1f\x7f]{1,63}")
_EGRESS_NAME = re.compile(r"^[a-z][a-z0-9-]{1,62}$")
_MODEL = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")
_EXTENSION = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}\.[a-z0-9][a-z0-9-]{0,63}$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_PROTOCOLS = frozenset({"openai_chat", "openai_responses", "anthropic_messages"})
_CAPABILITIES = frozenset({"chat", "tools", "vision", "reasoning"})
_MAX_BYTES = 32 * 1024 * 1024


def _positive(value: object, field: str, maximum: int) -> int:
    if type(value) is not int or not 1 <= value <= maximum:
        raise ValueError(f"{field} is invalid")
    return value


def _display_name(value: object, field: str) -> str:
    """校验提供方显示名称。

    2026-12-13 用户裁决放开 slug 限制：允许空格与中文，仅保留最小边界——
    去除首尾空白后非空、无控制字符、长度有界。
    """
    if type(value) is not str:
        raise ValueError(f"{field} is invalid")
    name = value.strip()
    if _DISPLAY_NAME.fullmatch(name) is None:
        raise ValueError(f"{field} is invalid")
    return name


def _egress_name(value: object, field: str) -> str:
    if type(value) is not str or _EGRESS_NAME.fullmatch(value) is None:
        raise ValueError(f"{field} is invalid")
    return value


def _provider_url(value: object) -> str:
    """校验 provider 接入地址。

    仅要求 http/https 根地址（无凭据、无 query/fragment、长度有界）；
    http 与 IP/localhost 均允许（2026-12-13 用户裁决移除 https 强制与
    IP 归属限制），出口安全由绑定的出站策略（egress_policy）统一管控。
    """
    if type(value) is not str or len(value) > 500:
        raise ValueError("base_url is invalid")
    parts = urlsplit(value)
    if parts.scheme not in {"http", "https"} or not parts.hostname or parts.username or parts.password:
        raise ValueError("base_url must be an http(s) origin")
    if parts.query or parts.fragment:
        raise ValueError("base_url must not contain query or fragment")
    return value.rstrip("/")


@dataclass(frozen=True, slots=True)
class InferenceProviderSpec:
    name: str
    protocol: str
    base_url: str
    egress_policy: str
    timeout_seconds: int
    max_concurrency: int
    max_request_bytes: int
    max_response_bytes: int
    max_stream_seconds: int
    models: tuple[str, ...]
    pricing: Mapping[str, Mapping[str, int]]


def parse_inference_provider(value: object) -> InferenceProviderSpec:
    required = {
        "name", "protocol", "base_url", "egress_policy", "timeout_seconds",
        "max_concurrency", "max_request_bytes", "max_response_bytes", "max_stream_seconds", "models",
    }
    if not isinstance(value, Mapping) or not required.issubset(value) or set(value) - (required | {"pricing"}):
        raise ValueError("inference provider fields are invalid")
    protocol = value["protocol"]
    if protocol not in _PROTOCOLS:
        raise ValueError("provider protocol is invalid")
    models = value["models"]
    if (
        not isinstance(models, list)
        or not 1 <= len(models) <= 128
        or any(type(item) is not str or _MODEL.fullmatch(item) is None for item in models)
        or len(set(models)) != len(models)
    ):
        raise ValueError("provider models are invalid")
    pricing_value = value.get("pricing", {})
    if not isinstance(pricing_value, Mapping) or len(pricing_value) > 128:
        raise ValueError("provider pricing is invalid")
    pricing: dict[str, Mapping[str, int]] = {}
    for model, prices in pricing_value.items():
        if type(model) is not str or model not in models or not isinstance(prices, Mapping):
            raise ValueError("provider pricing is invalid")
        if set(prices) != {"input_microunits_per_million", "output_microunits_per_million"}:
            raise ValueError("provider pricing is invalid")
        input_price = prices["input_microunits_per_million"]
        output_price = prices["output_microunits_per_million"]
        if any(type(item) is not int or item < 0 or item > 10**15 for item in (input_price, output_price)):
            raise ValueError("provider pricing is invalid")
        pricing[model] = {
            "input_microunits_per_million": input_price,
            "output_microunits_per_million": output_price,
        }
    return InferenceProviderSpec(
        name=_display_name(value["name"], "provider name"), protocol=protocol,
        base_url=_provider_url(value["base_url"]),
        egress_policy=_egress_name(value["egress_policy"], "egress policy"),
        timeout_seconds=_positive(value["timeout_seconds"], "timeout", 300),
        max_concurrency=_positive(value["max_concurrency"], "max concurrency", 10_000),
        max_request_bytes=_positive(value["max_request_bytes"], "max request bytes", _MAX_BYTES),
        max_response_bytes=_positive(value["max_response_bytes"], "max response bytes", _MAX_BYTES),
        max_stream_seconds=_positive(value["max_stream_seconds"], "max stream seconds", 3600),
        models=tuple(models), pricing=pricing,
    )


@dataclass(frozen=True, slots=True)
class ExtensionArtifactSpec:
    extension_id: str
    version: str
    sha256: str
    artifact_ref: str
    signature_ref: str
    capabilities: frozenset[str]


def parse_extension_artifact(value: object) -> ExtensionArtifactSpec:
    expected = {"extension_id", "version", "sha256", "artifact_ref", "signature_ref", "capabilities"}
    if not isinstance(value, Mapping) or set(value) != expected:
        raise ValueError("extension artifact fields are invalid")
    extension_id, version, sha256, artifact_ref, signature_ref, capabilities = (
        value["extension_id"], value["version"], value["sha256"], value["artifact_ref"], value["signature_ref"], value["capabilities"]
    )
    if type(extension_id) is not str or _EXTENSION.fullmatch(extension_id) is None:
        raise ValueError("extension_id is invalid")
    if type(version) is not str or not re.fullmatch(r"\d+\.\d+\.\d+", version):
        raise ValueError("extension version is invalid")
    if type(sha256) is not str or _SHA256.fullmatch(sha256) is None:
        raise ValueError("extension sha256 is invalid")
    if type(artifact_ref) is not str or not artifact_ref.startswith("minio-object://training-workspace/"):
        raise ValueError("extension artifact_ref is invalid")
    if type(signature_ref) is not str or not signature_ref.startswith("minio-object://training-workspace/"):
        raise ValueError("extension signature_ref is invalid")
    if not isinstance(capabilities, list) or not capabilities or set(capabilities) - _CAPABILITIES:
        raise ValueError("extension capabilities are invalid")
    if any(type(item) is not str for item in capabilities):
        raise ValueError("extension capabilities are invalid")
    return ExtensionArtifactSpec(extension_id, version, sha256, artifact_ref, signature_ref, frozenset(capabilities))


__all__ = ["ExtensionArtifactSpec", "InferenceProviderSpec", "parse_extension_artifact", "parse_inference_provider"]
