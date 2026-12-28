"""工作区 BYOK 推理提供方与扩展制品的输入契约。

控制面只保存这里校验过的描述符。凭据以独立的 SecretRef 形式存放，
本模块有意不包含任何凭据内容。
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
    """校验字段是落在 1..maximum 之间的正整数。"""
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
    """校验出站策略名是合法 slug 形态。"""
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
    """推理提供方规格，全部字段已通过输入契约校验。"""

    # 显示名称，允许空格与中文。
    name: str
    # 协议标识，取 openai_chat、openai_responses 或 anthropic_messages。
    protocol: str
    # 接入根地址，已去除结尾斜杠。
    base_url: str
    # 绑定的出站策略名，网络出口安全由此统一管控。
    egress_policy: str
    # 单次请求超时秒数。
    timeout_seconds: int
    # 最大并发数。
    max_concurrency: int
    # 请求体字节上限。
    max_request_bytes: int
    # 响应体字节上限。
    max_response_bytes: int
    # 流式响应最长秒数。
    max_stream_seconds: int
    # 允许的模型标识集合。
    models: tuple[str, ...]
    # 按模型划分的每百万微元计价表；未配置时为空映射。
    pricing: Mapping[str, Mapping[str, int]]


def parse_inference_provider(value: object) -> InferenceProviderSpec:
    """把原始映射解析为推理提供方规格。

    Args:
        value: 待解析的提供方描述映射。

    Returns:
        校验通过的提供方规格对象。

    Raises:
        ValueError: 字段集合、协议、模型列表、计价表或任一数值边界非法时抛出。
    """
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
    """扩展制品描述符，控制面据此校验并暂存 VSIX 制品。"""

    # 扩展标识，形如 <发布者>.<名称>。
    extension_id: str
    # 语义化版本号。
    version: str
    # 制品的 SHA-256 十六进制摘要。
    sha256: str
    # 制品在本插件对象存储中的引用。
    artifact_ref: str
    # 签名文件在本插件对象存储中的引用。
    signature_ref: str
    # 声明的能力集合，如 chat、tools、vision、reasoning。
    capabilities: frozenset[str]


def parse_extension_artifact(value: object) -> ExtensionArtifactSpec:
    """把原始映射解析为扩展制品描述符。

    Args:
        value: 待解析的制品描述映射，字段集合必须完全匹配。

    Returns:
        校验通过的制品描述符对象。

    Raises:
        ValueError: 字段集合不符、扩展标识或版本形态非法、摘要格式错误、
            引用前缀不符或能力集合非法时抛出。
    """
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
