"""一次性验收节点容器的环境隔离、GPU 预检与凭据挂载安全校验。

覆盖 DOCKER_HOST 不被无关环境继承、GPU 空闲预检只读不杀进程、容器归属校验、
节点槽位与 GPU 分区参数校验、配置写入的原子与权限约束，以及 mTLS/SPIFFE 凭据
只挂载节点自身材料。
"""

import json
from pathlib import Path
import sys
import tomllib

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes

from e2e.disposable_stack import OWNER_LABEL, certificates, read_state
from .test_disposable_acceptance import state_file


@pytest.fixture
def node(monkeypatch):
    """把 e2e 目录加入模块搜索路径并返回被测节点模块。"""
    monkeypatch.syspath_prepend(str(Path(__file__).parents[1] / 'e2e'))
    from e2e import disposable_node
    return disposable_node


def test_local_docker_does_not_inherit_remote_target(monkeypatch, node):
    """本地执行不继承无关的 DOCKER_HOST/CONTEXT 与环境变量，显式远端目标才透传。"""
    monkeypatch.setenv('DOCKER_HOST', 'ssh://unrelated.invalid')
    monkeypatch.setenv('DOCKER_CONTEXT', 'unrelated')
    monkeypatch.setenv('UNRELATED_PRODUCTION_TOKEN', 'must-not-inherit')
    environment = node._docker_environment(None)
    assert 'DOCKER_HOST' not in environment
    assert 'DOCKER_CONTEXT' not in environment
    assert 'UNRELATED_PRODUCTION_TOKEN' not in environment
    assert node._docker_environment('tester@10.0.0.2')['DOCKER_HOST'] == 'ssh://tester@10.0.0.2'


@pytest.mark.parametrize('occupied', [False, True])
def test_gpu_preflight_requires_no_compute_process_and_never_stops_it(monkeypatch, node, occupied):
    """GPU 空闲预检只查询计算进程，存在占用时报错而绝不终止进程。"""
    owner = 'training-platform-123456789abc'
    name = owner + '-node-single-a'
    calls = []

    def docker(*args, **kwargs):
        """归属检查返回 owner，GPU 查询按参数化场景返回占用或空闲。"""
        calls.append(args)
        if args[0] == 'inspect':
            return owner
        assert args == ('exec', name, 'nvidia-smi', '--query-compute-apps=gpu_uuid', '--format=csv,noheader')
        return 'GPU-occupied' if occupied else ''

    monkeypatch.setattr(node, 'docker', docker)
    if occupied:
        with pytest.raises(RuntimeError, match='计算进程'):
            node.require_idle_gpu_node(owner, name, {})
    else:
        node.require_idle_gpu_node(owner, name, {})
    assert [call[0] for call in calls] == ['inspect', 'exec']


def test_gpu_preflight_refuses_to_probe_a_foreign_container(monkeypatch, node):
    """容器归属不符时拒绝探测，且不再执行任何后续命令。"""
    calls = []
    def docker(*args, **kwargs):
        """一律返回异主标签，用于验证归属校验先于其它命令。"""
        calls.append(args)
        return 'another-owner'
    monkeypatch.setattr(node, 'docker', docker)
    with pytest.raises(RuntimeError, match='归属'):
        node.require_idle_gpu_node('training-platform-123456789abc', 'node', {})
    assert len(calls) == 1 and calls[0][0] == 'inspect'


def test_partitioned_nodes_have_disjoint_names_and_directories(node):
    """分区节点的名称与目录互不冲突，GPU 设备参数按规则加引号。"""
    owner = 'training-platform-123456789abc'
    assert node._node_resources(owner) == (owner + '-node', '/var/tmp/' + owner)
    resources = [node._node_resources(owner, slot) for slot in ('single-a', 'single-b', 'dual')]
    assert len({name for name, _ in resources}) == len({path for _, path in resources}) == 3
    assert node._gpu_request('device=2,3') == '"device=2,3"'
    assert node._gpu_request('"device=2,3"') == '"device=2,3"'
    assert node._gpu_request('device=0') == 'device=0'


