from dataclasses import replace

import pytest

import training_cvat_test_factories as F
from import_fakes import FakeImportPlugin
from test_import_runs import _command, _connection

pytestmark = pytest.mark.security


def prepared():
    from backend.repositories import CvatDataRepository
    from backend.services.import_runs import create_import_run

    plugin = FakeImportPlugin(member_user_ids=(81,))
    project_id = '00000000-0000-0000-0000-000000000081'
    connection = _connection(plugin, 81, project_id)
    run = create_import_run(F.actor(81), _command(project_id, connection.id), plugin_service=plugin)
    return plugin, CvatDataRepository().get_import_run(run.id)


def test_import_delegation_is_bound_to_saved_user_project_api_and_run():
    from backend.services.import_continuation import call_import_core

    plugin, row = prepared()
    result = call_import_core(plugin, row, 'training.project.get', row.project_id)
    assert result['id'] == row.project_id
    request, = plugin.invocation_delegations.values()
    assert request['final_user_id'] == row.created_by_user_id
    assert request['project_ids'] == (row.project_id,)
    assert request['api_name'] == 'training.project.get'
    assert request['purpose'] == f'cvat-import:{row.id}:training.project.get'


@pytest.mark.parametrize('changes', [{'created_by_user_id': 82},
    {'project_id': '00000000-0000-0000-0000-000000000082'}])
def test_import_descriptor_cannot_impersonate_a_different_saved_user_or_project(changes):
    from backend.exceptions import CvatForbidden
    from backend.services.import_continuation import call_import_core

    plugin, row = prepared()
    with pytest.raises(CvatForbidden):
        call_import_core(plugin, replace(row, **changes), 'training.project.get', row.project_id)
    assert plugin.invocation_delegations == {}


@pytest.mark.parametrize('api,args', [('training.project.get', ('other-project',)),
    ('training.job.submit', ({},)), ('training.dataset.external_tree_import.start', ({'project_id': 'other'},)),
    ('training.dataset.consumption.register', ({'dataset_version_id': 'other'},)),
    ('training.dataset.external_tree_import.abort', ({'lease_id': 'other'},))])
def test_import_cannot_delegate_an_unrelated_resource_or_api(api, args):
    from backend.exceptions import CvatForbidden
    from backend.services.import_continuation import call_import_core

    plugin, row = prepared()
    with pytest.raises(CvatForbidden):
        call_import_core(plugin, row, api, *args)
    assert plugin.invocation_delegations == {}


def test_import_changed_after_issuance_is_not_invoked(monkeypatch):
    from backend.exceptions import CvatForbidden
    from backend.repositories import CvatDataRepository
    from backend.services.import_continuation import call_import_core

    plugin, row = prepared()
    issue = plugin.host_issue_invocation_delegation

    def changed(**request):
        result = issue(**request)
        CvatDataRepository().update_import_run(row, {'status': 'cancelled'})
        return result

    monkeypatch.setattr(plugin, 'host_issue_invocation_delegation', changed)
    before = len(plugin.api_calls)
    with pytest.raises(CvatForbidden):
        call_import_core(plugin, row, 'training.project.get', row.project_id)
    assert len(plugin.api_calls) == before
