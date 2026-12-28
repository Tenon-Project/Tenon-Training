from __future__ import annotations

import pytest
from src.plugin_sdk.data import RecordDTO, RecordKey

from backend.services.inference_contract import parse_extension_artifact, parse_inference_provider


def test_provider_contract_rejects_private_or_unbounded_input():
    """验证推理提供方契约拒绝私有或无界输入"""
    value = {"name":"openai-prod","protocol":"openai_responses","base_url":"https://api.example.test/v1","egress_policy":"llm-egress","timeout_seconds":60,"max_concurrency":8,"max_request_bytes":1024,"max_response_bytes":2048,"max_stream_seconds":120,"models":["gpt-4.1-mini"]}
    assert parse_inference_provider(value).models == ("gpt-4.1-mini",)
    # 2026-12-13 用户裁决：base_url 放开 https 强制与 IP/localhost 限制，
    # 出口安全由绑定的出站策略（egress_policy）统一管控
    for url in ("http://192.168.100.10:9292/v1", "https://127.0.0.1/v1", "http://localhost:9292/v1"):
        value["base_url"] = url
        assert parse_inference_provider(value).base_url == url
    for url in ("ftp://api.example.test/v1", "https://user:pass@api.example.test/v1", "https://api.example.test/v1?x=1", "not-a-url"):
        value["base_url"] = url
        with pytest.raises(ValueError, match="base_url"):
            parse_inference_provider(value)
    value["base_url"] = "https://api.example.test/v1"
    # 2026-12-13 用户裁决：显示名称放开 slug 限制（空格/中文允许），
    # 仅保留非空/无控制字符/长度≤63 的最小边界，首尾空白剥除
    value["name"] = "A17 Qwen Local"
    assert parse_inference_provider(value).name == "A17 Qwen Local"
    value["name"] = "  本地 Qwen 模型  "
    assert parse_inference_provider(value).name == "本地 Qwen 模型"
    for bad_name in ("", "   ", "a" * 64, "bad\x01name", "bad\x7fname", None):
        value["name"] = bad_name
        with pytest.raises(ValueError, match="provider name"):
            parse_inference_provider(value)
    value["name"] = "openai-prod"
    value["max_request_bytes"] = 32 * 1024 * 1024 + 1
    with pytest.raises(ValueError, match="max request bytes"):
        parse_inference_provider(value)
    value["max_request_bytes"] = 1024
    value["models"] = ["gpt-4.1-mini", "gpt-4.1-mini"]
    with pytest.raises(ValueError, match="models"):
        parse_inference_provider(value)


def test_extension_artifact_contract_requires_internal_hashed_artifact():
    """验证扩展制品契约要求内部哈希制品"""
    value = {"extension_id":"ms-python.python","version":"1.2.3","sha256":"a" * 64,"artifact_ref":"minio-object://training-workspace/extensions/ms-python.python-1.2.3.vsix","signature_ref":"minio-object://training-workspace/extensions/ms-python.python-1.2.3.vsix.sig","capabilities":["chat","tools"]}
    assert parse_extension_artifact(value).extension_id == "ms-python.python"
    value["artifact_ref"] = "https://marketplace.example.test/a.vsix"
    with pytest.raises(ValueError, match="artifact_ref"):
        parse_extension_artifact(value)


def test_settlement_usage_is_bounded_by_the_admitted_provider_transport_limits():
    """验证结算用量受已接受提供方传输限制约束"""
    from backend.repositories.inference import _validate_usage_bounds

    provider = RecordDTO(
        key=RecordKey("123e4567-e89b-42d3-a456-426614174001"),
        fields={"max_request_bytes": 1024, "max_response_bytes": 2048},
        version=1,
    )
    _validate_usage_bounds(
        provider,
        input_tokens=1024,
        output_tokens=2048,
        total_tokens=3072,
    )
    with pytest.raises(ValueError, match="configured bounds"):
        _validate_usage_bounds(
            provider,
            input_tokens=1025,
            output_tokens=0,
            total_tokens=1025,
        )
