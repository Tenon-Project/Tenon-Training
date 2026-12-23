#!/usr/bin/env bash
# Read-only production cutover gate. Never stops services, changes databases,
# mounts datasets, or approves permissions. Run as host maintenance operator.
set -euo pipefail
: "${TENON_PROJECT_DIR:?absolute Compose project directory required}"
: "${CANDIDATE_OVERRIDE:?absolute candidate Compose override path required}"
: "${EXPECTED_OVERRIDE_SHA:?expected SHA256 from release manifest}"
: "${EXPECTED_PANEL_ID:?immutable Panel candidate image ID (sha256:...)}"
: "${EXPECTED_AGENT_REF:?digest-pinned Agent candidate repository reference}"
: "${EXPECTED_GATEWAY_ID:?immutable Workspace gateway image ID (sha256:...)}"
: "${PG_USER:?database login role required by current deployment}"
: "${PANEL_DB:?Panel database name required}"
: "${EXPECTED_WORKSPACE_ID:?existing protected stopped workspace UUID}"
: "${EXPECTED_VOLUME_ID:?existing protected stopped named volume UUID}"
: "${AGENT_DATA_ROOT:?Agent shared host data root}"
: "${ZFS_PARENT:?dedicated verified native dataset parent}"
: "${ZFS_HELPER_ROOT:?installed verified host helper root}"
cd "$TENON_PROJECT_DIR"
test "$(sha256sum "$CANDIDATE_OVERRIDE" | cut -d' ' -f1)" = "$EXPECTED_OVERRIDE_SHA"
live=(docker compose -p tenon --env-file .env -f compose.yaml -f compose.override.yaml)
next=(docker compose -p tenon --env-file .env -f compose.yaml -f "$CANDIDATE_OVERRIDE")
"${next[@]}" config --quiet
# Never print the expanded Compose configuration (contains secrets).
python3 - "$EXPECTED_PANEL_ID" "$EXPECTED_AGENT_REF" "$EXPECTED_GATEWAY_ID" \
  "$AGENT_DATA_ROOT" "$ZFS_HELPER_ROOT" \
  <( "${live[@]}" config --format json ) <( "${next[@]}" config --format json ) <<'PY'
import json, pathlib, subprocess, sys
panel_id, agent_ref, gateway_id, data_root, helper_root, old, new = sys.argv[1:]
a=json.load(open(old))["services"]; b=json.load(open(new))["services"]
allowed={"django_app","worker","scheduler","git_gateway","workspace_runtime_agent","workspace_runtime_gateway"}
assert set(a)==set(b), "unexpected Compose service insertion/removal; review separately"
assert not [k for k in a if k not in allowed and a[k]!=b[k]], "unaffected service configuration differs"
for k in ["django_app","worker","scheduler","git_gateway"]:
    assert subprocess.check_output(["docker","image","inspect",b[k]["image"],"--format","{{.Id}}"],text=True).strip()==panel_id
