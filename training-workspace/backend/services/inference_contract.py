"""Workspace BYOK provider and extension-artifact input contracts.

The control plane stores only these validated descriptors.  Credentials are
separate SecretRefs and are intentionally absent from this module.
"""
from __future__ import annotations

import ipaddress
import re
from dataclasses import dataclass
from types import MappingProxyType
from typing import Mapping
from urllib.parse import urlsplit


_NAME = re.compile(r"^[a-z][a-z0-9-]{1,62}$")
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


def _name(value: object, field: str) -> str:
    if type(value) is not str or _NAME.fullmatch(value) is None:
        raise ValueError(f"{field} is invalid")
    return value


def _https_url(value: object) -> str:
    if type(value) is not str or len(value) > 500:
        raise ValueError("base_url is invalid")
    parts = urlsplit(value)
    if parts.scheme != "https" or not parts.hostname or parts.username or parts.password:
        raise ValueError("base_url must be an https origin")
    if parts.query or parts.fragment:
        raise ValueError("base_url must not contain query or fragment")
    try:
        ipaddress.ip_address(parts.hostname)
    except ValueError:
        pass
    else:
        raise ValueError("base_url must not use an IP address")
    if parts.hostname.lower() == "localhost":
        raise ValueError("base_url must not use localhost")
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
        name=_name(value["name"], "provider name"), protocol=protocol,
        base_url=_https_url(value["base_url"]),
        egress_policy=_name(value["egress_policy"], "egress policy"),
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
