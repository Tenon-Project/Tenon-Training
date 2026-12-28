"""CVAT 连接管理的服务层测试。

覆盖地址归一与危险地址拒绝、令牌仅存宿主 Secret、写库失败与轮换时的 Secret 清理，
以及项目成员边界。
"""

from __future__ import annotations

import pytest

import training_cvat_test_factories as F


@pytest.mark.parametrize('base_url', ['http://localhost:8080', 'http://127.0.0.1:8080',
    'http://[::1]:8080', 'http://cvat.localhost:8080', 'http://localhost.localdomain:8080'])
def test_canonical_local_service_url_is_left_to_host_egress_authorization(base_url):
    """验证规范本机地址原样放行，交由宿主出口策略判定。"""
    from backend.services.connection_url import normalize_base_url
    assert normalize_base_url(base_url) == base_url


def test_create_connection_stores_token_only_in_host_secret():
    """验证令牌只落宿主 Secret，DTO 只暴露引用且不含明文。"""
    from backend.repositories import CvatDataRepository
    from backend.services.connections import create_connection

    plugin = F.FakePluginService(member_user_ids=(41,))
    project_id = '00000000-0000-0000-0000-000000000041'

    created = create_connection(
        F.actor(41),
        project_id=project_id,
        command=F.connection_command(),
        plugin_service=plugin,
    )

    row = CvatDataRepository().get_connection(created.id)
    assert row is not None
    assert row.token_secret_ref.startswith('plugin-secret://training-cvat/project-')
    assert 'top-secret-token' not in row.token_secret_ref
    assert created.token_configured is True
    assert not hasattr(created, 'token_secret_ref')
    assert list(plugin.secrets.values()) == ['top-secret-token']


