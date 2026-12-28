"""Git 仓库地址的协议与凭据安全校验。"""

from __future__ import annotations

import ipaddress
from urllib.parse import urlsplit

from .exceptions import ValidationError


def _is_loopback_hostname(hostname: str) -> bool:
    """识别字面回环地址与 RFC 6761 定义的 localhost 域。"""
    normalized = hostname.rstrip('.').lower()
    if (
        normalized in {'localhost', 'localhost.localdomain'}
        or normalized.endswith('.localhost')
    ):
        return True
    try:
        return ipaddress.ip_address(hostname).is_loopback
    except ValueError:
        return False


def validate_git_url(raw_url: str, *, allow_loopback_ssh: bool = False) -> str:
    """校验 Git 仓库地址，仅允许本机回环地址使用明文 HTTP。

    Args:
        raw_url: 待校验的仓库地址。
        allow_loopback_ssh: 是否允许指向回环地址的 ``ssh://`` 地址。

    Returns:
        去除首尾空白后的地址文本。

    Raises:
        ValidationError: 协议、端口、回环限制、内嵌凭据或 query/fragment 非法。
    """
    value = str(raw_url or '').strip()
    if not value or len(value) > 500 or any(char.isspace() for char in value):
        raise ValidationError('Git 仓库地址格式非法')
    parsed = urlsplit(value)
    try:
        if parsed.port is not None and parsed.port < 1:
            raise ValueError
    except ValueError as error:
        raise ValidationError('Git 仓库端口格式非法') from error
    hostname = parsed.hostname
    if not hostname:
        raise ValidationError('Git 仓库地址格式非法')
    if parsed.scheme == 'http':
        if not _is_loopback_hostname(hostname):
            raise ValidationError('Git 仓库仅支持本机回环地址使用 http://')
    elif parsed.scheme in {'https', 'ssh'}:
        if _is_loopback_hostname(hostname) and not (parsed.scheme == 'ssh' and allow_loopback_ssh is True):
            raise ValidationError('Git 仓库地址不得指向 localhost')
    else:
        raise ValidationError('Git 仓库仅支持 https://、ssh:// 或本机回环 http:// 地址')
    if parsed.password is not None or (
        parsed.scheme == 'ssh' and parsed.username != 'git'
    ) or (
        parsed.scheme != 'ssh' and parsed.username is not None
    ):
        raise ValidationError('Git 仓库地址不得内嵌账号或凭据')
    if parsed.query or parsed.fragment:
        raise ValidationError('Git 仓库地址不得包含 query 或 fragment')
    return value
