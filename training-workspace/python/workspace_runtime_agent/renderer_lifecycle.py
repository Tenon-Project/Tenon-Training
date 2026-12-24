"""Renderer membership and retirement under an authenticated code-server authority."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Mapping
from uuid import UUID


class RendererLifecycleError(ValueError):
    pass


_MAXIMUM_RENDERERS = 128
_MAXIMUM_GENERATIONS = 128
_GENERATION_FIELDS = frozenset({
    "renderer_id", "management_id", "generation", "extension_id", "session_id",
})


def _uuid(value: object) -> str:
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
    if type(value) is not int or not 1 <= value <= _MAXIMUM_GENERATIONS:
        raise RendererLifecycleError("invalid renderer generation")
    return value


def generation_key(payload: Mapping[str, object]) -> tuple[str, str, int, str, str]:
    return (
        _uuid(payload.get("renderer_id")), _uuid(payload.get("management_id")),
        _number(payload.get("generation")), _uuid(payload.get("extension_id")),
        _uuid(payload.get("session_id")),
    )


@dataclass
class _Generation:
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
    management_id: str
    generations: list[_Generation] = field(default_factory=list)
    terminal: bool = False
    retired: bool = False


class RendererLifecycle:
    """Only mutate server facts after the kernel-bound server peer is verified."""

    def __init__(self) -> None:
        self._renderers: dict[str, _Renderer] = {}
        self._sessions: dict[str, _Generation] = {}
        self._extension_ids: set[str] = set()
        self._management_ids: set[str] = set()
        self._retired_sessions: set[str] = set()

    def server_event(self, payload: Mapping[str, object]) -> None:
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
        self.expected_process(payload)
        self._sessions[generation_key(payload)[-1]].bound = True

    def has_session(self, session: str) -> bool:
        return session in self._sessions

    def session_ready(self, session: str) -> None:
        g = self._sessions.get(session)
        if g is None or not g.bound or g.fenced:
            raise RendererLifecycleError("renderer session unavailable")
        g.extension_ready = True

    def session_final_clean(self, session: str) -> None:
        g = self._sessions.get(session)
        if g is None or not g.bound:
            raise RendererLifecycleError("renderer session unavailable")
        g.final_clean = True
        g.final_after_quiesce = g.final_after_quiesce or g.quiesced

    def session_reconnected(self, session: str) -> None:
        g = self._sessions.get(session)
        if g is None or g.fenced:
            raise RendererLifecycleError("renderer session unavailable")
        # Any new extension socket invalidates an earlier departure candidate.
        g.final_clean = False
        g.final_after_quiesce = False
        g.extension_ready = False

    def retire_disconnected(self, disconnected: set[str]) -> set[str]:
        retired: set[str] = set()
        for renderer in self._renderers.values():
            if renderer.retired:
                continue
            generations = renderer.generations
            if renderer.terminal:
                # Only the trusted server's authenticated terminal working-copy
                # proof plus a fenced, final-clean exact generation can retire.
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
        return any(r.retired for r in self._renderers.values())
