"""Tenon Training SDK CLI。"""

from __future__ import annotations

import argparse
import json
from typing import Sequence

from .client import TrackingClient
from .frameworks import TensorBoardScalarImporter


def _json_value(text: str) -> object:
    """解析 CLI 值，失败时保留字符串。"""
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return text


def _json_object(text: str, field_name: str) -> dict[str, object]:
    """解析 CLI JSON 对象。"""
    if not text:
        return {}
    value = json.loads(text)
    if not isinstance(value, dict):
        raise ValueError(f'{field_name} 必须是 JSON 对象')
    return dict(value)


def _print_json(payload: object) -> None:
    """输出稳定 JSON。"""
    print(json.dumps(payload, ensure_ascii=False, sort_keys=True))


def build_parser() -> argparse.ArgumentParser:
    """构建 CLI parser。"""
    parser = argparse.ArgumentParser(prog='sm-training', description='Tenon training tracking CLI')
    sub = parser.add_subparsers(dest='command', required=True)

    start = sub.add_parser('start-run')
    start.add_argument('--project-id', required=False, default='')
    start.add_argument('--experiment-id', required=False, default='')
    start.add_argument('--name', default='')
    start.add_argument('--framework', default='')
    start.add_argument('--offline-resume-key', default='')
    start.add_argument('--no-save-context', action='store_true')

    metric = sub.add_parser('log-metric')
    metric.add_argument('name')
    metric.add_argument('value')
    metric.add_argument('--step', type=int, default=0)
    metric.add_argument('--flush', action='store_true')

    param = sub.add_parser('log-param')
    param.add_argument('key')
    param.add_argument('value')
    param.add_argument('--flush', action='store_true')

    tag = sub.add_parser('set-tag')
    tag.add_argument('key')
    tag.add_argument('value')
    tag.add_argument('--flush', action='store_true')

    artifact = sub.add_parser('log-artifact')
    artifact.add_argument('path_or_id')
    artifact.add_argument('--kind', default='artifact')
    artifact.add_argument('--logical-path', default='')
    artifact.add_argument('--artifact-path', default='')
    artifact.add_argument('--content-type', default='')
    artifact.add_argument('--metadata-json', default='')
    artifact.add_argument('--flush', action='store_true')

    model = sub.add_parser('log-model')
    model.add_argument('path_or_id')
    model.add_argument('--logical-path', default='')

    table = sub.add_parser('log-table')
    table.add_argument('path_or_id')
    table.add_argument('--logical-path', default='')

    image = sub.add_parser('log-image')
    image.add_argument('path_or_id')
    image.add_argument('--logical-path', default='')

    dataset = sub.add_parser('log-input-dataset')
    dataset.add_argument('dataset_version_id')
    dataset.add_argument('--role', default='train')
    dataset.add_argument('--schema-hash', default='')
    dataset.add_argument('--slice-ref', default='')
    dataset.add_argument('--flush', action='store_true')

    tensorboard = sub.add_parser('import-tensorboard')
    tensorboard.add_argument('log_path')
    tensorboard.add_argument('--rank', type=int, default=0)
    tensorboard.add_argument('--batch-id', default='')
    tensorboard.add_argument('--flush', action='store_true')

    sub.add_parser('flush')
    sub.add_parser('flush-offline')
    sub.add_parser('clear-context')

    end = sub.add_parser('end-run')
    end.add_argument('--status', default='finished')
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """执行 CLI。"""
    parser = build_parser()
    args = parser.parse_args(argv)
    client = TrackingClient()
    if args.command == 'start-run':
        payload = client.start_run(
            project_id=args.project_id or None,
            experiment_id=args.experiment_id or None,
            name=args.name,
            framework=args.framework,
            offline_resume_key=args.offline_resume_key or None,
            save_context=not args.no_save_context,
        )
        _print_json(payload)
        return 0
    if args.command == 'log-metric':
        client.log_metric(args.name, _json_value(args.value), step=args.step)
        if args.flush:
            _print_json(client.flush())
        return 0
    if args.command == 'log-param':
        client.log_param(args.key, _json_value(args.value))
        if args.flush:
            _print_json(client.flush())
        return 0
    if args.command == 'set-tag':
        client.set_tag(args.key, _json_value(args.value))
        if args.flush:
            _print_json(client.flush())
        return 0
    if args.command == 'log-artifact':
        payload = client.log_artifact(
            args.path_or_id,
            kind=args.kind,
            logical_path=args.logical_path,
            artifact_path=args.artifact_path,
            content_type=args.content_type,
            metadata=_json_object(args.metadata_json, 'metadata-json'),
        )
        if payload is not None:
            _print_json(payload)
        elif args.flush:
            _print_json(client.flush())
        return 0
    if args.command == 'log-model':
        payload = client.log_model(args.path_or_id, logical_path=args.logical_path)
        if payload is not None:
            _print_json(payload)
        return 0
    if args.command == 'log-table':
        payload = client.log_table(args.path_or_id, logical_path=args.logical_path)
        if payload is not None:
            _print_json(payload)
        return 0
    if args.command == 'log-image':
        payload = client.log_image(args.path_or_id, logical_path=args.logical_path)
        if payload is not None:
            _print_json(payload)
        return 0
    if args.command == 'log-input-dataset':
        client.log_input_dataset(
            args.dataset_version_id,
            role=args.role,
            schema_hash=args.schema_hash,
            slice_ref=args.slice_ref,
        )
        if args.flush:
            _print_json(client.flush())
        return 0
    if args.command == 'import-tensorboard':
        importer = TensorBoardScalarImporter(client, rank=args.rank)
        imported = importer.import_scalars(args.log_path, flush=args.flush, batch_id=args.batch_id)
        _print_json({'imported': imported})
        return 0
    if args.command == 'flush':
        _print_json(client.flush())
        return 0
    if args.command == 'flush-offline':
        _print_json({'replayed': client.flush_offline()})
        return 0
    if args.command == 'clear-context':
        _print_json({'cleared': client.clear_context()})
        return 0
    if args.command == 'end-run':
        _print_json(client.end_run(status=args.status))
        return 0
    parser.error(f'unknown command: {args.command}')
    return 2


if __name__ == '__main__':
    raise SystemExit(main())
