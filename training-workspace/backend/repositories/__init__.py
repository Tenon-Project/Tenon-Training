"""Training Workspace API-v2 migration repositories."""

from .capability import (
    WorkspaceCapabilityGrantRecord,
    WorkspaceCapabilityRepository,
    WorkspaceOwnedRecord,
)
from .git_bindings import WorkspaceGitBindingRecord, WorkspaceGitBindingRepository
from .traffic_usage import (
    WorkspaceTrafficIdentity,
    WorkspaceTrafficUsageRecord,
    WorkspaceTrafficUsageRepository,
)
from .provisioning import ProvisioningFacts, WorkspaceProvisioningRepository
from .training_submission import TrainingSubmissionOperation, WorkspaceTrainingSubmissionRepository
from .lifecycle import WorkspaceLifecycleRepository
from .access import WorkspaceAccessRepository
from .image_rollout import WorkspaceImageRolloutRepository
from .image_migration import WorkspaceImageMigrationRepository
from .runtime_events import WorkspaceRuntimeEventRepository
from .runtime_operations import WorkspaceRuntimeOperationRepository
from .maintenance import WorkspaceMaintenanceRepository
from .storage_governance import WorkspaceStorageGovernanceRepository
from .storage_accounting import (
    WorkspaceStorageAccountingRepository,
    WorkspaceStorageOutboxClaim,
    WorkspaceStorageVolumeFacts,
)
from .inference import WorkspaceInferenceRepository

__all__ = (
    "WorkspaceCapabilityGrantRecord",
    "WorkspaceCapabilityRepository",
    "WorkspaceOwnedRecord",
    "WorkspaceGitBindingRecord",
    "WorkspaceGitBindingRepository",
    "WorkspaceTrafficIdentity",
    "WorkspaceTrafficUsageRecord",
    "WorkspaceTrafficUsageRepository",
    "ProvisioningFacts",
    "WorkspaceProvisioningRepository",
    "TrainingSubmissionOperation",
    "WorkspaceTrainingSubmissionRepository",
    "WorkspaceLifecycleRepository",
    "WorkspaceAccessRepository",
    "WorkspaceImageRolloutRepository",
    "WorkspaceImageMigrationRepository",
    "WorkspaceRuntimeEventRepository",
    "WorkspaceRuntimeOperationRepository",
    "WorkspaceMaintenanceRepository",
    "WorkspaceStorageGovernanceRepository",
    "WorkspaceStorageAccountingRepository",
    "WorkspaceStorageOutboxClaim",
    "WorkspaceStorageVolumeFacts",
    "WorkspaceInferenceRepository",
)
