from __future__ import annotations


DATABASE_MODELS = [
    {
        "name": "WorkspaceCodeAccessPolicy",
        "table": "workspace_code_access_policy",
        "fields": {
            "id": {"type": "uuid", "primary_key": True},
            "workspace_id": {"type": "uuid", "unique": True},
            "project_id": {"type": "uuid", "index": True},
            "owner_user_id": {"type": "int", "index": True},
            "source_version": {"type": "bigint", "default": 0},
            "role": {"type": "str", "max_length": 24, "default": "unverified"},
            "applied_version": {"type": "bigint", "default": 0},
            "version": {"type": "bigint", "default": 1},
            "idempotency_key": {"type": "str", "max_length": 160, "null": True, "unique": True},
            "created_at": {"type": "datetime", "auto_now_add": True},
            "updated_at": {"type": "datetime", "auto_now": True},
        },
        "indexes": [{"fields": ["project_id", "owner_user_id"], "name": "ws_code_policy_scope_idx"}],
        "access": {
            "operations": ["get", "list", "create", "update", "delete"],
            "readable_fields": ["id", "workspace_id", "project_id", "owner_user_id", "source_version", "role", "applied_version", "version", "idempotency_key", "created_at", "updated_at"],
            "writable_fields": ["workspace_id", "project_id", "owner_user_id", "source_version", "role", "applied_version"],
            "filters": {"workspace_id": ["eq"], "project_id": ["eq"], "owner_user_id": ["eq"]},
            "ordering": ["id"], "max_page_size": 500, "scope": {"kind": "plugin"},
            "concurrency": {"version_field": "version", "idempotency_field": "idempotency_key"},
        },
    },
    {
        "name": "Workspace",
        "table": "workspace",
        "fields": {
            "id": {"type": "uuid", "primary_key": True},
            "project_id": {"type": "uuid", "index": True},
            "owner_user_id": {"type": "int", "index": True},
            "name": {"type": "str", "max_length": 120},
            "state": {"type": "str", "max_length": 24, "default": "pending", "index": True},
            "desired_state": {"type": "str", "max_length": 24, "default": "stopped", "index": True},
            "runtime_pool_id": {"type": "uuid", "index": True},
            "runtime_template_version_id": {"type": "uuid", "index": True},
            "resource_class": {"type": "str", "max_length": 64},
            "idle_timeout_seconds": {"type": "int", "default": 1800},
            "max_runtime_seconds": {"type": "int", "default": 43200},
            "volume_ref": {"type": "str", "max_length": 500, "unique": True},
            "version": {"type": "bigint", "default": 1},
            "last_activity_at": {"type": "datetime", "null": True, "index": True},
            "last_started_at": {"type": "datetime", "null": True},
            "idle_deadline": {"type": "datetime", "null": True, "index": True},
            "max_run_deadline": {"type": "datetime", "null": True, "index": True},
            "stop_notice_sent_at": {"type": "datetime", "null": True, "index": True},
            "stopped_at": {"type": "datetime", "null": True},
            "dormant_at": {"type": "datetime", "null": True, "index": True},
            "expires_at": {"type": "datetime", "null": True, "index": True},
            "deleted_at": {"type": "datetime", "null": True, "index": True},
            "storage_logical_bytes": {
                "type": "bigint",
                "default": 0,
                "db_column": "storage_bytes",
            },
            "storage_physical_bytes": {"type": "bigint", "default": 0},
            "storage_inodes": {"type": "bigint", "default": 0},
            "storage_usage_generation": {"type": "bigint", "default": 0},
            "storage_measured_at": {"type": "datetime", "null": True, "index": True},
            "storage_status": {
                "type": "str",
                "max_length": 24,
                "default": "unknown",
                "index": True,
            },
            "storage_over_limit_since": {
                "type": "datetime",
                "null": True,
                "index": True,
            },
            "dirty_state": {"type": "str", "max_length": 16, "default": "unknown"},
            "unsaved_file_count": {"type": "int", "default": 0},
            "git_change_count": {"type": "int", "default": 0},
            "active_terminal_count": {"type": "int", "default": 0},
            "active_task_count": {"type": "int", "default": 0},
            "debug_active": {"type": "bool", "default": False},
            "runtime_status_at": {"type": "datetime", "null": True},
            "config_version": {"type": "bigint", "default": 1},
            "idempotency_key": {"type": "str", "max_length": 160, "null": True, "unique": True},
            "created_at": {"type": "datetime", "auto_now_add": True},
            "updated_at": {"type": "datetime", "auto_now": True},
        },
        "unique_together": [["project_id", "name"]],
        "indexes": [
            {"fields": ["project_id", "owner_user_id", "state"], "name": "ws_project_owner_state_idx"},
            {"fields": ["state", "last_activity_at"], "name": "ws_state_activity_idx"},
        ],
    },
    {
        "name": "WorkspaceRuntimeBinding",
        "table": "workspace_runtime_binding",
        "fields": {
            "id": {"type": "uuid", "primary_key": True},
            "workspace_id": {"type": "uuid", "unique": True},
            "pool_id": {"type": "uuid", "index": True},
            "placement_id": {"type": "uuid", "null": True, "index": True},
            "lease_id": {"type": "uuid", "null": True, "index": True},
            "runtime_operation_id": {"type": "uuid", "null": True, "index": True},
            "pool_name": {"type": "str", "max_length": 120},
            "pool_target_kind": {"type": "str", "max_length": 24},
            "pool_storage_mode": {"type": "str", "max_length": 24},
            "placement_version": {"type": "bigint", "default": 0},
            "runtime_state": {"type": "str", "max_length": 24, "default": "unbound", "index": True},
            "sync_version": {"type": "bigint", "default": 1},
            "synced_at": {"type": "datetime", "null": True, "index": True},
            "idempotency_key": {"type": "str", "max_length": 160, "null": True, "unique": True},
            "created_at": {"type": "datetime", "auto_now_add": True},
            "updated_at": {"type": "datetime", "auto_now": True},
        },
        "indexes": [{"fields": ["pool_id", "runtime_state"], "name": "ws_bind_pool_state_idx"}],
    },
    {
        "name": "WorkspaceRuntimeTemplateVersion",
        "table": "workspace_runtime_template_version",
        "fields": {
            "id": {"type": "uuid", "primary_key": True},
            "name": {"type": "str", "max_length": 120},
            "version": {"type": "int"},
            "repository_version": {"type": "bigint", "default": 1},
            "image_digest": {"type": "str", "max_length": 71, "index": True},
            "extension_digest": {"type": "str", "max_length": 71, "default": ""},
            "architectures_json": {"type": "json", "default": "[]"},
            "runtime_defaults_json": {"type": "json", "default": "{}"},
            "template_definition_json": {"type": "json", "default": "{}"},
            "config_schema_version": {"type": "int", "default": 1},
            "volume_schema_version": {"type": "int", "default": 1},
            "min_gateway_version": {"type": "str", "max_length": 32, "default": "1.0.0"},
            "min_agent_version": {"type": "str", "max_length": 32, "default": "1.0.0"},
            "min_protocol_version": {"type": "int", "default": 1},
            "sbom_ref": {"type": "str", "max_length": 500, "default": ""},
            "signature_ref": {"type": "str", "max_length": 500, "default": ""},
            "release_key_id": {"type": "str", "max_length": 128, "default": "", "index": True},
            "attestation_hash": {"type": "str", "max_length": 64, "null": True, "unique": True},
            "verified_at": {"type": "datetime", "null": True, "index": True},
            "vulnerability_state": {"type": "str", "max_length": 24, "default": "pending", "index": True},
            "rollout_state": {"type": "str", "max_length": 24, "default": "draft", "index": True},
            "canary_percent": {"type": "int", "default": 0},
            "rollback_target_id": {"type": "uuid", "null": True, "index": True},
            "block_reason": {"type": "str", "max_length": 500, "default": ""},
            "blocked_at": {"type": "datetime", "null": True, "index": True},
            "published_at": {"type": "datetime", "null": True},
            "idempotency_key": {"type": "str", "max_length": 160, "null": True, "unique": True},
            "created_at": {"type": "datetime", "auto_now_add": True},
            "updated_at": {"type": "datetime", "auto_now": True},
        },
        "unique_together": [["name", "version"]],
        "indexes": [
            {"fields": ["rollout_state", "vulnerability_state"], "name": "ws_tpl_rollout_vuln_idx"},
        ],
    },
    {
        "name": "WorkspaceImageBinding",
        "table": "workspace_image_binding",
        "fields": {
            "id": {"type": "uuid", "primary_key": True},
            "workspace_id": {"type": "uuid", "unique": True},
            "current_template_id": {"type": "uuid", "index": True},
            "target_template_id": {"type": "uuid", "null": True, "index": True},
            "state": {"type": "str", "max_length": 24, "default": "current", "index": True},
            "current_config_schema_version": {"type": "int", "default": 1},
            "current_volume_schema_version": {"type": "int", "default": 1},
            "target_assigned_at": {"type": "datetime", "null": True, "index": True},
            "upgrade_deadline": {"type": "datetime", "null": True, "index": True},
            "last_error_code": {"type": "str", "max_length": 64, "default": ""},
            "version": {"type": "bigint", "default": 1},
            "idempotency_key": {"type": "str", "max_length": 160, "null": True, "unique": True},
            "created_at": {"type": "datetime", "auto_now_add": True},
            "updated_at": {"type": "datetime", "auto_now": True},
        },
        "indexes": [
            {"fields": ["state", "target_assigned_at"], "name": "ws_image_binding_state_idx"},
        ],
    },
    {
        "name": "WorkspaceRecoveryPoint",
        "table": "workspace_recovery_point",
        "fields": {
            "id": {"type": "uuid", "primary_key": True},
            "version": {"type": "bigint", "default": 1},
            "workspace_id": {"type": "uuid", "index": True},
            "source_template_id": {"type": "uuid", "index": True},
            "target_template_id": {"type": "uuid", "index": True},
            "source_image_digest": {"type": "str", "max_length": 71},
            "source_extension_digest": {"type": "str", "max_length": 71, "default": ""},
            "source_config_schema_version": {"type": "int"},
            "source_volume_schema_version": {"type": "int"},
            "volume_ref": {"type": "str", "max_length": 500},
            "recovery_ref": {"type": "str", "max_length": 500, "null": True, "unique": True},
            "git_head": {"type": "str", "max_length": 64, "default": ""},
            "dirty_hash": {"type": "str", "max_length": 71, "default": ""},
            "extensions_json": {"type": "json", "default": "[]"},
            "state": {"type": "str", "max_length": 24, "default": "creating", "index": True},
            "idempotency_key": {"type": "str", "max_length": 128, "unique": True},
            "migration_attempts": {"type": "int", "default": 0},
            "cleanup_attempts": {"type": "int", "default": 0},
            "error_code": {"type": "str", "max_length": 64, "default": ""},
            "error_message": {"type": "str", "max_length": 500, "default": ""},
            "ready_at": {"type": "datetime", "null": True},
            "applied_at": {"type": "datetime", "null": True},
            "restored_at": {"type": "datetime", "null": True},
            "deleted_at": {"type": "datetime", "null": True, "index": True},
            "created_at": {"type": "datetime", "auto_now_add": True},
            "updated_at": {"type": "datetime", "auto_now": True},
        },
        "indexes": [
            {"fields": ["workspace_id", "state"], "name": "ws_recovery_workspace_state_idx"},
            {"fields": ["source_template_id", "target_template_id"], "name": "ws_recovery_template_pair_idx"},
        ],
    },
    {
        "name": "WorkspaceOperation",
        "table": "workspace_operation",
        "fields": {
            "id": {"type": "uuid", "primary_key": True},
            "workspace_id": {"type": "uuid", "index": True},
            "actor_user_id": {"type": "int", "index": True},
            "kind": {"type": "str", "max_length": 24, "index": True},
            "idempotency_key": {"type": "str", "max_length": 128, "unique": True},
            "state": {"type": "str", "max_length": 24, "default": "pending", "index": True},
            "expected_workspace_version": {"type": "bigint"},
            "request_json": {"type": "json", "default": "{}"},
            "result_json": {"type": "json", "default": "{}"},
            "capability_cleanup_state": {"type": "str", "max_length": 16, "default": "none", "index": True},
            "runtime_start_cleanup_state": {"type": "str", "max_length": 16, "default": "none", "index": True},
            "error_code": {"type": "str", "max_length": 64, "default": ""},
            "error_message": {"type": "str", "max_length": 500, "default": ""},
            "attempts": {"type": "int", "default": 0},
            "version": {"type": "bigint", "default": 1},
            "started_at": {"type": "datetime", "null": True},
            "completed_at": {"type": "datetime", "null": True},
            "created_at": {"type": "datetime", "auto_now_add": True},
            "updated_at": {"type": "datetime", "auto_now": True},
        },
        "indexes": [{"fields": ["workspace_id", "state"], "name": "ws_op_workspace_state_idx"}],
    },
    {
        "name": "WorkspaceReservation",
        "table": "workspace_reservation",
        "fields": {
            "id": {"type": "uuid", "primary_key": True},
            "workspace_id": {"type": "uuid", "unique": True},
            "pool_id": {"type": "uuid", "index": True},
            "operation_id": {"type": "uuid", "unique": True},
            "state": {"type": "str", "max_length": 24, "default": "reserved", "index": True},
            "cpu_millicores": {"type": "int"},
            "memory_bytes": {"type": "bigint"},
            "disk_bytes": {"type": "bigint"},
            "disk_inodes": {"type": "bigint", "default": 100_000},
            "storage_reservation_id": {
                "type": "uuid",
                "null": True,
                "unique": True,
            },
            "storage_allocation_id": {
                "type": "uuid",
                "null": True,
                "unique": True,
            },
            "expires_at": {"type": "datetime", "index": True},
            "released_at": {"type": "datetime", "null": True},
            "version": {"type": "bigint", "default": 1},
            "idempotency_key": {"type": "str", "max_length": 160, "null": True, "unique": True},
            "created_at": {"type": "datetime", "auto_now_add": True},
            "updated_at": {"type": "datetime", "auto_now": True},
        },
        "indexes": [{"fields": ["pool_id", "state"], "name": "ws_res_pool_state_idx"}],
    },
    {
        "name": "WorkspaceStorageUsage",
        "table": "workspace_storage_usage",
        "fields": {
            "id": {"type": "uuid", "primary_key": True},
            "workspace_id": {"type": "uuid", "index": True},
            "generation": {"type": "bigint"},
            "logical_bytes": {"type": "bigint"},
            "physical_bytes": {"type": "bigint"},
            "inodes": {"type": "bigint"},
            "measured_at": {"type": "datetime", "index": True},
            "source": {"type": "str", "max_length": 32, "default": "runtime_agent"},
            "idempotency_key": {
                "type": "str",
                "max_length": 160,
                "unique": True,
            },
            "created_at": {"type": "datetime", "auto_now_add": True},
        },
        "unique_together": [["workspace_id", "generation"]],
        "indexes": [
            {
                "fields": ["workspace_id", "generation"],
                "name": "ws_usage_workspace_gen_idx",
            }
        ],
    },
    {
        "name": "WorkspaceStorageAccountingOutbox",
        "table": "workspace_storage_accounting_outbox",
        "fields": {
            "id": {"type": "uuid", "primary_key": True},
            "workspace_id": {"type": "uuid", "index": True},
            "event_kind": {"type": "str", "max_length": 24, "index": True},
            "generation": {"type": "bigint", "default": 0},
            "payload_json": {"type": "json", "default": "{}"},
            "state": {
                "type": "str",
                "max_length": 24,
                "default": "pending",
                "index": True,
            },
            "attempts": {"type": "int", "default": 0},
            "available_at": {"type": "datetime", "index": True},
            "lease_expires_at": {"type": "datetime", "null": True, "index": True},
            "delivered_at": {"type": "datetime", "null": True},
            "last_error": {"type": "str", "max_length": 500, "default": ""},
            "version": {"type": "bigint", "default": 1},
            "idempotency_key": {
                "type": "str",
                "max_length": 160,
                "unique": True,
            },
            "created_at": {"type": "datetime", "auto_now_add": True},
            "updated_at": {"type": "datetime", "auto_now": True},
        },
        "indexes": [
            {
                "fields": ["state", "available_at"],
                "name": "ws_storage_outbox_ready_idx",
            },
            {
                "fields": ["workspace_id", "event_kind", "generation"],
                "name": "ws_storage_outbox_resource_idx",
            },
        ],
    },
    {
        "name": "WorkspaceStorageGovernanceTask",
        "table": "workspace_storage_governance_task",
        "fields": {
            "id": {"type": "uuid", "primary_key": True},
            "workspace_id": {"type": "uuid", "index": True},
            "owner_user_id": {"type": "int", "index": True},
            "observed_generation": {"type": "bigint"},
            "state": {
                "type": "str",
                "max_length": 24,
                "default": "pending",
                "index": True,
            },
            "reason_dimensions_json": {"type": "json", "default": "[]"},
            "attempts": {"type": "int", "default": 0},
            "available_at": {"type": "datetime", "index": True},
            "notification_sent_at": {"type": "datetime", "null": True},
            "stop_requested_at": {"type": "datetime", "null": True},
            "resolved_at": {"type": "datetime", "null": True},
            "last_error": {"type": "str", "max_length": 500, "default": ""},
            "version": {"type": "bigint", "default": 1},
            "idempotency_key": {
                "type": "str",
                "max_length": 160,
                "unique": True,
            },
            "created_at": {"type": "datetime", "auto_now_add": True},
            "updated_at": {"type": "datetime", "auto_now": True},
        },
        "indexes": [
            {
                "fields": ["state", "available_at"],
                "name": "ws_governance_ready_idx",
            }
        ],
    },
    {
        "name": "WorkspaceUserAdmission",
        "table": "workspace_user_admission",
        "fields": {
            "owner_user_id": {"type": "int", "primary_key": True},
            "idempotency_key": {"type": "str", "max_length": 160, "null": True, "unique": True},
            "created_at": {"type": "datetime", "auto_now_add": True},
            "updated_at": {"type": "datetime", "auto_now": True},
        },
    },
    {
        "name": "WorkspaceQuotaLock",
        "table": "workspace_quota_lock",
        "fields": {
            "id": {"type": "uuid", "primary_key": True},
            "owner_user_id": {"type": "int", "unique": True},
            "version": {"type": "bigint", "default": 1},
            "idempotency_key": {"type": "str", "max_length": 160, "null": True, "unique": True},
            "created_at": {"type": "datetime", "auto_now_add": True},
            "updated_at": {"type": "datetime", "auto_now": True},
        },
    },
    {
        "name": "WorkspaceGitBinding",
        "table": "workspace_git_binding",
        "fields": {
            "id": {"type": "uuid", "primary_key": True},
            "workspace_id": {"type": "uuid", "unique": True},
            "project_id": {"type": "uuid", "index": True},
            "code_repository_id": {"type": "uuid", "index": True},
            "provider_kind": {"type": "str", "max_length": 32, "default": "git"},
            "https_clone_url": {"type": "str", "max_length": 500, "default": ""},
            "ssh_clone_url": {"type": "str", "max_length": 500, "default": ""},
            "interactive_private_key_secret_ref": {"type": "str", "max_length": 500, "default": ""},
            "interactive_public_key": {"type": "text", "default": ""},
            "interactive_key_fingerprint": {"type": "str", "max_length": 128, "default": ""},
            "interactive_grant_id": {"type": "uuid", "null": True, "index": True},
            "snapshot_private_key_secret_ref": {"type": "str", "max_length": 500, "default": ""},
            "snapshot_public_key": {"type": "text", "default": ""},
            "snapshot_key_fingerprint": {"type": "str", "max_length": 128, "default": ""},
            "snapshot_grant_id": {"type": "uuid", "null": True, "index": True},
            "ssh_known_hosts_secret_ref": {"type": "str", "max_length": 500, "default": ""},
            "deploy_key_state": {"type": "str", "max_length": 24, "default": "pending", "index": True},
            "default_branch": {"type": "str", "max_length": 255, "default": "main"},
            "checkout_ref": {"type": "str", "max_length": 255, "default": "main"},
            "initial_commit": {"type": "str", "max_length": 64, "default": ""},
            "last_push_commit": {"type": "str", "max_length": 64, "default": ""},
            "repository_version": {"type": "bigint", "default": 1},
            "state": {"type": "str", "max_length": 24, "default": "provisioning", "index": True},
            "idempotency_key": {"type": "str", "max_length": 160, "null": True, "unique": True},
            "created_at": {"type": "datetime", "auto_now_add": True},
            "updated_at": {"type": "datetime", "auto_now": True},
        },
        "indexes": [{"fields": ["project_id", "code_repository_id"], "name": "ws_git_project_repo_idx"}],
    },
    {
        "name": "WorkspaceCredentialGrant",
        "table": "workspace_credential_grant",
        "fields": {
            "id": {"type": "uuid", "primary_key": True},
            "version": {"type": "bigint", "default": 1},
            "workspace_id": {"type": "uuid", "index": True},
            "project_id": {"type": "uuid", "index": True},
            "user_id": {"type": "int", "index": True},
            "code_repository_id": {"type": "uuid", "index": True},
            "provider_grant_id": {"type": "uuid", "null": True, "index": True},
            "grant_kind": {"type": "str", "max_length": 24},
            "scope": {"type": "str", "max_length": 64},
            "token_hash": {"type": "str", "max_length": 64, "unique": True},
            "token_hash_prefix": {"type": "str", "max_length": 16},
            "refresh_secret_ref": {"type": "str", "max_length": 500, "default": ""},
            "lease_id": {"type": "uuid"},
            "fencing_epoch": {"type": "bigint"},
            "expires_at": {"type": "datetime", "index": True},
            "residual_until": {"type": "datetime", "null": True, "index": True},
            "revoked_at": {"type": "datetime", "null": True, "index": True},
            "revoke_reason": {"type": "str", "max_length": 120, "default": ""},
            "idempotency_key": {
                "type": "str",
                "max_length": 160,
                "null": True,
                "unique": True,
            },
            "created_at": {"type": "datetime", "auto_now_add": True},
            "updated_at": {"type": "datetime", "auto_now": True},
        },
        "indexes": [
            {"fields": ["workspace_id", "revoked_at"], "name": "ws_grant_workspace_idx"},
            {"fields": ["project_id", "user_id"], "name": "ws_grant_project_user_idx"},
        ],
    },
    {
        "name": "WorkspaceCapabilityGrant",
        "table": "workspace_capability_grant",
        "fields": {
            "id": {"type": "uuid", "primary_key": True},
            "version": {"type": "bigint", "default": 0},
            "workspace_id": {"type": "uuid", "index": True},
            "project_id": {"type": "uuid", "index": True},
            "user_id": {"type": "int", "index": True},
            "scopes_json": {"type": "json", "default": "[]"},
            "token_hash": {"type": "str", "max_length": 64, "unique": True},
            "token_hash_prefix": {"type": "str", "max_length": 16},
            "secret_ref": {"type": "str", "max_length": 500},
            "secret_claim_id": {"type": "uuid", "null": True},
            "secret_claim_generation": {"type": "bigint", "default": 0},
            "secret_deleted_at": {"type": "datetime", "null": True, "index": True},
            "idempotency_key": {
                "type": "str",
                "max_length": 160,
                "null": True,
                "unique": True,
            },
            "lease_id": {"type": "uuid", "index": True},
            "fencing_epoch": {"type": "bigint"},
            "expires_at": {"type": "datetime", "index": True},
            "revoked_at": {"type": "datetime", "null": True, "index": True},
            "revoke_reason": {"type": "str", "max_length": 120, "default": ""},
            "created_at": {"type": "datetime", "auto_now_add": True},
            "updated_at": {"type": "datetime", "auto_now": True},
        },
        "indexes": [
            {"fields": ["workspace_id", "revoked_at"], "name": "ws_cap_workspace_active_idx"},
            {"fields": ["lease_id", "fencing_epoch"], "name": "ws_cap_lease_epoch_idx"},
        ],
    },
    {
        "name": "WorkspaceTrafficUsage",
        "table": "workspace_traffic_usage",
        "fields": {
            "id": {"type": "uuid", "primary_key": True},
            "workspace_id": {"type": "uuid", "index": True},
            "project_id": {"type": "uuid", "index": True},
            "owner_user_id": {"type": "int", "index": True},
            "pool_id": {"type": "uuid", "index": True},
            "lease_id": {"type": "uuid", "index": True},
            "fencing_epoch": {"type": "bigint"},
            "placement_version": {"type": "bigint"},
            "protocol": {"type": "str", "max_length": 16, "index": True},
            "window_started_at": {"type": "datetime", "index": True},
            "window_ended_at": {"type": "datetime", "index": True},
            "ingress_bytes": {"type": "bigint", "default": 0},
            "egress_bytes": {"type": "bigint", "default": 0},
            "peak_connections": {"type": "int", "default": 1},
            "active_milliseconds": {"type": "bigint", "default": 0},
            "rate_limit_events": {"type": "int", "default": 0},
            "backpressure_milliseconds": {"type": "bigint", "default": 0},
            "abnormal_disconnects": {"type": "int", "default": 0},
            "http_429_count": {"type": "int", "default": 0},
            "http_503_count": {"type": "int", "default": 0},
            "websocket_close_1009_count": {"type": "int", "default": 0},
            "websocket_close_1013_count": {"type": "int", "default": 0},
            "aborted_uploads": {"type": "int", "default": 0},
            "estimated_cost_microunits": {"type": "bigint", "default": 0},
            "idempotency_key": {
                "type": "str",
                "max_length": 160,
                "null": True,
                "unique": True,
            },
            "created_at": {"type": "datetime", "auto_now_add": True},
        },
        "indexes": [
            {"fields": ["workspace_id", "window_started_at"], "name": "ws_traffic_workspace_at_idx"},
            {"fields": ["project_id", "window_started_at"], "name": "ws_traffic_project_at_idx"},
            {"fields": ["pool_id", "window_started_at"], "name": "ws_traffic_pool_at_idx"},
        ],
    },
    {
        "name": "WorkspaceInferenceProvider", "table": "workspace_inference_provider",
        "fields": {
            "id": {"type": "uuid", "primary_key": True}, "name": {"type": "str", "max_length": 64, "unique": True},
            "protocol": {"type": "str", "max_length": 32}, "base_url": {"type": "str", "max_length": 500},
            "egress_policy": {"type": "str", "max_length": 64}, "state": {"type": "str", "max_length": 24, "default": "disabled", "index": True},
            "timeout_seconds": {"type": "int"}, "max_concurrency": {"type": "int"},
            "max_request_bytes": {"type": "int"}, "max_response_bytes": {"type": "int"}, "max_stream_seconds": {"type": "int"},
            "models_json": {"type": "json", "default": "[]"},
            "pricing_json": {"type": "json", "default": "{}"},
            "config_revision": {"type": "bigint", "default": 1}, "idempotency_key": {"type": "str", "max_length": 160, "null": True, "unique": True},
            "created_at": {"type": "datetime", "auto_now_add": True}, "updated_at": {"type": "datetime", "auto_now": True},
        }, "indexes": [{"fields": ["state", "name"], "name": "ws_infer_provider_state_idx"}],
    },
    {
        "name": "WorkspaceInferenceCredential", "table": "workspace_inference_credential",
        "fields": {
            "id": {"type": "uuid", "primary_key": True}, "provider_id": {"type": "uuid", "index": True},
            "owner_kind": {"type": "str", "max_length": 16, "index": True}, "owner_user_id": {"type": "int", "null": True, "index": True},
            "secret_ref": {"type": "str", "max_length": 500}, "state": {"type": "str", "max_length": 24, "default": "active", "index": True},
            "key_version": {"type": "int", "default": 0}, "expires_at": {"type": "datetime", "null": True, "index": True},
            "revoked_at": {"type": "datetime", "null": True, "index": True}, "last_used_at": {"type": "datetime", "null": True},
            "version": {"type": "bigint", "default": 1}, "idempotency_key": {"type": "str", "max_length": 160, "null": True, "unique": True},
            "created_at": {"type": "datetime", "auto_now_add": True}, "updated_at": {"type": "datetime", "auto_now": True},
        }, "indexes": [{"fields": ["provider_id", "owner_user_id", "state"], "name": "ws_infer_credential_idx"}],
    },
    {
        "name": "WorkspaceInferencePoolMember", "table": "workspace_inference_pool_member",
        "fields": {
            "id": {"type": "uuid", "primary_key": True}, "provider_id": {"type": "uuid", "index": True},
            "credential_id": {"type": "uuid", "unique": True}, "priority": {"type": "int", "default": 100},
            "max_concurrency": {"type": "int"}, "rpm_limit": {"type": "int", "default": 0}, "tpm_limit": {"type": "int", "default": 0},
            "state": {"type": "str", "max_length": 24, "default": "active", "index": True}, "cooldown_until": {"type": "datetime", "null": True, "index": True},
            "version": {"type": "bigint", "default": 1}, "idempotency_key": {"type": "str", "max_length": 160, "null": True, "unique": True},
            "created_at": {"type": "datetime", "auto_now_add": True}, "updated_at": {"type": "datetime", "auto_now": True},
        }, "indexes": [{"fields": ["provider_id", "state", "priority"], "name": "ws_infer_pool_select_idx"}],
    },
    {
        "name": "WorkspaceInferenceSession", "table": "workspace_inference_session",
        "fields": {
            "id": {"type": "uuid", "primary_key": True}, "workspace_id": {"type": "uuid", "index": True}, "project_id": {"type": "uuid", "index": True},
            "owner_user_id": {"type": "int", "index": True}, "provider_id": {"type": "uuid", "index": True}, "credential_id": {"type": "uuid", "index": True},
            "credential_source": {"type": "str", "max_length": 16}, "model_id": {"type": "str", "max_length": 128},
            "state": {"type": "str", "max_length": 24, "default": "active", "index": True}, "last_activity_at": {"type": "datetime", "null": True, "index": True},
            "version": {"type": "bigint", "default": 1}, "idempotency_key": {"type": "str", "max_length": 160, "null": True, "unique": True},
            "created_at": {"type": "datetime", "auto_now_add": True}, "updated_at": {"type": "datetime", "auto_now": True},
        }, "indexes": [{"fields": ["workspace_id", "owner_user_id", "last_activity_at"], "name": "ws_infer_session_lookup_idx"}],
    },
    {
        "name": "WorkspaceInferenceRun", "table": "workspace_inference_run",
        "fields": {
            "id": {"type": "uuid", "primary_key": True}, "session_id": {"type": "uuid", "index": True}, "workspace_id": {"type": "uuid", "index": True},
            "project_id": {"type": "uuid", "index": True}, "owner_user_id": {"type": "int", "index": True}, "provider_id": {"type": "uuid", "index": True},
            "credential_id": {"type": "uuid", "index": True}, "pool_member_id": {"type": "uuid", "null": True, "index": True},
            "model_id": {"type": "str", "max_length": 128}, "state": {"type": "str", "max_length": 24, "default": "queued", "index": True},
            "request_hash": {"type": "str", "max_length": 64}, "idempotency_key": {"type": "str", "max_length": 160, "unique": True},
            "attempt": {"type": "int", "default": 1}, "started_at": {"type": "datetime", "null": True}, "completed_at": {"type": "datetime", "null": True},
            "error_code": {"type": "str", "max_length": 64, "default": ""}, "version": {"type": "bigint", "default": 1},
            "created_at": {"type": "datetime", "auto_now_add": True}, "updated_at": {"type": "datetime", "auto_now": True},
        }, "indexes": [{"fields": ["workspace_id", "state", "created_at"], "name": "ws_infer_run_queue_idx"}],
    },
    {
        "name": "WorkspaceInferenceReservation", "table": "workspace_inference_reservation",
        "fields": {
            "id": {"type": "uuid", "primary_key": True}, "run_id": {"type": "uuid", "unique": True},
            "provider_id": {"type": "uuid", "index": True}, "pool_member_id": {"type": "uuid", "null": True, "index": True},
            "credential_id": {"type": "uuid", "index": True}, "owner_user_id": {"type": "int", "index": True},
            "state": {"type": "str", "max_length": 24, "default": "reserved", "index": True},
            "expires_at": {"type": "datetime", "index": True}, "released_at": {"type": "datetime", "null": True},
            "version": {"type": "bigint", "default": 1}, "idempotency_key": {"type": "str", "max_length": 160, "unique": True},
            "created_at": {"type": "datetime", "auto_now_add": True}, "updated_at": {"type": "datetime", "auto_now": True},
        }, "indexes": [{"fields": ["provider_id", "state", "expires_at"], "name": "ws_infer_reservation_provider_idx"}, {"fields": ["pool_member_id", "state", "expires_at"], "name": "ws_infer_reservation_pool_idx"}],
    },
    {
        "name": "WorkspaceInferenceUsage", "table": "workspace_inference_usage",
        "fields": {
            "id": {"type": "uuid", "primary_key": True}, "run_id": {"type": "uuid", "index": True}, "workspace_id": {"type": "uuid", "index": True},
            "project_id": {"type": "uuid", "index": True}, "owner_user_id": {"type": "int", "index": True}, "provider_id": {"type": "uuid", "index": True},
            "input_tokens": {"type": "bigint", "default": 0}, "output_tokens": {"type": "bigint", "default": 0}, "total_tokens": {"type": "bigint", "default": 0},
            "cost_microunits": {"type": "bigint", "default": 0}, "provider_usage_id": {"type": "str", "max_length": 160, "default": ""},
            "attempt": {"type": "int"}, "idempotency_key": {"type": "str", "max_length": 160, "unique": True}, "created_at": {"type": "datetime", "auto_now_add": True},
        }, "unique_together": [["run_id", "attempt"]], "indexes": [{"fields": ["workspace_id", "created_at"], "name": "ws_infer_usage_workspace_idx"}],
    },
    {
        "name": "WorkspaceExtensionSource", "table": "workspace_extension_source",
        "fields": {
            "id": {"type": "uuid", "primary_key": True}, "name": {"type": "str", "max_length": 64, "unique": True},
            "state": {"type": "str", "max_length": 24, "default": "disabled", "index": True}, "artifact_prefix": {"type": "str", "max_length": 500},
            "public_key_ref": {"type": "str", "max_length": 500}, "version": {"type": "bigint", "default": 1},
            "idempotency_key": {"type": "str", "max_length": 160, "null": True, "unique": True}, "created_at": {"type": "datetime", "auto_now_add": True}, "updated_at": {"type": "datetime", "auto_now": True},
        }, "indexes": [{"fields": ["state", "name"], "name": "ws_extension_source_state_idx"}],
    },
    {
        "name": "WorkspaceExtensionPolicy", "table": "workspace_extension_policy",
        "fields": {
            "id": {"type": "uuid", "primary_key": True}, "project_id": {"type": "uuid", "null": True, "unique": True},
            "revision": {"type": "bigint", "default": 1}, "state": {"type": "str", "max_length": 24, "default": "active", "index": True},
            "extensions_json": {"type": "json", "default": "[]"}, "idempotency_key": {"type": "str", "max_length": 160, "null": True, "unique": True},
            "created_at": {"type": "datetime", "auto_now_add": True}, "updated_at": {"type": "datetime", "auto_now": True},
        }, "indexes": [{"fields": ["state", "project_id"], "name": "ws_extension_policy_scope_idx"}],
    },
    {
        "name": "WorkspaceExtensionInstallation", "table": "workspace_extension_installation",
        "fields": {
            "id": {"type": "uuid", "primary_key": True}, "workspace_id": {"type": "uuid", "index": True}, "project_id": {"type": "uuid", "index": True},
            "requested_by_user_id": {"type": "int", "index": True}, "extension_id": {"type": "str", "max_length": 128}, "version": {"type": "str", "max_length": 64},
            "sha256": {"type": "str", "max_length": 64}, "artifact_ref": {"type": "str", "max_length": 500}, "signature_ref": {"type": "str", "max_length": 500}, "policy_revision": {"type": "bigint"},
            "state": {"type": "str", "max_length": 24, "default": "requested", "index": True}, "error_code": {"type": "str", "max_length": 64, "default": ""},
            "applied_at": {"type": "datetime", "null": True}, "version_lock": {"type": "bigint", "default": 1}, "idempotency_key": {"type": "str", "max_length": 160, "unique": True},
            "created_at": {"type": "datetime", "auto_now_add": True}, "updated_at": {"type": "datetime", "auto_now": True},
        }, "unique_together": [["workspace_id", "extension_id"]], "indexes": [{"fields": ["workspace_id", "state"], "name": "ws_extension_install_state_idx"}],
    },
]

