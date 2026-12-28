"""数据集样例归档解包的路径穿越、链接与大小写冲突防护校验。"""

import stat
import zipfile

import pytest

from e2e.dataset_fixture import extract_dataset


@pytest.mark.parametrize('name', ['../outside', '/absolute', 'folder\\outside', 'folder/../outside'])
def test_fixture_rejects_unsafe_paths_before_writing(tmp_path, name):
    """不安全归档成员路径在写出任何文件之前被拒绝。"""
    archive, output = tmp_path / 'source.zip', tmp_path / 'output'
    with zipfile.ZipFile(archive, 'w') as writer:
        writer.writestr(name, b'data')
    with pytest.raises(ValueError, match='不安全'):
        extract_dataset(archive, output)
    assert not output.exists()


def test_fixture_rejects_links_and_duplicate_case_paths(tmp_path):
    """符号链接成员与仅大小写不同的重复路径均被拒绝。"""
    archive, output = tmp_path / 'source.zip', tmp_path / 'output'
    item = zipfile.ZipInfo('link')
    item.create_system = 3
    item.external_attr = (stat.S_IFLNK | 0o777) << 16
    with zipfile.ZipFile(archive, 'w') as writer:
        writer.writestr(item, b'../target')
    with pytest.raises(ValueError, match='不安全'):
        extract_dataset(archive, output)
    with zipfile.ZipFile(archive, 'w') as writer:
        writer.writestr('Images/A.png', b'a')
        writer.writestr('images/a.png', b'b')
    with pytest.raises(ValueError, match='重复'):
        extract_dataset(archive, output)
    assert not output.exists()


def test_fixture_streams_files_and_preserves_exact_bytes(tmp_path):
    """解包结果字节完全一致，并返回含大小与 SHA-256 的清单行。"""
    archive, output = tmp_path / 'source.zip', tmp_path / 'output'
    with zipfile.ZipFile(archive, 'w', compression=zipfile.ZIP_DEFLATED) as writer:
        writer.writestr('图像/train.csv', 'image,label\na,cat\n')
        writer.writestr('empty', b'')
    rows = extract_dataset(archive, output)
    assert (output / '图像/train.csv').read_bytes() == b'image,label\na,cat\n'
    assert {row['path']: row['size'] for row in rows} == {'图像/train.csv': 18, 'empty': 0}
    assert all(len(row['sha256']) == 64 for row in rows)
