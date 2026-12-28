from datetime import timezone


def test_default_workspace_service_clocks_are_utc_aware():
    """验证工作区服务的默认时钟返回带时区的 UTC 时间"""
    from backend.repositories import (
        WorkspaceImageMigrationRepository,
        WorkspaceImageRolloutRepository,
        WorkspaceLifecycleRepository,
        WorkspaceRuntimeOperationRepository,
        WorkspaceTrainingSubmissionRepository,
    )
    from backend.services.image_migration import WorkspaceImageMigrationService
    from backend.services.image_rollout import WorkspaceImageRolloutService
    from backend.services.lifecycle import WorkspaceLifecycleService
    from backend.services.runtime_operations import (
        WorkspaceRuntimeOperationService,
        WorkspaceRuntimeRenewalService,
    )
    from backend.services.training_submission import WorkspaceTrainingSubmissionService
    from backend.repositories.runtime_start_cleanup import WorkspaceRuntimeStartCleanupRepository
    from test_v3_lifecycle import _host

    data = _host().context().data
    lifecycle = WorkspaceLifecycleService(WorkspaceLifecycleRepository(data))
    rollout_service = WorkspaceImageRolloutService(
        WorkspaceImageRolloutRepository(data)
    )

    operation_service = WorkspaceRuntimeOperationService(
        WorkspaceRuntimeOperationRepository(data),
        lifecycle=lifecycle,
        image_rollout=rollout_service,
        list_runtime_pools=lambda _: [],
        resolve_runtime_lease=lambda _: {},
        resolve_runtime_absence=lambda _: {},
        prepare_runtime=lambda _: {},
        start_runtime=lambda _: {},
        stop_runtime=lambda _: {},
        cancel_runtime_start=lambda _: {},
        capability_service=None,
        start_cleanup_repository=WorkspaceRuntimeStartCleanupRepository(data),
        require_code_access=lambda _project, _user: 1,
    )
    renewal_service = WorkspaceRuntimeRenewalService(
        WorkspaceRuntimeOperationRepository(data),
        resolve_runtime_lease=lambda _: {},
        renew_runtime=lambda _: {},
    )
    migration_service = WorkspaceImageMigrationService(
        WorkspaceImageMigrationRepository(data),
        create_recovery_point=lambda _: {},
        migrate_volume=lambda _: {},
        restore_recovery_point=lambda _: {},
    )
    submission_service = WorkspaceTrainingSubmissionService(
        WorkspaceTrainingSubmissionRepository(data),
        create_snapshot=lambda *_: {},
        get_snapshot=lambda *_: {},
        submit_job=lambda *_: {},
    )
    for clock in (
        operation_service._now,
        renewal_service._now,
        migration_service._now,
        submission_service._clock,
        rollout_service._now,
    ):
        assert clock().tzinfo is timezone.utc
