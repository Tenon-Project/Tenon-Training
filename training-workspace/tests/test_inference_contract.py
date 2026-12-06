from __future__ import annotations

import pytest
from src.plugin_sdk.data import RecordDTO, RecordKey

from backend.services.inference_contract import parse_extension_artifact, parse_inference_provider


def test_provider_contract_rejects_private_or_unbounded_input():
    value = {"name":"openai-prod","protocol":"openai_responses","base_url":"https://api.example.test/v1","egress_policy":"llm-egress","timeout_seconds":60,"max_concurrency":8,"max_request_bytes":1024,"max_response_bytes":2048,"max_stream_seconds":120,"models":["gpt-4.1-mini"]}
    assert parse_inference_provider(value).models == ("gpt-4.1-mini",)
    value["base_url"] = "https://127.0.0.1/v1"
    with pytest.raises(ValueError, match="IP address"):
        parse_inference_provider(value)
    value["base_url"] = "https://api.example.test/v1"
    value["max_request_bytes"] = 32 * 1024 * 1024 + 1
    with pytest.raises(ValueError, match="max request bytes"):
        parse_inference_provider(value)
    value["max_request_bytes"] = 1024
    value["models"] = ["gpt-4.1-mini", "gpt-4.1-mini"]
    with pytest.raises(ValueError, match="models"):
        parse_inference_provider(value)


def test_extension_artifact_contract_requires_internal_hashed_artifact():
    value = {"extension_id":"ms-python.python","version":"1.2.3","sha256":"a" * 64,"artifact_ref":"minio-object://training-workspace/extensions/ms-python.python-1.2.3.vsix","signature_ref":"minio-object://training-workspace/extensions/ms-python.python-1.2.3.vsix.sig","capabilities":["chat","tools"]}
    assert parse_extension_artifact(value).extension_id == "ms-python.python"
    value["artifact_ref"] = "https://marketplace.example.test/a.vsix"
    with pytest.raises(ValueError, match="artifact_ref"):
        parse_extension_artifact(value)


def test_settlement_usage_is_bounded_by_the_admitted_provider_transport_limits():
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
