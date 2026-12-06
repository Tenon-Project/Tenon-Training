from __future__ import annotations

import pytest

import training_core_test_factories as F


def test_project_access_api_is_declared_by_plugin_hooks():
    from training_core_manifest_utils import effective_manifest

    api_names = {
        item["name"] for item in effective_manifest().get("plugin_apis") or []
    }
    assert "training.project.access" in api_names


@pytest.mark.django_db
def test_project_access_api_returns_only_normalized_role_summary():
    project = F.make_project(owner_user_id=701)
    ProjectMember = F.get_model("ProjectMember")
    ProjectMember.objects.create(project_id=project.id, user_id=702, role="admin")
    ProjectMember.objects.create(project_id=project.id, user_id=703, role="developer")

    from backend.services.job_query import api_project_access

    assert api_project_access(F.actor(701), str(project.id)) == {
        "project_id": str(project.id),
        "role": "owner",
    }
    assert api_project_access(F.actor(702), str(project.id)) == {
        "project_id": str(project.id),
        "role": "admin",
    }
    assert api_project_access(F.actor(703), str(project.id)) == {
        "project_id": str(project.id),
        "role": "member",
    }


@pytest.mark.django_db
def test_project_access_api_rejects_non_member_without_leaking_project():
    project = F.make_project(owner_user_id=711)

    from backend.exceptions import IDORError
    from backend.services.job_query import api_project_access

    with pytest.raises(IDORError):
        api_project_access(F.actor(799), str(project.id))