DATABASE_MODELS_BY_NAME = {item["name"]: item for item in DATABASE_MODELS}

DATABASE_MODELS_BY_NAME["WorkspaceUserAdmission"]["access"] = {
    "operations": ["get"],
    "readable_fields": ["owner_user_id", "created_at", "updated_at"],
    "writable_fields": [],
    "filters": {},
    "ordering": [],
    "max_page_size": 1,
    "scope": {"kind": "plugin"},
}

DATABASE_MODELS_BY_NAME["Workspace"]["access"] = {
    # delete 仅用于失败 create 残留丢弃（repositories.lifecycle._discard_failed_create）
    "operations": ["get", "list", "count", "create", "update", "delete"],
    "readable_fields": [
        "id", "project_id", "owner_user_id", "name", "state", "desired_state",
        "runtime_pool_id", "runtime_template_version_id", "resource_class",
        "volume_ref", "storage_logical_bytes", "storage_physical_bytes", "storage_inodes",
        "storage_usage_generation", "storage_measured_at", "storage_status",
        "storage_over_limit_since", "idle_timeout_seconds", "max_runtime_seconds", "deleted_at",
        "last_activity_at", "last_started_at", "idle_deadline", "max_run_deadline",
        "stop_notice_sent_at",
        "stopped_at", "dormant_at", "expires_at", "dirty_state", "unsaved_file_count", "git_change_count",
        "active_terminal_count", "active_task_count", "debug_active", "runtime_status_at",
        "version", "idempotency_key", "created_at", "updated_at",
    ],
    "writable_fields": [
        "project_id", "owner_user_id", "name", "state", "desired_state",
        "runtime_pool_id", "runtime_template_version_id", "resource_class",
        "volume_ref", "storage_logical_bytes", "storage_physical_bytes", "storage_inodes",
        "storage_usage_generation", "storage_measured_at", "storage_status",
        "storage_over_limit_since", "last_activity_at", "last_started_at",
        "idle_timeout_seconds",
        "max_runtime_seconds",
        "idle_deadline", "max_run_deadline", "stop_notice_sent_at",
        "stopped_at", "dormant_at", "expires_at", "deleted_at",
        "dirty_state", "unsaved_file_count", "git_change_count", "active_terminal_count",
        "active_task_count", "debug_active", "runtime_status_at",
    ],
    "filters": {
        "id": ["eq"],
        "project_id": ["eq"],
        "owner_user_id": ["eq"],
        "state": ["eq", "in"],
        "desired_state": ["eq"],
        "runtime_template_version_id": ["eq", "in"],
        "storage_status": ["eq", "in"],
        "deleted_at": ["is_null"],
        "idle_deadline": ["is_null", "lte"],
        "max_run_deadline": ["is_null", "lte"],
        "stop_notice_sent_at": ["is_null"],
        "stopped_at": ["is_null", "lte"],
    },
    "ordering": ["id"],
    "max_page_size": 500,
    "scope": {"kind": "plugin"},
    "concurrency": {"version_field": "version", "idempotency_field": "idempotency_key"},
}

