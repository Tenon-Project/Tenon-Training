#!/usr/bin/env python3
"""Atomically reconcile the managed VS Code Custom Endpoint provider.

The capability below is a short-lived, workspace-bound broker bearer.  It is
not a provider API key and is never sent to the Panel or to an upstream
provider.  The broker resolves the selected platform or user credential after
the request has passed control-plane admission.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import tempfile
from urllib.parse import urlsplit


_CAPABILITY = re.compile(r"^[A-Za-z0-9_-]{43,256}$")
_MODEL_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")
_WORKSPACE_ID = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$"
)
_API_TYPES = frozenset(("chat-completions", "responses", "messages"))
_PROVIDER_NAME = "Tenon Workspace"


def _environment(name: str) -> str:
    value = os.environ.get(name)
    if not isinstance(value, str) or not value:
        raise SystemExit(f"{name} is required")
    return value


def _endpoint(value: str) -> str:
    parsed = urlsplit(value)
    if (
        parsed.scheme != "http"
        or parsed.hostname != "sm-inference-broker"
        or parsed.port != 8181
        or parsed.query
        or parsed.fragment
        or _WORKSPACE_ID.fullmatch(parsed.path.removeprefix("/v1/workspaces/")) is None
    ):
        raise SystemExit("SM_WORKSPACE_INFERENCE_ENDPOINT is invalid")
    return value.rstrip("/")


def _models(value: str, endpoint: str) -> list[dict[str, object]]:
    try:
        parsed = json.loads(value)
    except json.JSONDecodeError as error:
        raise SystemExit("SM_WORKSPACE_INFERENCE_MODELS_JSON is invalid") from error
    if not isinstance(parsed, list) or not 1 <= len(parsed) <= 64:
        raise SystemExit("SM_WORKSPACE_INFERENCE_MODELS_JSON is invalid")
    result: list[dict[str, object]] = []
    ids: set[str] = set()
    for item in parsed:
        if not isinstance(item, dict):
            raise SystemExit("SM_WORKSPACE_INFERENCE_MODELS_JSON is invalid")
        model_id = item.get("id")
        name = item.get("name")
        url = item.get("url")
        api_type = item.get("apiType")
        max_input = item.get("maxInputTokens")
        max_output = item.get("maxOutputTokens")
        expected_suffix = "chat/completions" if api_type == "chat-completions" else api_type
        if (
            not isinstance(model_id, str)
            or _MODEL_ID.fullmatch(model_id) is None
            or model_id in ids
            or name != model_id
            or api_type not in _API_TYPES
            or url != f"{endpoint}/{expected_suffix}"
            or type(max_input) is not int
            or type(max_output) is not int
            or not 1024 <= max_input <= 1_000_000
            or not 1024 <= max_output <= max_input
        ):
            raise SystemExit("SM_WORKSPACE_INFERENCE_MODELS_JSON is invalid")
        ids.add(model_id)
        # Custom Endpoint forwards the request body through the Broker.  The
        # Broker validates workspace/model admission then preserves VS Code's
        # standard tool schema for the selected upstream protocol.
        result.append({
            "id": model_id,
            "name": model_id,
            "url": url,
            "apiType": api_type,
            "toolCalling": True,
            "maxInputTokens": max_input,
            "maxOutputTokens": max_output,
        })
    return result


def _load_existing(path: Path) -> list[object]:
    if not path.exists():
        return []
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise SystemExit("chatLanguageModels.json is invalid") from error
    if not isinstance(parsed, list):
        raise SystemExit("chatLanguageModels.json is invalid")
    return parsed


def _is_managed_provider(value: object) -> bool:
    return (
        isinstance(value, dict)
        and value.get("name") == _PROVIDER_NAME
        and value.get("vendor") == "customendpoint"
    )


def _atomic_write(path: Path, document: list[object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    encoded = json.dumps(document, ensure_ascii=False, separators=(",", ":")) + "\n"
    descriptor, temporary_name = tempfile.mkstemp(prefix=".chatLanguageModels.", dir=path.parent)
    temporary = Path(temporary_name)
    try:
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        temporary.replace(path)
    finally:
        if temporary.exists():
            temporary.unlink()


def main() -> None:
    user_data_dir = Path(_environment("SM_CODE_SERVER_USER_DATA_DIR"))
    if not user_data_dir.is_absolute():
        raise SystemExit("SM_CODE_SERVER_USER_DATA_DIR is invalid")
    endpoint_value = os.environ.get("SM_WORKSPACE_INFERENCE_ENDPOINT", "")
    models_value = os.environ.get("SM_WORKSPACE_INFERENCE_MODELS_JSON", "")
    capability_value = os.environ.get("SM_WORKSPACE_INFERENCE_CAPABILITY_FILE", "")
    path = user_data_dir / "User" / "chatLanguageModels.json"
    existing = _load_existing(path)
    preserved = [item for item in existing if not _is_managed_provider(item)]
    # An ordinary Workspace must start without inference configuration.  Remove
    # only the stale platform provider so an expired capability cannot survive
    # in its persistent user-data volume; never overwrite personal providers.
    # 每个 Workspace 都会挂载短期推理 capability，便于后续管理员启用
    # 平台模型时原子切换；它本身并不代表已配置可用模型。没有 endpoint 与
    # model catalog 时，应正常启动并仅移除过期的平台 provider。
    if not endpoint_value and not models_value:
        if len(preserved) != len(existing):
            _atomic_write(path, preserved)
        return
    if not endpoint_value or not models_value or not capability_value:
        raise SystemExit("workspace inference configuration is incomplete")
    endpoint = _endpoint(endpoint_value)
    capability_path = Path(capability_value)
    try:
        capability = capability_path.read_text(encoding="ascii").strip()
    except OSError as error:
        raise SystemExit("workspace inference capability is unavailable") from error
    if _CAPABILITY.fullmatch(capability) is None:
        raise SystemExit("workspace inference capability is invalid")
    models = _models(models_value, endpoint)
    preserved.append({
        "name": _PROVIDER_NAME,
        "vendor": "customendpoint",
        "apiKey": capability,
        "models": models,
    })
    _atomic_write(path, preserved)


if __name__ == "__main__":
    main()
