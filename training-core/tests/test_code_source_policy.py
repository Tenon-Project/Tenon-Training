import pytest


@pytest.mark.parametrize('managed,url,expected', [
    (True, 'ssh://git@localhost:443/team/repo.git', 'managed_local_code_sources'),
    (True, 'ssh://git@127.0.0.1:443/team/repo.git', 'managed_local_code_sources'),
    (False, 'ssh://git@localhost:443/team/repo.git', 'code_sources'),
    (True, 'ssh://git@localhost:22/team/repo.git', 'code_sources'),
    (True, 'https://localhost:443/team/repo.git', 'code_sources'),
    (True, 'ssh://git@other.localhost:443/team/repo.git', 'code_sources'),
    (True, 'ssh://git@10.0.0.1:443/team/repo.git', 'code_sources'),
    (True, 'ssh://git@git.example.test:443/team/repo.git', 'code_sources'),
])
def test_only_registered_managed_loopback_ssh_443_uses_the_explicit_private_egress(managed, url, expected):
    from backend.services.code_source_policy import source_archive_egress

    assert source_archive_egress(url, managed=managed) == expected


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


def test_manifest_private_egress_is_exact_and_the_public_policy_stays_private_denied():
    from training_core_manifest_utils import raw_manifest

    policies = {item['name']: item for item in raw_manifest()['network']['egress']}
    policy = policies['managed_local_code_sources']
    assert policy['hosts'] == ['localhost', '127.0.0.1']
    assert policy['schemes'] == ['ssh'] and policy['ports'] == [443]
    assert policy['allow_private_network'] is True
    assert policies['code_sources']['allow_private_network'] is False
