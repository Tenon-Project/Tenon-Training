from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from uuid import uuid4

import pytest

from src.plugin_sdk.data import CreateRecord
from src.plugin_sdk.errors import PluginConflictError

from test_v3_project_secret_repository import _host as _secret_host


pytestmark = pytest.mark.unit
NOW = datetime(2026, 7, 17, 12, 0, tzinfo=timezone.utc)


@dataclass
class _ClaimState:
    value: str
    token: str
    claim_id: str
    generation: int
    masked: str


class _SecretPort:
    def __init__(self) -> None:
        self.values: dict[tuple[str, str], _ClaimState] = {}
        self.claim_deletes: list[tuple[str, str]] = []
        self.deletes: list[tuple[str, str]] = []
        self.audits: list[str] = []
        self.after_claim = None

    def claim(self, namespace, key, value, token, **_kwargs):
        identity = (namespace, key)
        existing = self.values.get(identity)
        created = existing is None
        if existing is None:
            existing = _ClaimState(value, token, str(uuid4()), 1, f"***{value[-3:]}")
            self.values[identity] = existing
        elif existing.value != value or existing.token != token:
            raise PluginConflictError("claim conflict")
        result = {
            "reference": {
                "secret_ref": f"plugin-secret://training-core/{namespace}/{key}",
                "masked_value": existing.masked,
            },
            "claim_token": existing.token,
            "claim_id": existing.claim_id,
            "claim_generation": existing.generation,
            "created": created,
        }
        if self.after_claim is not None:
            callback, self.after_claim = self.after_claim, None
            callback()
        return result

    def delete_claim(self, namespace, key, token, claim_id, generation):
        state = self.values.get((namespace, key))
        if (
            state is not None and state.token == token and state.claim_id == claim_id
            and state.generation == generation
        ):
            del self.values[(namespace, key)]
        self.claim_deletes.append((namespace, key))
        return True

    def delete(self, namespace, key):
        self.values.pop((namespace, key), None)
        self.deletes.append((namespace, key))
        return True

    def resolve(self, namespace, key):
        return {"value": self.values[(namespace, key)].value}

    def audit(self, action, _actor, _project_id, _name):
        self.audits.append(action)


def _host_and_project():
    host = _secret_host().declare_model(
        "Project",
        fields={"id": "uuid", "owner_user_id": "int"},
        operations=("list", "create"),
        readable_fields=("owner_user_id",),
        writable_fields=("owner_user_id",),
        filters={"id": ("eq",), "owner_user_id": ("eq",)},
        version_field="",
    ).declare_model(
        "ProjectMember",
        fields={"id": "uuid", "project_id": "uuid", "user_id": "int", "role": "str"},
        operations=("list", "create"),
        readable_fields=("project_id", "user_id", "role"),
        writable_fields=("project_id", "user_id", "role"),
        filters={"project_id": ("eq",), "user_id": ("eq",), "role": ("in",)},
        version_field="",
    )
    project = host.context().data.repository("Project").create(
        CreateRecord({"owner_user_id": 7}), idempotency_key="project-a",
    )
    return host, str(project.key.id)


def _service(host, port: _SecretPort):
    from backend.services.project_secrets_v3 import (
        ProjectSecretDependencies,
        ProjectSecretV3Service,
    )

    return ProjectSecretV3Service(host.context().data, ProjectSecretDependencies(
        claim=port.claim,
        delete_claim=port.delete_claim,
        delete=port.delete,
        resolve=port.resolve,
        audit=port.audit,
        now=lambda: NOW,
    ))


def test_v3_secret_service_claims_idempotently_validates_and_deletes() -> None:
    from backend.dtos import ActorContext
    from backend.exceptions import Conflict, IDORError

    host, project_id = _host_and_project()
    port = _SecretPort()
    service = _service(host, port)
    actor = ActorContext(user_id=7)

    created = service.create(
        actor, project_id, name="HF_TOKEN", value="plaintext-secret",
        idempotency_key="create-secret-1", description="token",
    )
    replay = service.create(
        actor, project_id, name="HF_TOKEN", value="plaintext-secret",
        idempotency_key="create-secret-1", description="token",
    )
    assert created["id"] == replay["id"]
    assert "plaintext-secret" not in str(created)
    assert service.validate_refs(actor, project_id, ("HF_TOKEN",)) == ("HF_TOKEN",)
    assert service.list(actor, project_id)["items"][0]["name"] == "HF_TOKEN"
    assert port.audits == ["training.secret.created"]

    with pytest.raises(Conflict):
        service.create(
            actor, project_id, name="HF_TOKEN", value="changed-secret",
            idempotency_key="create-secret-1",
        )
    with pytest.raises(IDORError):
        service.list(ActorContext(user_id=8), project_id)

    assert service.delete(actor, project_id, created["id"])["deleted"] is True
    assert service.delete(actor, project_id, created["id"])["deleted"] is False
    assert service.list(actor, project_id)["items"] == []
    assert port.audits[-1] == "training.secret.deleted"


def test_v3_secret_rotation_switches_pointer_and_cleans_old_value() -> None:
    from backend.dtos import ActorContext

    host, project_id = _host_and_project()
    port = _SecretPort()
    service = _service(host, port)
    actor = ActorContext(user_id=7)
    created = service.create(
        actor, project_id, name="PASSWORD", value="old-value",
        idempotency_key="create-password",
    )

    rotated = service.rotate(
        actor, project_id, created["id"], value="new-value",
        idempotency_key="rotate-password",
    )

    assert "/rotation-" in rotated["host_secret_ref"]
    assert (f"project-{project_id}", "PASSWORD") in port.claim_deletes
    assert all(state.value != "old-value" for state in port.values.values())
    assert any(state.value == "new-value" for state in port.values.values())


def test_v3_secret_rotation_cas_conflict_compare_deletes_new_claim() -> None:
    from backend.dtos import ActorContext
    from backend.repositories.project_secrets import ProjectSecretRepository

    host, project_id = _host_and_project()
    port = _SecretPort()
    service = _service(host, port)
    actor = ActorContext(user_id=7)
    created = service.create(
        actor, project_id, name="PASSWORD", value="old-value",
        idempotency_key="create-password",
    )

    def concurrent_update():
        repository = ProjectSecretRepository(host.context().data)
        current = repository.get_for_project(project_id, created["id"])
        repository.update(current, {"description": "concurrent", "updated_by_id": 7})

    port.after_claim = concurrent_update
    with pytest.raises(PluginConflictError):
        service.rotate(
            actor, project_id, created["id"], value="new-value",
            idempotency_key="rotate-password",
        )

    assert len(port.claim_deletes) == 1
    assert list(port.values.values())[0].value == "old-value"
