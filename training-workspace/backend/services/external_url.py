from __future__ import annotations

import ipaddress
import re
from typing import TYPE_CHECKING
from urllib.parse import SplitResult

if TYPE_CHECKING:  # 仅用于类型注解；避免运行时载入重量级 SDK service 模块。
    from src.plugin_sdk.service import PluginService


# Portable-acceptance setting key. When explicitly enabled (local Docker E2E
# stacks only, never production), Git URL validation additionally allows the
# exact Workspace temporary domain forms below on high localhost ports.
PORTABLE_E2E_GIT_HTTP_SETTING_KEY = "allow_portable_e2e_http"

# Temporary local Git hosts used by explicitly-enabled portable E2E stacks.
# The label form mirrors the portable runtime agent's host mapping
# (``workspace-<12 hex>.localhost``). Anything else (subdomains of other
# suffixes, look-alike hosts, remote IPs) is never accepted.
PORTABLE_E2E_TEMPORARY_GIT_HOST_RE = re.compile(
    r"(?:localhost|workspace-[0-9a-f]{12}\.localhost)\Z"
)


def is_loopback_hostname(hostname: str | None) -> bool:
    """校验主机名是否指向 loopback（localhost / .localhost / 回环 IP）。

    RFC 6761 保留整个 ``.localhost`` 域用于 loopback；本机浏览器 E2E
    用独立子域名使每个测试栈拥有独立的 OAuth/cookie origin，因此接受
    任意 ``*.localhost`` 子域。后缀判断用 ``.endswith(".localhost")``，
    ``*.localhost.evil.com``、``localhost.evil.com`` 等"以 .localhost
    开头但非结尾"的相似主机名仍被拒绝。

    Args:
        hostname: URL 解析出的主机名（可空）。

    Returns:
        主机名为回环地址返回 True，空值、相似后缀或无法解析的主名返回
        False。
    """
    if not hostname:
        return False
    # RFC 6761 reserves the complete ``.localhost`` domain for loopback.
    # Local browser E2E uses a unique subdomain so that each test stack has a
    # separate OAuth/cookie origin; look-alike suffixes remain forbidden.
    normalized = hostname.rstrip(".").lower()
    if (
        normalized in {"localhost", "localhost.localdomain"}
        or normalized.endswith(".localhost")
    ):
        return True
    try:
        return ipaddress.ip_address(hostname).is_loopback
    except ValueError:
        return False


def is_portable_temporary_git_url(
    parsed: SplitResult,
    *,
    scheme: str = "http",
) -> bool:
    """校验 portable 验收专用临时 Git URL（仅 loopback http 高端口）。

    仅当调用方已确认 ``allow_portable_e2e_http`` 开关显式开启时才应调用。
    形态必须精确匹配：给定 scheme（默认 http）、主机严格为 ``localhost``
    或 ``workspace-<12 位小写十六进制>.localhost``（本机 Docker 验收栈的
    固定临时域名，与 portable runtime agent 的主机映射契约一致）、
    不携带用户名/密码。端口无限制（验收栈的 Gitea 跑在随机高端口，
    只通向本机，无公网可达面）。

    Args:
        parsed: ``urlsplit`` 结果的 URL 组件。
        scheme: 要求的 URL scheme（http 验 Git clone；留作参数便于
            其他校验点按同一形态契约扩展）。

    Returns:
        形态完全匹配返回 True；任何偏差（远端主机、HTTPS、look-alike
        后缀、带凭据）一律 False（fail-closed）。
    """
    if not parsed.hostname or parsed.username is not None or parsed.password is not None:
        return False
    if parsed.scheme != scheme or parsed.fragment or parsed.query:
        return False
    if not PORTABLE_E2E_TEMPORARY_GIT_HOST_RE.fullmatch(parsed.hostname):
        return False
    try:
        parsed.port
    except ValueError:
        return False
    return True


def is_portable_e2e_git_http_enabled(plugin: PluginService) -> bool:
    """读取插件 ``allow_portable_e2e_http`` 开关（fail-closed）。

    该开关只允许显式开启的本机 Docker 验收链路放行精确临时域名的
    loopback http 高端口 Git URL；读取失败或类型不符一律视为关闭，
    校验回落到默认严格规则（生产默认关闭）。

    Args:
        plugin: 持有开关配置的插件服务实例。

    Returns:
        开关显式为 True 才返回 True，其余情况（False/None/异常）均
        返回 False。
    """
    try:
        value = plugin.get_setting(PORTABLE_E2E_GIT_HTTP_SETTING_KEY, False)
    except Exception:
        return False
    return value is True


def is_https_or_loopback_http(
    parsed: SplitResult,
    *,
    allow_portable_e2e_git_http: bool = False,
) -> bool:
    """校验外部 URL 是否为 HTTPS，或指向 loopback 的 HTTP。

    这是 Workspace 所有对外 URL 的统一校验门槛：HTTPS 源接受任意主机与任意
    端口——端口是否可达由部署的反向代理与运行时 egress allowlist 决定，不在
    URL 校验里维护端口白名单。HTTP 源只用于本机验收栈：必须指向 loopback，
    且非 80 端口需要显式开启 ``allow_portable_e2e_http`` 并命中精确临时域名
    （见 ``is_portable_temporary_git_url``）。

    Args:
        parsed: ``urlsplit`` 结果的 URL 组件。
        allow_portable_e2e_git_http: portable 验收开关（默认 False，
            读取异常时调用方应回落到 False）。

    Returns:
        校验通过返回 True，任何越界（非 loopback 的 HTTP、loopback HTTP 高端口
        未开启验收开关、URL 内嵌凭据、端口无法解析）返回 False。
    """
    if not parsed.hostname or parsed.username is not None or parsed.password is not None:
        return False
    try:
        port = parsed.port
    except ValueError:
        return False
    if parsed.scheme == "https":
        return True
    if parsed.scheme != "http" or not is_loopback_hostname(parsed.hostname):
        return False
    if port is not None and port != 80 and not (
        allow_portable_e2e_git_http and is_portable_temporary_git_url(parsed)
    ):
        return False
    return True


__all__ = [
    "PORTABLE_E2E_GIT_HTTP_SETTING_KEY",
    "PORTABLE_E2E_TEMPORARY_GIT_HOST_RE",
    "is_https_or_loopback_http",
    "is_loopback_hostname",
    "is_portable_e2e_git_http_enabled",
    "is_portable_temporary_git_url",
]
