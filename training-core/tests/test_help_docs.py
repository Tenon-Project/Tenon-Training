"""training-core 插件文档目录与页面锚点契约。"""

from __future__ import annotations

from pathlib import Path

from src.apps.core.help.docs_directory import DocsDirectoryConfig, load_docs_directory

from training_core_manifest_utils import raw_manifest


PLUGIN_ROOT = Path(__file__).resolve().parents[1]


def test_training_help_directory_registers_docsify_navigation() -> None:
    """训练插件只声明一个 Markdown 目录，并提供中英文侧边导航。"""

    help_definition = raw_manifest()["docs"]
    assert help_definition["directory"] == "docs/help"
    docs_root = PLUGIN_ROOT / help_definition["directory"]
    groups, documents = load_docs_directory(DocsDirectoryConfig(
        owner_kind="plugin",
        owner_id="training-core",
        group_id="training-platform",
        root_dir=docs_root,
        group_titles=help_definition["group"]["title"],
        required_permissions=tuple(help_definition["required_permissions"]),
    ))

    assert {group.language for group in groups} == {"zh-CN", "en-US"}
    assert {document.document_id for document in documents} == {
        "training-overview",
        "training-submit-job",
        "training-experiment-analysis",
        "training-job-detail",
        "dataset-sftp-upload",
    }
    assert all(path.suffix == ".md" for path in docs_root.rglob("*" ) if path.is_file())


def test_training_help_actions_reference_plugin_owned_page_anchors() -> None:
    """文档动作只能引用 training-core 自己页面声明的稳定锚点。"""

    help_definition = raw_manifest()["docs"]
    _, documents = load_docs_directory(DocsDirectoryConfig(
        owner_kind="plugin",
        owner_id="training-core",
        group_id="training-platform",
        root_dir=PLUGIN_ROOT / help_definition["directory"],
        group_titles=help_definition["group"]["title"],
        required_permissions=tuple(help_definition["required_permissions"]),
    ))
    frontend_source = "\n".join(
        path.read_text(encoding="utf-8")
        for path in (PLUGIN_ROOT / "frontend").rglob("*.vue")
    )
    targets = {
        action.target
        for document in documents
        for action in document.actions
        if action.target
    }

    assert targets
    for target in targets:
        assert f'data-help-id="{target}"' in frontend_source
