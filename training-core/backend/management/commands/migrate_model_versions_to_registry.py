"""按声明式插件数据契约把旧 ModelVersion 记录迁移到新模型注册表体系。"""

from __future__ import annotations

import argparse

from django.core.management.base import BaseCommand, CommandError

from ...repositories.model_version_migration import ModelVersionMigrationRepository


class Command(BaseCommand):
    """把旧 ModelVersion 迁移到新 Model Registry 的管理命令。"""

    help = "迁移旧 ModelVersion 到新 Model Registry 体系"
    plugin: object

    def add_arguments(self, parser: argparse.ArgumentParser) -> None:
        """声明命令参数：项目过滤与预览模式。"""
        parser.add_argument("--project-id", type=str, default="", help="只迁移指定项目（UUID），默认全部")
        parser.add_argument("--dry-run", action="store_true", help="预览不写入")

    def handle(self, *args: object, **options: object) -> None:
        """执行迁移并汇总结果；存在失败项时以非零退出码结束。

        Raises:
            RuntimeError: 命令未绑定插件实例或缺少声明式数据上下文。
            CommandError: 迁移过程中出现错误条目。
        """
        del args
        plugin = self.plugin
        if plugin is None:
            raise RuntimeError("training-core 插件命令缺少声明式数据上下文")
        try:
            data = plugin.ctx.data
        except AttributeError as exc:
            raise RuntimeError("training-core 插件命令缺少声明式数据上下文") from exc
        repository = ModelVersionMigrationRepository(data)
        rows = repository.list_legacy(project_id=str(options.get("project_id") or ""))
        dry_run = bool(options.get("dry_run"))
        self.stdout.write(f"找到 {len(rows)} 个旧 ModelVersion")
        migrated = skipped = errors = 0
        for row in rows:
            if repository.is_migrated(row.id):
                skipped += 1
                continue
            if dry_run:
                self.stdout.write(f"  [DRY-RUN] 将迁移: {row.version_name} (project={row.project_id})")
                migrated += 1
                continue
            try:
                result = repository.migrate(row)
                migrated += result == "migrated"
                skipped += result == "skipped"
            except Exception as exc:
                errors += 1
                self.stderr.write(self.style.WARNING(f"  迁移失败 {row.id}: {type(exc).__name__}"))
        self.stdout.write(self.style.SUCCESS(
            f"迁移完成: {migrated} 已迁移, {skipped} 已跳过, {errors} 错误",
        ))
        if errors:
            raise CommandError(f"旧 ModelVersion 迁移存在 {errors} 个错误")
