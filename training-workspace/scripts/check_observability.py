#!/usr/bin/env python3
"""可观测性契约检查脚本：校验工作区运行时网关指标渲染、启动阶段枚举与生产观测源码片段是否符合约定。"""
from __future__ import annotations

import argparse
import ast
import json
import sys
from pathlib import Path

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
REPOSITORY_ROOT = next(p for p in PLUGIN_ROOT.parents if (p / "manage.py").is_file())
if str(REPOSITORY_ROOT) not in sys.path:
    sys.path.insert(0, str(REPOSITORY_ROOT))

from src.apps.plugin.core.python_paths import register_plugin_python_paths


register_plugin_python_paths(REPOSITORY_ROOT)

# 插件内交付的独立顶层包（workspace_runtime_gateway 等）源码在插件 python/ 下。
_PLUGIN_PYTHON_ROOT = PLUGIN_ROOT / "python"
if str(_PLUGIN_PYTHON_ROOT) not in sys.path:
    sys.path.insert(0, str(_PLUGIN_PYTHON_ROOT))

HOST_ID = "123e4567-e89b-12d3-a456-426614174031"
STARTUP_PHASES = (
    "placement",
    "lease",
    "volume_mount",
    "volume_scan",
    "container",
    "extension",
    "route",
    "ready",
)
STARTUP_MODES = (
    "new_cached",
    "new_uncached",
    "hot_restore",
    "restore_uncached",
    "idempotent",
    "unknown",
)
REQUIRED_METRICS = (
    "workspace_runtime_startup_phase_duration_seconds",
    "workspace_runtime_startups_total",
    "workspace_runtime_startup_rollbacks_total",
    "workspace_runtime_cache_requests_total",
    "workspace_runtime_volume_scans_total",
    "workspace_gateway_tunnel_reconnects_total",
    "workspace_gateway_tunnel_disconnects_total",
    "workspace_gateway_backpressure_seconds_total",
)
FORBIDDEN_LABELS = (
    "workspace_id",
    "user_id",
    "project_id",
    "repository_id",
    "lease_id",
    "route_id",
    "request_id",
    "path",
    "token",
    "secret",
)
# 相对仓库根的源码路径：宿主源码在 src/apps/，插件源码在 src/plugins/<组>/<id>/。
REQUIRED_SOURCE_FRAGMENTS = {
    "src/apps/core/runtime_control/control_plane.py": (
        '_StartupObservation("placement"',
        '_StartupObservation("lease"',
        '"panel_elapsed_seconds"',
    ),
    "src/plugins/training/training-workspace/python/workspace_runtime_agent/runtime.py": (
        '"volume_mount"',
        '"volume_scan"',
        '"container"',
        '"extension"',
        "take_start_failure",
        "_rollback_failed_start",
    ),
    "src/plugins/training/training-workspace/python/workspace_runtime_agent/ipc.py": ("wait_registered",),
    "src/plugins/training/training-workspace/python/workspace_runtime_agent/main.py": (
        "observe_image_cache=True",
        "take_start_failure=lifecycle.take_start_failure",
    ),
    "src/plugins/training/training-workspace/python/workspace_runtime_gateway/management.py": (
        'phase="route"',
        'phase="ready"',
        "startup_rollback",
        'scope="gateway_reconcile"',
    ),
    "src/plugins/training/training-workspace/python/workspace_runtime_gateway/upstreams.py": (
        "cache_observed",
        "volume_usage_observed",
        "_abandoned_start_requests",
        "Runtime observability is incomplete",
    ),
    "src/plugins/training/training-workspace/python/workspace_runtime_gateway/metrics.py": (
        "metric volume generation retry differs",
        "def quantile",
        "startup_phase_quantile",
    ),
    "src/plugins/training/training-workspace/python/workspace_runtime_gateway/control.py": ("reconnected=reconnected",),
    "src/plugins/training/training-workspace/python/workspace_runtime_gateway/server.py": (
        "tunnel_disconnected",
        "if session.reconnected",
    ),
}