def topology_receipts(tmp_path, node):
    """写入节点凭据、远端凭据与 GPU 拓扑三份回执文件。

    Args:
        tmp_path: pytest 临时目录。
        node: 被测节点模块。

    Returns:
        (状态文件路径, owner, 默认 UUID, 指定 UUID, 拓扑字典) 五元组。
    """
    path = state_file(tmp_path)
    owner = read_state(path)['owner']
    default = '00000000-0000-4000-8000-000000000001'
    assigned = '00000000-0000-4000-8000-000000000002'
    node.private_write(tmp_path / 'node.json', json.dumps({'uuid': default}))
    node.private_write(tmp_path / 'remote-node.json', json.dumps({
        'host': 'tester@10.0.0.2', 'directory': '/var/tmp/' + owner}))
    topology = {'owner': owner, 'host': 'tester@10.0.0.2',
        'nodes': [{'slot': 'dual', 'node_uuid': assigned}]}
    node.private_write(tmp_path / 'gpu-topology.json', json.dumps(topology))
    return path, owner, default, assigned, topology


def test_failure_injection_selects_the_assigned_node_not_the_default(tmp_path, node):
    """故障注入按 GPU 拓扑选中被分配的分区节点，未分配时回落默认节点。"""
    path, owner, default, assigned, _topology = topology_receipts(tmp_path, node)
    assert node.assigned_node_target(path, assigned) == ('tester@10.0.0.2', owner + '-node-dual')
    assert node.assigned_node_target(path, default) == ('tester@10.0.0.2', owner + '-node')


@pytest.mark.parametrize('invalid', ['foreign-owner', 'duplicate', 'slot', 'unknown-node', 'public-file', 'symlink'])
def test_failure_injection_rejects_unowned_or_unsafe_node_receipts(tmp_path, node, invalid):
    """拓扑回执的异主、重复、路径穿越、未知节点、公开权限与符号链接一律拒绝。"""
    path, _owner, _default, assigned, topology = topology_receipts(tmp_path, node)
    target = tmp_path / 'gpu-topology.json'
    if invalid == 'foreign-owner':
        topology['owner'] = 'training-platform-000000000000'
    elif invalid == 'duplicate':
        topology['nodes'].append(dict(topology['nodes'][0]))
    elif invalid == 'slot':
        topology['nodes'][0]['slot'] = '../other'
    elif invalid == 'unknown-node':
        assigned = '00000000-0000-4000-8000-000000000003'
    target.write_text(json.dumps(topology))
    if invalid == 'public-file':
        target.chmod(0o644)
    elif invalid == 'symlink':
        target.rename(tmp_path / 'actual.json')
        target.symlink_to(tmp_path / 'actual.json')
    with pytest.raises(ValueError):
        node.assigned_node_target(path, assigned)


@pytest.mark.parametrize('slot', ['../other', '/tmp', 'a/b', 'a;stop', 'X', '-' * 20])
def test_node_slot_rejects_paths_and_unowned_names(node, slot):
    """节点槽位含路径分隔符、命令注入字符、大写或过长时拒绝生成资源名。"""
    with pytest.raises(ValueError):
        node._node_resources('training-platform-123456789abc', slot)


@pytest.mark.parametrize('value', ['device=0,0', 'device=0,../../', 'device=', 'device=0;stop', 'device=0,', 'count=9'])
def test_gpu_partition_rejects_ambiguous_or_unbounded_devices(node, value):
    """GPU 设备参数存在重复卡号、路径穿越、空值或超出卡数上限时拒绝。"""
    with pytest.raises(ValueError):
        node._gpu_request(value)


