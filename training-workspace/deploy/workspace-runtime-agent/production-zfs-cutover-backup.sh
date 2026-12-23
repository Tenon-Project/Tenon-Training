#!/usr/bin/env bash
# Read-only source backup, creating a private new release directory only.
# Invoke after preflight, once before cutover and again after the affected
# application/worker/Agent writers are frozen. Never delete or restore anything.
set -euo pipefail
umask 077
: "${TENON_PROJECT_DIR:?Compose project directory required}"
: "${PG_USER:?database role required}"
: "${PANEL_DB:?panel database name required}"
: "${GITEA_DB:?Gitea database name required}"
: "${AGENT_DATA_ROOT:?agent data root required}"
: "${EXPECTED_WORKSPACE_ID:?workspace UUID required}"
: "${EXPECTED_VOLUME_ID:?protected legacy named volume ID required}"
: "${BACKUP_TAR_IMAGE_ID:?installed immutable GNU tar image ID required}"
: "${PHASE:?backup phase (pre-stop or frozen) required}"
case "$PHASE" in pre-stop|frozen) ;; *) exit 2;; esac
cd "$TENON_PROJECT_DIR"
compose=(docker compose -p tenon --env-file .env -f compose.yaml -f compose.override.yaml)
pg=$("${compose[@]}" ps -q postgres)
test -n "$pg"
volume="sm-ws-volume-$EXPECTED_VOLUME_ID"
test -z "$(docker ps -aq --filter "volume=$volume")"
test "$(docker volume inspect "$volume" --format '{{index .Labels "sm.workspace.id"}}')" = "$EXPECTED_WORKSPACE_ID"
test "$(docker volume inspect "$volume" --format '{{index .Labels "sm.workspace.volume_id"}}')" = "$EXPECTED_VOLUME_ID"
if [ "$PHASE" = frozen ]; then
 for svc in django_app worker scheduler git_gateway workspace_runtime_agent workspace_runtime_gateway; do
  test -z "$(docker ps -q --filter label=com.docker.compose.project=tenon --filter "label=com.docker.compose.service=$svc")"
 done
fi
backup=$(mktemp -d "$TENON_PROJECT_DIR/releases/ws-env-zfs-refresh-$PHASE-$(date -u +%Y%m%dT%H%M%SZ)-XXXXXX")
printf 'BACKUP_DIR=%s\n' "$backup"
trap 'echo INCOMPLETE_BACKUP' ERR
date -u --iso-8601=seconds > "$backup/start-utc.txt"
if [ -n "${DRAIN_PROOF_PATH:-}" ]; then test -f "$DRAIN_PROOF_PATH"; cp "$DRAIN_PROOF_PATH" "$backup/runtime-pool-drain-proof.json"; chmod 600 "$backup/runtime-pool-drain-proof.json"; fi
for f in compose.yaml compose.override.yaml .env; do [ ! -f "$f" ] || { cp --preserve=timestamps "$f" "$backup/$f"; chmod 600 "$backup/$f"; }; done
"${compose[@]}" config --images > "$backup/image-refs.txt"
docker inspect --format '{{.Name}}|{{.Config.Image}}|{{.Image}}' $("${compose[@]}" ps -aq) > "$backup/container-immutable-images.txt"
docker volume inspect "$volume" > "$backup/named-volume-inspect.json"
docker exec "$pg" psql -v ON_ERROR_STOP=1 -U "$PG_USER" -d "$PANEL_DB" -Atc "select json_build_object('name',name,'status',status,'approved_permissions',approved_permissions) from plugin where name='training-workspace'" > "$backup/training-workspace-permissions-before.json"
docker exec "$pg" psql -v ON_ERROR_STOP=1 -U "$PG_USER" -d "$PANEL_DB" -Atc "select json_agg(json_build_object('id',id,'enabled',enabled,'draining',draining,'health',health,'allow_fallback',allow_fallback)) from runtime_pool" > "$backup/runtime-pools-before.json"
for db in "$PANEL_DB" "$GITEA_DB"; do
 docker exec "$pg" pg_dump -U "$PG_USER" -d "$db" -Fc > "$backup/$db.dump"
 docker exec -i "$pg" pg_restore -l < "$backup/$db.dump" > "$backup/$db.list"
 docker exec -i "$pg" pg_restore -f /dev/null < "$backup/$db.dump"
 test -s "$backup/$db.dump"; test -s "$backup/$db.list"
