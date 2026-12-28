"""持久化受管推理与工作区扩展的控制面事实。

这里不保存 API Key，也不执行任何上游 HTTP 调用；两者分别归 Secret Port 和
独立 Broker 数据面。所有选择与并发占用在同一 DataClient transaction 中完成。
"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Mapping

from src.plugin_sdk.data import (
    CreateRecord, DataClient, DataFilter, DataQuery, DataSort, PageDTO,
    RecordDTO, RecordKey, UpdateRecord,
)
from src.plugin_sdk.errors import PluginConflictError


def _record(value: object, label: str) -> dict[str, object]:
    """把记录 DTO 展开为含 id 与 version 的字典。"""
    if type(value) is not RecordDTO or value.relations:
        raise ValueError(f"{label} response is invalid")
    result = dict(value.fields)
    result["id"] = str(value.key.id)
    if value.version is not None:
        result["version"] = value.version
    return result


def _rows(value: object, label: str, maximum: int = 500) -> tuple[RecordDTO, ...]:
    """断言分页响应为单页且未超上限，返回其中的记录。"""
    if type(value) is not PageDTO or value.page != 1 or value.total != len(value.records) or value.total > maximum:
        raise ValueError(f"{label} response is invalid")
    return value.records


def _one(repository: Any, label: str, *filters: DataFilter) -> RecordDTO | None:
    """按过滤条件取唯一一条记录，无命中时返回 None。"""
    rows = _rows(repository.list(DataQuery(
        filters=filters, ordering=(DataSort("id"),), page=1, page_size=1,
    )), label, 1)
    return rows[0] if rows else None


def _version(value: RecordDTO, label: str) -> int:
    """读取记录版本号，缺失或非正整数时拒绝。"""
    if type(value.version) is not int or value.version < 1:
        raise ValueError(f"{label} version is invalid")
    return value.version


def _cost_microunits(
    provider: RecordDTO | None,
    model_id: object,
    input_tokens: int,
    output_tokens: int,
) -> int:
    """按管理员保存的单价计算费用，绝不接受 Broker/客户端自报费用。"""
    if provider is None or type(model_id) is not str:
        return 0
    pricing = provider.fields.get("pricing_json", {})
    if not isinstance(pricing, Mapping):
        return 0
    model_pricing = pricing.get(model_id)
    if not isinstance(model_pricing, Mapping):
        return 0
    input_rate = model_pricing.get("input_microunits_per_million")
    output_rate = model_pricing.get("output_microunits_per_million")
    if any(type(value) is not int or value < 0 for value in (input_rate, output_rate)):
        raise ValueError("inference provider pricing is invalid")
    return (
        (input_tokens * input_rate + 999_999) // 1_000_000
        + (output_tokens * output_rate + 999_999) // 1_000_000
    )


def _validate_usage_bounds(
    provider: RecordDTO | None,
    *,
    input_tokens: int,
    output_tokens: int,
    total_tokens: int,
) -> None:
    """拒绝超出已配置传输上限的伪造用量。"""
    if provider is None:
        raise ValueError("inference provider is unavailable")
    max_input = provider.fields.get("max_request_bytes")
    max_output = provider.fields.get("max_response_bytes")
    if (
        any(type(value) is not int or value < 1 for value in (max_input, max_output))
        or input_tokens > max_input
        or output_tokens > max_output
        or total_tokens > max_input + max_output
    ):
        raise ValueError("inference usage exceeds configured bounds")


class WorkspaceInferenceRepository:
    """受管推理与扩展治理的控制面仓储，覆盖服务商、凭据、池、会话与用量。"""

    __slots__ = ("__data",)

    def __init__(self, data: DataClient) -> None:
        """绑定数据客户端，类型不符立即拒绝。"""
        if type(data) is not DataClient:
            raise TypeError("data must be exact DataClient")
        self.__data = data

    def create_provider(self, values: dict[str, object], idempotency_key: str) -> dict[str, object]:
        """按幂等键创建推理服务商配置。"""
        row = self.__data.repository("WorkspaceInferenceProvider").create(
            CreateRecord(values), idempotency_key=idempotency_key,
        )
        return _record(row, "inference provider")

    def list_providers(self, *, active_only: bool) -> tuple[dict[str, object], ...]:
        """列出推理服务商，可按启用状态过滤并按名称排序。"""
        filters = (DataFilter("state", "eq", "active"),) if active_only else ()
        rows = _rows(self.__data.repository("WorkspaceInferenceProvider").list(DataQuery(
            filters=filters, ordering=(DataSort("name"), DataSort("id")), page=1, page_size=500,
        )), "inference providers")
        return tuple(_record(row, "inference provider") for row in rows)

    def get_provider(self, provider_id: str) -> dict[str, object] | None:
        """按标识读取单个服务商，不存在时返回 None。"""
        row = self.__data.repository("WorkspaceInferenceProvider").get(
            key=RecordKey(provider_id),
        )
        return None if row is None else _record(row, "inference provider")

    def update_provider(self, provider_id: str, values: dict[str, object], expected_version: int) -> dict[str, object]:
        """按期望版本号更新服务商配置。

        Args:
            provider_id: 服务商标识。
            values: 待更新字段。
            expected_version: 客户端持有的版本号。

        Returns:
            更新后的服务商字典。

        Raises:
            LookupError: 服务商不存在时抛出。
            RuntimeError: 版本号不匹配时抛出。
        """
        repository = self.__data.repository("WorkspaceInferenceProvider")
        current = repository.get(key=RecordKey(provider_id))
        if current is None:
            raise LookupError("provider not found")
        if _version(current, "provider") != expected_version:
            raise RuntimeError("provider version conflict")
        updated = repository.update(current.key, UpdateRecord(values), expected_version=expected_version)
        return _record(updated, "inference provider")

    def create_credential(self, values: dict[str, object], idempotency_key: str) -> dict[str, object]:
        """按幂等键创建凭据记录（只存引用，不存密钥明文）。"""
        row = self.__data.repository("WorkspaceInferenceCredential").create(
            CreateRecord(values), idempotency_key=idempotency_key,
        )
        return _record(row, "inference credential")

    def update_credential(self, credential_id: str, values: dict[str, object], expected_version: int) -> dict[str, object]:
        """按期望版本号更新凭据记录。

        Args:
            credential_id: 凭据标识。
            values: 待更新字段。
            expected_version: 客户端持有的版本号。

        Returns:
            更新后的凭据字典。

        Raises:
            LookupError: 凭据不存在时抛出。
            RuntimeError: 版本号不匹配时抛出。
        """
        repository = self.__data.repository("WorkspaceInferenceCredential")
        current = repository.get(key=RecordKey(credential_id))
        if current is None:
            raise LookupError("inference credential not found")
        if _version(current, "inference credential") != expected_version:
            raise RuntimeError("inference credential changed")
        return _record(repository.update(current.key, UpdateRecord(values), expected_version=expected_version), "inference credential")

    def get_credential_by_idempotency(self, idempotency_key: str) -> dict[str, object] | None:
        """按幂等键查找凭据记录，用于重放去重。"""
        row = _one(
            self.__data.repository("WorkspaceInferenceCredential"),
            "inference credential",
            DataFilter("idempotency_key", "eq", idempotency_key),
        )
        return None if row is None else _record(row, "inference credential")

    def list_credentials(self, *, provider_id: str | None, owner_user_id: int | None, platform_only: bool) -> tuple[dict[str, object], ...]:
        """列出凭据记录，可按服务商、归属用户或仅平台级过滤。"""
        filters: list[DataFilter] = []
        if provider_id:
            filters.append(DataFilter("provider_id", "eq", provider_id))
        if platform_only:
            filters.append(DataFilter("owner_kind", "eq", "platform"))
            filters.append(DataFilter("owner_user_id", "is_null", True))
        elif owner_user_id is not None:
            filters.append(DataFilter("owner_user_id", "eq", owner_user_id))
        rows = _rows(self.__data.repository("WorkspaceInferenceCredential").list(DataQuery(
            filters=tuple(filters), ordering=(DataSort("created_at"), DataSort("id")), page=1, page_size=500,
        )), "inference credentials")
        return tuple(_record(row, "inference credential") for row in rows)

    def create_pool_member(self, values: dict[str, object], idempotency_key: str) -> dict[str, object]:
        """按幂等键创建并发池成员，含优先级与速率上限。"""
        row = self.__data.repository("WorkspaceInferencePoolMember").create(
            CreateRecord(values), idempotency_key=idempotency_key,
        )
        return _record(row, "inference pool member")

    def list_pool_members(self, provider_id: str) -> tuple[dict[str, object], ...]:
        """列出指定服务商的并发池成员，按优先级排序。"""
        rows = _rows(self.__data.repository("WorkspaceInferencePoolMember").list(DataQuery(
            filters=(DataFilter("provider_id", "eq", provider_id),),
            ordering=(DataSort("priority"), DataSort("id")), page=1, page_size=500,
        )), "inference pool members")
        return tuple(_record(row, "inference pool member") for row in rows)

    def create_session(self, values: dict[str, object], idempotency_key: str) -> dict[str, object]:
        """按幂等键创建推理会话记录。"""
        row = self.__data.repository("WorkspaceInferenceSession").create(
            CreateRecord(values), idempotency_key=idempotency_key,
        )
        return _record(row, "inference session")

    def update_session(
        self,
        session_id: str,
        values: dict[str, object],
        expected_version: int,
    ) -> dict[str, object]:
        """按期望版本号更新推理会话。

        Args:
            session_id: 会话标识。
            values: 待更新字段。
            expected_version: 客户端持有的版本号。

        Returns:
            更新后的会话字典。

        Raises:
            LookupError: 会话不存在时抛出。
            RuntimeError: 版本号不匹配时抛出。
        """
        repository = self.__data.repository("WorkspaceInferenceSession")
        current = repository.get(key=RecordKey(session_id))
        if current is None:
            raise LookupError("inference session not found")
        if _version(current, "inference session") != expected_version:
            raise RuntimeError("inference session changed")
        return _record(
            repository.update(
                current.key,
                UpdateRecord(values),
                expected_version=expected_version,
            ),
            "inference session",
        )

    def active_session(
        self, *, workspace_id: str, owner_user_id: int, provider_id: str, model_id: str,
        credential_source: str | None,
    ) -> dict[str, object] | None:
        """在会话列表中查找匹配的服务商、模型与凭据来源的活跃会话。"""
        return next(
            (
                item for item in self.list_sessions(
                    workspace_id=workspace_id, owner_user_id=owner_user_id,
                )
                if item.get("provider_id") == provider_id
                and item.get("model_id") == model_id
                and (credential_source is None or item.get("credential_source") == credential_source)
                and item.get("state") == "active"
            ),
            None,
        )

    def list_sessions(self, *, workspace_id: str, owner_user_id: int | None) -> tuple[dict[str, object], ...]:
        """列出指定工作区的推理会话，可按归属用户过滤，按创建时间倒序。"""
        filters = [DataFilter("workspace_id", "eq", workspace_id)]
        if owner_user_id is not None:
            filters.append(DataFilter("owner_user_id", "eq", owner_user_id))
        rows = _rows(self.__data.repository("WorkspaceInferenceSession").list(DataQuery(
            filters=tuple(filters), ordering=(DataSort("created_at", "desc"), DataSort("id", "desc")), page=1, page_size=500,
        )), "inference sessions")
        return tuple(_record(row, "inference session") for row in rows)

    def list_all_sessions(self) -> tuple[dict[str, object], ...]:
        """列出全部推理会话，按创建时间倒序。"""
        rows = _rows(self.__data.repository("WorkspaceInferenceSession").list(DataQuery(
            filters=(), ordering=(DataSort("created_at", "desc"), DataSort("id", "desc")), page=1, page_size=500,
        )), "inference sessions")
        return tuple(_record(row, "inference session") for row in rows)

    def list_usage(self, *, workspace_id: str | None, owner_user_id: int | None) -> tuple[dict[str, object], ...]:
        """列出用量记录，可按工作区与归属用户过滤。"""
        filters: list[DataFilter] = []
        if workspace_id:
            filters.append(DataFilter("workspace_id", "eq", workspace_id))
        if owner_user_id is not None:
            filters.append(DataFilter("owner_user_id", "eq", owner_user_id))
        rows = _rows(self.__data.repository("WorkspaceInferenceUsage").list(DataQuery(
            filters=tuple(filters), ordering=(DataSort("created_at", "desc"), DataSort("id", "desc")), page=1, page_size=500,
        )), "inference usage")
        return tuple(_record(row, "inference usage") for row in rows)

    def list_all_usage(self) -> tuple[dict[str, object], ...]:
        """列出全部用量记录，按创建时间倒序。"""
        rows = _rows(self.__data.repository("WorkspaceInferenceUsage").list(DataQuery(
            filters=(), ordering=(DataSort("created_at", "desc"), DataSort("id", "desc")), page=1, page_size=500,
        )), "inference usage")
        return tuple(_record(row, "inference usage") for row in rows)

    def upsert_policy(self, values: dict[str, object], idempotency_key: str) -> dict[str, object]:
        """写入或推进项目级扩展策略；已存在时递增修订号。

        Args:
            values: 策略字段，project_id 为 None 表示全局默认策略。
            idempotency_key: 新建时的幂等键。

        Returns:
            写入后的策略字典。

        Raises:
            ValueError: 分页响应形态不合契约时抛出。
        """
        project_id = values["project_id"]
        filters = (DataFilter("project_id", "is_null", True),) if project_id is None else (
            DataFilter("project_id", "eq", str(project_id)),
        )
        existing = _one(
            self.__data.repository("WorkspaceExtensionPolicy"),
            "extension policy",
            *filters,
        )
        if existing is not None:
            revision = _version(existing, "extension policy")
            updated = self.__data.repository("WorkspaceExtensionPolicy").update(
                existing.key,
                UpdateRecord({
                    "revision": revision + 1,
                    "state": values["state"],
                    "extensions_json": values["extensions_json"],
                }),
                expected_version=revision,
            )
            return _record(updated, "extension policy")
        row = self.__data.repository("WorkspaceExtensionPolicy").create(
            CreateRecord(values), idempotency_key=idempotency_key,
        )
        return _record(row, "extension policy")

    def create_source(self, values: dict[str, object], idempotency_key: str) -> dict[str, object]:
        """按幂等键创建扩展来源。"""
        row = self.__data.repository("WorkspaceExtensionSource").create(
            CreateRecord(values), idempotency_key=idempotency_key,
        )
        return _record(row, "extension source")

    def list_sources(self, *, active_only: bool) -> tuple[dict[str, object], ...]:
        """列出扩展来源，可按启用状态过滤并按名称排序。"""
        filters = (DataFilter("state", "eq", "active"),) if active_only else ()
        rows = _rows(self.__data.repository("WorkspaceExtensionSource").list(DataQuery(
            filters=filters, ordering=(DataSort("name"), DataSort("id")), page=1, page_size=500,
        )), "extension sources")
        return tuple(_record(row, "extension source") for row in rows)

    def list_policies(self) -> tuple[dict[str, object], ...]:
        """列出全部扩展策略，按项目排序。"""
        rows = _rows(self.__data.repository("WorkspaceExtensionPolicy").list(DataQuery(
            filters=(), ordering=(DataSort("project_id"), DataSort("id")), page=1, page_size=500,
        )), "extension policies")
        return tuple(_record(row, "extension policy") for row in rows)

    def get_policy(self, policy_id: str) -> dict[str, object] | None:
        """按标识读取单个扩展策略，不存在时返回 None。"""
        row = self.__data.repository("WorkspaceExtensionPolicy").get(
            key=RecordKey(policy_id),
        )
        return None if row is None else _record(row, "extension policy")

    def create_installation(self, values: dict[str, object], idempotency_key: str) -> dict[str, object]:
        """按幂等键创建扩展安装记录。"""
        row = self.__data.repository("WorkspaceExtensionInstallation").create(
            CreateRecord(values), idempotency_key=idempotency_key,
        )
        return _record(row, "extension installation")

    def get_installation(self, installation_id: str) -> dict[str, object] | None:
        """按标识读取单个扩展安装记录，不存在时返回 None。"""
        row = self.__data.repository("WorkspaceExtensionInstallation").get(
            key=RecordKey(installation_id),
        )
        return None if row is None else _record(row, "extension installation")

    def update_installation(
        self,
        installation_id: str,
        *,
        state: str,
        error_code: str,
        applied_at: datetime | None,
        expected_version: int,
    ) -> dict[str, object]:
        """按期望版本号推进扩展安装状态，并同步版本锁。

        Args:
            installation_id: 安装记录标识。
            state: 目标状态。
            error_code: 错误码。
            applied_at: 生效时刻，未生效时为 None。
            expected_version: 客户端持有的版本号。

        Returns:
            更新后的安装记录字典。

        Raises:
            LookupError: 安装记录不存在时抛出。
            RuntimeError: 版本号不匹配时抛出。
        """
        repository = self.__data.repository("WorkspaceExtensionInstallation")
        row = repository.get(key=RecordKey(installation_id))
        if row is None:
            raise LookupError("extension installation not found")
        if _version(row, "extension installation") != expected_version:
            raise RuntimeError("extension installation changed")
        updated = repository.update(
            row.key,
            UpdateRecord({
                "state": state,
                "error_code": error_code,
                "applied_at": applied_at,
                "version_lock": expected_version + 1,
            }),
            expected_version=expected_version,
        )
        return _record(updated, "extension installation")

    def list_installations(self, *, workspace_id: str) -> tuple[dict[str, object], ...]:
        """列出指定工作区的扩展安装记录，按扩展标识排序。"""
        rows = _rows(self.__data.repository("WorkspaceExtensionInstallation").list(DataQuery(
            filters=(DataFilter("workspace_id", "eq", workspace_id),),
            ordering=(DataSort("extension_id"), DataSort("id")), page=1, page_size=500,
        )), "extension installations")
        return tuple(_record(row, "extension installation") for row in rows)

    def reserve_run(self, values: dict[str, object], *, now: datetime, lease_seconds: int) -> dict[str, object]:
        """串行化 provider/member 槽位后创建 run + reservation。

        ``DataTransaction`` 本身不保证两个计数查询之间会锁住同一个 provider。
        先以 CAS 空更新取得 provider（以及可选 pool member）的行锁；版本竞争
        会回滚并从头重试，因此不会出现两个事务都读到未满后同时超配。
        """
        for _attempt in range(4):
            try:
                return self.__reserve_run_once(values, now=now, lease_seconds=lease_seconds)
            except PluginConflictError:
                continue
        raise RuntimeError("inference reservation contention")

    def __reserve_run_once(self, values: dict[str, object], *, now: datetime, lease_seconds: int) -> dict[str, object]:
        """在单个事务内完成槽位校验、run 创建与预留登记。"""
        with self.__data.transaction() as transaction:
            provider_repository = transaction.repository("WorkspaceInferenceProvider")
            provider = provider_repository.get(
                key=RecordKey(str(values["provider_id"]))
            )
            if provider is None or provider.fields.get("state") != "active":
                raise LookupError("provider unavailable")
            # SDK 的更新路径在同一事务内使用 SELECT ... FOR UPDATE。
            # 它同时推进 config_revision，使并发的过期准入重试整条选择与计数路径。
            provider = provider_repository.update(
                provider.key, UpdateRecord({}), expected_version=_version(provider, "provider"),
            )
            provider_limit = provider.fields.get("max_concurrency")
            if type(provider_limit) is not int or provider_limit < 1:
                raise ValueError("provider concurrency is invalid")
            member_id = values.get("pool_member_id")
            member_limit = None
            if member_id is not None:
                member_repository = transaction.repository("WorkspaceInferencePoolMember")
                member = member_repository.get(key=RecordKey(str(member_id)))
                if member is None or member.fields.get("state") != "active":
                    raise LookupError("pool member unavailable")
                member = member_repository.update(
                    member.key, UpdateRecord({}), expected_version=_version(member, "pool member"),
                )
                member_limit = member.fields.get("max_concurrency")
                if type(member_limit) is not int or member_limit < 1:
                    raise ValueError("pool member concurrency is invalid")
                cooldown_until = member.fields.get("cooldown_until")
                if isinstance(cooldown_until, datetime) and cooldown_until > now:
                    raise RuntimeError("inference pool member is cooling down")
            active_filters = (DataFilter("state", "eq", "reserved"), DataFilter("expires_at", "gte", now))
            reservations = transaction.repository("WorkspaceInferenceReservation")
            provider_active = reservations.count(DataQuery(
                filters=active_filters + (DataFilter("provider_id", "eq", str(values["provider_id"])),),
            ))
            if type(provider_active) is not int or provider_active >= provider_limit:
                raise RuntimeError("provider concurrency exhausted")
            if member_id is not None:
                member_active = reservations.count(DataQuery(
                    filters=active_filters + (DataFilter("pool_member_id", "eq", str(member_id)),),
                ))
                if type(member_active) is not int or member_active >= member_limit:
                    raise RuntimeError("pool member concurrency exhausted")
                window_started = now - timedelta(seconds=60)
                run_repository = transaction.repository("WorkspaceInferenceRun")
                recent_runs = run_repository.count(DataQuery(filters=(
                    DataFilter("pool_member_id", "eq", str(member_id)),
                    DataFilter("created_at", "gte", window_started),
                )))
                rpm_limit = member.fields.get("rpm_limit")
                if type(rpm_limit) is not int or rpm_limit < 0:
                    raise ValueError("pool member RPM limit is invalid")
                if rpm_limit and (type(recent_runs) is not int or recent_runs >= rpm_limit):
                    raise RuntimeError("inference pool member RPM limit exhausted")
                tpm_limit = member.fields.get("tpm_limit")
                if type(tpm_limit) is not int or tpm_limit < 0:
                    raise ValueError("pool member TPM limit is invalid")
                if tpm_limit:
                    usage_repository = transaction.repository("WorkspaceInferenceUsage")
                    recent = run_repository.list(DataQuery(filters=(
                        DataFilter("pool_member_id", "eq", str(member_id)),
                        DataFilter("created_at", "gte", window_started),
                    ), ordering=(DataSort("created_at", "desc"), DataSort("id")), page=1, page_size=500))
                    if not isinstance(recent, PageDTO) or recent.page != 1 or recent.total != len(recent.records):
                        raise ValueError("inference recent runs response is invalid")
                    token_total = 0
                    for recent_run in recent.records:
                        usage_page = usage_repository.list(DataQuery(
                            filters=(DataFilter("run_id", "eq", str(recent_run.key.id)),),
                            ordering=(DataSort("id"),), page=1, page_size=1,
                        ))
                        if not isinstance(usage_page, PageDTO) or usage_page.total > 1:
                            raise ValueError("inference usage response is invalid")
                        if usage_page.records:
                            value = usage_page.records[0].fields.get("total_tokens", 0)
                            if type(value) is not int or value < 0:
                                raise ValueError("inference usage total is invalid")
                            token_total += value
                    if token_total >= tpm_limit:
                        raise RuntimeError("inference pool member TPM limit exhausted")
            run = transaction.repository("WorkspaceInferenceRun").create(
                CreateRecord(values), idempotency_key=str(values["idempotency_key"]),
            )
            record = _record(run, "inference run")
            reservation = reservations.create(CreateRecord({
                "run_id": record["id"], "provider_id": values["provider_id"],
                "pool_member_id": member_id, "credential_id": values["credential_id"],
                "owner_user_id": values["owner_user_id"], "state": "reserved",
                "expires_at": now.replace(microsecond=0) + timedelta(seconds=lease_seconds),
            }), idempotency_key=f"inference-reservation:{record['id']}")
            record["reservation_id"] = str(reservation.key.id)
            return record

    def run_with_reservation(self, run_id: str) -> tuple[dict[str, object], dict[str, object]]:
        """读取运行记录及其预留记录。

        Args:
            run_id: 运行标识。

        Returns:
            二元组：运行记录字典与预留记录字典。

        Raises:
            LookupError: 运行或预留记录不可用时抛出。
        """
        run = self.__data.repository("WorkspaceInferenceRun").get(key=RecordKey(run_id))
        reservation = _one(
            self.__data.repository("WorkspaceInferenceReservation"),
            "inference reservation", DataFilter("run_id", "eq", run_id),
        )
        if run is None or reservation is None:
            raise LookupError("inference run is unavailable")
        return _record(run, "inference run"), _record(reservation, "inference reservation")

    def settle_run(
        self, *, run_id: str, usage: dict[str, int], outcome: str, now: datetime,
    ) -> dict[str, object]:
        """结算运行：释放预留、落用量与费用，必要时给池成员加冷却。

        Args:
            run_id: 运行标识。
            usage: 用量字段，含输入、输出与总 token 数。
            outcome: 结算结论，限 completed、timeout、client_disconnect、
                upstream_error、response_limit、usage_invalid。
            now: 结算时刻。

        Returns:
            结算后的运行记录字典。

        Raises:
            ValueError: 结论或用量字段非法、超出配置上限时抛出。
            LookupError: 运行或预留记录不可用时抛出。
        """
        if outcome not in {"completed", "timeout", "client_disconnect", "upstream_error", "response_limit", "usage_invalid"}:
            raise ValueError("inference outcome is invalid")
        with self.__data.transaction() as transaction:
            run_repository = transaction.repository("WorkspaceInferenceRun")
            run = run_repository.get(key=RecordKey(run_id))
            reservation_repository = transaction.repository("WorkspaceInferenceReservation")
            reservation = _one(reservation_repository, "inference reservation", DataFilter("run_id", "eq", run_id))
            if run is None or reservation is None:
                raise LookupError("inference run is unavailable")
            run_fields = run.fields
            if run_fields.get("state") in {"completed", "failed"}:
                return _record(run, "inference run")
            run_version = _version(run, "inference run")
            reservation_version = _version(reservation, "inference reservation")
            state = "completed" if outcome == "completed" else "failed"
            updated_run = run_repository.update(
                run.key,
                UpdateRecord({
                    "state": state, "completed_at": now,
                    "error_code": "" if state == "completed" else outcome,
                }),
                expected_version=run_version,
            )
            reservation_repository.update(
                reservation.key,
                UpdateRecord({"state": "released", "released_at": now}),
                expected_version=reservation_version,
            )
            if state == "completed":
                input_tokens = usage.get("input_tokens", 0)
                output_tokens = usage.get("output_tokens", 0)
                total_tokens = usage.get("total_tokens", input_tokens + output_tokens)
                provider = transaction.repository("WorkspaceInferenceProvider").get(
                    key=RecordKey(str(run_fields["provider_id"]))
                )
                cost = _cost_microunits(
                    provider,
                    run_fields.get("model_id"),
                    input_tokens,
                    output_tokens,
                )
                provider_usage_id = usage.get("provider_usage_id", "")
                if (
                    any(type(value) is not int or value < 0 for value in (input_tokens, output_tokens, total_tokens, cost))
                    or total_tokens != input_tokens + output_tokens
                    or type(provider_usage_id) is not str or len(provider_usage_id) > 160
                ):
                    raise ValueError("inference usage is invalid")
                _validate_usage_bounds(
                    provider,
                    input_tokens=input_tokens,
                    output_tokens=output_tokens,
                    total_tokens=total_tokens,
                )
                transaction.repository("WorkspaceInferenceUsage").create(
                    CreateRecord({
                        "run_id": run_id, "workspace_id": run_fields["workspace_id"],
                        "project_id": run_fields["project_id"], "owner_user_id": run_fields["owner_user_id"],
                        "provider_id": run_fields["provider_id"], "input_tokens": input_tokens,
                        "output_tokens": output_tokens, "total_tokens": total_tokens,
                        "cost_microunits": cost, "provider_usage_id": provider_usage_id,
                        "attempt": run_fields["attempt"],
                    }),
                    idempotency_key=f"inference-usage:{run_id}:{run_fields['attempt']}",
                )
            pool_member_id = reservation.fields.get("pool_member_id")
            if pool_member_id is not None and outcome in {"timeout", "upstream_error"}:
                member_repository = transaction.repository("WorkspaceInferencePoolMember")
                member = member_repository.get(key=RecordKey(str(pool_member_id)))
                if member is not None and member.fields.get("state") == "active":
                    member_version = _version(member, "pool member")
                    member_repository.update(
                        member.key,
                        UpdateRecord({"cooldown_until": now + timedelta(seconds=30)}),
                        expected_version=member_version,
                    )
            return _record(updated_run, "inference run")


__all__ = ("WorkspaceInferenceRepository",)
