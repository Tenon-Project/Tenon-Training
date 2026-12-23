"""外部数据集源适配器：清单解析、URL 构造与错误映射。"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from backend.exceptions import NotFound, UpstreamUnavailable, ValidationError
from backend.services import dataset_sources


class _Response:
    """模拟出站 HTTP 响应。"""

    def __init__(self, payload, status_code: int = 200) -> None:
        import json

        self.status_code = status_code
        self.text = json.dumps(payload) if not isinstance(payload, str) else payload


def _http(payload, *, status_code: int = 200, sink: list | None = None):
    """构造出站请求函数。

    Args:
        payload: 返回体。
        status_code: HTTP 状态码。
        sink: 记录调用参数。

    Returns:
        请求函数。
    """
    def _request(**kwargs):
        if sink is not None:
            sink.append(kwargs)
        return _Response(payload, status_code=status_code)

    return _request


def test_huggingface_lists_files_and_skips_directories():
    """目录条目必须跳过，只返回文件。"""
    payload = [
        {'type': 'file', 'path': 'data/train.csv', 'size': 128, 'oid': 'a' * 40},
        {'type': 'directory', 'path': 'data'},
        {'type': 'file', 'path': 'README.md', 'size': 64},
    ]
    source = dataset_sources.HuggingFaceSource(http=_http(payload))

    tree = source.list_files('org/dataset', 'main')

    assert [item.path for item in tree.files] == ['data/train.csv', 'README.md']
    assert tree.files[0].size_bytes == 128


def test_huggingface_resolves_branch_to_commit_sha():
    """按分支导入必须固化成提交 SHA。

    分支会移动；版本若只记分支名，事后无法按同一份字节复现。
    """
    commit = 'c' * 40
    calls: list[dict] = []

    def _route(**kwargs):
        calls.append(kwargs)
        if '/revision/' in str(kwargs.get('url')):
            return _Response({'sha': commit})
        return _Response([{'type': 'file', 'path': 'a.csv', 'size': 8}])

    tree = dataset_sources.HuggingFaceSource(http=_route).list_files('org/dataset', 'main')

    assert tree.resolved_revision == commit
    assert any('/revision/main' in str(call.get('url')) for call in calls)


def test_huggingface_keeps_explicit_commit_sha():
    """显式给出完整 SHA 时不再回源解析。"""
    commit = 'd' * 40
    calls: list[dict] = []

    def _route(**kwargs):
        calls.append(kwargs)
        return _Response([{'type': 'file', 'path': 'a.csv', 'size': 8}])

    tree = dataset_sources.HuggingFaceSource(http=_route).list_files('org/dataset', commit)

    assert tree.resolved_revision == commit
    assert all('/revision/' not in str(call.get('url')) for call in calls)


def test_huggingface_uses_lfs_sha256():
    """LFS 指针里的 oid 必须作为内容摘要保留。"""
    payload = [{
        'type': 'file', 'path': 'big.parquet', 'size': 1024,
        'lfs': {'oid': 'b' * 64, 'size': 1024},
    }]
    source = dataset_sources.HuggingFaceSource(http=_http(payload))

    tree = source.list_files('org/dataset', 'main')

    assert tree.files[0].sha256 == 'b' * 64


def test_huggingface_rejects_path_traversal_entries():
    """含路径回溯的条目必须丢弃。"""
    payload = [
        {'type': 'file', 'path': '../escape.csv', 'size': 1},
        {'type': 'file', 'path': '/abs.csv', 'size': 1},
        {'type': 'file', 'path': 'ok.csv', 'size': 1},
    ]
    source = dataset_sources.HuggingFaceSource(http=_http(payload))

    tree = source.list_files('org/dataset', 'main')

    assert [item.path for item in tree.files] == ['ok.csv']


def test_huggingface_maps_404_to_not_found():
    """404 必须映射为 NotFound，便于调用方区分「不存在」与「不可用」。"""
    source = dataset_sources.HuggingFaceSource(http=_http({}, status_code=404))
    with pytest.raises(NotFound):
        source.list_files('org/missing', 'main')


def test_huggingface_maps_5xx_to_upstream_unavailable():
    """5xx 必须映射为 UpstreamUnavailable。"""
    source = dataset_sources.HuggingFaceSource(http=_http({}, status_code=503))
    with pytest.raises(UpstreamUnavailable):
        source.list_files('org/dataset', 'main')


def test_huggingface_file_url_encodes_path():
    """下载地址必须保留目录分隔符并转义其它字符。"""
    source = dataset_sources.HuggingFaceSource(http=_http([]))

    url = source.file_url('org/dataset', 'v1.0', 'data/train 01.csv')

    assert url == 'https://huggingface.co/datasets/org/dataset/resolve/v1.0/data/train%2001.csv'


def test_modelscope_parses_data_envelope():
    """ModelScope 的 Data 信封必须被正确解析。"""
    payload = {'Data': [
        {'Path': 'data/train.csv', 'Size': 256, 'Type': 'blob'},
        {'Path': 'data', 'Type': 'tree'},
    ]}
    source = dataset_sources.ModelScopeSource(http=_http(payload))

    tree = source.list_files('org/dataset', 'master')

    assert [item.path for item in tree.files] == ['data/train.csv']
    assert tree.default_branch == 'master'


def test_modelscope_file_url_includes_revision_and_path():
    """下载地址必须带上 Revision 与 FilePath。"""
    source = dataset_sources.ModelScopeSource(http=_http({'Data': []}))

    url = source.file_url('org/dataset', 'v2', 'data/test.csv')

    assert url.startswith('https://www.modelscope.cn/api/v1/datasets/org/dataset/repo?')
    assert 'Revision=v2' in url
    assert 'FilePath=data/test.csv' in url


def test_modelscope_resolves_repository_latest_commit():
    """仓库级修订必须取最新提交，而不是第一个文件条目的 Revision。

    ModelScope 文件条目的 Revision 是最后改动该文件的提交（各文件不同）；
    拿第一个条目的 Revision 去下载其它文件会 404。LatestCommitter.ShortId
    指向仓库最新提交，必须按其前缀匹配到完整 Revision。
    """
    latest = '3' * 40
    older = '2' * 40
    payload = {'Data': {
        'Files': [
            {'Path': '.gitattributes', 'Size': 10, 'Type': 'blob', 'Revision': older, 'CommittedDate': 100},
            {'Path': 'Campus.zip', 'Size': 20, 'Type': 'blob', 'Revision': latest, 'CommittedDate': 200},
        ],
        'LatestCommitter': {'ShortId': latest[:8]},
    }}

    tree = dataset_sources.ModelScopeSource(http=_http(payload)).list_files('org/dataset', 'master')

    assert tree.resolved_revision == latest
    assert [item.etag for item in tree.files] == [older, latest]


def test_modelscope_falls_back_to_newest_committed_file_revision():
    """缺少 LatestCommitter 时退回改动时间最新的条目 Revision。"""
    older = '2' * 40
    newer = '4' * 40
    payload = {'Data': {'Files': [
        {'Path': 'a.csv', 'Size': 1, 'Type': 'blob', 'Revision': older, 'CommittedDate': 100},
        {'Path': 'b.csv', 'Size': 1, 'Type': 'blob', 'Revision': newer, 'CommittedDate': 200},
    ]}}

    tree = dataset_sources.ModelScopeSource(http=_http(payload)).list_files('org/dataset', 'master')

    assert tree.resolved_revision == newer


def test_modelscope_legacy_list_shape_has_no_revision_hint():
    """旧版 Data 列表形态没有修订信息时不伪造提交 SHA。"""
    payload = {'Data': [{'Path': 'data/train.csv', 'Size': 256, 'Type': 'blob'}]}

    tree = dataset_sources.ModelScopeSource(http=_http(payload)).list_files('org/dataset', 'master')

    assert tree.resolved_revision == ''
    assert tree.default_branch == 'master'


def test_build_source_rejects_unknown_provider():
    """未知提供方必须拒绝。"""
    with pytest.raises(ValidationError):
        dataset_sources.build_source('kaggle', http=_http({}))


def test_validate_repo_id_rejects_bad_shapes():
    """仓库标识必须是 org/name 或单段 name。"""
    assert dataset_sources.validate_repo_id('org/name') == 'org/name'
    for value in ('', '/leading', 'trailing/', 'a/b/c', '../x', 'a b'):
        with pytest.raises(ValidationError):
            dataset_sources.validate_repo_id(value)


def test_validate_remote_path_rejects_traversal():
    """相对路径不得包含回溯或绝对前缀。"""
    assert dataset_sources.validate_remote_path('a/b.csv') == 'a/b.csv'
    for value in ('', '/abs', 'a/../b', './a', 'a//b', 'a\\b'):
        with pytest.raises(ValidationError):
            dataset_sources.validate_remote_path(value)


def test_huggingface_base_url_setting_override(monkeypatch):
    """hf_endpoint_base 必须能切换 HF 基址（镜像部署）。"""
    sink: list = []

    monkeypatch.setattr('backend._get_plugin', lambda: SimpleNamespace(
        get_setting=lambda key, default: {'hf_endpoint_base': 'https://hf-mirror.com'}.get(key, default)))
    source = dataset_sources.build_source('hf', http=_http([], sink=sink))
    assert source._base_url == 'https://hf-mirror.com'

    source.list_files('org/dataset', 'main')
    requested = sink[0]['url']
    assert requested.startswith('https://hf-mirror.com/api/datasets/org/dataset/tree/')


def test_huggingface_base_url_default_and_explicit():
    """未配置镜像回落官方站；显式参数优先级最高。"""
    default_source = dataset_sources.HuggingFaceSource(http=_http([]))
    assert default_source._base_url == 'https://huggingface.co'

    explicit = dataset_sources.HuggingFaceSource(
        http=_http([]), base_url='https://custom.example',
    )
    assert explicit._base_url == 'https://custom.example'
