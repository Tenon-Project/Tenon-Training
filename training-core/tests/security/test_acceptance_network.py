import json
from pathlib import Path

import pytest

from e2e.acceptance_network import EXAMPLE_CONFIG, load_network, network_for
from e2e.disposable_stack import environment_for, ingress_configuration, nginx_options, read_state
from .test_disposable_acceptance import state_file


def test_remote_control_uses_configured_ssh_host_and_quotes_arguments(monkeypatch):
    from types import SimpleNamespace
    from e2e import disposable_stack
    import shlex

    calls = []
    def execute(command, **kwargs):
        calls.append(command)
        return SimpleNamespace(stdout='owned-container\n')
    monkeypatch.setattr(disposable_stack.subprocess, 'run', execute)
    assert disposable_stack.docker('inspect', '--format', '{{.Name}}', 'owned-container',
        environment={'DOCKER_HOST': 'ssh://tester@node.example.test'}) == 'owned-container'
    assert calls[0][0] == 'ssh'
    assert calls[0][-2] == 'tester@node.example.test'
    assert shlex.split(calls[0][-1]) == ['docker', 'inspect', '--format', '{{.Name}}', 'owned-container']
    with pytest.raises(ValueError):
        disposable_stack.docker('inspect', environment={'DOCKER_HOST': 'ssh://-oProxyCommand@node.example.test'})
    assert len(calls) == 1


def test_custom_network_controls_every_connection_and_port_mapping(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).parents[1] / 'e2e'))
    from e2e.disposable_worker import container_environment

    path = state_file(tmp_path)
    configured = json.loads(EXAMPLE_CONFIG.read_text())
    configured['bind_host'] = '127.0.0.2'
    configured['container_host'] = 'acceptance.internal'
    for key in tuple(configured):
        if key.endswith('_port'):
            configured[key] += 1000
    config_file = tmp_path / 'custom-network.json'
    config_file.write_text(json.dumps(configured))
    monkeypatch.setenv('TRAINING_E2E_NETWORK_CONFIG', str(config_file))
    network = network_for(path)
    state = read_state(path)
    host = environment_for(path, state)
    container = container_environment(path, state)
    assert host['DATABASE_URL'].endswith(f'@{network.bind_host}:{network.database_port}/training_acceptance')
    assert host['REDIS_URL'] == network.redis_url
    assert host['S3_ENDPOINT'] == host['RUSTFS_ENDPOINT'] == network.storage_endpoint
    assert host['TDENGINE_URL'] == network.telemetry_url
    assert container['DATABASE_URL'].endswith(f'@{network.container_host}:{network.database_port}/training_acceptance')
    assert container['S3_ENDPOINT'] == container['RUSTFS_ENDPOINT'] == f'{network.container_host}:{network.storage_port}'
    config = ingress_configuration(state, network=network)
    assert f'http://{network.container_host}:{network.panel_port}' in config
    options = nginx_options(path.parent, state)
    assert f'{state["address"]}:{network.node_tls_port}:8443' in options
    assert f'{network.bind_host}:{network.storage_tls_port}:8445' in options


@pytest.mark.parametrize('invalid', ['unknown', 'duplicate-port', 'boolean-port', 'public-bind', 'url-host', 'public-proxy'])
def test_network_config_rejects_unsafe_or_ambiguous_values(tmp_path, invalid):
    value = json.loads(EXAMPLE_CONFIG.read_text())
    if invalid == 'unknown':
        value['password'] = 'unexpected'
    elif invalid == 'duplicate-port':
        value['panel_port'] = value['redis_port']
    elif invalid == 'boolean-port':
        value['panel_port'] = True
    elif invalid == 'public-bind':
        value['bind_host'] = '0.0.0.0'
    elif invalid == 'url-host':
        value['container_host'] = 'https://user:pass@example.test'
    else:
        value['trusted_proxy_cidrs'] = ['0.0.0.0/0']
    path = tmp_path / 'network.json'
    path.write_text(json.dumps(value))
    with pytest.raises(ValueError):
        load_network(path)
