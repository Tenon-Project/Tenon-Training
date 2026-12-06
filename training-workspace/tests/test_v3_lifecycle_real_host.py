from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

import pytest
import yaml

from src.apps.core.plugin_services.contracts import PluginInvocationIdentity
from src.apps.plugin.core.manifest_v2 import normalize_api_v2_data_contract
from src.apps.plugin.core.plugin_data import PluginDataGateway
from src.plugin_sdk.data import DataClient

from test_v3_lifecycle import _create_payload


pytestmark = [pytest.mark.integration, pytest.mark.django_db(transaction=True)]


_PLUGIN_ROOT = Path(__file__).resolve().parents[1]


class _Gateway:
    def __init__(self, *, fail_repository: str = "") -> None:
        manifest = yaml.safe_load(
            (_PLUGIN_ROOT / "plugin.yaml").read_text(encoding="utf-8")
        )
        identity = PluginInvocationIdentity(
            caller_plugin_id="training-workspace",
            final_user_id=7,
            project_ids=(),
            invocation_id=str(uuid4()),
            source="worker",
        )
        self._gateway = PluginDataGateway(
            plugin_id="training-workspace",
            identity=identity,
            grants=normalize_api_v2_data_contract(manifest).plugin_models,
        )
        self._fail_repository = fail_repository

    def call_data(self, repository: str, operation: str, request: object) -> object:
        if repository == self._fail_repository and operation == "create":
            raise RuntimeError("injected repository failure")
        return self._gateway.call(repository, operation, request)


def _counts(workspace_database) -> dict[str, int]:
    names = (
        "Workspace",
        "WorkspaceOperation",
        "WorkspaceImageBinding",
        "WorkspaceGitBinding",
        "WorkspaceReservation",
        "WorkspaceQuotaLock",
    )
    return {
        name: workspace_database[name].objects.count()
        for name in names
    }


def test_v3_lifecycle_real_host_commits_once_and_replays_idempotently(
    workspace_database,
) -> None:
    from backend.repositories import WorkspaceLifecycleRepository
    from backend.services.lifecycle import WorkspaceLifecycleService

    payload = _create_payload(datetime.now(timezone.utc))
    dispatched: list[dict[str, object]] = []
    service = WorkspaceLifecycleService(
        WorkspaceLifecycleRepository(DataClient(_Gateway())),
        dispatched.append,
    )

    created = service.create(payload)
    replayed = service.create(payload)

    assert replayed == created
    assert created["workspace"]["id"] != payload["volume_id"]
    assert created["operation"]["id"] != payload["operation_id"]
    assert _counts(workspace_database) == {
        "Workspace": 1,
        "WorkspaceOperation": 1,
        "WorkspaceImageBinding": 1,
        "WorkspaceGitBinding": 1,
        "WorkspaceReservation": 1,
        "WorkspaceQuotaLock": 1,
    }
    assert len(dispatched) == 1


def test_v3_lifecycle_real_host_rolls_back_every_fact_on_mid_transaction_failure(
    workspace_database,
) -> None:
    from backend.repositories import WorkspaceLifecycleRepository
    from backend.services.lifecycle import WorkspaceLifecycleService

    service = WorkspaceLifecycleService(
        WorkspaceLifecycleRepository(
            DataClient(_Gateway(fail_repository="WorkspaceGitBinding"))
        )
    )

    with pytest.raises(RuntimeError, match="injected repository failure"):
        service.create(_create_payload(datetime.now(timezone.utc)))

    assert _counts(workspace_database) == {
        "Workspace": 0,
        "WorkspaceOperation": 0,
        "WorkspaceImageBinding": 0,
        "WorkspaceGitBinding": 0,
        "WorkspaceReservation": 0,
        "WorkspaceQuotaLock": 0,
    }
