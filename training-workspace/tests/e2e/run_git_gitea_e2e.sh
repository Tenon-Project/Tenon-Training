#!/bin/sh
set -eu

script_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
image=${SM_CODE_SERVER_E2E_IMAGE:-tenon-code-server:e2e-current}
suffix="$$-$(date +%s)"
network="sm-git-e2e-net-$suffix"
gitea_container="sm-git-e2e-gitea-$suffix"
workspace_volume="sm-git-e2e-workspace-$suffix"
gitea_volume="sm-git-e2e-gitea-$suffix"
secret_dir=$(mktemp -d "${TMPDIR:-/tmp}/sm-git-e2e-secrets.XXXXXX")

cleanup() {
    docker rm -f "$gitea_container" >/dev/null 2>&1 || true
    docker volume rm -f "$workspace_volume" >/dev/null 2>&1 || true
    docker volume rm -f "$gitea_volume" >/dev/null 2>&1 || true
    docker network rm "$network" >/dev/null 2>&1 || true
    chmod 0700 "$secret_dir" >/dev/null 2>&1 || true
    rm -rf "$secret_dir"
}
trap cleanup EXIT INT TERM

docker image inspect "$image" >/dev/null
docker network create "$network" >/dev/null
docker volume create "$workspace_volume" >/dev/null
docker volume create "$gitea_volume" >/dev/null

docker run -d \
    --name "$gitea_container" \
    --network "$network" \
    --network-alias gitea \
    -p 127.0.0.1::3000 \
    -e GITEA__database__DB_TYPE=sqlite3 \
    -e GITEA__database__PATH=/data/gitea/gitea.db \
    -e GITEA__server__DOMAIN=gitea \
    -e GITEA__server__ROOT_URL=http://gitea:3000/ \
    -e GITEA__server__HTTP_PORT=3000 \
    -e GITEA__server__LFS_START_SERVER=true \
    -e GITEA__indexer__ISSUE_INDEXER_TYPE=db \
    -e GITEA__indexer__REPO_INDEXER_ENABLED=false \
    -e GITEA__security__INSTALL_LOCK=true \
    --mount "type=volume,source=$gitea_volume,target=/data" \
    gitea/gitea:1.26.4 >/dev/null

gitea_port=$(docker port "$gitea_container" 3000/tcp | sed -n 's/.*://p' | head -1)
case "$gitea_port" in
    ''|*[!0-9]*)
        echo "Gitea did not publish a valid test port" >&2
        exit 1
        ;;
esac
gitea_url="http://127.0.0.1:$gitea_port"
ready=0
attempt=0
while [ "$attempt" -lt 360 ]; do
    if curl -fsS --max-time 2 "$gitea_url/api/healthz" >/dev/null 2>&1; then
        ready=1
        break
    fi
    attempt=$((attempt + 1))
    sleep 0.5
done
if [ "$ready" -ne 1 ]; then
    docker logs "$gitea_container" >&2 || true
    echo "Gitea did not become ready within 180 seconds" >&2
    exit 1
fi

docker exec --user git "$gitea_container" \
    gitea admin user create \
    --username e2e-admin \
    --random-password \
    --random-password-length 32 \
    --email e2e-admin@example.test \
    --admin \
    --must-change-password=false >/dev/null

token=$(docker exec --user git "$gitea_container" \
    gitea admin user generate-access-token \
    --username e2e-admin \
    --token-name "workspace-e2e-$suffix" \
    --scopes all \
    --raw)
case "$token" in
    ''|*[!A-Za-z0-9_-]*)
        echo "Gitea returned an invalid test token" >&2
        exit 1
        ;;
esac
if [ "${#token}" -lt 32 ]; then
    echo "Gitea returned a short test token" >&2
    exit 1
fi
printf '%s\n' "$token" > "$secret_dir/gitea-token"
chmod 0444 "$secret_dir/gitea-token"
chmod 0555 "$secret_dir"

python3 - "$gitea_url" "$secret_dir/gitea-token" <<'PY'
import json
import pathlib
import sys
import urllib.request