@pytest.mark.parametrize(
    'base_url',
    [
        'file:///etc/passwd',
        'http://user:password@cvat.internal',
        'http://cvat.internal/#fragment',
        'http://cvat.internal/?token=secret',
        # 云元数据、链路本地与回环地址可泄露实例凭据或命中 Panel 自身服务。
        'http://169.254.169.254/latest/meta-data/',
        'http://169.254.170.2/v2/credentials',
        'http://100.100.100.200/latest/meta-data/',
        'http://192.0.0.192/latest/meta-data/',
        'http://metadata.google.internal/',
        # GCP 官方稳定别名与 AWS 内部别名。
        'http://metadata.goog/',
        'http://instance-data.ec2.internal/',
        'http://metadata.aws.internal/',
        # 未指定地址在 Linux 上会连到本机所有监听端口。
        'http://0.0.0.0:2375/',
        'http://[::]:2375/',
        # 整数字面量与缩写写法在 getaddrinfo 下等价于被拦地址。
        'http://2130706433:6379/',
        'http://0x7f000001:6379/',
        'http://127.1:6379/',
        'http://127.0.0.01:6379/',
        'http://0:6379/',
        'http://2852039166/latest/meta-data/',
        'http://0xa9fea9fe/latest/meta-data/',
        # 前导零按十进制解析（与 getaddrinfo 一致），不能当成八进制放过。
        'http://0127.0.0.1:6379/',
        'http://00127.0.0.1:6379/',
        'http://0100.100.100.200/latest/meta-data/',
        # 百分号编码：urlsplit 不解码，但 HTTP 客户端会解码后连接。
        'http://%31%32%37.0.0.1:6379/',
        'http://127%2e0%2e0%2e1:6379/',
        'http://%6c%6f%63%61%6c%68%6f%73%74:6379/',
        'http://%31%36%39%2e254%2e169%2e254/latest/meta-data/',
        # inet_aton 对超界整数按 2^32 回绕，不能因为溢出就放行。
        'http://4294967296:6379/',
        'http://0x100000000:6379/',
        'http://6425673729:6379/',
        'http://7147006462/latest/meta-data/',
        # 非规范 IP 写法一律拒绝：getaddrinfo 会做 inet_aton 回退（八进制、
        # 十六进制、1–3 段缩写、超界取模），口径无法安全对齐。
        'http://0177.0.0.1:6379/',
        'http://0177.0.1:6379/',
        'http://017700000001:6379/',
        'http://169.0376.169.254/latest/meta-data/',
        'http://0xa9.0376.169.254/latest/meta-data/',
        'http://0300.0.0.192/latest/meta-data/',
        'http://0144.0144.0144.0310/latest/meta-data/',
        'http://025177524776/latest/meta-data/',
        'http://0377.0377.0377.0377/',
        # 非首段的十六进制写法：整体看只是含字母的字符串，但仍是 IP。
        'http://127.0.0.0x1:6379/',
        'http://127.0.0.0X1:6379/',
        'http://127.0x1:6379/',
        'http://169.254.169.0xfe/latest/meta-data/',
        'http://169.0xfe.169.0xfe/latest/meta-data/',
        'http://100.100.100.0xc8/latest/meta-data/',
        'http://192.0.0.0xc0/latest/meta-data/',
        'http://0.0.0.0x0:6379/',
        'http://169.254.1.0x1:6379/',
        'http://127.1.2.0x3:6379/',
        # 6to4 把 IPv4 编进第 2–3 组，需解出后复判。
        'http://[2002:a9fe:a9fe::1]/latest/meta-data/',
        'http://[2002:7f00::1]:6379/',
        # Teredo 把 IPv4 取反后放进末 32 位。
        'http://[2001:0:4136:e378:8000:63bf:5601:5601]/latest/meta-data/',
        'http://[2001:0:4136:e378:8000:63bf:80ff:fffe]:6379/',
        # 0.0.0.0/8 在 Linux 上被路由到本机。
        'http://0.0.0.1:6379/',
        'http://0.0.1.1:6379/',
        'http://1:6379/',
        # urlsplit 把反斜杠算进 host，urllib3 却当路径分隔符。
        'http://127.0.0.1\\/',
        'http://169.254.169.254\\latest/meta-data/',
        'http://0.0.0.0\\/',
        # host 内嵌 NUL 会在解析时截断。
        'http://127.0.0.1%00:6379/',
        # 端口越界与非法方括号 IPv6 必须在写入连接前被拒绝。
        'http://cvat.internal:99999/',
        'http://cvat.internal:0/',
        'http://[1.2.3.4::]/',
    ],
)
def test_create_connection_rejects_unsafe_base_url_before_storing_secret(base_url):
    """验证危险或歧义地址在写入 Secret 之前即被拒绝。"""
    from backend.exceptions import CvatValidationError
    from backend.services.connections import create_connection

    plugin = F.FakePluginService(member_user_ids=(42,))
    with pytest.raises(CvatValidationError):
        create_connection(
            F.actor(42),
            project_id='00000000-0000-0000-0000-000000000042',
            command=F.connection_command(base_url=base_url),
            plugin_service=plugin,
        )
    assert plugin.secrets == {}


def test_create_connection_deletes_new_secret_when_database_write_fails(monkeypatch):
    """验证数据库写入失败时清理新写入的 Secret，不留孤儿凭据。"""
    from backend.exceptions import CvatConflict
    from backend.repositories import CvatDataRepository
    from backend.services.connections import create_connection
    from src.plugin_sdk.errors import PluginConflictError

    plugin = F.FakePluginService(member_user_ids=(43,))
    monkeypatch.setattr(
        CvatDataRepository,
        'create_connection',
        lambda *_args, **_kwargs: (_ for _ in ()).throw(PluginConflictError('duplicate')),
    )

    with pytest.raises(CvatConflict):
        create_connection(
            F.actor(43),
            project_id='00000000-0000-0000-0000-000000000043',
            command=F.connection_command(),
            plugin_service=plugin,
        )
    assert plugin.secrets == {}
    assert len(plugin.deleted_secrets) == 1