DATABASE_MODELS_BY_NAME["WorkspaceCapabilityGrant"]["access"] = {
    "operations": ["list", "create", "update"],
    "readable_fields": [
        "id", "version", "workspace_id", "project_id", "user_id",
        "scopes_json", "token_hash", "token_hash_prefix", "secret_ref",
        "secret_claim_id", "secret_claim_generation", "secret_deleted_at",
        "idempotency_key", "lease_id", "fencing_epoch", "expires_at",
        "revoked_at", "revoke_reason", "created_at", "updated_at",
    ],
    "writable_fields": [
        "workspace_id", "project_id", "user_id", "scopes_json",
        "token_hash", "token_hash_prefix", "secret_ref", "lease_id",
        "secret_claim_id", "secret_claim_generation", "secret_deleted_at",
        "fencing_epoch", "expires_at", "revoked_at", "revoke_reason",
    ],
    "filters": {
        "id": ["gt"],
        "workspace_id": ["eq"],
        "token_hash": ["eq"],
        "secret_ref": ["eq"],
        "secret_claim_generation": ["gt"],
        "secret_deleted_at": ["is_null"],
        "expires_at": ["lte"],
        "idempotency_key": ["eq"],
        "lease_id": ["eq"],
        "fencing_epoch": ["eq"],
        "revoked_at": ["is_null"],
    },
    "ordering": ["id"],
    "max_page_size": 100,
    "scope": {"kind": "plugin"},
    "concurrency": {
        "version_field": "version",
        "idempotency_field": "idempotency_key",
    },
}

