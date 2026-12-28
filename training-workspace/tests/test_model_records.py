from __future__ import annotations


def test_model_record_projects_editable_django_meta_fields_without_forms_import():
    """验证模型记录投影可编辑 Django 元字段且不导入表单"""
    from backend.services._records import model_record

    class Field:
        def __init__(self, name, *, editable=True, value_reader=None):
            self.name = name
            self.editable = editable
            self._value_reader = value_reader

        def value_from_object(self, instance):
            if self._value_reader is None:
                raise AssertionError(f"{self.name} missing value_reader")
            return self._value_reader(instance)

    class Meta:
        concrete_fields = (
            Field("id", editable=False),
            Field("name", value_reader=lambda instance: instance.name),
            Field("workspace", value_reader=lambda instance: instance.workspace_id),
        )
        private_fields = ()
        many_to_many = ()

    class Record:
        _meta = Meta()
        id = "hidden-primary-key"
        name = "workspace-a"
        workspace_id = "workspace-1"

    assert model_record(Record()) == {
        "name": "workspace-a",
        "workspace": "workspace-1",
    }
