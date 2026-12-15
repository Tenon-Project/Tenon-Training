from __future__ import annotations

import pytest

from _venv_helpers import make_allocation, make_job_spec


def test_spec_builds_python_entrypoint_and_args():
    from backend.services.venv_spec import build_venv_run_spec
    spec = build_venv_run_spec(make_job_spec(), make_allocation())
    assert spec.python_version == "3.11"
    assert spec.entrypoint == "python"
    assert spec.args == ("-m", "train", "--epochs", "10")


def test_requirements_fields_and_cache_key():
    from backend.services.venv_spec import build_venv_run_spec
    spec = build_venv_run_spec(make_job_spec(), make_allocation())
    assert spec.requirements_url.startswith("https://")
    assert spec.requirements_sha256 == "a" * 64
    assert spec.wheelhouse_url.startswith("https://")
    assert spec.wheelhouse_sha256 == "b" * 64
    assert spec.venv_archive_url == ""
    assert spec.venv_archive_sha256 == ""
    assert spec.cache_key.startswith("venv-3.11-")


def test_node_payload_includes_wheelhouse_for_offline_install():
    from backend.services.venv_spec import build_venv_run_spec
    payload = build_venv_run_spec(make_job_spec(), make_allocation()).to_node_payload()
    assert payload["wheelhouse_url"].startswith("https://")
    assert payload["wheelhouse_sha256"] == "b" * 64
    assert payload["requirements_sha256"] == "a" * 64


def test_legacy_venv_archive_remains_accepted_when_no_wheelhouse():
    from backend.services.venv_spec import build_venv_run_spec
    job = make_job_spec(env_preset_version_spec={
        "kind": "venv",
        "python_version": "3.11",
        "venv_archive_url": "https://s3.test/venv.tar.gz?sig=abc",
        "venv_archive_sha256": "b" * 64,
        "requirements_url": "https://s3.test/requirements.txt?sig=abc",
        "requirements_sha256": "a" * 64,
    })

    spec = build_venv_run_spec(job, make_allocation())

    assert spec.venv_archive_url.startswith("https://")
    assert spec.venv_archive_sha256 == "b" * 64
    assert spec.wheelhouse_url == ""
    assert spec.cache_key.startswith("venv-3.11-")
    assert spec.to_node_payload()["venv_archive_sha256"] == "b" * 64


def test_presigned_url_argument_overrides_env_spec():
    from backend.services.venv_spec import build_venv_run_spec
    spec = build_venv_run_spec(
        make_job_spec(),
        make_allocation(),
        requirements_url="https://core.local/presigned",
    )
    assert spec.requirements_url == "https://core.local/presigned"


def test_sm_training_job_id_injected_first():
    from backend.services.venv_spec import (
        ENV_COMPAT_JOB_ID_KEY,
        ENV_JOB_ID_KEY,
        ENV_PROJECT_ID_KEY,
        ENV_WORKLOAD_ID_KEY,
        build_venv_run_spec,
    )
    spec = build_venv_run_spec(make_job_spec(), make_allocation())
    assert spec.env[0] == (ENV_JOB_ID_KEY, "job-abc-001")
    assert spec.env[1] == (ENV_WORKLOAD_ID_KEY, "job-abc-001")
    assert spec.env[2] == (ENV_COMPAT_JOB_ID_KEY, "job-abc-001")
    assert spec.env[3] == (ENV_PROJECT_ID_KEY, "proj-xyz")


def test_user_sm_prefix_override_rejected():
    from backend.services.venv_spec import build_venv_run_spec
    job = make_job_spec(env_vars=(("SM_TRAINING_JOB_ID", "evil"), ("SM_OTHER", "bad"), ("OK", "1")))
    spec = build_venv_run_spec(job, make_allocation())
    assert ("SM_TRAINING_JOB_ID", "evil") not in spec.env
    assert ("SM_OTHER", "bad") not in spec.env
    assert ("OK", "1") in spec.env


def test_hpo_params_reach_process_and_join_env_allowlist():
    """调参超参数须进入运行环境并出现在允许列表里，其它 SM_ 变量仍被丢弃。"""
    from backend.services.venv_spec import build_venv_run_spec
    env_spec = dict(make_job_spec().env_preset_version_spec)
    env_spec["isolation"] = {"env_allowlist": ["DATA_DIR"]}
    job = make_job_spec(
        env_preset_version_spec=env_spec,
        env_vars=(("SM_HPO_PARAM_LR", "0.01"), ("SM_HPO_PARAM_BATCH_SIZE", "32"), ("SM_OTHER", "bad")),
    )
    spec = build_venv_run_spec(job, make_allocation())
    assert ("SM_HPO_PARAM_LR", "0.01") in spec.env
    assert ("SM_HPO_PARAM_BATCH_SIZE", "32") in spec.env
    assert ("SM_OTHER", "bad") not in spec.env
    allowlist = spec.isolation.env_allowlist
    assert "SM_HPO_PARAM_LR" in allowlist
    assert "SM_HPO_PARAM_BATCH_SIZE" in allowlist
    assert "DATA_DIR" in allowlist
    assert "SM_OTHER" not in allowlist