DATABASE_MODELS_BY_NAME["WorkspaceGitBinding"]["access"] = {
    # delete 仅用于失败 create 残留丢弃（repositories.lifecycle._discard_failed_create）
    "operations": ["list", "create", "update", "delete"],
    "readable_fields": [
        "id", "workspace_id", "project_id", "code_repository_id",
        "https_clone_url", "ssh_clone_url", "default_branch", "checkout_ref",
        "interactive_private_key_secret_ref", "interactive_public_key",
        "interactive_key_fingerprint", "interactive_grant_id",
        "snapshot_private_key_secret_ref", "snapshot_public_key",
        "snapshot_key_fingerprint", "snapshot_grant_id",
        "ssh_known_hosts_secret_ref", "deploy_key_state",
        "initial_commit", "last_push_commit", "repository_version", "state", "idempotency_key",
    ],
    "writable_fields": [
        "workspace_id", "project_id", "code_repository_id", "provider_kind",
        "https_clone_url", "ssh_clone_url", "default_branch", "checkout_ref",
        "interactive_private_key_secret_ref", "interactive_public_key",
        "interactive_key_fingerprint", "interactive_grant_id",
        "snapshot_private_key_secret_ref", "snapshot_public_key",
        "snapshot_key_fingerprint", "snapshot_grant_id",
        "ssh_known_hosts_secret_ref", "deploy_key_state",
        "initial_commit", "last_push_commit", "state",
    ],
    "filters": {
        "workspace_id": ["eq"],
        "project_id": ["eq"],
        "code_repository_id": ["eq"],
        "state": ["eq"],
        "deploy_key_state": ["eq", "in"],
    },
    "ordering": ["id"],
    "max_page_size": 500,
    "scope": {"kind": "plugin"},
    "concurrency": {"version_field": "repository_version", "idempotency_field": "idempotency_key"},
}