url, token_path = sys.argv[1:]
token = pathlib.Path(token_path).read_text(encoding="utf-8").strip()
request = urllib.request.Request(
    f"{url}/api/v1/user/repos",
    data=json.dumps({"name": "workspace-e2e", "private": True}).encode("utf-8"),
    headers={"Authorization": f"token {token}", "Content-Type": "application/json"},
    method="POST",
)
with urllib.request.urlopen(request, timeout=30) as response:
    if response.status != 201:
        raise RuntimeError(f"repository creation returned HTTP {response.status}")
PY

coder_uid=$(docker run --rm --entrypoint id "$image" -u)
coder_gid=$(docker run --rm --entrypoint id "$image" -g)
case "$coder_uid:$coder_gid" in
    *[!0-9:]*|:|*:)
        echo "code-server image has an invalid coder identity" >&2
        exit 1
        ;;
esac

docker run --rm \
    --user 0 \
    --entrypoint sh \
    --mount "type=volume,source=$workspace_volume,target=/workspace" \
    "$image" -ec \
    "mkdir -p /workspace/home /workspace/project && chown -R $coder_uid:$coder_gid /workspace"

docker run --rm \
    --network "$network" \
    --user "$coder_uid:$coder_gid" \
    --read-only \
    --tmpfs /tmp:rw,nosuid,noexec,size=67108864 \
    --security-opt no-new-privileges \
    --cap-drop ALL \
    --cpus 1 \
    --memory 512m \
    --pids-limit 128 \
    --entrypoint sh \
    --mount "type=volume,source=$workspace_volume,target=/workspace" \
    --mount "type=bind,source=$secret_dir,target=/run/secrets,readonly" \
    --mount "type=bind,source=$script_dir,target=/opt/e2e,readonly" \
    -e HOME=/workspace/home \
    -e GIT_CONFIG_GLOBAL=/workspace/gitconfig \
    "$image" -ec '
        git config --global credential.helper /opt/e2e/git-credential-fixture.sh
        git config --global credential.useHttpPath true
        git config --global credential.interactive never
        cd /workspace/project
        git init -b main
        git config user.name "Workspace E2E"
        git config user.email workspace-e2e@example.test
        git lfs install --local
        printf "# Workspace Git E2E\n" > README.md
        git remote add origin http://gitea:3000/e2e-admin/workspace-e2e.git
        git add README.md
        git commit -m initial
        git push -u origin main
        git lfs track "*.bin"
        dd if=/dev/urandom of=model.bin bs=1024 count=32 status=none
        git add .gitattributes model.bin
        git commit -m lfs-object
        git push origin main
        git checkout -b feature/e2e
        printf "feature\n" > feature.txt
        git add feature.txt
        git commit -m feature
        git push -u origin feature/e2e
        git checkout main
        git tag v0.0.1-e2e
        git push origin v0.0.1-e2e
    '

docker volume rm "$workspace_volume" >/dev/null
if docker volume inspect "$workspace_volume" >/dev/null 2>&1; then
    exit 1
fi

docker run --rm \
    --network "$network" \
    --user "$coder_uid:$coder_gid" \
    --read-only \
    --tmpfs /tmp:rw,nosuid,noexec,size=67108864 \
    --security-opt no-new-privileges \
    --cap-drop ALL \
    --cpus 1 --memory 512m --pids-limit 128 \
    --entrypoint sh \
    --mount "type=bind,source=$secret_dir,target=/run/secrets,readonly" \
    --mount "type=bind,source=$script_dir,target=/opt/e2e,readonly" \
    -e HOME=/tmp -e GIT_CONFIG_GLOBAL=/tmp/gitconfig \
    "$image" -ec '
        git config --global credential.helper /opt/e2e/git-credential-fixture.sh
        git config --global credential.useHttpPath true
        git config --global credential.interactive never
        git clone http://gitea:3000/e2e-admin/workspace-e2e.git /tmp/repository
        cd /tmp/repository
        grep -Fx "# Workspace Git E2E" README.md
        git lfs pull
        test "$(wc -c < model.bin)" -eq 32768
        git lfs ls-files | grep -F model.bin
        git ls-remote --heads origin feature/e2e | grep -F refs/heads/feature/e2e
        git ls-remote --tags origin v0.0.1-e2e | grep -F refs/tags/v0.0.1-e2e
        test "$(id -u)" != 0
    '

echo "Git/Gitea/LFS E2E passed"
