#!/bin/sh
set -eu

repository_root=$(CDPATH= cd -- "$(dirname "$0")/../.." && pwd)
deployment_env=${R43_DEPLOYMENT_ENV:?R43_DEPLOYMENT_ENV is required}
budget_file=${R43_BUDGET_FILE:?R43_BUDGET_FILE is required}
runtime_root=${R43_RUNTIME_DEPLOY_ROOT:-$repository_root/plugins/training-workspace/deploy/workspace-runtime-agent}

case "$deployment_env" in
    /*) ;;
    *) printf 'R43_DEPLOYMENT_ENV must be absolute\n' >&2; exit 64 ;;
esac
case "$budget_file" in
    /*) ;;
    *) printf 'R43_BUDGET_FILE must be absolute\n' >&2; exit 64 ;;
esac

report_file=$(mktemp "${TMPDIR:-/tmp}/tenon-r43-report.XXXXXX")
cleanup() {
    rm -f "$report_file"
}
trap cleanup EXIT HUP INT TERM

if python3 "$runtime_root/resource_acceptance_executor.py" \
    --deployment-env "$deployment_env" \
    --budget-file "$budget_file" \
    --check R43 >"$report_file"; then
    printf 'R43 unexpectedly passed without a separately proven object-store hard limit\n' >&2
    exit 1
fi

python3 - "$report_file" <<'PY'
import json
import sys
from pathlib import Path

report = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
if report.get("schema_version") != 1 or report.get("status") != "checks_completed":
    raise SystemExit("R43 report schema is invalid")
checks = report.get("checks")
if not isinstance(checks, list) or len(checks) != 1 or not isinstance(checks[0], dict):
    raise SystemExit("R43 report check is invalid")
check = checks[0]
evidence = check.get("evidence")
if check.get("id") != "R43" or check.get("status") != "failed" or not isinstance(evidence, dict):
    raise SystemExit("R43 must fail closed until object storage has a real hard limit")
required = ("byte_enospc", "inode_enospc", "cross_directory_enospc", "sentinel_hashes_unchanged", "cleanup_verified")
if any(evidence.get(field) is not True for field in required):
    raise SystemExit("R43 Workspace portable-volume evidence is incomplete")
object_limit = evidence.get("object_store_hard_limit")
if not isinstance(object_limit, dict) or object_limit.get("status") != "not_proven":
    raise SystemExit("R43 object-store limitation was not reported honestly")
PY

printf 'Workspace Runtime R43 portable-volume evidence: verified; object-store hard limit remains open\n'