DATABASE_MODELS_BY_NAME["WorkspaceImageBinding"]["access"] = {
    # delete 仅用于失败 create 残留丢弃（repositories.lifecycle._discard_failed_create）
    "operations": ["get", "list", "create", "update", "delete"],
    "readable_fields": list(DATABASE_MODELS_BY_NAME["WorkspaceImageBinding"]["fields"]),
    "writable_fields": [
        "workspace_id", "current_template_id", "target_template_id", "state",
        "current_config_schema_version", "current_volume_schema_version",
        "target_assigned_at", "upgrade_deadline", "last_error_code",
    ],
    "filters": {
        "workspace_id": ["eq", "in"], "current_template_id": ["eq", "in"],
        "target_template_id": ["is_null"], "state": ["eq", "in"],
    },
    "ordering": ["updated_at", "workspace_id", "id"], "max_page_size": 500, "scope": {"kind": "plugin"},
    "concurrency": {"version_field": "version", "idempotency_field": "idempotency_key"},
}

DATABASE_MODELS_BY_NAME["WorkspaceReservation"]["access"] = {
    # delete 仅用于失败 create 残留丢弃（repositories.lifecycle._discard_failed_create）
    "operations": ["get", "list", "create", "update", "delete"],
    "readable_fields": list(DATABASE_MODELS_BY_NAME["WorkspaceReservation"]["fields"]),
    "writable_fields": [
        "workspace_id", "pool_id", "operation_id", "state", "cpu_millicores",
        "memory_bytes", "disk_bytes", "disk_inodes", "storage_reservation_id",
        "storage_allocation_id", "expires_at", "released_at",
    ],
    "filters": {"workspace_id": ["eq", "in"], "pool_id": ["eq"], "state": ["eq"]},
    "ordering": ["id"], "max_page_size": 500, "scope": {"kind": "plugin"},
    "concurrency": {"version_field": "version", "idempotency_field": "idempotency_key"},
}

