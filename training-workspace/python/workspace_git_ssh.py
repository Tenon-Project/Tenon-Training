"""Git SSH 代理的请求契约，Git 客户端和宿主 Agent 共用。"""

from __future__ import annotations

import re
import ipaddress
from dataclasses import dataclass
from urllib.parse import urlsplit

_HOST = re.compile(r"[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?\Z")
_SLUG = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}\Z")
_COMMAND = re.compile(r"(git-upload-pack|git-receive-pack) '(/?[A-Za-z0-9._/-]+)'\Z")
_LFS_AUTH = re.compile(r"git-lfs-authenticate (/?[A-Za-z0-9._/-]+) (download|upload)\Z")


def _valid_host(value: object) -> bool:
    """判断取值是否为规范书写的 IP 字面量或合法主机名。

    Args:
        value: 待判断的原始值。

    Returns:
        合法返回 True；非字符串、非法主机名或含连续点号的返回 False。
    """
    if type(value) is not str:
        return False
    try:
        return str(ipaddress.ip_address(value)) == value
    except ValueError:
        return bool(_HOST.fullmatch(value)) and ".." not in value


@dataclass(frozen=True, slots=True)
class GitSshRequest:
    """一次严格定位到仓库的原生 Git SSH 命令。"""

    host: str
    port: int
    path: str
    operation: str

    def __post_init__(self) -> None:
        """校验主机、端口、仓库路径与操作类型的合法性。

        Raises:
            ValueError: 主机非法、端口越界、操作不是 read/write，或仓库路径不是
                「/<命名空间>/<仓库>.git」三段形式。
        """
        if (not _valid_host(self.host)
                or type(self.port) is not int or not 1 <= self.port <= 65535
                or type(self.path) is not str or self.operation not in {"read", "write"}):
            raise ValueError("Git SSH request is invalid")
        parts = self.path.split("/")
        if len(parts) != 3 or parts[0] or not all(_SLUG.fullmatch(part) for part in parts[1:]) or not parts[2].endswith(".git"):
            raise ValueError("Git SSH repository path is invalid")

    @property
    def remote_url(self) -> str:
        """返回等价的 ssh:// 克隆地址，IPv6 主机按惯例加方括号。"""
        host = f"[{self.host}]" if ":" in self.host else self.host
        return f"ssh://git@{host}:{self.port}{self.path}"

    @property
    def command(self) -> str:
        """返回 SSH 远端要执行的 Git 服务命令串。"""
        verb = "git-upload-pack" if self.operation == "read" else "git-receive-pack"
        return f"{verb} '{self.path}'"

    def payload(self) -> dict[str, object]:
        """返回可直接序列化为协议载荷的字段字典。"""
        return {"host": self.host, "port": self.port, "path": self.path, "operation": self.operation}

    @classmethod
    def parse(cls, value: object) -> GitSshRequest:
        """从字段集合完全匹配的字典构造请求。

        Args:
            value: 待解析对象，必须恰好含 host、port、path、operation 四个键。

        Returns:
            构造完成的不可变请求对象。

        Raises:
            ValueError: 取值不是字典、字段集合不符或字段内容非法。
        """
        if type(value) is not dict or set(value) != {"host", "port", "path", "operation"}:
            raise ValueError("Git SSH fields are invalid")
        return cls(value["host"], value["port"], value["path"], value["operation"])

    @classmethod
    def from_remote(cls, value: str, operation: str) -> GitSshRequest:
        """从 ssh:// 克隆地址构造请求。

        Args:
            value: 克隆地址，scheme 必须为 ssh 且用户名必须为 git。
            operation: 操作类型，read 或 write。

        Returns:
            构造完成的请求对象，端口缺省为 22。

        Raises:
            ValueError: scheme/用户名不符、带口令、缺主机名，或含查询串与片段。
        """
        parsed = urlsplit(value)
        if (parsed.scheme != "ssh" or parsed.username != "git" or parsed.password is not None
                or not parsed.hostname or parsed.query or parsed.fragment):
            raise ValueError("Git SSH clone URL is invalid")
        return cls(parsed.hostname, parsed.port or 22, parsed.path, operation)

    @classmethod
    def from_argv(cls, argv: list[str]) -> GitSshRequest:
        """只解析 Git 自己生成的 SSH argv；拒绝任意 ssh 选项及 shell。

        Args:
            argv: Git 通过 GIT_SSH_COMMAND 派生的完整参数列表。

        Returns:
            构造完成的请求对象，只接受 -p 端口与 SendEnv=GIT_PROTOCOL 两类选项。

        Raises:
            ValueError: 出现未允许的选项、缺少 git@ 目标或远端命令不是受支持的 Git 服务命令。
        """
        port = 22
        has_port = False
        sent_protocol = False
        index = 0
        while index < len(argv) and argv[index].startswith("-"):
            flag = argv[index]
            if index + 1 >= len(argv):
                raise ValueError("Git SSH options are invalid")
            value = argv[index + 1]
            if flag == "-p" and not has_port and value.isascii() and value.isdigit() and str(int(value)) == value:
                port = int(value)
                has_port = True
            elif flag == "-o" and value == "SendEnv=GIT_PROTOCOL" and not sent_protocol:
                sent_protocol = True
            else:
                raise ValueError("Git SSH options are invalid")
            index += 2
        if len(argv) != index + 2 or not argv[index].startswith("git@"):
            raise ValueError("Git SSH command is invalid")
        match = _COMMAND.fullmatch(argv[index + 1])
        if match is None:
            raise ValueError("Git SSH command is invalid")
        verb, path = match.groups()
        if path.startswith("//"):
            raise ValueError("Git SSH repository path is invalid")
        host = argv[index].removeprefix("git@")
        if host.startswith("[") and host.endswith("]"):
            host = host[1:-1]
        return cls(host, port, "/" + path.lstrip("/"),
                   "read" if verb == "git-upload-pack" else "write")

    @classmethod
    def from_lfs_argv(cls, argv: list[str]) -> GitSshRequest | None:
        """只将 git-lfs-authenticate 映射为本地仓库身份，绝不执行远端命令。

        Args:
            argv: 完整的 SSH argv 列表。

        Returns:
            末项是 git-lfs-authenticate 时返回对应仓库的请求对象；否则返回 None。

        Raises:
            ValueError: 末项以 git-lfs-authenticate 开头但不符合受支持语法。
        """
        if not argv or not argv[-1].startswith("git-lfs-authenticate"):
            return None
        match = _LFS_AUTH.fullmatch(argv[-1])
        if match is None:
            raise ValueError("Git LFS SSH request is invalid")
        path, operation = match.groups()
        command = "git-upload-pack" if operation == "download" else "git-receive-pack"
        return cls.from_argv([*argv[:-1], f"{command} '{path}'"])