def test_rotate_token_commits_new_ref_then_deletes_old_secret():
    """验证令牌轮换先落新引用再删旧 Secret，且旧凭据不残留。"""
    from backend.repositories import CvatDataRepository
    from backend.services.connections import create_connection, rotate_connection_token

    plugin = F.FakePluginService(member_user_ids=(44,))
    project_id = '00000000-0000-0000-0000-000000000044'
    created = create_connection(
        F.actor(44),
        project_id=project_id,
        command=F.connection_command(),
        plugin_service=plugin,
    )
    old_keys = set(plugin.secrets)

    rotated = rotate_connection_token(
        F.actor(44),
        project_id=project_id,
        connection_id=created.id,
        token='rotated-secret-token',
        plugin_service=plugin,
    )

    row = CvatDataRepository().get_connection(rotated.id)
    assert row is not None
    assert row.token_secret_ref.endswith(next(iter(plugin.secrets))[1])
    assert list(plugin.secrets.values()) == ['rotated-secret-token']
    assert old_keys.isdisjoint(plugin.secrets)
    assert plugin.deleted_secrets


def test_list_connections_requires_project_membership():
    """验证非项目成员列举连接时被拒绝。"""
    from backend.exceptions import CvatForbidden
    from backend.services.connections import create_connection, list_connections

    plugin = F.FakePluginService(member_user_ids=(45,))
    project_id = '00000000-0000-0000-0000-000000000045'
    create_connection(
        F.actor(45),
        project_id=project_id,
        command=F.connection_command(),
        plugin_service=plugin,
    )

    with pytest.raises(CvatForbidden):
        list_connections(F.actor(46), project_id=project_id, plugin_service=plugin)


def test_get_connection_filters_by_project_id():
    """验证按项目过滤读取连接，跨项目标识返回未找到。"""
    from backend.exceptions import CvatNotFound
    from backend.services.connections import create_connection, get_connection

    plugin = F.FakePluginService(member_user_ids=(47,))
    project_id = '00000000-0000-0000-0000-000000000047'
    created = create_connection(
        F.actor(47),
        project_id=project_id,
        command=F.connection_command(),
        plugin_service=plugin,
    )

    with pytest.raises(CvatNotFound):
        get_connection(
            F.actor(47),
            project_id='00000000-0000-0000-0000-000000000999',
            connection_id=created.id,
            plugin_service=plugin,
        )





@pytest.mark.parametrize(
    'base_url',
    (
        'http://cvat.internal:8080/',
        'http://cvat.example.io/',
        'http://192.168.1.50:8080/',
        'http://10.0.0.5/',
        'http://8.8.8.8/',
        # 单标签主机是 Docker Compose / k8s service 的常见写法。
        'http://cvat:8080/',
        'http://cvat-server:8080/',
        # 纯字母域名不能被误判成十六进制 IP。
        'http://cafe.de/',
        'http://abc.de/',
        'http://dead.beef.example/',
        'http://cvat.default.svc.cluster.local/',
    ),
)
def test_base_url_accepts_unambiguous_hosts(base_url):
    """校验器不得误拦合法的内网、容器或公网 CVAT 地址。

    内网 CVAT 是本插件的既定用法，因此 ``192.168/10.x`` 与单标签服务名
    必须放行；被拒绝的只有歧义写法与危险地址段。
    """
    from backend.services.connection_url import normalize_base_url

    assert normalize_base_url(base_url) == base_url.rstrip('/')


@pytest.mark.parametrize(
    'base_url',
    (
        # getaddrinfo 会把这些写法回退到 inet_aton（八进制/缩写/超界取模），
        # 精确对齐口径不可靠，因此一律拒绝。
        'http://0177.0.0.1:8080/',
        'http://0177.000.000.001:8080/',
        'http://017700000001:8080/',
        'http://0177.0.1:8080/',
    ),
)
def test_base_url_rejects_ambiguous_ip_notation(base_url):
    """非规范 IP 写法必须拒绝，避免校验与客户端解析口径不一致。"""
    from backend.exceptions import CvatValidationError
    from backend.services.connection_url import normalize_base_url

    with pytest.raises(CvatValidationError):
        normalize_base_url(base_url)