DATABASE_MODELS_BY_NAME["WorkspaceStorageUsage"]["access"] = {
    "operations": ["get", "list", "create"],
    "readable_fields": list(DATABASE_MODELS_BY_NAME["WorkspaceStorageUsage"]["fields"]),
    "writable_fields": [
        "workspace_id", "generation", "logical_bytes", "physical_bytes", "inodes",
        "measured_at", "source",
    ],
    "filters": {
        "workspace_id": ["eq"],
        "generation": ["eq", "lt", "lte", "gte"],
        "measured_at": ["lte", "gte"],
        "idempotency_key": ["eq"],
    },
    "ordering": ["generation", "measured_at", "id"],
    "max_page_size": 500,
    "scope": {"kind": "plugin"},
    "concurrency": {"idempotency_field": "idempotency_key"},
}

DATABASE_MODELS_BY_NAME["WorkspaceStorageAccountingOutbox"]["access"] = {
    "operations": ["get", "list", "create", "update"],
    "readable_fields": list(
        DATABASE_MODELS_BY_NAME["WorkspaceStorageAccountingOutbox"]["fields"]
    ),
    "writable_fields": [
        "workspace_id", "event_kind", "generation", "payload_json", "state",
        "attempts", "available_at", "lease_expires_at", "delivered_at",
        "last_error",
    ],
    "filters": {
        "workspace_id": ["eq"],
        "event_kind": ["eq"],
        "generation": ["eq", "lte"],
        "state": ["eq", "in"],
        "available_at": ["lte"],
        "idempotency_key": ["eq"],
    },
    "ordering": ["available_at", "created_at", "id"],
    "max_page_size": 100,
    "scope": {"kind": "plugin"},
    "concurrency": {
        "version_field": "version",
        "idempotency_field": "idempotency_key",
    },
}

