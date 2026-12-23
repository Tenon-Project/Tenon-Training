#!/bin/sh
set -eu
umask 077
root=/mnt/Application_Pool/tenon-workspace-builder
name=workspace-managed-registry.tenon.internal
ip=172.31.244.4
line="$ip $name # tenon-workspace-builder-managed"
source="$root/config/registry-ca.pem"
certdir="/etc/docker/certs.d/$name:8443"
test ! -L "$source"; test -f "$source"
test "$(sha256sum "$source" | awk '{print $1}')" = "$(cat "$root/config/registry-ca.sha256")"
python3 -c 'import sys;from pathlib import Path
p=Path("/etc/hosts"); name=sys.argv[1].encode(); line=(sys.argv[2]+"\n").encode(); data=p.read_bytes()
found=[x for x in data.splitlines(keepends=True) if name in x.split(b"#",1)[0].split()[1:]]
if found: assert found==[line],"conflicting managed registry hostname"
else:
 assert data.endswith(b"\n")
 with p.open("ab") as f:f.write(line)' "$name" "$line"
test ! -L "$certdir"; mkdir -p -m 755 "$certdir"
if test -e "$certdir/ca.crt"; then
 test ! -L "$certdir/ca.crt"; cmp -s "$source" "$certdir/ca.crt"
else
 install -m 644 "$source" "$certdir/ca.crt"
fi
