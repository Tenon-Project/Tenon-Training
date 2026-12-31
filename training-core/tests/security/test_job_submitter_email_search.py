"""Explicit scoped email matching retains the existing authorized search behavior."""

import uuid

import pytest
from django.test import Client
from src.apps.audit.models import Audit
import training_core_test_factories as F
from training_core_test_security import bootstrap_plain_user, bootstrap_super_admin, get_with_token, grant_permissions, post_json

pytestmark = [pytest.mark.security, pytest.mark.django_db(transaction=True)]


def test_job_submitter_email_search_is_scoped_and_never_returns_email(monkeypatch):
    import backend
    from src.apps.core.plugin_services.contracts import SystemOperationGrant
    from src.apps.core.plugin_services.dispatcher import SystemServiceDispatcher
    from src.apps.core.plugin_services.registry import SystemServiceRegistry
    from src.apps.plugin.core.invocation import trusted_plugin_invocation_identity
    from src.apps.plugin.core.sdk_adapter import PluginCapabilityGateway
    from src.apps.user_manager.models import User
    from src.apps.user_manager.plugin_services import USERS_PLUGIN_SERVICE
    from src.plugin_sdk.system.users import UserSummariesRequest

    plugin = F.bind_declared_worker_plugin(monkeypatch)
    dispatch = SystemServiceDispatcher(SystemServiceRegistry((USERS_PLUGIN_SERVICE,)), audit_sink=PluginCapabilityGateway._audit_system_service_call)
    grant = (SystemOperationGrant("users", "summaries.read", "task submitter contact"),)

    def host_summaries(ids, *, presentation_only=False):
        result = dispatch.dispatch(
            trusted_plugin_invocation_identity("training-core"), grant, "users", "summaries.read",
            UserSummariesRequest(tuple(ids), presentation_only=presentation_only),
        )
        return {row.user_id: {"id": row.user_id, "username": row.username,
                              "real_name": row.real_name, "avatar": row.avatar, "email": row.email} for row in result.users}

    monkeypatch.setattr(plugin, "host_get_user_summaries", host_summaries)
    owner, _ = bootstrap_super_admin("contact-search-owner")
    viewer, token = bootstrap_plain_user("contact-search-viewer")
    User.objects.filter(pk=owner.pk).update(email="hidden-owner@example.invalid")
    User.objects.filter(pk=viewer.pk).update(email="viewer@example.invalid")
    grant_permissions(viewer, ("plugin.training-core.job.read",))
    visible = F.make_project(owner_user_id=owner.id, pool_total="0")
    foreign = F.make_project(owner_user_id=owner.id, pool_total="0")
    F.add_member(visible.id, viewer.id, role="viewer")
    exp = F.make_experiment(project_id=visible.id, created_by_id=owner.id)
    hidden_exp = F.make_experiment(project_id=foreign.id, created_by_id=owner.id)
    TrainingJob = F.get_model("TrainingJob")

    def job(project, experiment, uid):
        env = F.make_env_preset_version(project_id=project.id, created_by_id=owner.id)
        return TrainingJob.objects.create(id=uuid.uuid4(), project_id=project.id,
                                          experiment_id=experiment.id, env_preset_version_id=env.id,
                                          submitted_by_user_id=uid, entrypoint="train.py", idempotency_key=uuid.uuid4().hex)

    own_job = job(visible, exp, viewer.id)
    other_job = job(visible, exp, owner.id)
    foreign_job = job(foreign, hidden_exp, viewer.id)
    client = Client()
    url = f"/api/plugins/training-core/experiments/{exp.id}/jobs/submitter-email-search"
    ordinary = get_with_token(client, f"/api/plugins/training-core/jobs?experiment_id={exp.id}", token=token)
    assert ordinary.status_code == 200
    assert "viewer@example.invalid" not in ordinary.content.decode()
    records = Audit.objects.filter(action_id="plugin.system_service.invoke")
    before = records.count()
    response = post_json(client, url, {"project_id": str(visible.id), "query": "VIEWER@", "page": 1}, token=token)
    assert response.status_code == 200, response.content
    assert response.json()["data"]["matched_job_ids"] == [str(own_job.id)]
    assert "viewer@example.invalid" not in response.content.decode()
    assert records.count() > before
    denied = post_json(client, url, {"project_id": str(visible.id), "query": "hidden-owner", "page": 1}, token=token)
    assert denied.status_code == 200
    assert denied.json()["data"]["matched_job_ids"] == []
    foreign_response = post_json(client, f"/api/plugins/training-core/experiments/{hidden_exp.id}/jobs/submitter-email-search",
                                 {"project_id": str(foreign.id), "query": "viewer", "page": 1}, token=token)
    assert foreign_response.status_code == 200
    assert foreign_response.json()["data"]["matched_job_ids"] == []
    mismatch = post_json(client, url, {"project_id": str(foreign.id), "query": "viewer", "page": 1}, token=token)
    assert mismatch.status_code == 200
    assert mismatch.json()["data"]["matched_job_ids"] == []
    invalid = post_json(client, url, {"project_id": str(visible.id), "query": "", "page": 1}, token=token)
    assert invalid.status_code == 400