def test_download_hosts_match_exact_configured_endpoints(tmp_path, monkeypatch, node):
    """可信下载主机只由状态地址、宿主网关名与对象存储端点精确推导，主机名小写归一。"""
    monkeypatch.setattr(node, 'environment_for', lambda *_args: {
        'S3_PUBLIC_ENDPOINT': 'https://Objects.Example.test:9443/bucket',
    })
    hosts = node._trusted_download_hosts(tmp_path / 'state.json', {'address': '10.0.0.2'}, 'host.docker.internal')
    assert hosts.split(',') == ['10.0.0.2', 'host.docker.internal', 'objects.example.test']


def test_node_config_preserves_tls_and_sandbox(tmp_path, node):
    """节点配置写入后权限收敛、mTLS 与插件沙箱开关保持强制，异构配置整体覆盖被拒。"""
    path = tmp_path / 'node.toml'
    values = node._node_values(node={'name': 'node', 'token': 'fixture-token'}, owner='fixture',
        server_host='10.0.0.2', tls_root='/tls', signing_key='fixture-public-key',
        trusted_download_hosts='10.0.0.2,storage.example.test')
    node._write_config(path, values)
    assert tomllib.loads(path.read_text()) == values
    assert not path.stat().st_mode & 0o077
    node._write_config(path, values)
    assert values['server']['require_mtls'] is True
    assert values['safe']['allow_insecure_trusted_download_http'] is False
    assert values['safe']['allow_plugin_sandbox_disable'] is False
    assert values['plugin_runtime']['worker_require_os_sandbox'] is True
    with pytest.raises(RuntimeError):
        node._write_config(path, {'server': {'client_token': 'other'}})


def test_config_rejects_dangling_link(tmp_path, node):
    """配置目标是悬空符号链接时拒绝写入，且不创建链接目标文件。"""
    target = tmp_path / 'target'
    path = tmp_path / 'node.toml'
    path.symlink_to(target)
    with pytest.raises(RuntimeError):
        node._write_config(path, {})
    assert not target.exists()


def run_stop(tmp_path, monkeypatch, node, *, local=True, actual_owner=None):
    """准备 stop 场景：写回执、桩化 docker 与命令行参数，并按名称加归属标签检索容器。

    Args:
        tmp_path: pytest 临时目录。
        monkeypatch: pytest 打补丁夹具。
        node: 被测节点模块。
        local: 是否本地执行（False 则走远端 ssh 主机）。
        actual_owner: 容器实际归属标签值，None 表示与状态文件一致。

    Returns:
        记录到的 docker 调用参数列表（按发生顺序）。
    """
    path = state_file(tmp_path)
    owner = read_state(path)['owner']
    receipt = node._receipt_path(path, local)
    node.private_write(receipt, json.dumps({'local': local, 'host': 'tester@10.0.0.2',
        'directory': str(tmp_path) if local else '/var/tmp/' + owner, 'image': 'sha256:' + 'a' * 64}))
    calls = []

    def docker(*args, **kwargs):
        """断言检索同时带名称与归属标签，并只允许删除该自有容器。"""
        calls.append(args)
        if args[0] == 'ps':
            assert f'name=^/{owner}-node$' in args
            assert f'label={OWNER_LABEL}={owner}' in args
            return 'owned-node-id'
        if args[0] == 'inspect':
            return owner if actual_owner is None else actual_owner
        if args[0] == 'rm':
            assert args == ('rm', '--force', 'owned-node-id')
            return ''
        raise AssertionError(args)

    monkeypatch.setattr(node, 'docker', docker)
    monkeypatch.setattr(sys, 'argv', ['disposable_node', 'stop', '--state', str(path),
        *(['--local'] if local else ['--host', 'tester@10.0.0.2'])])
    return calls


@pytest.mark.parametrize('local', [True, False])
def test_stop_only_removes_owned_node_not_other_stack_services(tmp_path, monkeypatch, local, node):
    """stop 只按名称加归属标签定位并删除自己的节点容器，不触碰栈内其它服务。"""
    calls = run_stop(tmp_path, monkeypatch, node, local=local)
    node.main()
    assert calls[-1] == ('rm', '--force', 'owned-node-id')


