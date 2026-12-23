#!/bin/sh
# TrueNAS supported POSTINIT hook. No global service changes or Docker restart.
set -eu
umask 077
root=/mnt/Application_Pool/tenon-workspace-zfs-helper
unit=tenon-workspace-zfs-helper.service
unit_path=/run/systemd/system/$unit
[ "$(id -u)" = 0 ]
[ "$(stat -c '%u:%a' "$root")" = 0:700 ]
[ "$(stat -c '%u:%a' "$root/socket")" = 0:700 ]
[ "$(stat -c '%u:%a' "$root/config.env")" = 0:600 ]
[ "$(stat -c '%u:%a' "$root/$unit")" = 0:644 ]
[ ! -L "$root" ] && [ ! -L "$root/socket" ] && [ ! -L "$root/config.env" ] && [ ! -L "$root/$unit" ]
release=$(readlink -f "$root/current")
case "$release" in "$root"/releases/*) ;; *) exit 1;; esac
[ -d "$release" ]
[ -z "$(find "$release" -xdev \( ! -uid 0 -o -perm /022 -o -type l \) -print -quit)" ]
# A root-owned file supplies only the dedicated parent and data-root.
. "$root/config.env"
[ "$(zfs get -Hp -o value,source org.tenon:workspace-root "$TENON_ZFS_PARENT")" = "$(printf '1\tlocal')" ]
[ "$(zfs get -Hp -o value canmount "$TENON_ZFS_PARENT")" = off ]
[ "$(zfs get -Hp -o value mountpoint "$TENON_ZFS_PARENT")" = none ]
[ -d "$TENON_ZFS_DATA_ROOT" ] && [ ! -L "$TENON_ZFS_DATA_ROOT" ]
fragment=$(systemctl show "$unit" -p FragmentPath --value 2>/dev/null || true)
[ -z "$fragment" ] || [ "$fragment" = "$unit_path" ]
if [ -e "$unit_path" ]; then
    [ ! -L "$unit_path" ] && cmp -s "$root/$unit" "$unit_path"
else
    install -o root -g root -m0644 "$root/$unit" "$unit_path"
    systemctl daemon-reload
fi
systemctl start "$unit"
i=0
while [ "$i" -lt 30 ]; do
    if [ -S "$root/socket/helper.sock" ] && [ "$(stat -c '%u:%a' "$root/socket/helper.sock")" = 0:600 ]; then
        if PYTHONPATH="$root/current" /usr/bin/python3 -c 'import sys; from pathlib import Path; from workspace_runtime_agent.zfs_dataset import ZfsDatasetClient; v=ZfsDatasetClient(Path(sys.argv[1])).health(); assert v=={"parent":sys.argv[2],"data_root":sys.argv[3]}' "$root/socket/helper.sock" "$TENON_ZFS_PARENT" "$TENON_ZFS_DATA_ROOT"; then
            exit 0
        fi
    fi
    i=$((i+1))
    sleep 1
done
journalctl -u "$unit" -n 30 --no-pager
exit 1
