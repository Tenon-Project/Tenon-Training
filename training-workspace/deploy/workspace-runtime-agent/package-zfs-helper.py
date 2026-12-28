#!/usr/bin/env python3
"""从当前代码检出构建最小化的不可变宿主 helper 部署归档。"""
from __future__ import annotations
import argparse
import hashlib
import io
import json
import tarfile
from pathlib import Path


def main() -> None:
    """打包 workspace_runtime_agent 源码与 ZFS helper 部署脚本为 gzip tar 归档。

    归档内每个成员都记录 SHA-256 到 MANIFEST.sha256.json，并在 stdout 输出归档
    自身的哈希与路径。源文件缺失、为软链接或越出仓库根目录时直接以非零码退出。
    """
    parser=argparse.ArgumentParser()
    parser.add_argument("--repo-root",required=True,type=Path)
    parser.add_argument("--output",required=True,type=Path)
    args=parser.parse_args()
    repo=args.repo_root.resolve(strict=True)
    plugin=repo/"src/plugins/training/training-workspace/python"
    deploy=plugin.parent/"deploy/workspace-runtime-agent"
    sources={}
    for p in sorted((plugin/"workspace_runtime_agent").glob("*.py")):
        sources[f"lib/workspace_runtime_agent/{p.name}"]=p
    for name in ("workspace_runtime_contracts.py","workspace_runtime_pki.py","workspace_git_ssh.py"):
        sources[f"lib/{name}"]=plugin/name
    for name in ("src/__init__.py","src/apps/__init__.py","src/apps/core/__init__.py",
                 "src/apps/core/runtime_control/__init__.py","src/apps/core/runtime_control/contracts.py",
                 "src/apps/core/runtime_control/reconcile_contracts.py","src/apps/core/runtime_control/volume_contracts.py",
                 "src/apps/core/runtime_control/gateway_tickets.py"):
        sources[f"lib/{name}"]=repo/name
    sources["tenon-workspace-zfs-helper.service"]=deploy/"truenas-zfs-helper.service.example"
    sources["start.sh"]=deploy/"truenas-zfs-helper-start.sh"
    manifest={}
    with tarfile.open(args.output,"x:gz") as archive:
        for name,source in sorted(sources.items()):
            if source.is_symlink() or not source.is_file() or not source.resolve().is_relative_to(repo):
                raise SystemExit(f"missing or unsafe source: {source}")
            data=source.read_bytes(); manifest[name]=hashlib.sha256(data).hexdigest()
            info=tarfile.TarInfo(name); info.uid=info.gid=0; info.uname=info.gname="root"
            info.mode=0o755 if name=="start.sh" else 0o644; info.size=len(data); info.mtime=0
            archive.addfile(info,io.BytesIO(data))
        content=json.dumps(manifest,sort_keys=True,indent=2).encode()+b"\n"
        info=tarfile.TarInfo("MANIFEST.sha256.json"); info.mode=0o644; info.size=len(content)
        archive.addfile(info,io.BytesIO(content))
    print(hashlib.sha256(args.output.read_bytes()).hexdigest(),args.output)


if __name__=="__main__":
    main()