def test_stop_refuses_foreign_owner(tmp_path, monkeypatch, node):
    """容器归属标签与状态文件不一致时报错，且不下发 rm。"""
    calls = run_stop(tmp_path, monkeypatch, node, actual_owner='another-stack')
    with pytest.raises(RuntimeError, match='归属'):
        node.main()
    assert not any(call[0] == 'rm' for call in calls)


def test_local_start_creates_ca_bundle_and_mounts_only_node_credentials(tmp_path, monkeypatch, node):
    """本地启动生成 CA 合并包，只挂载节点自身凭据且不泄漏宿主状态与发布私钥。"""
    path = state_file(tmp_path)
    tls = tmp_path / 'tls'
    tls.mkdir(mode=0o700)
    certificates(tls, '10.7.7.3')
    node.private_write(tmp_path / 'node.json', json.dumps({
        'name': 'node', 'token': 'fixture-token',
        'uuid': '11111111-1111-4111-8111-111111111111',
    }))
    monkeypatch.setattr(node, 'verify_image_source', lambda *_args: None)
    monkeypatch.setattr(node, '_trusted_download_hosts', lambda *_args: '10.7.7.3')
    calls = []

    def docker(*args, **kwargs):
        """记录调用并对镜像检查与启动返回固定结果，其它子命令视为意外。"""
        calls.append(args)
        if args[:2] == ('image', 'inspect'):
            return 'sha256:' + 'a' * 64
        if args[0] == 'run':
            return 'container-id'
        raise AssertionError(args)

    monkeypatch.setattr(node, 'docker', docker)
    monkeypatch.setattr(sys, 'argv', ['disposable_node', 'start', '--state', str(path), '--local'])
    node.main()
    command = next(args for args in calls if args[0] == 'run')
    mounts = [command[index + 1] for index, value in enumerate(command) if value == '--mount']
    assert all('publisher.' not in value and 'state.json' not in value for value in mounts)
    assert f'type=bind,src={tmp_path},dst=/run/acceptance' not in mounts
    assert len(mounts) == 7
    for filename in ('ca.pem', 'node.pem', 'node.key'):
        assert f'type=bind,src={tls}/{filename},dst=/run/acceptance/tls/{filename},readonly' in mounts
    assert f'type=bind,src={tmp_path}/node-data,dst=/app/data' in mounts
    assert (tmp_path / 'node-ca-bundle.pem').read_bytes().endswith((tls / 'ca.pem').read_bytes())
    configuration = tomllib.loads((tmp_path / 'local-node-config.toml').read_text())
    assert configuration['safe']['host_data_root'] == str(tmp_path / 'node-data')
    assert configuration['server']['gateway_grpc_endpoint'].endswith(':18441')
    leaf = x509.load_pem_x509_certificate((tls / 'node.pem').read_bytes())
    uris = leaf.extensions.get_extension_for_class(
        x509.SubjectAlternativeName).value.get_values_for_type(x509.UniformResourceIdentifier)
    assert [str(uri) for uri in uris] == [
        'spiffe://tenon.local/node/11111111-1111-4111-8111-111111111111',
    ]
    assert (tmp_path / 'local-node.json').is_file()


def test_spiffe_node_certificate_is_idempotent(node, tmp_path):
    """重复签发 SPIFFE 节点证书返回同一指纹，证书 SAN 与文件一致。"""
    tls = tmp_path / 'tls'
    tls.mkdir(mode=0o700)
    certificates(tls, '10.7.7.3')
    node_uuid = '22222222-2222-4222-8222-222222222222'
    first = node.ensure_spiffe_node_certificate(tls, node_uuid)
    second = node.ensure_spiffe_node_certificate(tls, node_uuid)
    assert first == second
    leaf = x509.load_pem_x509_certificate((tls / 'node.pem').read_bytes())
    assert first == leaf.fingerprint(hashes.SHA256()).hex()