def _render_complete_sample() -> str:
    """渲染覆盖全部启动阶段与模式的完整指标样本。"""
    from workspace_runtime_gateway.metrics import GatewayMetrics

    metrics = GatewayMetrics()
    for mode in STARTUP_MODES:
        for phase in STARTUP_PHASES:
            metrics.observe_startup_phase(
                host_id=HOST_ID,
                phase=phase,
                mode=mode,
                result="success",
                error_type="none",
                seconds=0.01,
            )
        metrics.startup_finished(
            host_id=HOST_ID,
            mode=mode,
            result="success",
            error_type="none",
        )
    metrics.startup_rollback(
        host_id=HOST_ID,
        scope="route",
        result="success",
        error_type="none",
    )
    for cache_kind in ("image", "volume", "git_mirror"):
        metrics.cache_observed(
            host_id=HOST_ID,
            cache_kind=cache_kind,
            result="hit",
        )
    metrics.volume_usage_observed(
        host_id=HOST_ID,
        workspace_id="123e4567-e89b-12d3-a456-426614174032",
        generation=1,
        logical_bytes=1,
        physical_bytes=4096,
        inodes=1,
        measured_at=1_752_355_200,
    )
    metrics.tunnel_reconnected(host_id=HOST_ID, result="accepted")
    metrics.tunnel_disconnected(
        host_id=HOST_ID,
        result="closed",
        error_type="disconnected",
    )
    metrics.observe_backpressure(
        host_id=HOST_ID,
        protocol="websocket",
        seconds=0.01,
    )
    return metrics.render()


def _stop_observations(source: str) -> bool:
    """静态检查运行时代码是否包含完整的生产停止观测点。"""
    tree = ast.parse(source)
    methods = [node for node in ast.walk(tree) if isinstance(node, ast.AsyncFunctionDef)
               and node.name == "_stop"]
    if len(methods) != 1:
        return False
    calls = [node for node in ast.walk(methods[0]) if isinstance(node, ast.Call)
             and isinstance(node.func, ast.Attribute)
             and isinstance(node.func.value, ast.Name) and node.func.value.id == "self"]
    prepare = [call for call in calls if call.func.attr == "_prepare_stop"
               and [ast.unparse(arg) for arg in call.args] == ["command", "current", "observation"]]
    phases = {call.args[1].value for call in calls if call.func.attr == "_log_stop_phase"
              and len(call.args) == 3 and isinstance(call.args[1], ast.Constant)}
    return len(prepare) == 1 and {"begin", "prepared", "runtime_absent", "usage_reported_or_deferred", "failed"} <= phases


def check(repository_root: Path) -> list[str]:
    """执行全部可观测性契约检查，返回失败项列表（空表示通过）。"""
    failures: list[str] = []
    rendered = _render_complete_sample()
    for metric in REQUIRED_METRICS:
        if f"# TYPE {metric}" not in rendered:
            failures.append(f"missing rendered metric: {metric}")
    for label in FORBIDDEN_LABELS:
        if f'{label}="' in rendered:
            failures.append(f"forbidden Prometheus label: {label}")
    for phase in STARTUP_PHASES:
        if f'phase="{phase}"' not in rendered:
            failures.append(f"missing rendered startup phase: {phase}")
    for mode in STARTUP_MODES:
        if f'mode="{mode}"' not in rendered:
            failures.append(f"missing rendered startup mode: {mode}")
    for relative_path, fragments in REQUIRED_SOURCE_FRAGMENTS.items():
        path = repository_root / relative_path
        if not path.is_file():
            failures.append(f"missing observability source: {relative_path}")
            continue
        source = path.read_text(encoding="utf-8")
        if relative_path.endswith("/workspace_runtime_agent/runtime.py") and not _stop_observations(source):
            failures.append(f"missing production stop observations in {relative_path}")
        for fragment in fragments:
            if fragment not in source:
                failures.append(
                    f"missing production observation in {relative_path}: {fragment}"
                )
    return failures


def contract_report(repository_root: Path) -> dict[str, object]:
    """生成契约检查报告字典（含 R48 发布证据缺口声明）。"""
    failures = check(repository_root)
    return {
        "contract_ok": not failures,
        "failures": failures,
        "r48_release_ready": False,
        "missing_release_evidence": [
            "target_pool_cold_start_p50_p95",
            "target_pool_hot_restore_p50_p95",
            "git_mirror_cache_hit_samples",
        ],
    }


def main() -> int:
    """命令行入口：解析参数并运行可观测性契约检查。"""
    parser = argparse.ArgumentParser(
        description=(
            "Validate Workspace Runtime instrumentation contracts. "
            "This does not validate R48 performance acceptance."
        )
    )
    parser.add_argument(
        "--repository-root",
        type=Path,
        default=REPOSITORY_ROOT,
    )
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    root = args.repository_root.resolve()
    result = contract_report(root)
    failures = result["failures"]
    if args.json:
        print(json.dumps(result, sort_keys=True, separators=(",", ":")))
    elif failures:
        for failure in failures:
            print(f"ERROR: {failure}")
    else:
        print(
            "Workspace Runtime instrumentation contract: ok; "
            "R48 performance acceptance: not evaluated"
        )
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
