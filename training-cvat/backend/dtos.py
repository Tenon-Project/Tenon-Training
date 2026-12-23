from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Mapping, Optional, Tuple


IMPORT_STATES = frozenset({
    'queued',
    'exporting',
    'waiting_cvat',
    'importing',
    'validating',
    'completed',
    'failed',
    'cancelled',
})


@dataclass(frozen=True)
class ActorContext:
    user_id: int
    username: str = ''
    is_superuser: bool = False

    @property
    def is_anonymous(self) -> bool:
        return self.user_id <= 0


def actor_plugin_payload(actor: ActorContext) -> dict[str, object]:
    """Serialize the local actor DTO for a cross-plugin API boundary."""
    if not isinstance(actor, ActorContext):
        raise TypeError('actor must be an ActorContext')
    return {
        'user_id': actor.user_id,
        'username': actor.username,
        'is_superuser': actor.is_superuser,
    }


@dataclass(frozen=True)
class CvatConnectionDTO:
    id: str
    project_id: str
    name: str
    base_url: str
    token_configured: bool
    organization_slug: str
    enabled: bool
    created_by_user_id: int
    last_test_status: str
    last_tested_at: Optional[datetime]
    last_test_version: str
    last_test_template_count: int
    last_test_error_code: str
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True)
class CvatConnectionCreate:
    name: str
    base_url: str
    token: str
    organization_slug: str = ''
    enabled: bool = True


@dataclass(frozen=True)
class CvatConnectionConfig:
    id: str
    project_id: str
    base_url: str
    token_secret_ref: str
    organization_slug: str = ''
    version: int = 0


@dataclass(frozen=True)
class CvatConnectionHealth:
    ok: bool
    name: str
    version: str


@dataclass(frozen=True)
class CvatImportRunDTO:
    id: str
    project_id: str
    connection_id: str
    source_kind: str
    source_id: int
    source_name_snapshot: str
    dataset_name: str
    template_id: str
    format_name_snapshot: str
    include_images: bool
    requested_version: str
    cvat_request_id: str
    status: str
    progress: int
    poll_count: int
    cancel_requested: bool
    dataset_id: Optional[str]
    dataset_version_id: Optional[str]
    consumption_profile_id: Optional[str]
    content_hash: str
    data_entry_path: str
    validation_summary: Mapping[str, object]
    error_code: str
    error_summary: str
    created_by_user_id: int
    created_at: datetime
    updated_at: datetime
    completed_at: Optional[datetime]
    dismissed: bool = False
    card_cancelled: bool = False
    superseded_by_id: Optional[str] = None
    target_dataset_id: Optional[str] = None
    target_branch_id: Optional[str] = None
    source_version_id: Optional[str] = None
    bootstrap_main: bool = False


@dataclass(frozen=True)
class CreateCvatImportCommand:
    project_id: str
    connection_id: str
    source_kind: str
    source_id: int
    source_name: str
    template_id: str
    dataset_name: str
    version: str


@dataclass(frozen=True)
class CvatImportAuditSnapshotDTO:
    id: str
    import_run_id: str
    resource_revision: str
    label_schema_hash: str
    exported_at: Optional[datetime]
    summary: Mapping[str, object]
    created_at: datetime


@dataclass(frozen=True)
class CvatExportFormat:
    name: str
    enabled: bool
    dimension: str
    importable: bool
    exportable: bool


@dataclass(frozen=True)
class CvatResource:
    id: int
    name: str
    updated_date: str
    subset: str = ''


@dataclass(frozen=True)
class CvatPage:
    items: Tuple[CvatResource, ...]
    count: int
    next_page: Optional[int]


@dataclass(frozen=True)
class CvatAsyncRequest:
    id: str
    status: str
    progress: int
    message: str
    result_url: str
    operation: str


__all__ = (
    'ActorContext',
    'actor_plugin_payload',
    'CvatConnectionCreate',
    'CvatConnectionDTO',
    'CvatConnectionConfig',
    'CvatConnectionHealth',
    'CvatAsyncRequest',
    'CvatExportFormat',
    'CvatImportAuditSnapshotDTO',
    'CvatImportRunDTO',
    'CreateCvatImportCommand',
    'CvatPage',
    'CvatResource',
    'IMPORT_STATES',
)