DATABASE_MODELS_BY_NAME["WorkspaceStorageGovernanceTask"]["access"] = {
    "operations": ["get", "list", "create", "update"],
    "readable_fields": list(
        DATABASE_MODELS_BY_NAME["WorkspaceStorageGovernanceTask"]["fields"]
    ),
    "writable_fields": [
        "workspace_id", "owner_user_id", "observed_generation", "state",
        "reason_dimensions_json", "attempts", "available_at", "notification_sent_at",
        "stop_requested_at", "resolved_at", "last_error",
    ],
    "filters": {
        "workspace_id": ["eq"],
        "state": ["eq", "in"],
        "available_at": ["lte"],
        "idempotency_key": ["eq"],
    },
    "ordering": ["available_at", "created_at", "id"],
    "max_page_size": 500,
    "scope": {"kind": "plugin"},
    "concurrency": {
        "version_field": "version",
        "idempotency_field": "idempotency_key",
    },
}

DATABASE_MODELS_BY_NAME["WorkspaceQuotaLock"]["access"] = {
    "operations": ["list", "create", "update"],
    "readable_fields": list(DATABASE_MODELS_BY_NAME["WorkspaceQuotaLock"]["fields"]),
    "writable_fields": ["owner_user_id"],
    "filters": {"owner_user_id": ["eq"]}, "ordering": ["id"], "max_page_size": 1, "scope": {"kind": "plugin"},
    "concurrency": {"version_field": "version", "idempotency_field": "idempotency_key"},
}

DATABASE_MODELS_BY_NAME["WorkspaceOperation"]["access"] = {
    # delete 仅用于失败 create 残留丢弃（repositories.lifecycle._discard_failed_create）
    "operations": ["get", "list", "create", "update", "delete"],
    "readable_fields": [
        "id", "workspace_id", "actor_user_id", "kind", "idempotency_key",
        "state", "expected_workspace_version", "request_json", "result_json",
        "capability_cleanup_state",
        "runtime_start_cleanup_state",
        "error_code", "error_message", "attempts", "version", "started_at",
        "completed_at", "created_at", "updated_at",
    ],
    "writable_fields": [
        "workspace_id", "actor_user_id", "kind", "state",
        "expected_workspace_version", "request_json", "result_json",
        "capability_cleanup_state",
        "runtime_start_cleanup_state",
        "error_code", "error_message", "attempts", "started_at", "completed_at",
    ],
    "filters": {
        "id": ["gt"], "capability_cleanup_state": ["eq", "in"],
        "runtime_start_cleanup_state": ["eq"],
        "workspace_id": ["eq", "in"], "kind": ["eq", "in"], "state": ["eq", "in"],
        "expected_workspace_version": ["gt"],
        "idempotency_key": ["eq"], "attempts": ["lt"], "updated_at": ["lte"],
    },
    "ordering": ["updated_at", "created_at", "id"],
    "max_page_size": 500,
    "scope": {"kind": "plugin"},
    "concurrency": {
        "version_field": "version",
        "idempotency_field": "idempotency_key",
    },
}

DATABASE_MODELS_BY_NAME["WorkspaceTrafficUsage"]["access"] = {
    "operations": ["list", "create"],
    "readable_fields": list(DATABASE_MODELS_BY_NAME["WorkspaceTrafficUsage"]["fields"]),
    "writable_fields": [
        field
        for field in DATABASE_MODELS_BY_NAME["WorkspaceTrafficUsage"]["fields"]
        if field not in {"id", "created_at", "idempotency_key"}
    ],
    "filters": {
        "workspace_id": ["eq"], "project_id": ["eq"], "idempotency_key": ["eq"],
    },
    "ordering": ["window_started_at", "id"],
    "max_page_size": 500,
    "scope": {"kind": "plugin"},
    "concurrency": {"idempotency_field": "idempotency_key"},
}

for _model_name in (
    "WorkspaceInferenceProvider", "WorkspaceInferencePoolMember", "WorkspaceInferenceSession",
    "WorkspaceInferenceRun", "WorkspaceInferenceReservation", "WorkspaceInferenceUsage", "WorkspaceExtensionSource",
    "WorkspaceExtensionPolicy", "WorkspaceExtensionInstallation",
):
    _definition = DATABASE_MODELS_BY_NAME[_model_name]
    _fields = _definition["fields"]
    _definition["access"] = {
        "operations": ["get", "list", "create", "update"],
        "readable_fields": list(_fields),
        "writable_fields": [
            field for field in _fields
            if field not in {"id", "created_at", "updated_at", "idempotency_key"}
        ],
        "filters": {"idempotency_key": ["eq"], "state": ["eq", "in"]},
        "ordering": ["created_at", "id"], "max_page_size": 500,
        "scope": {"kind": "plugin"},
        "concurrency": {"version_field": "version", "idempotency_field": "idempotency_key"},
    }