done
cp "$AGENT_DATA_ROOT/state/$EXPECTED_WORKSPACE_ID/volume.json" "$backup/legacy-volume.json"
entries=(state); [ ! -d "$AGENT_DATA_ROOT/control" ] || entries+=(control)
tar --numeric-owner --xattrs --acls --sparse --one-file-system -cpf "$backup/agent-state.tar" -C "$AGENT_DATA_ROOT" "${entries[@]}" 2>"$backup/agent-state-tar.log"
tar -tf "$backup/agent-state.tar" > "$backup/agent-state.list"
# Runtime trust/settings include sensitive private credentials. Preserve in
# protected archive, never show contents or copy them into ordinary logs.
tar --numeric-owner --xattrs --acls --sparse --one-file-system -cpf "$backup/runtime-trust.tar" -C "$TENON_PROJECT_DIR" runtime 2>"$backup/runtime-trust-tar.log"
tar -tf "$backup/runtime-trust.tar" > "$backup/runtime-trust.list"
( cd "$TENON_PROJECT_DIR/runtime"; find . -type f -print0 | sort -z | xargs -0 -r sha256sum ) > "$backup/runtime-trust-files.sha256"
args=(--rm --pull=never --network=none --read-only --user 0:0 --cap-drop=ALL --cap-add=DAC_OVERRIDE --cap-add=DAC_READ_SEARCH --security-opt=no-new-privileges:true)
docker run "${args[@]}" --mount "type=volume,source=$volume,destination=/source,readonly,volume-nocopy" --entrypoint /bin/tar "$BACKUP_TAR_IMAGE_ID" --numeric-owner --xattrs --acls --sparse --one-file-system -cpf - -C /source . > "$backup/named-volume.tar"
tar -tf "$backup/named-volume.tar" > "$backup/named-volume.list"
docker run "${args[@]}" --mount "type=volume,source=$volume,destination=/source,readonly,volume-nocopy" --mount "type=bind,source=$backup/named-volume.tar,destination=/backup.tar,readonly" --entrypoint /bin/tar "$BACKUP_TAR_IMAGE_ID" --numeric-owner --xattrs --acls -C /source -df /backup.tar > "$backup/named-volume-compare.log" 2>&1
# Back up the exact installed trust volume, not another live service volume.
trust_volume=tenon_Tenon_panel_trust
docker volume inspect "$trust_volume" >/dev/null
docker run "${args[@]}" --mount "type=volume,source=$trust_volume,destination=/source,readonly,volume-nocopy" --entrypoint /bin/tar "$BACKUP_TAR_IMAGE_ID" --numeric-owner --xattrs --acls --one-file-system -cpf - -C /source . > "$backup/panel-trust-volume.tar"
tar -tf "$backup/panel-trust-volume.tar" > "$backup/panel-trust-volume.list"
test -z "$(docker ps -aq --filter "volume=$volume")"
date -u --iso-8601=seconds > "$backup/end-utc.txt"
chmod 700 "$backup"; find "$backup" -maxdepth 1 -type f -exec chmod 600 {} +
( cd "$backup"; find . -maxdepth 1 -type f ! -name SHA256SUMS -print0 | sort -z | xargs -0 sha256sum > SHA256SUMS; sha256sum -c SHA256SUMS >/dev/null; sha256sum SHA256SUMS )
printf 'BACKUP_COMPLETE %s\n' "$backup"
