from __future__ import annotations

from pathlib import Path
from uuid import uuid4

import pytest
import yaml

from src.apps.core.plugin_services.contracts import PluginInvocationIdentity
from src.apps.plugin.core.manifest_v2 import normalize_api_v2_data_contract
from src.apps.plugin.core.plugin_data import PluginDataGateway
from src.plugin_sdk.data import DataClient, PageDTO, RecordDTO
from src.plugin_sdk.time import parse_datetime_value


pytestmark = [pytest.mark.integration, pytest.mark.django_db(transaction=True)]


_PLUGIN_DIR = Path(__file__).resolve().parents[1]


def _plugin_model_grants():
    manifest = yaml.safe_load((_PLUGIN_DIR / "plugin.yaml").read_text(encoding="utf-8"))
    manifest["api_version"] = 2
    manifest["sdk_version"] = "^3.0"
    manifest.pop("cache_keys", None)
    return normalize_api_v2_data_contract(manifest).plugin_models


class _CapturingGateway:
    """把 SDK DataClient 接到真实 PluginDataRepository 并保留出站 DTO。"""

    def __init__(self) -> None:
        identity = PluginInvocationIdentity(
            caller_plugin_id="training-scheduler",
            final_user_id=1,
            project_ids=(),
            invocation_id=str(uuid4()),
            source="event",
        )
        self._gateway = PluginDataGateway(
            plugin_id="training-scheduler",
            identity=identity,
            grants=_plugin_model_grants(),
        )
        self.gpu_results: list[RecordDTO | PageDTO] = []

    def call_data(self, repository: str, operation: str, request: object) -> object:
        result = self._gateway.call(repository, operation, request)
        if repository == "GpuDevice" and type(result) in {RecordDTO, PageDTO}:
            self.gpu_results.append(result)
        return result


def _item(*, model: str):
    from backend.repositories import GpuInventoryItem

    return GpuInventoryItem(
        node_uuid="node-real-host",
        accelerator_id="gpu-real-host",
        vendor="NVIDIA",
        model=model,
        total_memory_bytes=80 * 1024**2,
        mig_enabled=False,
        accelerator_backend="",
        architecture="",
        generation="",
        sdk_family="",
        sdk_version="",
        compute_capability="",
    )


def test_v3_inventory_consumes_real_host_iso_timestamps() -> None:
    from backend.repositories import SchedulerDataRepository

    gateway = _CapturingGateway()
    repository = SchedulerDataRepository(DataClient(gateway))

    created = repository.sync_gpu_inventory(
        node_uuid="node-real-host",
        items=(_item(model="H100"),),
    )
    updated = repository.sync_gpu_inventory(
        node_uuid="node-real-host",
        items=(_item(model="H200"),),
    )
    replayed = repository.sync_gpu_inventory(
        node_uuid="node-real-host",
        items=(_item(model="H200"),),
    )

    records = tuple(
        result
        for item in gateway.gpu_results
        for result in (item.records if type(item) is PageDTO else (item,))
    )
    assert created.created == 1
    assert updated.updated == 1
    assert replayed.updated == 0
    assert records
    for record in records:
        for field_name in ("created_at", "updated_at"):
            raw_value = record.fields[field_name]
            parsed = parse_datetime_value(raw_value)
            assert type(raw_value) is str
            assert parsed is not None
            assert parsed.tzinfo is not None and parsed.utcoffset() is not None