DATABASE_MODELS_BY_NAME["WorkspaceInferenceProvider"]["access"]["filters"].update({"name": ["eq"], "state": ["eq", "in"]})
DATABASE_MODELS_BY_NAME["WorkspaceInferenceProvider"]["access"]["ordering"] = ["name", "created_at", "id"]
DATABASE_MODELS_BY_NAME["WorkspaceInferenceProvider"]["access"]["concurrency"]["version_field"] = "config_revision"
DATABASE_MODELS_BY_NAME["WorkspaceInferencePoolMember"]["access"]["filters"].update({"provider_id": ["eq"], "credential_id": ["eq"]})
DATABASE_MODELS_BY_NAME["WorkspaceInferencePoolMember"]["access"]["ordering"] = ["priority", "created_at", "id"]
DATABASE_MODELS_BY_NAME["WorkspaceInferenceSession"]["access"]["filters"].update({"workspace_id": ["eq"], "project_id": ["eq"], "owner_user_id": ["eq"]})
DATABASE_MODELS_BY_NAME["WorkspaceInferenceRun"]["access"]["filters"].update({"session_id": ["eq"], "workspace_id": ["eq"], "project_id": ["eq"]})
DATABASE_MODELS_BY_NAME["WorkspaceInferenceReservation"]["access"]["filters"].update({"run_id": ["eq"], "provider_id": ["eq"], "pool_member_id": ["eq", "is_null"], "credential_id": ["eq"], "expires_at": ["lte"]})
DATABASE_MODELS_BY_NAME["WorkspaceInferenceUsage"]["access"] = {
    "operations": ["list", "create"], "readable_fields": list(DATABASE_MODELS_BY_NAME["WorkspaceInferenceUsage"]["fields"]),
    "writable_fields": [field for field in DATABASE_MODELS_BY_NAME["WorkspaceInferenceUsage"]["fields"] if field not in {"id", "created_at", "idempotency_key"}],
    "filters": {"run_id": ["eq"], "workspace_id": ["eq"], "project_id": ["eq"], "owner_user_id": ["eq"], "idempotency_key": ["eq"]},
    "ordering": ["created_at", "id"], "max_page_size": 500, "scope": {"kind": "plugin"}, "concurrency": {"idempotency_field": "idempotency_key"},
}
DATABASE_MODELS_BY_NAME["WorkspaceExtensionSource"]["access"]["filters"].update({"name": ["eq"]})
DATABASE_MODELS_BY_NAME["WorkspaceExtensionSource"]["access"]["ordering"] = ["name", "created_at", "id"]
DATABASE_MODELS_BY_NAME["WorkspaceExtensionPolicy"]["access"]["filters"].update({"project_id": ["eq", "is_null"]})
DATABASE_MODELS_BY_NAME["WorkspaceExtensionPolicy"]["access"]["ordering"] = ["project_id", "created_at", "id"]
DATABASE_MODELS_BY_NAME["WorkspaceExtensionPolicy"]["access"]["concurrency"]["version_field"] = "revision"
DATABASE_MODELS_BY_NAME["WorkspaceExtensionInstallation"]["access"]["filters"].update({"workspace_id": ["eq"], "project_id": ["eq"], "extension_id": ["eq"]})
DATABASE_MODELS_BY_NAME["WorkspaceExtensionInstallation"]["access"]["ordering"] = ["extension_id", "created_at", "id"]
DATABASE_MODELS_BY_NAME["WorkspaceExtensionInstallation"]["access"]["concurrency"]["version_field"] = "version_lock"

DATABASE_MODELS_BY_NAME["WorkspaceInferenceCredential"]["access"] = {
    "operations": ["get", "list", "create", "update"],
    "readable_fields": [field for field in DATABASE_MODELS_BY_NAME["WorkspaceInferenceCredential"]["fields"] if field != "secret_ref"],
    "writable_fields": [field for field in DATABASE_MODELS_BY_NAME["WorkspaceInferenceCredential"]["fields"] if field not in {"id", "created_at", "updated_at", "idempotency_key"}],
    "filters": {"provider_id": ["eq"], "owner_kind": ["eq"], "owner_user_id": ["eq", "is_null"], "state": ["eq", "in"], "idempotency_key": ["eq"]},
    "ordering": ["created_at", "id"], "max_page_size": 500, "scope": {"kind": "plugin"},
    "concurrency": {"version_field": "version", "idempotency_field": "idempotency_key"},
}

DATABASE_MODELS_BY_NAME["WorkspaceCredentialGrant"]["access"] = {
    "operations": ["list", "create", "update"],
    "readable_fields": list(DATABASE_MODELS_BY_NAME["WorkspaceCredentialGrant"]["fields"]),
    "writable_fields": [
        field
        for field in DATABASE_MODELS_BY_NAME["WorkspaceCredentialGrant"]["fields"]
        if field not in {"id", "version", "created_at", "updated_at", "idempotency_key"}
    ],
    "filters": {
        "workspace_id": ["eq"], "token_hash": ["eq"],
        "lease_id": ["eq"],
        "idempotency_key": ["eq"], "revoked_at": ["is_null"],
    },
    "ordering": ["id"],
    "max_page_size": 100,
    "scope": {"kind": "plugin"},
    "concurrency": {"version_field": "version", "idempotency_field": "idempotency_key"},
}

DATABASE_MODELS_BY_NAME["WorkspaceRuntimeBinding"]["access"] = {
    "operations": ["list", "create", "update"],
    "readable_fields": list(DATABASE_MODELS_BY_NAME["WorkspaceRuntimeBinding"]["fields"]),
    "writable_fields": [
        "workspace_id", "pool_id", "placement_id", "lease_id", "runtime_operation_id",
        "pool_name", "pool_target_kind", "pool_storage_mode", "placement_version",
        "runtime_state", "synced_at",
    ],
    "filters": {
        "workspace_id": ["eq", "in"], "pool_id": ["eq"],
        "runtime_operation_id": ["eq"], "runtime_state": ["eq", "in"],
        "lease_id": ["is_null"], "placement_id": ["is_null"],
        "placement_version": ["gte"],
    },
    "ordering": ["synced_at", "id"],
    "max_page_size": 500,
    "scope": {"kind": "plugin"},
    "concurrency": {"version_field": "sync_version", "idempotency_field": "idempotency_key"},
}

DATABASE_MODELS_BY_NAME["WorkspaceRuntimeTemplateVersion"]["access"] = {
    "operations": ["get", "list", "create", "update"],
    "readable_fields": list(DATABASE_MODELS_BY_NAME["WorkspaceRuntimeTemplateVersion"]["fields"]),
    "writable_fields": [
        field for field in DATABASE_MODELS_BY_NAME["WorkspaceRuntimeTemplateVersion"]["fields"]
        if field not in {
            "id", "repository_version", "idempotency_key", "created_at", "updated_at"
        }
    ],
    "filters": {
        "name": ["eq"], "version": ["eq", "lt"],
        "attestation_hash": ["eq", "is_null"], "vulnerability_state": ["eq"],
        "rollout_state": ["eq", "in"],
        "verified_at": ["is_null"],
    },
    "ordering": ["name", "version", "id"],
    "max_page_size": 500,
    "scope": {"kind": "plugin"},
    "concurrency": {
        "version_field": "repository_version", "idempotency_field": "idempotency_key",
    },
}

DATABASE_MODELS_BY_NAME["WorkspaceRecoveryPoint"]["access"] = {
    "operations": ["get", "list", "create", "update"],
    "readable_fields": list(DATABASE_MODELS_BY_NAME["WorkspaceRecoveryPoint"]["fields"]),
    "writable_fields": [
        field for field in DATABASE_MODELS_BY_NAME["WorkspaceRecoveryPoint"]["fields"]
        if field not in {"id", "version", "idempotency_key", "created_at", "updated_at"}
    ],
    "filters": {
        "workspace_id": ["eq"], "state": ["eq"], "target_template_id": ["eq"],
        "idempotency_key": ["eq"], "deleted_at": ["is_null"],
        "recovery_ref": ["is_null"], "applied_at": ["is_null", "lte"],
    },
    "ordering": ["updated_at", "workspace_id", "applied_at", "created_at", "id"],
    "max_page_size": 500,
    "scope": {"kind": "plugin"},
    "concurrency": {"version_field": "version", "idempotency_field": "idempotency_key"},
}

__all__ = ["DATABASE_MODELS", "DATABASE_MODELS_BY_NAME"]