def test_internal_tracking_system_env_allowed():
    from backend.services.venv_spec import (
        ENV_RUN_ID_KEY,
        ENV_TRACKING_TOKEN_KEY,
        INTERNAL_SYSTEM_ENV_VARS_KEY,
        build_venv_run_spec,
    )

    env_spec = dict(make_job_spec().env_preset_version_spec)
    env_spec[INTERNAL_SYSTEM_ENV_VARS_KEY] = (
        (ENV_RUN_ID_KEY, "run-1"),
        (ENV_TRACKING_TOKEN_KEY, "smt_token"),
    )
    spec = build_venv_run_spec(make_job_spec(env_preset_version_spec=env_spec), make_allocation())
    assert (ENV_RUN_ID_KEY, "run-1") in spec.env
    assert (ENV_TRACKING_TOKEN_KEY, "smt_token") in spec.env
    assert ENV_TRACKING_TOKEN_KEY in spec.isolation.env_allowlist


def test_gpu_indices_preserved():
    from backend.services.venv_spec import build_venv_run_spec
    spec = build_venv_run_spec(make_job_spec(), make_allocation(gpu_indices=(2, 4)))
    assert spec.gpu_indices == (2, 4)
    assert spec.to_node_payload()["gpu_indices"] == [2, 4]


def test_working_dir_is_node_workspace_relative():
    from backend.services.venv_spec import build_venv_run_spec
    spec = build_venv_run_spec(make_job_spec(working_dir="src"), make_allocation())
    assert spec.working_dir == "src"


def test_unsafe_working_dir_rejected():
    from backend.services.venv_spec import build_venv_run_spec
    with pytest.raises(ValueError):
        build_venv_run_spec(make_job_spec(working_dir="../escape"), make_allocation())


def test_missing_requirements_hash_rejected():
    from backend.services.venv_spec import build_venv_run_spec
    job = make_job_spec(env_preset_version_spec={"python_version": "3.11", "requirements_url": "https://x/y"})
    with pytest.raises(ValueError, match="requirements_sha256"):
        build_venv_run_spec(job, make_allocation())


def test_to_node_payload_shape():
    from backend.services.venv_spec import build_venv_run_spec
    payload = build_venv_run_spec(make_job_spec(), make_allocation()).to_node_payload()
    assert payload["job_id"] == "job-abc-001"
    assert payload["env"][0] == {"key": "SM_TRAINING_JOB_ID", "value": "job-abc-001"}
    assert payload["env"][1] == {"key": "SM_WORKLOAD_ID", "value": "job-abc-001"}
    assert payload["working_dir"] == "workspace"
    assert payload["timeout_seconds"] == 3600
    assert payload["isolation"]["mode"] == "restricted"
    assert payload["isolation"]["run_as_user"] == "tenon-training"
    assert payload["isolation"]["allow_insecure_fallback"] is False


def test_custom_isolation_policy_validated_and_serialized():
    from backend.services.venv_spec import build_venv_run_spec

    job = make_job_spec(env_preset_version_spec={
        "kind": "venv",
        "python_version": "3.11",
        "requirements_url": "https://s3.test/requirements.txt?sig=abc",
        "requirements_sha256": "a" * 64,
        "isolation": {
            "mode": "restricted",
            "run_as_user": "trainer",
            "cpu_limit_percent": 200,
            "memory_limit_mb": 4096,
            "pids_limit": 256,
            "disk_limit_mb": 2048,
            "env_allowlist": ["PATH", "CUDA_VISIBLE_DEVICES"],
        },
    })

    payload = build_venv_run_spec(job, make_allocation()).to_node_payload()

    assert payload["isolation"]["run_as_user"] == "trainer"
    assert payload["isolation"]["cpu_limit_percent"] == 200
    assert payload["isolation"]["env_allowlist"][:2] == ["PATH", "CUDA_VISIBLE_DEVICES"]
    assert "HOME" in payload["isolation"]["env_allowlist"]
    assert "TMPDIR" in payload["isolation"]["env_allowlist"]
    assert "SM_TRACKING_TOKEN" in payload["isolation"]["env_allowlist"]
    assert payload["isolation"]["allow_insecure_fallback"] is False


