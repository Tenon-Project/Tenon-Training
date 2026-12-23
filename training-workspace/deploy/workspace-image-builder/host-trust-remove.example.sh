#!/bin/sh
set -eu
root=/mnt/Application_Pool/tenon-workspace-builder
name=workspace-managed-registry.tenon.internal
line="172.31.244.4 $name # tenon-workspace-builder-managed"
source="$root/config/registry-ca.pem"
certdir="/etc/docker/certs.d/$name:8443"
python3 -c 'import sys;from pathlib import Path
p=Path("/etc/hosts"); data=p.read_bytes(); line=(sys.argv[1]+"\n").encode(); n=data.count(line)
assert n in (0,1)
if n:p.write_bytes(data.replace(line,b"",1))' "$line"
if test -e "$certdir/ca.crt"; then
 test ! -L "$certdir/ca.crt"; cmp -s "$source" "$certdir/ca.crt"; rm -- "$certdir/ca.crt"; rmdir "$certdir"
fi
