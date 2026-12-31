#!/bin/sh
set -eu

root=/opt/tenon/registered-workspace
out=/etc/nginx/tenon
base=${WORKSPACE_GATEWAY_WORKSPACE_BASE_PATH:-/panel/plugins/training}
zone=${SERVICE_PROXY_APPS_ZONE:?}
origin=${WORKSPACE_GATEWAY_WORKSPACE_ORIGIN:?}
authority=${origin#https://}
git_host=${GITEA_DOMAIN:?}
[ "${WORKSPACE_GATEWAY_WORKSPACE_URL_STYLE:-base_path}" = base_path ] || exit 64
[ "${GATEWAY_SERVICE_PROXY_ENABLED:-0}" = 1 ] || exit 64
[ "$origin" = "https://$authority" ] || exit 64
[ "${authority%:*}" = "$PANEL_DOMAIN" ] || exit 64
printf '%s' "$authority" | grep -Eq '^[a-zA-Z0-9.-]+(:[0-9]{1,5})?$' || exit 64
/bin/sh /opt/tenon/nginx/entrypoint.sh validate-config
mkdir -p "$out/panel-entry.d" "$out/git-entry.d" "$out/git-dispatch.d"
render() {
    sed -e "s|__BASE__|$base|g" -e "s|__ZONE__|$zone|g" \
        -e "s|__AUTHORITY__|$authority|g" -e "s|__GIT_HOST__|$git_host|g" "$root/$1.conf" > "$2.tmp"
    mv "$2.tmp" "$2"
}
render editor "$out/panel-entry.d/editor.conf"
render git-entry "$out/git-entry.d/git.conf"
render git-entry "$out/panel-entry.d/git.conf"
render git-dispatch "$out/git-dispatch.d/dispatch.conf"
render adapters /etc/nginx/conf.d/registered-workspace.conf
exec /bin/sh /opt/tenon/nginx/entrypoint.sh "$@"