assert b["workspace_runtime_agent"]["image"]==agent_ref
assert subprocess.check_output(["docker","image","inspect",b["workspace_runtime_gateway"]["image"],"--format","{{.Id}}"],text=True).strip()==gateway_id
agent=b["workspace_runtime_agent"]
env=agent["environment"]
assert env["WORKSPACE_RUNTIME_VOLUME_BACKEND"]=="zfs_dataset"
assert env["WORKSPACE_RUNTIME_DATA_ROOT"]==data_root
assert env["WORKSPACE_RUNTIME_ZFS_SOCKET"]=="/run/workspace-zfs/helper.sock"
assert any(v.get("source")==data_root and v.get("target")==data_root and v.get("bind",{}).get("propagation")=="rshared" for v in agent["volumes"])
assert any(v.get("source")==str(pathlib.Path(helper_root)/"socket") and v.get("target")=="/run/workspace-zfs" and v.get("read_only") for v in agent["volumes"])
print("COMPOSE_AND_IMMUTABLE_IMAGES_OK")
PY
pg=$("${live[@]}" ps -q postgres)
test -n "$pg"
sql(){ docker exec "$pg" psql -v ON_ERROR_STOP=1 -U "$PG_USER" -d "$PANEL_DB" -Atc "$1"; }
# Terminal rows and permanently retained payloads are not writers.
test "$(sql "select count(*) from plugin_training_workspace_workspace where state not in ('deleted','failed','stopped')")" = 0
test "$(sql "select count(*) from plugin_training_workspace_workspace_operation where state not in ('failed','succeeded')")" = 0
test "$(sql "select count(*) from plugin_training_workspace_workspace_reservation where state <> 'released'")" = 0
test "$(sql "select count(*) from runtime_lease where state <> 'released'")" = 0
test "$(sql "select count(*) from plugin_training_core_training_job where state not in ('completed','failed','cancelled')")" = 0
test "$(sql "select count(*) from plugin_training_core_training_job_attempt a left join plugin_training_core_training_job j on j.id=a.job_id where a.state='running' and (j.id is null or j.state not in ('completed','failed','cancelled'))")" = 0
test "$(sql "select count(*) from plugin_training_core_gpu_allocation where released_at is null")" = 0
# Record persistent allocations and stale attempts without altering either.
sql "select a.state,j.state,count(*) from plugin_training_core_training_job_attempt a join plugin_training_core_training_job j on j.id=a.job_id group by 1,2 order by 1,2"
sql "select a.owner_plugin_id,a.resource_kind,a.state,w.state,count(*) from plugin_training_core_storage_allocation a left join plugin_training_workspace_workspace w on w.id=a.workspace_id where a.state='active' group by 1,2,3,4"
test -z "$(docker ps -aq --filter label=sm.workspace.managed=true)"
volume="sm-ws-volume-$EXPECTED_VOLUME_ID"
test -z "$(docker ps -aq --filter "volume=$volume")"
test "$(docker volume inspect "$volume" --format '{{index .Labels "sm.workspace.id"}}')" = "$EXPECTED_WORKSPACE_ID"
test "$(docker volume inspect "$volume" --format '{{index .Labels "sm.workspace.volume_id"}}')" = "$EXPECTED_VOLUME_ID"
python3 - "$AGENT_DATA_ROOT" "$EXPECTED_WORKSPACE_ID" "$EXPECTED_VOLUME_ID" <<'PY'
import json, pathlib, sys
root, wid, vid=sys.argv[1:]
state=pathlib.Path(root)/"state"
assert {p.name for p in state.iterdir() if p.is_dir()}=={wid}, "unexpected physical records; review before rollout"
p=state/wid
record=json.load(open(p/"volume.json"))
assert record["workspace_id"]==wid and record["volume_id"]==vid
assert record["state"]=="formatted" and record["writer_epoch"]==0 and not record.get("read_only")
assert not record.get("storage_backend") or record["storage_backend"] in {"named","legacy","docker_named"}
assert not record.get("loop_device")
assert not any(x.name.endswith(".json") and x.name not in {"volume.json","usage.json"} for x in p.iterdir())
print("SOURCE_RECORD_AND_FENCE_OK")
PY
test "$(zfs get -H -o value org.tenon:workspace-root "$ZFS_PARENT")" = 1
test "$(zfs get -H -o value canmount "$ZFS_PARENT")" = off
test "$(zfs get -H -o value mountpoint "$ZFS_PARENT")" = none
test "$(zfs get -H -o value mounted "$ZFS_PARENT")" = no
test "$(zfs list -H -o name -r "$ZFS_PARENT" | wc -l | tr -d ' ')" = 1
test -S "$ZFS_HELPER_ROOT/socket/helper.sock"
test "$(stat -c %a "$ZFS_HELPER_ROOT/socket/helper.sock")" = 600
echo ZFS_PARENT_AND_SOCKET_OK
echo PREFLIGHT_OK_DO_NOT_STOP_OR_CONVERT_UNTIL_EXPLICIT_GO
