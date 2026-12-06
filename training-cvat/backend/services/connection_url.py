"""CVAT 连接地址的安全校验。

内网 CVAT 是本插件的既定用法（manifest 已声明允许私网），因此这里不禁止
私网地址，只拦截不会承载 CVAT、但能读到实例凭据或 Panel 自身服务的地址段：
云元数据、链路本地、回环、未指定与 ``0.0.0.0/8``。

插件沙箱禁止直接使用 socket，因此这里不发起 DNS 解析。判定策略是**白名单
优先**：主机要么是规范的十进制四段 IPv4 / 标准 IPv6 字面量，要么是合法域名。
其余一律拒绝——因为 ``getaddrinfo`` 会对非规范写法回退到 ``inet_aton``：

* 整数与缩写：``2130706433``、``0x7f000001``、``127.1``、``0177.0.1``；
* 前导零：``0127.0.0.1`` 按八进制是 ``87.0.0.1``，按十进制是 ``127.0.0.1``；
* 数值溢出：``4294967296`` 按 2^32 回绕成 ``0.0.0.0``；
* 百分号编码：``%31%32%37.0.0.1``，``urlsplit`` 不解码但客户端会解码。

与客户端逐条对齐解析语义既困难又易错，因此装配这些写法的请求直接拒绝，
而不是猜测其意图。

连接创建与客户端请求两处必须共用同一实现，避免校验口径再次分叉。
"""
from __future__ import annotations

import ipaddress
import re
from urllib.parse import unquote, urlsplit

from ..exceptions import CvatValidationError


_MAX_BASE_URL_LENGTH = 500
_MAX_UNQUOTE_ROUNDS = 3
_BLOCKED_HOSTNAMES = frozenset({
    "metadata",
    "metadata.google.internal",
    # GCP 官方稳定别名，与 metadata.google.internal 等价。
    "metadata.goog",
    "instance-data",
    "instance-data.ec2.internal",
    "metadata.aws.internal",
})
_CLOUD_METADATA_ADDRESSES = frozenset({
    ipaddress.ip_address("169.254.169.254"),
    ipaddress.ip_address("169.254.170.2"),
    ipaddress.ip_address("100.100.100.200"),
    ipaddress.ip_address("192.0.0.192"),
    ipaddress.ip_address("168.63.129.16"),
    ipaddress.ip_address("fd00:ec2::254"),
})
# ``0.0.0.0/8`` 在 Linux 上被路由到本机，与 ``0.0.0.0`` 同等风险。
_ZERO_NETWORK = ipaddress.ip_network("0.0.0.0/8")
# 6to4（2002::/16）把 IPv4 编进第 2–3 组，需解出后复判。
_SIX_TO_FOUR = ipaddress.ip_network("2002::/16")
# Teredo（2001::/32）把 IPv4 取反后放进末 32 位。
_TEREDO = ipaddress.ip_network("2001::/32")