def test_allow_insecure_fallback_is_serialized_when_explicitly_enabled():
    from backend.services.venv_spec import build_venv_run_spec

    job = make_job_spec(env_preset_version_spec={
        "kind": "venv",
        "python_version": "3.11",
        "requirements_url": "https://s3.test/requirements.txt?sig=abc",
        "requirements_sha256": "a" * 64,
        "isolation": {
            "mode": "restricted",
            "run_as_user": "trainer",
            "cpu_limit_percent": 200,
            "memory_limit_mb": 4096,
            "pids_limit": 256,
            "disk_limit_mb": 2048,
            "env_allowlist": ["PATH", "CUDA_VISIBLE_DEVICES"],
            "allow_insecure_fallback": True,
            "allow_insecure_fallback_approval_id": "APP-venv-fallback-1",
            "allow_insecure_fallback_approved_by_user_id": 1,
        },
    })

    payload = build_venv_run_spec(job, make_allocation()).to_node_payload()

    assert payload["isolation"]["allow_insecure_fallback"] is True


def test_allow_insecure_fallback_without_approval_is_rejected():
    """普通 venv 任务不能绕过审批直接启用弱隔离 fallback。"""
    from backend.services.venv_spec import build_venv_run_spec

    job = make_job_spec(env_preset_version_spec={
        "kind": "venv",
        "python_version": "3.11",
        "requirements_url": "https://s3.test/requirements.txt?sig=abc",
        "requirements_sha256": "a" * 64,
        "isolation": {
            "mode": "restricted",
            "run_as_user": "trainer",
            "allow_insecure_fallback": True,
        },
    })

    with pytest.raises(ValueError, match="审批"):
        build_venv_run_spec(job, make_allocation())


def test_unrestricted_venv_isolation_mode_rejected():
    from backend.services.venv_spec import build_venv_run_spec

    job = make_job_spec(env_preset_version_spec={
        "kind": "venv",
        "python_version": "3.11",
        "requirements_url": "https://s3.test/requirements.txt?sig=abc",
        "requirements_sha256": "a" * 64,
        "isolation": {"mode": "none"},
    })

    with pytest.raises(ValueError, match="restricted"):
        build_venv_run_spec(job, make_allocation())


# ---------------------------------------------------------------------------
# 平台用户身份派生（双层隔离）
# ---------------------------------------------------------------------------


def test_user_identity_stable_for_same_submitter():
    """同一提交人同一项目跨任务身份恒定（缓存复用的前提）。"""
    from backend.services.venv_spec import build_venv_run_spec
    job = make_job_spec(submitted_by_user_id=42)
    first = build_venv_run_spec(job, make_allocation()).user_identity
    second = build_venv_run_spec(job, make_allocation()).user_identity
    assert first == second
    assert first.startswith("panel-user-42-")


def test_user_identity_differs_between_submitters():
    """不同提交人即使同项目也必须得到不同身份（用户间隔离）。"""
    from backend.services.venv_spec import build_venv_run_spec
    job_a = make_job_spec(submitted_by_user_id=42)
    job_b = make_job_spec(submitted_by_user_id=99)
    assert build_venv_run_spec(job_a, make_allocation()).user_identity != \
        build_venv_run_spec(job_b, make_allocation()).user_identity


def test_user_identity_empty_without_submitter():
    """旧调度器（0 值）回退旧行为：不建平台用户。"""
    from backend.services.venv_spec import build_venv_run_spec
    spec = build_venv_run_spec(make_job_spec(submitted_by_user_id=0), make_allocation())
    assert spec.user_identity == ""
    assert "user_identity" not in spec.to_node_payload()


def test_user_identity_disabled_by_env_preset_switch():
    """EnvPreset 显式关闭 venv_persistent_home 时回退旧行为。"""
    from backend.services.venv_spec import build_venv_run_spec
    job = make_job_spec(
        submitted_by_user_id=42,
        env_preset_version_spec={
            "kind": "venv",
            "python_version": "3.11",
            "requirements_url": "https://s3.test/requirements.txt?sig=abc",
            "requirements_sha256": "a" * 64,
            "venv_persistent_home": False,
        },
    )
    spec = build_venv_run_spec(job, make_allocation())
    assert spec.user_identity == ""
    assert "user_identity" not in spec.to_node_payload()


def test_node_payload_carries_user_identity_when_present():
    """携带提交人时顶层 payload 输出身份。"""
    from backend.services.venv_spec import build_venv_run_spec
    payload = build_venv_run_spec(
        make_job_spec(submitted_by_user_id=42), make_allocation(),
    ).to_node_payload()
    assert payload["user_identity"].startswith("panel-user-42-")
