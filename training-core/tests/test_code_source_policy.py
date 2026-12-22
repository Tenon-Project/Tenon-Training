import pytest


@pytest.mark.parametrize('managed,url,expected', [
    (True, 'ssh://git@localhost:443/team/repo.git', 'managed_local_code_sources'),
    (True, 'ssh://git@127.0.0.1:443/team/repo.git', 'managed_local_code_sources'),
    # 托管仓库的 SSH 入口端口与主机由管理员配置，档位选择不再按端口挑。
    (True, 'ssh://git@192.168.1.112:2022/team/repo.git', 'managed_local_code_sources'),
    (True, 'ssh://git@10.0.0.1:2222/team/repo.git', 'managed_local_code_sources'),
    (True, 'ssh://git@git.example.test:2222/team/repo.git', 'managed_local_code_sources'),
    (False, 'ssh://git@localhost:443/team/repo.git', 'code_sources'),
    (True, 'ssh://git@localhost:22/team/repo.git', 'managed_local_code_sources'),
    # 托管仓库的 HTTPS 入口走通用档位。
    (True, 'https://localhost:443/team/repo.git', 'code_sources'),
    (True, 'https://192.168.1.112:18443/team/repo.git', 'code_sources'),
    (True, 'ssh://git@other.localhost:443/team/repo.git', 'managed_local_code_sources'),
    (True, 'ssh://git@10.0.0.1:443/team/repo.git', 'managed_local_code_sources'),
    (True, 'ssh://git@git.example.test:443/team/repo.git', 'managed_local_code_sources'),
])
def test_managed_ssh_repositories_use_the_managed_egress(managed, url, expected):
    from backend.services.code_source_policy import source_archive_egress

    assert source_archive_egress(url, managed=managed) == expected


def test_invalid_policy_input_is_rejected():
    from backend.services.code_source_policy import source_archive_egress
    from pytest import raises

    with raises(ValueError):
        source_archive_egress(123, managed=True)
    with raises(ValueError):
        source_archive_egress('ssh://git@localhost:2222/team/repo.git', managed='yes')


def test_ordinary_binding_keeps_loopback_ssh_rejected_and_managed_syntax_does_not_grant_network_access():
    from backend.git_urls import validate_git_url
    from backend.exceptions import ValidationError

    value = 'ssh://git@localhost:443/team/repo.git'
    with pytest.raises(ValidationError):
        validate_git_url(value)
    assert validate_git_url(value, allow_loopback_ssh=True) == value
    for value in ('ssh://git@localhost:bad/repo.git', 'ssh://git@localhost:0/repo.git', 'ssh://git@localhost:65536/repo.git'):
        with pytest.raises(ValidationError):
            validate_git_url(value, allow_loopback_ssh=True)


def test_manifest_egress_profiles_have_no_port_or_host_whitelist():
    """出口档位只按协议区分托管/普通取码；主机与端口由管理员配置。"""
    from training_core_manifest_utils import raw_manifest

    policies = {item['name']: item for item in raw_manifest()['network']['egress']}
    policy = policies['managed_local_code_sources']
    assert policy['hosts'] == ['*']
    assert policy['schemes'] == ['ssh']
    assert not policy.get('ports')
    assert policy['allow_private_network'] is True
    assert policies['code_sources']['schemes'] == ['https', 'ssh']
    assert not policies['code_sources'].get('ports')
    assert policies['code_sources']['allow_private_network'] is True