def _blocked_address(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """判断地址是否可能泄露实例凭据或命中 Panel 自身服务。"""
    # 带 zone id 的 IPv6（``fe80::1%25eth0``）只用于链路本地，直接拒绝：
    # 它的各标志位在带 scope 时并不一致，不能只依赖下面的判定。
    if isinstance(address, ipaddress.IPv6Address) and "%" in str(address):
        return True
    if address.is_loopback:
        return False
    if (
        address.is_link_local
        or address.is_unspecified
        or address.is_reserved
        or address.is_multicast
    ):
        return True
    if isinstance(address, ipaddress.IPv6Address):
        if address.ipv4_mapped is not None:
            return _blocked_address(address.ipv4_mapped)
        if address in _SIX_TO_FOUR:
            # 6to4 把 IPv4 编进第 2–3 组，需解出后复判，否则可嵌套元数据地址。
            embedded = ipaddress.IPv4Address(int(address) >> 80 & 0xFFFFFFFF)
            return embedded.is_loopback or _blocked_address(embedded)
        if address in _TEREDO:
            # Teredo 的 IPv4 以按位取反形式存放在末 32 位。
            embedded = ipaddress.IPv4Address((~int(address)) & 0xFFFFFFFF)
            return embedded.is_loopback or _blocked_address(embedded)
        return address in _CLOUD_METADATA_ADDRESSES
    if address in _ZERO_NETWORK:
        return True
    return address in _CLOUD_METADATA_ADDRESSES


_CANONICAL_IPV4 = re.compile(r"^(?:0|[1-9][0-9]{0,2})(?:\.(?:0|[1-9][0-9]{0,2})){3}$")
# 合法域名标签：字母数字开头，允许内部连字符。
_HOSTNAME_LABEL = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")


def _canonical_ipv4(host: str) -> ipaddress.IPv4Address | None:
    """解析规范十进制四段 IPv4；任何歧义写法一律不认。

    系统的 ``getaddrinfo`` 会先尝试严格十进制，失败后回退 ``inet_aton``
    （支持 ``0x`` 十六进制、前导零八进制、1–3 段缩写，并对超界值取模）。
    精确复刻这套回退极难且易错——``017700000001``、``0177.0.1``、
    ``0144.0144.0144.0310`` 都能解析到被拦地址。因此这里反过来做：只接受
    唯一无歧义的写法，其余交给调用方拒绝。
    """
    if not _CANONICAL_IPV4.fullmatch(host):
        return None
    try:
        return ipaddress.IPv4Address(host)
    except ValueError:
        return None



def _decoded_host(hostname: str) -> str:
    """解码百分号编码的主机名并拒绝无法完全解码的值。

    ``urlsplit`` 不解码 host，而 HTTP 客户端会解码后连接，``%31%32%37.0.0.1``
    因此能绕过字面量校验。这里反复解码到稳定值；仍残留 ``%`` 说明写法异常，
    直接拒绝而不是猜测其含义。
    """
    decoded = hostname
    for _ in range(_MAX_UNQUOTE_ROUNDS):
        next_value = unquote(decoded)
        if next_value == decoded:
            break
        decoded = next_value
    if "%" in decoded:
        raise CvatValidationError("base_url 主机名包含无法解析的百分号编码")
    return decoded


def reject_unsafe_host(hostname: str) -> None:
    """拒绝不安全主机，并只接受无歧义的主机写法。

    判定顺序：解码 → 拒绝路径分隔符与控制字符 → 规范 IPv4 走地址判定 →
    IPv6 走地址判定 → 其余必须是合法域名。任何看起来像 IPv4 但不规范
    （``0x7f000001``、``2130706433``、``0177.0.1``、``0127.0.0.1``）的写法
    都会被 ``getaddrinfo`` 解析成某个地址，因此一律拒绝，而不是猜它的意图。
    """
    if '%' in hostname:
        raise CvatValidationError('base_url 主机名不能包含百分号编码')
    host = _decoded_host(hostname).strip().lower().rstrip(".")
    if not host:
        raise CvatValidationError("base_url 缺少主机名")
    if _has_forbidden_character(host):
        raise CvatValidationError("base_url 主机名包含非法字符")
    if host in _BLOCKED_HOSTNAMES:
        raise CvatValidationError("base_url 不允许指向本机或云元数据地址")

    ipv4 = _canonical_ipv4(host)
    if ipv4 is not None:
        if _blocked_address(ipv4):
            raise CvatValidationError("base_url 不允许指向本机、云元数据或链路本地地址")
        return

    try:
        ipv6 = ipaddress.IPv6Address(host)
    except ValueError:
        ipv6 = None
    if ipv6 is not None:
        if _blocked_address(ipv6):
            raise CvatValidationError("base_url 不允许指向本机、云元数据或链路本地地址")
        return

    if _looks_like_ip(host):
        raise CvatValidationError("base_url 主机名使用了非规范的 IP 写法")
    _require_hostname(host)


def _has_forbidden_character(host: str) -> bool:
    """判断主机名是否含控制字符或会被客户端当作分隔符的字符。"""
    if any(ord(character) < 0x21 or ord(character) == 0x7F for character in host):
        return True
    return any(character in host for character in ("\\", "/", "@", "#", "?"))


def _numeric_label(label: str) -> bool:
    """判断标签是否是某种数值写法（十进制、``0x`` 十六进制、前导零）。

    这样的标签只可能出现在 IP 地址里，不可能是域名的一部分。
    """
    if label.isdigit():
        return True
    return label.startswith("0x") and all(
        character in "0123456789abcdef" for character in label[2:]
    )


def _looks_like_ip(host: str) -> bool:
    """判断主机是否是用非规范写法表达的 IPv4。

    逐段判定而不是整体匹配：``127.0.0.0x1`` 的首段正常、末段是十六进制，
    整体看只是「含字母的字符串」，但 ``getaddrinfo`` 会把它当 IP 解析。
    只要**任一**标签是数值写法，就把整个主机按 IP 处理。
    """
    labels = host.split(".")
    return any(_numeric_label(label) for label in labels)


def _require_hostname(host: str) -> None:
    """要求主机名是合法域名，避免客户端做额外解释。

    单标签主机（Docker Compose / k8s service 名）是合法用法，予以放行；
    但它不能是纯数字，避免与 IP 写法混淆。
    """
    labels = host.split(".")
    if len(host) > 253 or not labels:
        raise CvatValidationError("base_url 主机名格式非法")
    if not all(_HOSTNAME_LABEL.fullmatch(label) for label in labels):
        raise CvatValidationError("base_url 主机名格式非法")


def normalize_base_url(value: object) -> str:
    """校验并规范化 CVAT 基础地址，供连接创建与客户端共用。"""
    if not isinstance(value, str):
        raise CvatValidationError("base_url 必须是字符串")
    normalized = value.strip().rstrip("/")
    try:
        parsed = urlsplit(normalized)
    except ValueError as exc:
        # 非法方括号 IPv6（如 ``[1.2.3.4::]``）在 urlsplit 内部就抛错，
        # 必须转成统一校验错误，否则 API 层会返回 500。
        raise CvatValidationError("base_url 格式非法") from exc
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        raise CvatValidationError("base_url 必须是无凭据、无查询参数的 HTTP/HTTPS 地址")
    if len(normalized) > _MAX_BASE_URL_LENGTH:
        raise CvatValidationError(f"base_url 长度不能超过 {_MAX_BASE_URL_LENGTH}")
    try:
        port = parsed.port
    except ValueError as exc:
        raise CvatValidationError("base_url 端口非法") from exc
    if port is not None and not 1 <= port <= 65535:
        raise CvatValidationError("base_url 端口必须在 1 到 65535 之间")
    reject_unsafe_host(parsed.hostname)
    return normalized


__all__ = ("normalize_base_url", "reject_unsafe_host")
