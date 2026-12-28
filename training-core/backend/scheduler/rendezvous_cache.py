"""training-scheduler 的 V3 rendezvous 逻辑缓存访问器。

该模块是 V1 ``services/rendezvous.py`` 的声明式替代实现准备；在插件完成
API V2 清单和调用方原子切换前，不由运行时导入。它只通过 SDK 逻辑命名空间
访问 gang secret、端口占用和成员 ready 去重，不暴露 Redis 客户端或物理 key。
"""

from __future__ import annotations

from src.plugin_sdk.cache_namespace import CacheKey
from src.plugin_sdk.runtime import get_context


_MAX_CACHE_TTL_SECONDS = 7 * 24 * 3600
_SECRET_TTL_SECONDS = 3600
_PORT_TTL_SECONDS = 7200
_MEMBER_READY_TTL_SECONDS = 24 * 3600
_PORT_MIN = 29500
_PORT_MAX = 29599
_HEX_DIGITS = frozenset("0123456789abcdef")


class RendezvousNamespaceStore:
    """固定的 Gang rendezvous 缓存命名空间操作。"""

    __slots__ = ("__cache",)

    def __init__(self, cache=None):
        """默认绑定运行时逻辑缓存命名空间；测试可注入替身。"""
        self.__cache = get_context().cache if cache is None else cache

    @staticmethod
    def _identifier(value: str, *, field: str) -> str:
        """校验并规范化标识符；空值或超长抛 ValueError。"""
        text = str(value).strip()
        if not text or len(text) > 128:
            raise ValueError(f"{field} 无效")
        return text

    @staticmethod
    def _ttl(value: int | None, *, default: int, maximum: int) -> int:
        """解析 TTL 并校验范围；bool 或越界抛 ValueError。"""
        ttl_seconds = default if value is None else int(value)
        if isinstance(value, bool) or not 1 <= ttl_seconds <= maximum:
            raise ValueError("rendezvous 缓存 TTL 无效")
        return ttl_seconds

    def store_gang_secret(self, gang_id: str, secret: str, *, ttl_seconds: int | None = None) -> None:
        """存储 Gang rendezvous secret（32 位十六进制，规范化小写）。"""
        gang_text = self._identifier(gang_id, field="gang_id")
        secret_text = str(secret).strip().lower()
        if len(secret_text) != 32 or any(character not in _HEX_DIGITS for character in secret_text):
            raise ValueError("rendezvous secret 无效")
        self.__cache.namespace("gang_secret").set(
            key=CacheKey({"gang_id": gang_text}),
            value=secret_text,
            ttl_seconds=self._ttl(
                ttl_seconds,
                default=_SECRET_TTL_SECONDS,
                maximum=_MAX_CACHE_TTL_SECONDS,
            ),
        )

    def get_gang_secret(self, gang_id: str) -> str | None:
        """读取 Gang rendezvous secret；缺失或格式非法返回 None。"""
        gang_text = self._identifier(gang_id, field="gang_id")
        value = self.__cache.namespace("gang_secret").get(
            key=CacheKey({"gang_id": gang_text}),
            default=None,
        )
        if not isinstance(value, str):
            return None
        secret_text = value.strip().lower()
        return secret_text if len(secret_text) == 32 and all(character in _HEX_DIGITS for character in secret_text) else None

    def delete_gang_secret(self, gang_id: str) -> None:
        """删除 Gang rendezvous secret 缓存。"""
        gang_text = self._identifier(gang_id, field="gang_id")
        self.__cache.namespace("gang_secret").delete(key=CacheKey({"gang_id": gang_text}))

    def claim_port(self, port: int, *, ttl_seconds: int | None = None) -> bool:
        """原子声明固定端口窗口内的端口；已占用返回 False。"""
        if isinstance(port, bool) or not _PORT_MIN <= int(port) <= _PORT_MAX:
            raise ValueError("rendezvous 端口无效")
        return self.__cache.namespace("port_claim").add(
            key=CacheKey({"port": int(port)}),
            value=1,
            ttl_seconds=self._ttl(
                ttl_seconds,
                default=_PORT_TTL_SECONDS,
                maximum=_MAX_CACHE_TTL_SECONDS,
            ),
        )

    def allocate_port(self, *, ttl_seconds: int | None = None) -> int:
        """在声明的固定端口窗口中以逻辑缓存原子申请首个空闲端口。"""
        for port in range(_PORT_MIN, _PORT_MAX + 1):
            if self.claim_port(port, ttl_seconds=ttl_seconds):
                return port
        raise RuntimeError("没有可用的 rendezvous 端口")

    def release_port(self, port: int) -> None:
        """释放端口声明；端口越界抛 ValueError。"""
        if isinstance(port, bool) or not _PORT_MIN <= int(port) <= _PORT_MAX:
            raise ValueError("rendezvous 端口无效")
        self.__cache.namespace("port_claim").delete(key=CacheKey({"port": int(port)}))

    def claim_member_ready(
        self,
        gang_id: str,
        member_id: str,
        *,
        ttl_seconds: int | None = None,
    ) -> bool:
        """原子登记成员 ready 去重标记；已登记返回 False。"""
        gang_text = self._identifier(gang_id, field="gang_id")
        member_text = self._identifier(member_id, field="member_id")
        return self.__cache.namespace("member_ready").add(
            key=CacheKey({"gang_id": gang_text, "member_id": member_text}),
            value=1,
            ttl_seconds=self._ttl(
                ttl_seconds,
                default=_MEMBER_READY_TTL_SECONDS,
                maximum=_MEMBER_READY_TTL_SECONDS,
            ),
        )


__all__ = ("RendezvousNamespaceStore",)
