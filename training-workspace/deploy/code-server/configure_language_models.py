#!/usr/bin/env python3
"""原子化对齐工作区受管的 VS Code Custom Endpoint 推理提供方配置。

下文写入的 capability 是短期、绑定单个工作区的 broker 承载令牌。它不是提供方
API 密钥，也不会回传 Panel 或任何上游提供方。请求通过控制面准入后，由 broker
解析本次所选的平台凭据或用户凭据。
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
    """读取必需的环境变量，缺失或为空即退出。

    Args:
        name: 环境变量名。

    Returns:
        非空的环境变量取值。

    Raises:
        SystemExit: 变量未设置或取值为空时退出。
    """
    value = os.environ.get(name)
    if not isinstance(value, str) or not value:
        raise SystemExit(f"{name} is required")
    return value


def _endpoint(value: str) -> str:
    """校验推理端点确实指向本机 broker 上该工作区的路径。

    Args:
        value: 待校验的端点字符串。

    Returns:
        去掉尾部斜杠后的端点字符串。

    Raises:
        SystemExit: 协议、主机、端口、查询串、片段或路径中的工作区标识不合规时退出。
    """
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
    """把模型目录 JSON 校验并展开为 VS Code 的模型条目列表。

    Args:
        value: 模型目录的 JSON 文本。
        endpoint: 已校验的推理端点，用于核对每条模型的请求地址。

    Returns:
        按输入顺序展开、附带工具调用标志的模型条目列表。

    Raises:
        SystemExit: JSON 不可解析、条目数越界、字段缺失或取值越界，或请求地址
            与端点加协议后缀不一致时退出。
    """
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
        # Custom Endpoint 把请求体原样转发给 broker；broker 先校验工作区与
        # 模型的准入，再按所选上游协议保留 VS Code 标准的工具调用 schema。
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
    """读取既有的 chatLanguageModels.json；文件不存在时返回空列表。

    Args:
        path: 配置文件路径。

    Returns:
        既有的提供方条目列表。

    Raises:
        SystemExit: 文件不可读、内容不是合法 JSON 或顶层不是数组时退出。
    """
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
    """判断条目是否是本脚本托管的平台推理提供方。"""
    return (
        isinstance(value, dict)
        and value.get("name") == _PROVIDER_NAME
        and value.get("vendor") == "customendpoint"
    )


def _atomic_write(path: Path, document: list[object]) -> None:
    """以同目录临时文件加替换的方式原子写出配置。

    Args:
        path: 目标配置文件路径。
        document: 待写出的文档内容。
    """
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
    """按环境变量重建用户数据目录中的受管推理提供方条目。

    缺少端点与模型目录时视为普通工作区，仅移除过期的平台条目后正常返回；
    三者齐备时校验 capability 与模型目录，再原子写入完整的提供方配置。

    Raises:
        SystemExit: 用户数据目录、推理配置完整性、capability 或模型目录不合规时退出。
    """
    user_data_dir = Path(_environment("SM_CODE_SERVER_USER_DATA_DIR"))
    if not user_data_dir.is_absolute():
        raise SystemExit("SM_CODE_SERVER_USER_DATA_DIR is invalid")
    endpoint_value = os.environ.get("SM_WORKSPACE_INFERENCE_ENDPOINT", "")
    models_value = os.environ.get("SM_WORKSPACE_INFERENCE_MODELS_JSON", "")
    capability_value = os.environ.get("SM_WORKSPACE_INFERENCE_CAPABILITY_FILE", "")
    path = user_data_dir / "User" / "chatLanguageModels.json"
    existing = _load_existing(path)
    preserved = [item for item in existing if not _is_managed_provider(item)]
    # 普通工作区必须在没有推理配置的情况下正常启动。这里只移除过期的平台
    # provider，避免过期的 capability 残留在持久化的用户数据卷里；绝不覆盖
    # 用户自建的 provider。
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
