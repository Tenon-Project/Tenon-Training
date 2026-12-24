"""Declared persistence for registered models, versions, metadata, and promotions."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import datetime, timezone

from src.plugin_sdk.data import (
    AtomicUpdate, CreateRecord, DataFilter, DataQuery, DataSort, RecordKey, UpdateRecord,
)
from src.plugin_sdk.errors import PluginConflictError


_MODEL_FIELDS = (
    "project_id", "name", "description", "owner_user_id", "visibility", "archived",
    "version_sequence", "created_at", "updated_at", "version", "idempotency_key",
)
_VERSION_FIELDS = (
    "registered_model_id", "project_id", "version", "source_run_id", "source_job_id",
    "source_artifact_id", "source_model_version_id", "status", "stage", "description",
    "object_key", "lineage_json", "created_by_user_id", "created_at", "updated_at",
    "row_version", "idempotency_key",
)
_ALIAS_FIELDS = (
    "registered_model_id", "project_id", "alias", "version_id", "updated_by_user_id",
    "created_at", "updated_at", "version", "idempotency_key",
)
_SIGNATURE_FIELDS = (
    "version_id", "project_id", "inputs_json", "outputs_json", "params_json",
    "examples_artifact_id", "created_by_user_id", "updated_by_user_id", "created_at",
    "updated_at", "version", "idempotency_key",
)
_CARD_FIELDS = (
    "version_id", "project_id", "body_md", "risks_json", "intended_use_json",
    "limitations_json", "updated_by_user_id", "created_at", "updated_at", "version",
    "idempotency_key",
)
_PROMOTION_FIELDS = (
    "version_id", "registered_model_id", "project_id", "from_stage", "to_stage", "state",
    "reason", "requested_by_user_id", "approved_by_user_id", "approval_id",
    "idempotency_key", "resolved_at", "created_at", "updated_at", "version",
    "write_idempotency_key",
)
_GATE_FIELDS = ("project_id", "touched_at", "version", "idempotency_key")


def _key(prefix: str, *values: object) -> str:
    digest = hashlib.sha256("\0".join(str(value) for value in values).encode()).hexdigest()
    return f"{prefix}:{digest}"


def _time(value):
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        return value
    return datetime.fromisoformat(str(value).replace("Z", "+00:00"))


def _one(repository, filters, fields, *, ordering=()):
    page = repository.list(DataQuery(
        filters=tuple(filters), ordering=tuple(ordering), page_size=1, select=tuple(fields),
    ))
    return page.records[0] if page.records else None


def _all(repository, *, filters=(), ordering=(), fields=(), max_rows=10_000):
    rows = []
    page_no = 1
    while True:
        page = repository.list(DataQuery(
            filters=tuple(filters), ordering=tuple(ordering), page=page_no,
            page_size=min(500, max_rows - len(rows)), select=tuple(fields),
        ))
        rows.extend(page.records)
        if len(rows) >= page.total:
            return tuple(rows)
        if len(rows) >= max_rows:
            raise ValueError(f"模型注册表声明式读取超过上限 {max_rows}")
        page_no += 1


@dataclass(frozen=True, slots=True)
class RegisteredModelRecord:
    id: str
    project_id: str
    name: str
    description: str
    owner_user_id: int
    visibility: str
    archived: bool
    version_sequence: int
    created_at: datetime | None
    updated_at: datetime | None
    version: int

    @classmethod
    def from_dto(cls, value):
        fields = value.fields
        if set(fields) != set(_MODEL_FIELDS) or fields["version"] != value.version:
            raise ValueError("RegisteredModel Host 返回字段无效")
        return cls(
            str(value.key.id), str(fields["project_id"]), str(fields["name"]),
            str(fields["description"] or ""), int(fields["owner_user_id"]),
            str(fields["visibility"]), bool(fields["archived"]),
            int(fields["version_sequence"]), _time(fields["created_at"]),
            _time(fields["updated_at"]), value.version,
        )


@dataclass(frozen=True, slots=True)
class RegisteredModelVersionRecord:
    id: str
    registered_model_id: str
    project_id: str
    version: int
    source_run_id: str | None
    source_job_id: str | None
    source_artifact_id: str | None
    source_model_version_id: str | None
    status: str
    stage: str
    description: str
    object_key: str
    lineage_json: dict
    created_by_user_id: int
    created_at: datetime | None
    updated_at: datetime | None
    row_version: int

    @classmethod
    def from_dto(cls, value):
        fields = value.fields
        if set(fields) != set(_VERSION_FIELDS) or fields["row_version"] != value.version:
            raise ValueError("RegisteredModelVersion Host 返回字段无效")
        if not isinstance(fields["lineage_json"], dict):
            raise ValueError("RegisteredModelVersion lineage 无效")
        def nullable(name: str) -> str | None:
            return str(fields[name]) if fields[name] else None

        return cls(
            str(value.key.id), str(fields["registered_model_id"]), str(fields["project_id"]),
            int(fields["version"]), nullable("source_run_id"), nullable("source_job_id"),
            nullable("source_artifact_id"), nullable("source_model_version_id"),
            str(fields["status"]), str(fields["stage"]), str(fields["description"] or ""),
            str(fields["object_key"] or ""), dict(fields["lineage_json"]),
            int(fields["created_by_user_id"]), _time(fields["created_at"]),
            _time(fields["updated_at"]), value.version,
        )


@dataclass(frozen=True, slots=True)
class ModelAliasRecord:
    id: str
    registered_model_id: str
    project_id: str
    alias: str
    version_id: str
    updated_by_user_id: int
    created_at: datetime | None
    updated_at: datetime | None
    version: int

    @classmethod
    def from_dto(cls, value):
        fields = value.fields
        if set(fields) != set(_ALIAS_FIELDS) or fields["version"] != value.version:
            raise ValueError("ModelAlias Host 返回字段无效")
        return cls(
            str(value.key.id), str(fields["registered_model_id"]), str(fields["project_id"]),
            str(fields["alias"]), str(fields["version_id"]),
            int(fields["updated_by_user_id"]), _time(fields["created_at"]),
            _time(fields["updated_at"]), value.version,
        )


@dataclass(frozen=True, slots=True)
class ModelSignatureRecord:
    id: str
    version_id: str
    project_id: str
    inputs_json: list
    outputs_json: list
    params_json: dict
    examples_artifact_id: str | None
    created_by_user_id: int
    updated_by_user_id: int
    created_at: datetime | None
    updated_at: datetime | None
    version: int

    @classmethod
    def from_dto(cls, value):
        fields = value.fields
        if set(fields) != set(_SIGNATURE_FIELDS) or fields["version"] != value.version:
            raise ValueError("ModelSignature Host 返回字段无效")
        if not isinstance(fields["inputs_json"], list) or not isinstance(
            fields["outputs_json"], list,
        ) or not isinstance(fields["params_json"], dict):
            raise ValueError("ModelSignature JSON 无效")
        return cls(
            str(value.key.id), str(fields["version_id"]), str(fields["project_id"]),
            list(fields["inputs_json"]), list(fields["outputs_json"]),
            dict(fields["params_json"]),
            str(fields["examples_artifact_id"]) if fields["examples_artifact_id"] else None,
            int(fields["created_by_user_id"]), int(fields["updated_by_user_id"]),
            _time(fields["created_at"]), _time(fields["updated_at"]), value.version,
        )


@dataclass(frozen=True, slots=True)
class ModelCardRecord:
    id: str
    version_id: str
    project_id: str
    body_md: str
    risks_json: list
    intended_use_json: dict
    limitations_json: list
    updated_by_user_id: int
    created_at: datetime | None
    updated_at: datetime | None
    version: int

    @classmethod
    def from_dto(cls, value):
        fields = value.fields
        if set(fields) != set(_CARD_FIELDS) or fields["version"] != value.version:
            raise ValueError("ModelCard Host 返回字段无效")
        return cls(
            str(value.key.id), str(fields["version_id"]), str(fields["project_id"]),
            str(fields["body_md"] or ""), list(fields["risks_json"]),
            dict(fields["intended_use_json"]), list(fields["limitations_json"]),
            int(fields["updated_by_user_id"]), _time(fields["created_at"]),
            _time(fields["updated_at"]), value.version,
        )


@dataclass(frozen=True, slots=True)
class ModelPromotionRecord:
    id: str
    version_id: str
    registered_model_id: str
    project_id: str
    from_stage: str
    to_stage: str
    state: str
    reason: str
    requested_by_user_id: int
    approved_by_user_id: int
    approval_id: str
    idempotency_key: str
    resolved_at: datetime | None
    created_at: datetime | None
    updated_at: datetime | None
    version: int

    @classmethod
    def from_dto(cls, value):
        fields = value.fields
        if set(fields) != set(_PROMOTION_FIELDS) or fields["version"] != value.version:
            raise ValueError("ModelPromotionRequest Host 返回字段无效")
        return cls(
            str(value.key.id), str(fields["version_id"]),
            str(fields["registered_model_id"]), str(fields["project_id"]),
            str(fields["from_stage"]), str(fields["to_stage"]), str(fields["state"]),
            str(fields["reason"] or ""), int(fields["requested_by_user_id"]),
            int(fields["approved_by_user_id"]), str(fields["approval_id"] or ""),
            str(fields["idempotency_key"] or ""), _time(fields["resolved_at"]),
            _time(fields["created_at"]), _time(fields["updated_at"]), value.version,
        )


class ModelRegistryRepository:
    __slots__ = ("__data",)

    def __init__(self, data) -> None:
        self.__data = data

    def model(self, model_id: str, project_id: str | None = None):
        filters = [DataFilter("id", "eq", model_id)]
        if project_id is not None:
            filters.append(DataFilter("project_id", "eq", project_id))
        value = _one(self.__data.repository("RegisteredModel"), filters, _MODEL_FIELDS)
        return None if value is None else RegisteredModelRecord.from_dto(value)

    def version(self, version_id: str, project_id: str | None = None):
        filters = [DataFilter("id", "eq", version_id)]
        if project_id is not None:
            filters.append(DataFilter("project_id", "eq", project_id))
        value = _one(
            self.__data.repository("RegisteredModelVersion"), filters, _VERSION_FIELDS,
        )
        return None if value is None else RegisteredModelVersionRecord.from_dto(value)

    def promotion(self, request_id: str, project_id: str | None = None):
        filters = [DataFilter("id", "eq", request_id)]
        if project_id is not None:
            filters.append(DataFilter("project_id", "eq", project_id))
        value = _one(
            self.__data.repository("ModelPromotionRequest"), filters, _PROMOTION_FIELDS,
        )
        return None if value is None else ModelPromotionRecord.from_dto(value)

    def models(self, project_id: str, *, include_archived: bool):
        filters = [DataFilter("project_id", "eq", project_id)]
        if not include_archived:
            filters.append(DataFilter("archived", "eq", False))
        values = _all(
            self.__data.repository("RegisteredModel"), filters=filters,
            ordering=(DataSort("updated_at", "desc"), DataSort("id", "desc")),
            fields=_MODEL_FIELDS,
        )
        return tuple(RegisteredModelRecord.from_dto(value) for value in values)

    def _ensure_gate(self, project_id: str):
        gates = self.__data.repository("ModelRegistryAdmissionGate")
        existing = _one(
            gates, (DataFilter("project_id", "eq", project_id),), _GATE_FIELDS,
        )
        if existing is not None:
            return existing
        try:
            created = gates.create(
                CreateRecord({"project_id": project_id, "touched_at": datetime.now(timezone.utc)}),
                idempotency_key=_key("model-registry-gate", project_id), select=_GATE_FIELDS,
            )
            return created
        except PluginConflictError:
            existing = _one(
                gates, (DataFilter("project_id", "eq", project_id),), _GATE_FIELDS,
            )
            if existing is None:
                raise
            return existing

    def create_model(self, values: dict) -> RegisteredModelRecord:
        project_id = str(values["project_id"])
        for attempt in range(8):
            try:
                gate = self._ensure_gate(project_id)
                with self.__data.transaction() as transaction:
                    from ..services.job_deletion import touch_project_scope
                    touch_project_scope(transaction, project_id=project_id)
                    gates = transaction.repository("ModelRegistryAdmissionGate")
                    gates.atomic_update(
                        RecordKey(gate.key.id),
                        AtomicUpdate("claim", {"value": datetime.now(timezone.utc)}),
                        expected_version=gate.version, select=_GATE_FIELDS,
                    )
                    models = transaction.repository("RegisteredModel")
                    if models.count(DataQuery(filters=(
                        DataFilter("project_id", "eq", project_id),
                    ))) >= 500:
                        raise ValueError("注册模型数量已达到上限 500")
                    if _one(models, (
                        DataFilter("project_id", "eq", project_id),
                        DataFilter("name", "eq", values["name"]),
                    ), _MODEL_FIELDS):
                        raise ValueError(f"同名注册模型已存在: {values['name']}")
                    created = models.create(
                        CreateRecord({**values, "version_sequence": 0}),
                        idempotency_key=_key("registered-model", project_id, values["name"]),
                        select=_MODEL_FIELDS,
                    )
                    return RegisteredModelRecord.from_dto(created)
            except PluginConflictError:
                if attempt == 7:
                    raise
        raise PluginConflictError("注册模型并发创建失败")

    def update_model(self, model: RegisteredModelRecord, **changes):
        value = self.__data.repository("RegisteredModel").update(
            RecordKey(model.id), UpdateRecord(changes), expected_version=model.version,
            select=_MODEL_FIELDS,
        )
        return RegisteredModelRecord.from_dto(value)

    def versions(
        self, model_id: str, project_id: str, *, stage: str | None = None,
        status: str | None = None,
    ):
        filters = [
            DataFilter("registered_model_id", "eq", model_id),
            DataFilter("project_id", "eq", project_id),
        ]
        if stage:
            filters.append(DataFilter("stage", "eq", stage))
        if status:
            filters.append(DataFilter("status", "eq", status))
        values = _all(
            self.__data.repository("RegisteredModelVersion"), filters=filters,
            ordering=(DataSort("version", "desc"), DataSort("id", "desc")),
            fields=_VERSION_FIELDS,
        )
        return tuple(RegisteredModelVersionRecord.from_dto(value) for value in values)

    def versions_for_project(self, project_id: str | None = None):
        filters = () if project_id is None else (
            DataFilter("project_id", "eq", project_id),
        )
        values = _all(
            self.__data.repository("RegisteredModelVersion"), filters=filters,
            ordering=(DataSort("version", "asc"), DataSort("id", "asc")),
            fields=_VERSION_FIELDS,
        )
        return tuple(RegisteredModelVersionRecord.from_dto(value) for value in values)

    def create_version(self, model_id: str, project_id: str, values: dict):
        for attempt in range(8):
            try:
                return self._create_version_once(model_id, project_id, values)
            except PluginConflictError:
                if attempt == 7:
                    raise
        raise PluginConflictError("模型版本并发创建失败")

    def _create_version_once(
        self, model_id: str, project_id: str, values: dict,
    ):
        with self.__data.transaction() as transaction:
            from ..services.job_deletion import touch_project_scope
            touch_project_scope(transaction, project_id=project_id)
            if str(values.get("object_key") or "").startswith("guarded/") and not values.get("source_artifact_id"):
                raise ValueError("guarded registered model requires exact source artifact")
            if values.get("source_artifact_id"):
                from ..services.job_deletion import touch_artifact_reference
                touch_artifact_reference(transaction, values["source_artifact_id"], project_id)
                from ..services.job_deletion import touch_guarded_object_reference
                touch_guarded_object_reference(transaction,values["source_artifact_id"],project_id,values.get("object_key"))
            models = transaction.repository("RegisteredModel")
            model_dto = _one(models, (
                DataFilter("id", "eq", model_id),
                DataFilter("project_id", "eq", project_id),
            ), _MODEL_FIELDS)
            if model_dto is None:
                return None, False
            model = RegisteredModelRecord.from_dto(model_dto)
            if model.archived:
                raise ValueError("注册模型不存在或已归档")
            model_value = models.atomic_update(
                RecordKey(model.id), AtomicUpdate("allocate_version", {"amount": 1}),
                expected_version=model.version, select=_MODEL_FIELDS,
            )
            model = RegisteredModelRecord.from_dto(model_value)
            if model.project_id != project_id or model.archived:
                raise ValueError("注册模型不存在或已归档")
            versions = transaction.repository("RegisteredModelVersion")
            if values.get("source_model_version_id"):
                existing = _one(versions, (
                    DataFilter("registered_model_id", "eq", model.id),
                    DataFilter("source_model_version_id", "eq", values["source_model_version_id"]),
                ), _VERSION_FIELDS)
                if existing is not None:
                    return RegisteredModelVersionRecord.from_dto(existing), True
            latest = _one(
                versions, (DataFilter("registered_model_id", "eq", model.id),),
                _VERSION_FIELDS, ordering=(DataSort("version", "desc"),),
            )
            latest_number = RegisteredModelVersionRecord.from_dto(latest).version if latest else 0
            next_number = max(model.version_sequence, latest_number + 1)
            if next_number > 1000:
                raise ValueError("模型版本数量已达到上限 1000")
            if next_number != model.version_sequence:
                model_value = models.update(
                    RecordKey(model.id), UpdateRecord({"version_sequence": next_number}),
                    expected_version=model.version, select=_MODEL_FIELDS,
                )
                model = RegisteredModelRecord.from_dto(model_value)
            created = versions.create(
                CreateRecord({**values, "registered_model_id": model.id,
                              "project_id": project_id, "version": next_number}),
                idempotency_key=_key(
                    "registered-model-version", model.id,
                    values.get("source_model_version_id") or next_number,
                ), select=_VERSION_FIELDS,
            )
            return RegisteredModelVersionRecord.from_dto(created), False

    def update_version(self, version: RegisteredModelVersionRecord, **changes):
        if ("source_artifact_id" in changes or "object_key" in changes):
            with self.__data.transaction() as tx:
                from ..services.job_deletion import touch_artifact_reference
                artifact_id=changes.get("source_artifact_id",version.source_artifact_id)
                key=changes.get("object_key",version.object_key)
                if str(key or "").startswith("guarded/") and not artifact_id:
                    raise ValueError("guarded registered model requires exact source artifact")
                if artifact_id:
                    touch_artifact_reference(tx,str(artifact_id),str(version.project_id))
                    from ..services.job_deletion import touch_guarded_object_reference
                    touch_guarded_object_reference(tx,artifact_id,version.project_id,key)
                value=tx.repository("RegisteredModelVersion").update(RecordKey(version.id),UpdateRecord(changes),
                    expected_version=version.row_version,select=_VERSION_FIELDS)
                return RegisteredModelVersionRecord.from_dto(value)
        value = self.__data.repository("RegisteredModelVersion").update(
            RecordKey(version.id), UpdateRecord(changes), expected_version=version.row_version,
            select=_VERSION_FIELDS,
        )
        return RegisteredModelVersionRecord.from_dto(value)

    def aliases(self, model_id: str, project_id: str):
        values = _all(
            self.__data.repository("ModelAlias"),
            filters=(
                DataFilter("registered_model_id", "eq", model_id),
                DataFilter("project_id", "eq", project_id),
            ), ordering=(DataSort("alias"), DataSort("id")), fields=_ALIAS_FIELDS,
        )
        return tuple(ModelAliasRecord.from_dto(value) for value in values)

    def set_alias(
        self, *, model_id: str, project_id: str, alias: str, version_id: str,
        actor_user_id: int, expected_version: int | None,
    ):
        with self.__data.transaction() as transaction:
            versions = transaction.repository("RegisteredModelVersion")
            version = _one(versions, (
                DataFilter("id", "eq", version_id),
                DataFilter("registered_model_id", "eq", model_id),
                DataFilter("project_id", "eq", project_id),
            ), _VERSION_FIELDS)
            if version is None:
                return None
            aliases = transaction.repository("ModelAlias")
            existing = _one(aliases, (
                DataFilter("registered_model_id", "eq", model_id),
                DataFilter("alias", "eq", alias),
            ), _ALIAS_FIELDS)
            if existing is not None:
                current = ModelAliasRecord.from_dto(existing)
                if expected_version is not None and current.version != expected_version:
                    raise PluginConflictError("模型别名版本冲突")
                updated = aliases.update(
                    RecordKey(current.id),
                    UpdateRecord({"version_id": version_id, "updated_by_user_id": actor_user_id}),
                    expected_version=current.version, select=_ALIAS_FIELDS,
                )
                return ModelAliasRecord.from_dto(updated)
            created = aliases.create(
                CreateRecord({
                    "registered_model_id": model_id, "project_id": project_id,
                    "alias": alias, "version_id": version_id,
                    "updated_by_user_id": actor_user_id,
                }), idempotency_key=_key("model-alias", model_id, alias), select=_ALIAS_FIELDS,
            )
            return ModelAliasRecord.from_dto(created)

    def delete_alias(self, alias: ModelAliasRecord) -> None:
        self.__data.repository("ModelAlias").delete(
            RecordKey(alias.id), expected_version=alias.version,
        )

    def alias(self, model_id: str, project_id: str, alias: str):
        value = _one(self.__data.repository("ModelAlias"), (
            DataFilter("registered_model_id", "eq", model_id),
            DataFilter("project_id", "eq", project_id), DataFilter("alias", "eq", alias),
        ), _ALIAS_FIELDS)
        return None if value is None else ModelAliasRecord.from_dto(value)

    def signature(self, version_id: str, project_id: str):
        value = _one(self.__data.repository("ModelSignature"), (
            DataFilter("version_id", "eq", version_id),
            DataFilter("project_id", "eq", project_id),
        ), _SIGNATURE_FIELDS)
        return None if value is None else ModelSignatureRecord.from_dto(value)

    def set_signature(self, current: ModelSignatureRecord | None, values: dict):
        with self.__data.transaction() as transaction:
            if values.get("examples_artifact_id"):
                from ..services.job_deletion import touch_artifact_reference
                touch_artifact_reference(transaction, values["examples_artifact_id"], values["project_id"])
            signatures = transaction.repository("ModelSignature")
            if current is not None:
                updated = signatures.update(RecordKey(current.id), UpdateRecord(values), expected_version=current.version,
                    select=_SIGNATURE_FIELDS)
                return ModelSignatureRecord.from_dto(updated)
            created = signatures.create(CreateRecord(values), idempotency_key=_key("model-signature", values["version_id"]),
                select=_SIGNATURE_FIELDS)
            return ModelSignatureRecord.from_dto(created)

    def card(self, version_id: str, project_id: str):
        value = _one(self.__data.repository("ModelCard"), (
            DataFilter("version_id", "eq", version_id),
            DataFilter("project_id", "eq", project_id),
        ), _CARD_FIELDS)
        return None if value is None else ModelCardRecord.from_dto(value)

    def set_card(self, current: ModelCardRecord | None, values: dict):
        cards = self.__data.repository("ModelCard")
        if current is not None:
            updated = cards.update(
                RecordKey(current.id), UpdateRecord(values), expected_version=current.version,
                select=_CARD_FIELDS,
            )
            return ModelCardRecord.from_dto(updated)
        created = cards.create(
            CreateRecord(values), idempotency_key=_key("model-card", values["version_id"]),
            select=_CARD_FIELDS,
        )
        return ModelCardRecord.from_dto(created)

    def promotions(
        self, project_id: str, *, version_id: str | None = None, state: str | None = None,
    ):
        filters = [DataFilter("project_id", "eq", project_id)]
        if version_id:
            filters.append(DataFilter("version_id", "eq", version_id))
        if state:
            filters.append(DataFilter("state", "eq", state))
        values = _all(
            self.__data.repository("ModelPromotionRequest"), filters=filters,
            ordering=(DataSort("created_at", "desc"), DataSort("id", "desc")),
            fields=_PROMOTION_FIELDS,
        )
        return tuple(ModelPromotionRecord.from_dto(value) for value in values)

    def promotion_by_token(self, version_id: str, idempotency_key: str):
        value = _one(self.__data.repository("ModelPromotionRequest"), (
            DataFilter("version_id", "eq", version_id),
            DataFilter("idempotency_key", "eq", idempotency_key),
        ), _PROMOTION_FIELDS)
        return None if value is None else ModelPromotionRecord.from_dto(value)

    def create_promotion(self, values: dict):
        promotions = self.__data.repository("ModelPromotionRequest")
        existing = _one(promotions, (
            DataFilter("version_id", "eq", values["version_id"]),
            DataFilter("idempotency_key", "eq", values["idempotency_key"]),
        ), _PROMOTION_FIELDS)
        if existing is not None:
            return ModelPromotionRecord.from_dto(existing), False
        created = promotions.create(
            CreateRecord(values),
            idempotency_key=_key(
                "model-promotion", values["version_id"], values["idempotency_key"],
            ), select=_PROMOTION_FIELDS,
        )
        return ModelPromotionRecord.from_dto(created), True

    def resolve_promotion(
        self, promotion: ModelPromotionRecord, *, state: str, actor_user_id: int,
        reason: str | None = None, promote: bool,
    ):
        with self.__data.transaction() as transaction:
            promotions = transaction.repository("ModelPromotionRequest")
            current_value = promotions.get(
                key=RecordKey(promotion.id), select=_PROMOTION_FIELDS,
            )
            if current_value is None:
                return None
            current = ModelPromotionRecord.from_dto(current_value)
            if current.state != "pending":
                raise PluginConflictError(f"晋级请求状态为 {current.state}，无法处理")
            versions = transaction.repository("RegisteredModelVersion")
            version_value = versions.get(key=RecordKey(current.version_id), select=_VERSION_FIELDS)
            if version_value is None:
                return None
            version = RegisteredModelVersionRecord.from_dto(version_value)
            if version.project_id != current.project_id:
                return None
            if promote:
                if version.stage != current.from_stage:
                    raise PluginConflictError('模型阶段已变化，请重新申请晋级')
                version_value = versions.update(
                    RecordKey(version.id), UpdateRecord({"stage": current.to_stage}),
                    expected_version=version.row_version, select=_VERSION_FIELDS,
                )
                version = RegisteredModelVersionRecord.from_dto(version_value)
            updated_value = promotions.update(
                RecordKey(current.id), UpdateRecord({
                    "state": state, "approved_by_user_id": actor_user_id,
                    "reason": reason if reason is not None else current.reason,
                    "resolved_at": datetime.now(timezone.utc),
                }), expected_version=current.version, select=_PROMOTION_FIELDS,
            )
            updated = ModelPromotionRecord.from_dto(updated_value)
            if promote:
                transaction.repository("JobOutboxEvent").create(
                    CreateRecord({
                        "aggregate_id": version.id, "project_id": version.project_id,
                        "event_type": "model.promoted",
                        "payload_json": {
                            "project_id": version.project_id,
                            "registered_model_id": version.registered_model_id,
                            "model_version_id": version.id, "version": version.version,
                            "from_stage": current.from_stage, "to_stage": version.stage,
                            "promotion_request_id": current.id,
                            "promoted_by_user_id": actor_user_id,
                        }, "published": False,
                    }), idempotency_key=_key("model-promoted", current.id, version.row_version),
                    select=("event_type",),
                )
            return updated, version

    def transition_and_emit(
        self, version: RegisteredModelVersionRecord, *, to_stage: str, actor_user_id: int,
        promotion_request_id: str = "",
    ):
        with self.__data.transaction() as transaction:
            versions = transaction.repository("RegisteredModelVersion")
            updated_value = versions.update(
                RecordKey(version.id), UpdateRecord({"stage": to_stage}),
                expected_version=version.row_version, select=_VERSION_FIELDS,
            )
            updated = RegisteredModelVersionRecord.from_dto(updated_value)
            if to_stage == "prod":
                transaction.repository("JobOutboxEvent").create(
                    CreateRecord({
                        "aggregate_id": updated.id, "project_id": updated.project_id,
                        "event_type": "model.promoted",
                        "payload_json": {
                            "project_id": updated.project_id,
                            "registered_model_id": updated.registered_model_id,
                            "model_version_id": updated.id, "version": updated.version,
                            "from_stage": version.stage, "to_stage": updated.stage,
                            "promotion_request_id": promotion_request_id,
                            "promoted_by_user_id": actor_user_id,
                        }, "published": False,
                    }), idempotency_key=_key(
                        "model-promoted-direct", updated.id, updated.row_version,
                    ), select=("event_type",),
                )
            return updated

    def delete_model_tree(self, model: RegisteredModelRecord) -> None:
        with self.__data.transaction() as transaction:
            versions = _all(
                transaction.repository("RegisteredModelVersion"),
                filters=(DataFilter("registered_model_id", "eq", model.id),),
                fields=_VERSION_FIELDS,
            )
            version_ids = tuple(str(value.key.id) for value in versions)
            for name, fields in (
                ("ModelSignature", _SIGNATURE_FIELDS), ("ModelCard", _CARD_FIELDS),
            ):
                repository = transaction.repository(name)
                for version_id in version_ids:
                    value = _one(repository, (DataFilter("version_id", "eq", version_id),), fields)
                    if value is not None:
                        repository.delete(RecordKey(value.key.id), expected_version=value.version)
            promotions = transaction.repository("ModelPromotionRequest")
            for value in _all(
                promotions, filters=(DataFilter("registered_model_id", "eq", model.id),),
                fields=_PROMOTION_FIELDS,
            ):
                promotions.delete(RecordKey(value.key.id), expected_version=value.version)
            aliases = transaction.repository("ModelAlias")
            for value in _all(
                aliases, filters=(DataFilter("registered_model_id", "eq", model.id),),
                fields=_ALIAS_FIELDS,
            ):
                aliases.delete(RecordKey(value.key.id), expected_version=value.version)
            version_repo = transaction.repository("RegisteredModelVersion")
            for value in versions:
                version_repo.delete(RecordKey(value.key.id), expected_version=value.version)
            transaction.repository("RegisteredModel").delete(
                RecordKey(model.id), expected_version=model.version,
            )


__all__ = (
    "ModelAliasRecord", "ModelCardRecord", "ModelPromotionRecord",
    "ModelRegistryRepository", "ModelSignatureRecord", "RegisteredModelRecord",
    "RegisteredModelVersionRecord",
)
