#!/bin/bash
set -euo pipefail
umask 077
root=/mnt/Application_Pool/tenon-workspace-builder
cd "$root"
exec 9>config/db-refresh.lock
flock -n 9 || exit 0
set -a; . ./.env; set +a
# Only the dedicated scanner proxy has egress. The official OCI manifest and
# exact single gzip DB layer are pinned and rehashed before decompression.
if test "${FORCE_REFRESH:-0}" != 1 && python3 -c 'import json,datetime,pathlib; x=json.loads(pathlib.Path("cache/trivy/db/metadata.json").read_text()); assert datetime.datetime.fromisoformat(x["NextUpdate"].replace("Z","+00:00"))>datetime.datetime.now(datetime.timezone.utc)+datetime.timedelta(hours=8)' 2>/dev/null; then echo DB_CURRENT_NOT_DUE; exit 0; fi
ready="$root/cache/db-refresh-ready"
if test ! -d "$ready/db" || ! python3 -c 'import json,datetime,pathlib,sys; x=json.loads(pathlib.Path(sys.argv[1]).read_text()); assert datetime.datetime.fromisoformat(x["NextUpdate"].replace("Z","+00:00"))>datetime.datetime.now(datetime.timezone.utc)+datetime.timedelta(hours=4)' "$ready/db/metadata.json" 2>/dev/null; then
  if test -d "$ready"; then rm -rf -- "$ready"; fi
  work=$(mktemp -d "$root/cache/db-refresh.XXXXXX")
  trap 'docker rm -f tenon-workspace-builder-db-refresh-oneshot >/dev/null 2>&1 || true; rm -rf -- "$work"' EXIT
  chown 10001:10001 "$work"
  ! docker inspect tenon-workspace-builder-db-refresh-oneshot >/dev/null 2>&1
  timeout 1800 docker run --rm --name tenon-workspace-builder-db-refresh-oneshot --label io.tenon.owner=workspace-builder --network tenon_builder_scanner --cpus .5 --memory 768m --memory-swap 768m --pids-limit 128 --read-only --cap-drop ALL --security-opt no-new-privileges --tmpfs /tmp:rw,nosuid,nodev,size=32m,mode=1777 -e HTTPS_PROXY=http://172.31.245.3:3128 -e HTTP_PROXY=http://172.31.245.3:3128 -v "$work:/refresh:rw" --entrypoint /bin/sh "$BUILDER_IMAGE" -ec '
    cd /refresh
    ref=ghcr.io/aquasecurity/trivy-db
    digest=$(crane digest "$ref:2")
    printf "%s\n" "$digest" > manifest.digest
    crane manifest "$ref@$digest" > manifest.json
    layer=$(python -c "import json,hashlib,pathlib; p=pathlib.Path(\"manifest.json\"); b=p.read_bytes(); digest=pathlib.Path(\"manifest.digest\").read_text().strip(); assert \"sha256:\"+hashlib.sha256(b).hexdigest()==digest or \"sha256:\"+hashlib.sha256(b.rstrip(b\"\\n\")).hexdigest()==digest; m=json.loads(b); assert len(m[\"layers\"])==1; d=m[\"layers\"][0]; assert d[\"size\"]>0 and d[\"size\"]<512*1024*1024; print(d[\"digest\"])")
    crane blob "$ref@$layer" > db-layer.tar.gz
  '
  python3 - "$work" <<'PY'
import pathlib,json,hashlib,tarfile,sys,datetime
root=pathlib.Path(sys.argv[1]); raw=(root/"manifest.json").read_bytes(); manifest=json.loads(raw)
digest=(root/"manifest.digest").read_text().strip()
assert "sha256:"+hashlib.sha256(raw).hexdigest()==digest or "sha256:"+hashlib.sha256(raw.rstrip(b"\n")).hexdigest()==digest
assert len(manifest["layers"])==1
layer=manifest["layers"][0]; archive=root/"db-layer.tar.gz"
assert archive.stat().st_size==layer["size"] and archive.stat().st_size<512*1024*1024
with archive.open("rb") as f:assert "sha256:"+hashlib.file_digest(f,"sha256").hexdigest()==layer["digest"]
db=root/"db"; db.mkdir(mode=0o700)
with tarfile.open(archive,"r:gz") as t:
 members=t.getmembers(); assert len(members)==2 and {m.name.removeprefix("./") for m in members}=={"trivy.db","metadata.json"}
 for member in members:
  name=member.name.removeprefix("./"); assert member.isfile() and 0<member.size<=(3*1024**3 if name=="trivy.db" else 4096)
  with t.extractfile(member) as src,(db/name).open("xb") as out:
   while chunk:=src.read(1024**2):out.write(chunk)
meta=json.loads((db/"metadata.json").read_bytes());utc=datetime.timezone.utc;now=datetime.datetime.now(utc);u=datetime.datetime.fromisoformat(meta["UpdatedAt"].replace("Z","+00:00"));e=datetime.datetime.fromisoformat(meta["NextUpdate"].replace("Z","+00:00"));assert now-datetime.timedelta(hours=48)<=u<=now+datetime.timedelta(minutes=5) and now<e<=u+datetime.timedelta(hours=48)
with (db/"trivy.db").open("rb") as f:db_sha=hashlib.file_digest(f,"sha256").hexdigest()
proof={"layer_digest":layer["digest"],"db_sha256":db_sha,"metadata_sha256":hashlib.sha256((db/"metadata.json").read_bytes()).hexdigest()}
(db/"provenance.json").write_text(json.dumps(proof,sort_keys=True)); print("VERIFIED_OFFICIAL_DB",digest,layer["digest"],meta["NextUpdate"])
PY
  chown -R 10001:10001 "$work/db"
  mv "$work" "$ready"; trap - EXIT
fi
idle(){
 python3 - "$root/state" <<'PY'
import pathlib,sys,json
p=pathlib.Path(sys.argv[1])
for d in p.iterdir():
 if d.is_dir() and (d/"input.json").exists():
  r=d/"result.json"
  if not r.exists() or json.loads(r.read_text()).get("state") in ("queued","building"):
   raise SystemExit(1)
PY
}
if ! idle; then echo DB_REFRESH_READY_DEFERRED_ACTIVE_JOB; exit 0; fi
compose=(docker compose -p tenon-workspace-builder --env-file .env -f compose.yaml)
"${compose[@]}" stop -t 30 workspace-builder
trap '"${compose[@]}" up -d --no-deps --no-build --pull never workspace-builder' EXIT
if ! idle; then echo DB_REFRESH_DEFERRED_RACE; exit 0; fi
db="$root/cache/trivy/db"; old="$root/cache/trivy/db.previous"
if test -d "$old"; then rm -rf -- "$old"; fi
mv "$db" "$old"
if ! mv "$ready/db" "$db"; then mv "$old" "$db"; exit 1; fi
rm -rf -- "$ready"
"${compose[@]}" up -d --no-deps --no-build --pull never workspace-builder
trap - EXIT
echo DB_REFRESH_ATOMIC_PROMOTED
