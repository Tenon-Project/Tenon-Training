"""在已认证的 code-server 权威下管理 Renderer 的成员资格与退役。"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Mapping
from uuid import UUID


class RendererLifecycleError(ValueError):
    """Renderer 生命周期状态机拒绝某次状态变更时抛出的错误。"""


# Renderer 与会话代次的数量上限。
_MAXIMUM_RENDERERS = 128
_MAXIMUM_GENERATIONS = 128
# 代次事件的必需字段集合。
_GENERATION_FIELDS = frozenset({
    "renderer_id", "management_id", "generation", "extension_id", "session_id",
})


def _uuid(value: object) -> str:
    """校验取值是规范书写的 UUID 字符串。

    Args:
        value: 待校验取值。

    Returns:
        规范形式的小写 UUID 字符串。

    Raises:
        RendererLifecycleError: 取值非字符串、无法解析或不是规范写法。
    """
    if not isinstance(value, str):
        raise RendererLifecycleError("invalid renderer identity")
    try:
        result = str(UUID(value))
    except ValueError as error:
        raise RendererLifecycleError("invalid renderer identity") from error
    if result != value:
        raise RendererLifecycleError("invalid renderer identity")
    return result


def _number(value: object) -> int:
    """校验代次序号是 1 到上限之间的整数。

    Args:
        value: 待校验取值。

    Returns:
        原样返回的整数。

    Raises:
        RendererLifecycleError: 取值非整数或越界。
    """
    if type(value) is not int or not 1 <= value <= _MAXIMUM_GENERATIONS:
        raise RendererLifecycleError("invalid renderer generation")
    return value


def generation_key(payload: Mapping[str, object]) -> tuple[str, str, int, str, str]:
    """从事件载荷推导代次的唯一键。

    Args:
        payload: 含 renderer_id、management_id、generation、extension_id、session_id 的载荷。

    Returns:
        (renderer_id, management_id, generation, extension_id, session_id) 五元组。

    Raises:
        RendererLifecycleError: 任一标识不是规范 UUID，或代次序号越界。
    """
    return (
        _uuid(payload.get("renderer_id")), _uuid(payload.get("management_id")),
        _number(payload.get("generation")), _uuid(payload.get("extension_id")),
        _uuid(payload.get("session_id")),
    )


@dataclass
class _Generation:
    """单个 Renderer 代次的状态机记录。"""

    key: tuple[str, str, int, str, str]
    bound: bool = False
    process_identity: tuple[int, int] | None = None
    extension_ready: bool = False
    server_ready: bool = False
    quiesced: bool = False
    fenced: bool = False
    final_clean: bool = False
    final_after_quiesce: bool = False


@dataclass
class _Renderer:
    """单个 Renderer 的成员记录，含其全部代次与终态标记。"""

    management_id: str
    generations: list[_Generation] = field(default_factory=list)
    terminal: bool = False
    retired: bool = False


class RendererLifecycle:
    """只在经内核绑定的服务端对端校验通过后，才变更服务端事实。"""

    def __init__(self) -> None:
        """初始化空的 Renderer、会话、扩展与管理标识登记表。"""
        self._renderers: dict[str, _Renderer] = {}
        self._sessions: dict[str, _Generation] = {}
        self._extension_ids: set[str] = set()
        self._management_ids: set[str] = set()
        self._retired_sessions: set[str] = set()

    def server_event(self, payload: Mapping[str, object]) -> None:
        """处理来自可信服务端的事件，推进 Renderer 与代次状态机。

        支持 renderer_open、renderer_terminal 与四类 generation_* 事件；字段集合、
        身份绑定、容量上限与终态约束任一不满足即拒绝。

        Args:
            payload: 事件载荷。

        Raises:
            RendererLifecycleError: 事件类型不受支持、字段集合不符、身份或容量冲突、
                终态证明不完整，或进程绑定与已记录值不同。
        """
        event = payload.get("event")
        if event == "renderer_open":
            if set(payload) != {"event", "renderer_id", "management_id"}:
                raise RendererLifecycleError("invalid renderer event")
            rid, mid = _uuid(payload["renderer_id"]), _uuid(payload["management_id"])
            existing = self._renderers.get(rid)
            if existing is not None:
                if existing.management_id == mid and not existing.terminal and not existing.retired:
                    return
                raise RendererLifecycleError("renderer identity already bound")
            if len(self._renderers) >= _MAXIMUM_RENDERERS or mid in self._management_ids:
                raise RendererLifecycleError("renderer capacity or identity conflict")
            self._renderers[rid] = _Renderer(mid)
            self._management_ids.add(mid)
            return

        if event == "renderer_terminal":
            if (
                set(payload) != {"event", "renderer_id", "management_id", "modified_count",
                                 "working_copies_complete", "terminal"}
                or type(payload.get("modified_count")) is not int
                or payload["modified_count"] != 0
                or payload.get("working_copies_complete") is not True
                or payload.get("terminal") is not True
            ):
                raise RendererLifecycleError("renderer terminal proof is incomplete")
            rid, mid = _uuid(payload["renderer_id"]), _uuid(payload["management_id"])
            renderer = self._renderers.get(rid)
            if renderer is None or renderer.management_id != mid:
                raise RendererLifecycleError("renderer management binding differs")
            renderer.terminal = True
            return

        if event not in {"generation_open", "generation_process", "generation_quiesced", "generation_fenced", "generation_ready"}:
            raise RendererLifecycleError("renderer event unsupported")
        fields = _GENERATION_FIELDS | {"event"}
        if event == "generation_process":
            fields |= {"process_id", "process_started"}
        if set(payload) != fields:
            raise RendererLifecycleError("invalid renderer generation event")
        key = generation_key(payload)
        rid, mid, number, extension_id, session = key
        renderer = self._renderers.get(rid)
        if renderer is None or renderer.management_id != mid:
            raise RendererLifecycleError("renderer management binding differs")
        if event == "generation_open":
            if renderer.terminal or renderer.retired:
                raise RendererLifecycleError("renderer terminal")
            if number <= len(renderer.generations):
                if renderer.generations[number - 1].key == key:
                    return
                raise RendererLifecycleError("generation identity conflict")
            if (
                number != len(renderer.generations) + 1
                or len(self._sessions) >= _MAXIMUM_GENERATIONS
                or session in self._sessions or extension_id in self._extension_ids
            ):
                raise RendererLifecycleError("generation capacity or identity conflict")
            g = _Generation(key)
            renderer.generations.append(g)
            self._sessions[session] = g
            self._extension_ids.add(extension_id)
            return

        g = self._sessions.get(session)
        if g is None or g.key != key:
            raise RendererLifecycleError("renderer generation binding differs")
        if event == "generation_process":
            pid, started = payload["process_id"], payload["process_started"]
            if (
                renderer.terminal or g.fenced
                or type(pid) is not int or not 1 <= pid <= 2**31 - 1
                or type(started) is not int or started < 1
                or (g.process_identity is not None and g.process_identity != (pid, started))
            ):
                raise RendererLifecycleError("renderer process binding differs")
            g.process_identity = (pid, started)
        elif event == "generation_quiesced":
            g.quiesced = True
        elif event == "generation_fenced":
            g.fenced = True
        elif event == "generation_ready":
            if g.fenced or renderer.terminal:
                raise RendererLifecycleError("renderer generation terminal")
            g.server_ready = True

    def expected_process(self, payload: Mapping[str, object]) -> tuple[int, int]:
        """返回该代次已被权威记录的服务端进程身份。

        Args:
            payload: 含代次标识的载荷。

        Returns:
            (进程 PID, 进程启动时间) 二元组。

        Raises:
            RendererLifecycleError: 会话不存在、已 fenced、Renderer 已终态，或尚未记录进程身份。
        """
        key = generation_key(payload)
        g = self._sessions.get(key[-1])
        renderer = self._renderers.get(key[0])
        if (
            g is None or g.key != key or g.fenced or renderer is None
            or renderer.terminal or g.process_identity is None
        ):
            raise RendererLifecycleError("renderer session authority unavailable")
        return g.process_identity

    def bind_session(self, payload: Mapping[str, object]) -> None:
        """在内核校验通过后把该代次会话标记为已绑定。

        Args:
            payload: 含代次标识的载荷。

        Raises:
            RendererLifecycleError: 会话权威不可用。
        """
        self.expected_process(payload)
        self._sessions[generation_key(payload)[-1]].bound = True

    def has_session(self, session: str) -> bool:
        """判断会话是否仍在登记表中。"""
        return session in self._sessions

    def session_ready(self, session: str) -> None:
        """把已绑定且未 fenced 的会话标记为扩展就绪。

        Args:
            session: 会话 ID。

        Raises:
            RendererLifecycleError: 会话不存在、未绑定或已 fenced。
        """
        g = self._sessions.get(session)
        if g is None or not g.bound or g.fenced:
            raise RendererLifecycleError("renderer session unavailable")
        g.extension_ready = True

    def session_final_clean(self, session: str) -> None:
        """记录会话的最终清理完成；仅在已静默过时同时标记静默后终清。

        Args:
            session: 会话 ID。

        Raises:
            RendererLifecycleError: 会话不存在或未绑定。
        """
        g = self._sessions.get(session)
        if g is None or not g.bound:
            raise RendererLifecycleError("renderer session unavailable")
        g.final_clean = True
        g.final_after_quiesce = g.final_after_quiesce or g.quiesced

    def session_reconnected(self, session: str) -> None:
        """会话重连后作废此前的离开候选标记与扩展就绪状态。

        Args:
            session: 会话 ID。

        Raises:
            RendererLifecycleError: 会话不存在或已 fenced。
        """
        g = self._sessions.get(session)
        if g is None or g.fenced:
            raise RendererLifecycleError("renderer session unavailable")
        # 任何新的扩展 socket 都会作废此前的离开候选判定。
        g.final_clean = False
        g.final_after_quiesce = False
        g.extension_ready = False

    def retire_disconnected(self, disconnected: set[str]) -> set[str]:
        """按断开集合筛选可退役的会话，并写回退役登记表。

        终态 Renderer 要求全部代次都已绑定、fenced、最终清理且处于断开或已退役；
        非终态 Renderer 只有在最新代次已就绪活跃时，才退役更旧的静默终清代次。

        Args:
            disconnected: 当前已断开的会话 ID 集合。

        Returns:
            本次判定为可退役的会话 ID 集合。
        """
        retired: set[str] = set()
        for renderer in self._renderers.values():
            if renderer.retired:
                continue
            generations = renderer.generations
            if renderer.terminal:
                # 只有可信服务端的已认证终态工作副本证明，加上已 fenced 且最终清理
                # 干净的精确代次，才允许退役。
                if generations and all(
                    g.bound and g.fenced and g.final_clean
                    and (g.key[-1] in disconnected or g.key[-1] in self._retired_sessions)
                    for g in generations
                ):
                    retired.update(g.key[-1] for g in generations if g.key[-1] in disconnected)
                    renderer.retired = True
                continue
            if not generations:
                continue
            successor = generations[-1]
            if not successor.bound or not successor.extension_ready or not successor.server_ready or successor.fenced:
                continue
            for old in generations[:-1]:
                if old.bound and old.fenced and old.quiesced and old.final_after_quiesce and old.key[-1] in disconnected:
                    retired.add(old.key[-1])
        self._retired_sessions.update(retired)
        return retired

    def complete(self, actual_sessions: set[str]) -> bool:
        """判断全部未退役 Renderer 的活跃代次是否都已绑定且真实存在。

        Args:
            actual_sessions: 实际在线的会话 ID 集合。

        Returns:
            全部满足返回 True；存在终态、无代次、未绑定、已 fenced 或不在实际集合中的代次时返回 False。
        """
        for renderer in self._renderers.values():
            if renderer.retired:
                continue
            if renderer.terminal or not renderer.generations:
                return False
            for g in renderer.generations:
                if g.key[-1] in self._retired_sessions:
                    continue
                if not g.bound or g.key[-1] not in actual_sessions or g.fenced:
                    return False
        return True

    @property
    def confirmed_retirement(self) -> bool:
        """是否已有至少一个 Renderer 被确认退役。"""
        return any(r.retired for r in self._renderers.values())
