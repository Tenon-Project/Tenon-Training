"""数据集导出包解压夹具：安全校验 zip 成员并解压为带清单的目录。

校验项：成员数与总大小上限、路径穿越/绝对路径/空字节、特殊文件类型、
加密标志、压缩算法白名单、单成员大小与压缩比（防 zip 炸弹）、
路径重复；解压后逐成员校验实际大小与声明一致并生成 SHA-256 清单。
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path, PurePosixPath
import stat
import zipfile


def extract_dataset(archive: Path, output: Path) -> list[dict[str, object]]:
    """将数据集 zip 安全解压到独立目录，返回成员清单。

    Args:
        archive: 数据集导出 zip 路径。
        output: 解压目标目录，必须尚不存在。

    Returns:
        每个成员的 path/size/sha256 字典列表。

    Raises:
        ValueError: 目标已存在、超出数量/大小上限、成员不安全或大小不符时。
    """
    if output.exists() or output.is_symlink():
        raise ValueError('解压目标必须是尚不存在的独立目录')
    with zipfile.ZipFile(archive) as source:
        entries = source.infolist()
        if len(entries) > 5000 or sum(item.file_size for item in entries) > 8 * 1024**3:
            raise ValueError('导出包超过验收数据上限')
        seen = set()
        for item in entries:
            path = PurePosixPath(item.filename)
            mode = item.external_attr >> 16
            if (not item.filename or path.is_absolute() or '\\' in item.filename or '\x00' in item.filename
                    or any(part in ('', '.', '..') for part in item.filename.rstrip('/').split('/'))
                    or (mode and stat.S_IFMT(mode) not in (0, stat.S_IFREG, stat.S_IFDIR))
                    or item.flag_bits & 1 or item.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
                    or item.file_size > 1024**3 or item.file_size > max(1, item.compress_size) * 1000):
                raise ValueError('导出包包含不安全成员')
            normalized = str(path).casefold()
            if normalized in seen:
                raise ValueError('导出包包含重复路径')
            seen.add(normalized)
        output.mkdir(mode=0o700)
        inventory = []
        for item in entries:
            target = output.joinpath(*PurePosixPath(item.filename).parts)
            if item.is_dir():
                target.mkdir(mode=0o700, parents=True, exist_ok=True)
                continue
            target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            digest, size = hashlib.sha256(), 0
            with source.open(item) as reader, target.open('xb') as writer:
                target.chmod(0o600)
                while chunk := reader.read(1024 * 1024):
                    size += len(chunk)
                    if size > item.file_size:
                        raise ValueError('成员实际大小超过声明')
                    digest.update(chunk)
                    writer.write(chunk)
            if size != item.file_size:
                raise ValueError('成员实际大小与声明不符')
            inventory.append({'path': item.filename, 'size': size, 'sha256': digest.hexdigest()})
    return inventory


def main() -> None:
    """命令行入口：解压数据集归档并把成员清单写入独立 JSON 文件。"""
    parser = argparse.ArgumentParser()
    parser.add_argument('--archive', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--inventory', type=Path, required=True)
    args = parser.parse_args()
    if args.inventory.exists() or args.inventory.is_symlink():
        raise ValueError('清单目标已存在')
    entries = extract_dataset(args.archive, args.output)
    with args.inventory.open('x') as writer:
        args.inventory.chmod(0o600)
        json.dump(entries, writer, ensure_ascii=False)
    print(json.dumps({'files': len(entries), 'bytes': sum(int(item['size']) for item in entries)}))


if __name__ == '__main__':
    main()
