"""主流训练框架低侵入适配器。"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import pickle
import re
import time
from pathlib import Path
from typing import Mapping

from .client import TrackingClient, TrackingError, get_default_client


_YOLO_METRIC_RE = re.compile(
    r'(?P<name>box_loss|cls_loss|dfl_loss|obj_loss|mAP50|mAP50-95|precision|recall)'
    r'\s*[:=]\s*(?P<value>-?\d+(?:\.\d+)?)'
)


def parse_yolo_line(line: str) -> dict[str, float]:
    """从 YOLO 日志行解析常见指标。"""
    metrics: dict[str, float] = {}
    for match in _YOLO_METRIC_RE.finditer(str(line or '')):
        metrics[match.group('name')] = float(match.group('value'))
    return metrics


def log_pytorch_scalars(metrics: Mapping[str, int | float], *, step: int, client: TrackingClient | None = None) -> None:
    """记录 PyTorch 原生训练循环中的 scalar 指标。"""
    target = client or get_default_client()
    target.log_metrics({str(key): value for key, value in metrics.items()}, step=step, source='framework')


@dataclass(frozen=True)
class TensorBoardScalarSample:
    """TensorBoard scalar 样本。"""

    name: str
    value: float
    step: int
    wall_time: float
    rank: int
    idempotency_key: str


class TensorBoardScalarImporter:
    """TensorBoard event scalar 导入器。"""

    def __init__(
        self,
        client: TrackingClient | None = None,
        *,
        rank: int = 0,
        source_id: str = '',
        max_samples_per_tag: int = 0,
    ) -> None:
        """初始化 TensorBoard scalar 导入器。"""
        self.client = client or get_default_client()
        self.rank = int(rank)
        self.source_id = str(source_id or '')
        self.max_samples_per_tag = int(max_samples_per_tag)

    def read_scalars(self, log_path: str | Path) -> list[TensorBoardScalarSample]:
        """读取 TensorBoard event 文件或目录中的 scalar。"""
        event_accumulator, tensor_util = self._load_tensorboard_modules()
        path = Path(log_path)
        if not path.exists():
            raise TrackingError(f'TensorBoard log path 不存在: {path}')
        size_guidance = {
            event_accumulator.SCALARS: self.max_samples_per_tag,
            event_accumulator.TENSORS: self.max_samples_per_tag,
        }
        accumulator = event_accumulator.EventAccumulator(str(path), size_guidance=size_guidance)
        accumulator.Reload()
        tags = dict(accumulator.Tags())
        samples: list[TensorBoardScalarSample] = []
        for tag in [str(item) for item in tags.get(event_accumulator.SCALARS, [])]:
            for event in accumulator.Scalars(tag):
                value = event.value
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    samples.append(self._sample_from_event(path, tag, float(value), event))
        for tag in [str(item) for item in tags.get(event_accumulator.TENSORS, [])]:
            for event in accumulator.Tensors(tag):
                tensor_value = self._tensor_scalar_value(tensor_util, event)
                if tensor_value is not None:
                    samples.append(self._sample_from_event(path, tag, tensor_value, event))
        return samples

    def import_scalars(self, log_path: str | Path, *, flush: bool = False, batch_id: str = '') -> int:
        """读取 TensorBoard scalar 并写入 TrackingClient。"""
        samples = self.read_scalars(log_path)
        for sample in samples:
            self.client.log_metric(
                sample.name,
                sample.value,
                step=sample.step,
                rank=sample.rank,
                source='tensorboard',
                idempotency_key=sample.idempotency_key,
            )
        if flush and samples:
            self.client.flush(batch_id=batch_id or f'tensorboard-{self._path_key(Path(log_path))}')
        return len(samples)

    def _sample_from_event(
        self,
        path: Path,
        tag: str,
        value: float,
        event: object,
    ) -> TensorBoardScalarSample:
        """从 TensorBoard event 对象构造样本。"""
        step = int(event.step or 0)
        wall_time = float(event.wall_time or 0.0)
        event_source = self.source_id or self._path_key(path)
        return TensorBoardScalarSample(
            name=str(tag),
            value=float(value),
            step=step,
            wall_time=wall_time,
            rank=self.rank,
            idempotency_key=f'tensorboard:{event_source}:{tag}:{step}:{self.rank}',
        )

    def _tensor_scalar_value(self, tensor_util: object, event: object) -> float | None:
        """从 tensor event 中提取 0 维 scalar；非 scalar 返回 None。"""
        tensor_proto = event.tensor_proto
        if tensor_proto is None:
            return None
        try:
            array_value = tensor_util.make_ndarray(tensor_proto)
            scalar = array_value.item()
        except (AttributeError, ValueError, TypeError):
            return None
        if isinstance(scalar, (int, float)) and not isinstance(scalar, bool):
            return float(scalar)
        return None

    def _path_key(self, path: Path) -> str:
        """生成稳定且不泄露完整路径的 event 来源键。"""
        resolved = str(path.resolve())
        return hashlib.sha256(resolved.encode('utf-8')).hexdigest()[:16]

    def _load_tensorboard_modules(self) -> tuple[object, object]:
        """按需导入 TensorBoard event_accumulator 与 tensor_util。"""
        try:
            from tensorboard.backend.event_processing import event_accumulator
            from tensorboard.util import tensor_util
        except ImportError as exc:
            raise TrackingError('未安装 tensorboard，无法导入 TensorBoard event；请安装 tenon-training[tensorboard]') from exc
        return event_accumulator, tensor_util


def log_tensorboard_scalars(
    log_path: str | Path,
    *,
    client: TrackingClient | None = None,
    rank: int = 0,
    flush: bool = False,
    batch_id: str = '',
) -> int:
    """读取 TensorBoard event scalar 并写入当前 TrackingRun。"""
    importer = TensorBoardScalarImporter(client, rank=rank)
    return importer.import_scalars(log_path, flush=flush, batch_id=batch_id)


def _framework_attribute(target: object, name: str, default: object = None) -> object:
    """Read an optional third-party framework attribute in one auditable adapter."""
    try:
        return getattr(target, name)
    except AttributeError:
        return default


class HuggingFaceTrainerCallback:
    """Hugging Face Trainer callback 兼容对象。"""

    def __init__(
        self,
        client: TrackingClient | None = None,
        *,
        log_checkpoints: bool = True,
        checkpoint_artifact_path: str = '',
        fail_on_log_error: bool = False,
    ) -> None:
        """初始化 callback。"""
        self.client = client or get_default_client()
        self.log_checkpoints = bool(log_checkpoints)
        self.checkpoint_artifact_path = str(checkpoint_artifact_path or '')
        self.fail_on_log_error = bool(fail_on_log_error)

    def on_train_begin(self, args: object, state: object, control: object, **kwargs: object) -> object:
        """训练开始时记录 Trainer 参数和框架标签。"""
        self._safe_log(lambda: self.client.set_tag('framework', 'huggingface'))
        params = self._training_args(args)
        if params:
            self._safe_log(lambda: self.client.log_params(params))
        return control

    def on_log(self, args: object, state: object, control: object, logs: Mapping[str, object] | None = None, **kwargs: object) -> object:
        """处理 Trainer.on_log。"""
        step = int(state.global_step or 0)
        metrics = self._numeric_metrics(logs)
        if metrics:
            self._safe_log(lambda: self.client.log_metrics(metrics, step=step, source='framework'))
        return control

    def on_evaluate(
        self,
        args: object,
        state: object,
        control: object,
        metrics: Mapping[str, object] | None = None,
        **kwargs: object,
    ) -> object:
        """处理 Trainer.on_evaluate。"""
        step = int(state.global_step or 0)
        numeric = self._numeric_metrics(metrics)
        if numeric:
            self._safe_log(lambda: self.client.log_metrics(numeric, step=step, source='framework_eval'))
        return control

    def on_save(self, args: object, state: object, control: object, **kwargs: object) -> object:
        """处理 Trainer.on_save 并登记 checkpoint artifact。"""
        if not self.log_checkpoints:
            return control
        checkpoint_path = self._resolve_checkpoint_path(args, state, kwargs)
        if checkpoint_path is None:
            return control
        for path in self._checkpoint_files(checkpoint_path):
            logical_path = f'checkpoints/{checkpoint_path.name}/{path.name}' if checkpoint_path.is_dir() else f'checkpoints/{path.name}'
            self._safe_log(lambda path=path, logical_path=logical_path: self.client.log_artifact(
                path,
                kind='checkpoint',
                logical_path=logical_path,
            ))
        return control

    def _numeric_metrics(self, payload: Mapping[str, object] | None) -> dict[str, int | float]:
        """从 Trainer payload 中提取数字指标。"""
        return {
            str(key): value
            for key, value in dict(payload or {}).items()
            if isinstance(value, (int, float)) and not isinstance(value, bool)
        }

    def _training_args(self, args: object) -> dict[str, object]:
        """从 TrainingArguments 中提取可记录参数。"""
        serializer = _framework_attribute(args, 'to_dict')
        if not callable(serializer):
            return {}
        payload = serializer()
        if isinstance(payload, Mapping):
            return {
                str(key): self._tracking_value(value)
                for key, value in payload.items()
            }
        return {}

    def _tracking_value(self, value: object) -> object:
        """把 Trainer 参数规整为 JSON 友好的值。"""
        if value is None or isinstance(value, (str, int, float, bool)):
            return value
        if isinstance(value, (list, tuple)):
            return [self._tracking_value(item) for item in value]
        if isinstance(value, Mapping):
            return {str(key): self._tracking_value(item) for key, item in value.items()}
        return repr(value)

    def _resolve_checkpoint_path(
        self,
        args: object,
        state: object,
        kwargs: Mapping[str, object],
    ) -> Path | None:
        """解析 Trainer 当前 checkpoint 路径。"""
        candidates = [
            self.checkpoint_artifact_path,
            str(kwargs.get('checkpoint_path') or ''),
            str(kwargs.get('checkpoint') or ''),
            str(state.best_model_checkpoint or ''),
        ]
        output_dir = str(args.output_dir or '')
        global_step = int(state.global_step or 0)
        if output_dir and global_step:
            candidates.append(str(Path(output_dir) / f'checkpoint-{global_step}'))
        for candidate in candidates:
            if not candidate:
                continue
            path = Path(candidate)
            if path.exists():
                return path
        return None

    def _checkpoint_files(self, checkpoint_path: Path) -> list[Path]:
        """返回 checkpoint 中可上传的直接文件。"""
        if checkpoint_path.is_file():
            return [checkpoint_path]
        if not checkpoint_path.is_dir():
            return []
        return sorted(path for path in checkpoint_path.iterdir() if path.is_file())

    def _safe_log(self, callback: object) -> None:
        """执行日志回调；默认不让追踪错误中断 Trainer。"""
        if not callable(callback):
            return
        try:
            callback()
        except Exception as exc:
            if self.fail_on_log_error:
                raise exc


class LightningMetricLogger:
    """Lightning logger/callback 风格适配器。"""

    def __init__(
        self,
        client: TrackingClient | None = None,
        *,
        log_checkpoints: bool = True,
        fail_on_log_error: bool = False,
    ) -> None:
        """初始化 logger/callback。"""
        self.client = client or get_default_client()
        self.log_checkpoints = bool(log_checkpoints)
        self.fail_on_log_error = bool(fail_on_log_error)
        self._logged_checkpoint_paths: set[str] = set()

    @property
    def name(self) -> str:
        """返回 Lightning logger 名称。"""
        return 'tenon'

    @property
    def version(self) -> str:
        """返回 Lightning logger 版本标识。"""
        return 'tracking'

    def log_hyperparams(self, params: Mapping[str, object], *args: object, **kwargs: object) -> None:
        """处理 Lightning logger.log_hyperparams。"""
        self._safe_log(lambda: self.client.log_params({
            str(key): self._tracking_value(value)
            for key, value in dict(params or {}).items()
        }))

    def log_metrics(self, metrics: Mapping[str, object], step: int | None = None) -> None:
        """处理 Lightning logger.log_metrics。"""
        numeric = self._numeric_metrics(metrics)
        if numeric:
            self._safe_log(lambda: self.client.log_metrics(numeric, step=int(step or 0), source='framework'))

    def on_fit_start(self, trainer: object, pl_module: object) -> None:
        """处理 Lightning Callback.on_fit_start。"""
        self._safe_log(lambda: self.client.set_tag('framework', 'lightning'))
        params = self._lightning_params(trainer, pl_module)
        if params:
            self._safe_log(lambda: self.client.log_params(params))

    def after_save_checkpoint(self, checkpoint_callback: object) -> None:
        """处理 Lightning logger.after_save_checkpoint。"""
        if not self.log_checkpoints:
            return
        for path in self._checkpoint_callback_paths(checkpoint_callback):
            self._log_checkpoint_path(path)

    def on_train_end(self, trainer: object, pl_module: object) -> None:
        """训练结束时补登记 trainer 上可见的 checkpoint。"""
        if not self.log_checkpoints:
            return
        for callback in self._trainer_checkpoint_callbacks(trainer):
            for path in self._checkpoint_callback_paths(callback):
                self._log_checkpoint_path(path)

    def finalize(self, status: str) -> None:
        """兼容 Lightning logger.finalize。"""
        self._safe_log(lambda: self.client.set_tag('lightning_status', str(status)))

    def save(self) -> None:
        """兼容 Lightning logger.save。"""

    def _numeric_metrics(self, payload: Mapping[str, object] | None) -> dict[str, int | float]:
        """从 Lightning metrics 中提取数字指标。"""
        return {
            str(key): value
            for key, value in dict(payload or {}).items()
            if isinstance(value, (int, float)) and not isinstance(value, bool)
        }

    def _lightning_params(self, trainer: object, pl_module: object) -> dict[str, object]:
        """提取 Lightning trainer/module 参数。"""
        params: dict[str, object] = {}
        hparams = _framework_attribute(pl_module, 'hparams', {})
        if isinstance(hparams, Mapping):
            params.update({str(key): self._tracking_value(value) for key, value in hparams.items()})
        trainer_values = {
            name: _framework_attribute(trainer, name)
            for name in (
                'max_epochs', 'min_epochs', 'limit_train_batches',
                'limit_val_batches', 'accumulate_grad_batches', 'accelerator',
                'strategy', 'devices', 'num_nodes', 'precision',
            )
        }
        for name in ('max_epochs', 'min_epochs', 'limit_train_batches', 'limit_val_batches', 'accumulate_grad_batches'):
            value = trainer_values[name]
            if value is not None:
                params[f'trainer.{name}'] = self._tracking_value(value)
        for name in ('accelerator', 'strategy', 'devices', 'num_nodes', 'precision'):
            value = trainer_values[name]
            if value is not None:
                params[f'trainer.{name}'] = self._tracking_value(value)
        return params

    def _checkpoint_callback_paths(self, checkpoint_callback: object) -> list[Path]:
        """从 Lightning checkpoint callback 中提取文件路径。"""
        raw_paths: list[str] = []
        checkpoint_paths = (
            _framework_attribute(checkpoint_callback, 'last_model_path', ''),
            _framework_attribute(checkpoint_callback, 'best_model_path', ''),
        )
        for raw_value in checkpoint_paths:
            value = str(raw_value or '')
            if value:
                raw_paths.append(value)
        best_k_models = _framework_attribute(checkpoint_callback, 'best_k_models', {})
        if isinstance(best_k_models, Mapping):
            raw_paths.extend(str(path) for path in best_k_models.keys())
        paths: list[Path] = []
        seen: set[str] = set()
        for raw_path in raw_paths:
            path = Path(raw_path)
            key = str(path)
            if key in seen or not path.exists() or not path.is_file():
                continue
            seen.add(key)
            paths.append(path)
        return paths

    def _trainer_checkpoint_callbacks(self, trainer: object) -> list[object]:
        """返回 trainer 上可见的 checkpoint callback。"""
        callbacks: list[object] = []
        checkpoint_callback = _framework_attribute(trainer, 'checkpoint_callback')
        if checkpoint_callback is not None:
            callbacks.append(checkpoint_callback)
        checkpoint_callbacks = _framework_attribute(trainer, 'checkpoint_callbacks', [])
        if isinstance(checkpoint_callbacks, list):
            callbacks.extend(item for item in checkpoint_callbacks if item is not None)
        return callbacks

    def _log_checkpoint_path(self, path: Path) -> None:
        """登记单个 Lightning checkpoint 文件。"""
        key = str(path.resolve())
        if key in self._logged_checkpoint_paths:
            return
        self._logged_checkpoint_paths.add(key)
        self._safe_log(lambda: self.client.log_artifact(
            path,
            kind='checkpoint',
            logical_path=f'checkpoints/{path.name}',
        ))

    def _tracking_value(self, value: object) -> object:
        """把 Lightning 参数规整为 JSON 友好的值。"""
        if value is None or isinstance(value, (str, int, float, bool)):
            return value
        if isinstance(value, (list, tuple)):
            return [self._tracking_value(item) for item in value]
        if isinstance(value, Mapping):
            return {str(key): self._tracking_value(item) for key, item in value.items()}
        return repr(value)

    def _safe_log(self, callback: object) -> None:
        """执行日志回调；默认不让追踪错误中断 Lightning。"""
        if not callable(callback):
            return
        try:
            callback()
        except Exception as exc:
            if self.fail_on_log_error:
                raise exc


class KerasTrainingCallback:
    """TensorFlow/Keras callback 兼容对象。"""

    def __init__(
        self,
        client: TrackingClient | None = None,
        *,
        log_batch_metrics: bool = False,
        model_artifact_path: str = '',
    ) -> None:
        """初始化 Keras callback。"""
        self.client = client or get_default_client()
        self.log_batch_metrics = bool(log_batch_metrics)
        self.model_artifact_path = str(model_artifact_path or '')
        self.model: object | None = None
        self.params: dict[str, object] = {}

    def set_model(self, model: object) -> None:
        """兼容 Keras Callback.set_model。"""
        self.model = model

    def set_params(self, params: Mapping[str, object] | None) -> None:
        """兼容 Keras Callback.set_params。"""
        self.params = dict(params or {})

    def on_train_begin(self, logs: Mapping[str, object] | None = None) -> None:
        """训练开始时记录框架标签。"""
        self.client.set_tag('framework', 'keras')

    def on_epoch_end(self, epoch: int, logs: Mapping[str, object] | None = None) -> None:
        """处理 Keras epoch 结束指标。"""
        metrics = self._numeric_metrics(logs)
        if metrics:
            self.client.log_metrics(metrics, step=int(epoch) + 1, source='framework')

    def on_train_batch_end(self, batch: int, logs: Mapping[str, object] | None = None) -> None:
        """按需处理 Keras batch 结束指标。"""
        if not self.log_batch_metrics:
            return
        metrics = self._numeric_metrics(logs)
        if metrics:
            self.client.log_metrics(metrics, step=int(batch) + 1, source='framework')

    def on_train_end(self, logs: Mapping[str, object] | None = None) -> None:
        """训练结束时按需登记模型 artifact。"""
        if not self.model_artifact_path:
            return
        path = Path(self.model_artifact_path)
        if path.exists() and path.is_file():
            self.client.log_model(path, logical_path=f'models/{path.name}')

    def _numeric_metrics(self, logs: Mapping[str, object] | None) -> dict[str, int | float]:
        """从 Keras logs 中提取数字指标。"""
        return {
            str(key): value
            for key, value in dict(logs or {}).items()
            if isinstance(value, (int, float)) and not isinstance(value, bool)
        }


class RLLibCallbacks:
    """Ray RLlib callback 兼容对象。"""

    def __init__(
        self,
        client: TrackingClient | None = None,
        *,
        fail_on_log_error: bool = False,
        log_checkpoints: bool = True,
    ) -> None:
        """初始化 callback。"""
        self.client = client or get_default_client()
        self.fail_on_log_error = bool(fail_on_log_error)
        self.log_checkpoints = bool(log_checkpoints)
        self._logged_checkpoint_paths: set[str] = set()

    def on_train_result(self, *, algorithm: object | None = None, result: Mapping[str, object] | None = None, **kwargs: object) -> None:
        """处理 RLlib on_train_result。"""
        payload = dict(result or {})
        step = int(payload.get('training_iteration') or payload.get('timesteps_total') or 0)
        metrics = self._numeric_metrics(payload)
        if metrics:
            self._safe_log(lambda: self.client.log_metrics(metrics, step=step, source='framework'))

    def on_checkpoint(self, *, checkpoint_path: str | None = None, **kwargs: object) -> None:
        """处理 RLlib on_checkpoint；登记 checkpoint artifact。"""
        if not self.log_checkpoints or not checkpoint_path:
            return
        path = Path(str(checkpoint_path))
        if not path.exists():
            return
        resolved = str(path.resolve())
        if resolved in self._logged_checkpoint_paths:
            return
        self._logged_checkpoint_paths.add(resolved)
        if path.is_file():
            self._safe_log(lambda: self.client.log_artifact(
                path,
                kind='checkpoint',
                logical_path=f'checkpoints/{path.name}',
            ))
        elif path.is_dir():
            for file_path in sorted(path.iterdir()):
                if file_path.is_file():
                    self._safe_log(lambda fp=file_path: self.client.log_artifact(
                        fp,
                        kind='checkpoint',
                        logical_path=f'checkpoints/{path.name}/{fp.name}',
                    ))

    def _numeric_metrics(self, payload: Mapping[str, object] | None) -> dict[str, int | float]:
        """从 RLlib result 中提取数字指标。"""
        return {
            str(key): value
            for key, value in dict(payload or {}).items()
            if isinstance(value, (int, float)) and not isinstance(value, bool)
        }

    def _safe_log(self, callback: object) -> None:
        """执行日志回调；默认不让追踪错误中断 RLlib 训练。"""
        if not callable(callback):
            return
        try:
            callback()
        except Exception as exc:
            if self.fail_on_log_error:
                raise exc


class PyTorchTrainerCallback:
    """PyTorch 原生训练循环低侵入 callback 适配器。

    适用于手写 PyTorch 训练循环。用户在训练循环关键位置调用对应钩子方法，
    适配器自动记录 epoch/batch 指标、训练超参与 checkpoint artifact。

    用法::

        callback = PyTorchTrainerCallback(client)
        callback.on_train_begin(model, epochs=10, lr=1e-3)
        for epoch in range(epochs):
            callback.on_epoch_begin(epoch)
            for batch_idx, (x, y) in enumerate(loader):
                ...
                callback.on_batch_end(batch_idx, metrics={'loss': loss.item()})
            callback.on_epoch_end(epoch, metrics={'val_loss': val_loss})
        callback.on_train_end()
    """

    def __init__(
        self,
        client: TrackingClient | None = None,
        *,
        log_batch_metrics: bool = False,
        log_checkpoints: bool = True,
        fail_on_log_error: bool = False,
    ) -> None:
        """初始化 PyTorch callback。"""
        self.client = client or get_default_client()
        self.log_batch_metrics = bool(log_batch_metrics)
        self.log_checkpoints = bool(log_checkpoints)
        self.fail_on_log_error = bool(fail_on_log_error)
        self._logged_checkpoint_paths: set[str] = set()
        self._global_step: int = 0

    def on_train_begin(
        self,
        model: object | None = None,
        *,
        epochs: int | None = None,
        lr: float | None = None,
        batch_size: int | None = None,
        optimizer: str | None = None,
        extra_params: Mapping[str, object] | None = None,
    ) -> None:
        """训练开始时记录框架标签与训练超参。"""
        self._safe_log(lambda: self.client.set_tag('framework', 'pytorch'))
        params: dict[str, object] = {}
        if epochs is not None:
            params['epochs'] = epochs
        if lr is not None:
            params['learning_rate'] = lr
        if batch_size is not None:
            params['batch_size'] = batch_size
        if optimizer is not None:
            params['optimizer'] = optimizer
        if model is not None:
            model_class = model.__class__
            params['model_name'] = model_class.__name__
            params['model_class'] = f'{model_class.__module__}.{model_class.__name__}'
        if extra_params:
            params.update({str(key): self._tracking_value(value) for key, value in extra_params.items()})
        if params:
            self._safe_log(lambda: self.client.log_params(params))

    def on_epoch_begin(self, epoch: int) -> None:
        """每个 epoch 开始时递增全局步数。"""
        self._global_step = 0

    def on_batch_end(self, batch: int, *, metrics: Mapping[str, object] | None = None) -> None:
        """每个 batch 结束时按需记录 batch 级指标。"""
        self._global_step += 1
        if not self.log_batch_metrics:
            return
        numeric = self._numeric_metrics(metrics)
        if numeric:
            self._safe_log(lambda: self.client.log_metrics(
                numeric,
                step=self._global_step,
                source='framework',
            ))

    def on_epoch_end(self, epoch: int, *, metrics: Mapping[str, object] | None = None) -> None:
        """每个 epoch 结束时记录 epoch 级指标。"""
        numeric = self._numeric_metrics(metrics)
        if numeric:
            self._safe_log(lambda: self.client.log_metrics(
                numeric,
                step=int(epoch) + 1,
                source='framework_epoch',
            ))

    def on_checkpoint(self, checkpoint_path: str | Path) -> None:
        """登记 checkpoint 文件 artifact。"""
        if not self.log_checkpoints:
            return
        path = Path(str(checkpoint_path))
        if not path.exists():
            return
        resolved = str(path.resolve())
        if resolved in self._logged_checkpoint_paths:
            return
        self._logged_checkpoint_paths.add(resolved)
        if path.is_file():
            self._safe_log(lambda: self.client.log_artifact(
                path,
                kind='checkpoint',
                logical_path=f'checkpoints/{path.name}',
            ))
        elif path.is_dir():
            for file_path in sorted(path.iterdir()):
                if file_path.is_file():
                    self._safe_log(lambda fp=file_path: self.client.log_artifact(
                        fp,
                        kind='checkpoint',
                        logical_path=f'checkpoints/{path.name}/{fp.name}',
                    ))

    def on_train_end(self, *, metrics: Mapping[str, object] | None = None) -> None:
        """训练结束时记录最终指标。"""
        numeric = self._numeric_metrics(metrics)
        if numeric:
            self._safe_log(lambda: self.client.log_metrics(
                numeric,
                step=0,
                source='framework_final',
            ))

    def _numeric_metrics(self, payload: Mapping[str, object] | None) -> dict[str, int | float]:
        """从 metrics dict 中提取数字指标。"""
        return {
            str(key): value
            for key, value in dict(payload or {}).items()
            if isinstance(value, (int, float)) and not isinstance(value, bool)
        }

    def _tracking_value(self, value: object) -> object:
        """把训练参数规整为 JSON 友好的值。"""
        if value is None or isinstance(value, (str, int, float, bool)):
            return value
        if isinstance(value, (list, tuple)):
            return [self._tracking_value(item) for item in value]
        if isinstance(value, Mapping):
            return {str(key): self._tracking_value(item) for key, item in value.items()}
        return repr(value)

    def _safe_log(self, callback: object) -> None:
        """执行日志回调；默认不让追踪错误中断训练。"""
        if not callable(callback):
            return
        try:
            callback()
        except Exception as exc:
            if self.fail_on_log_error:
                raise exc


class SklearnRunLogger:
    """scikit-learn 估计器参数与分数记录器。"""

    def __init__(self, client: TrackingClient | None = None, *, fail_on_log_error: bool = False) -> None:
        """初始化 logger。"""
        self.client = client or get_default_client()
        self.fail_on_log_error = bool(fail_on_log_error)

    def wrap(
        self,
        estimator: object,
        *,
        log_model: bool = True,
        model_artifact_path: str = '',
        score_after_fit: bool = True,
    ) -> 'SklearnEstimatorWrapper':
        """返回低侵入 sklearn estimator 包装器。"""
        return SklearnEstimatorWrapper(
            estimator,
            logger=self,
            log_model=log_model,
            model_artifact_path=model_artifact_path,
            score_after_fit=score_after_fit,
        )

    def log_estimator(self, estimator: object, *, score: float | None = None) -> None:
        """记录 estimator.get_params() 与可选 score。"""
        self.log_estimator_metadata(estimator)
        if score is not None:
            self.log_score(score)

    def log_estimator_metadata(self, estimator: object) -> None:
        """记录 estimator 参数与标签。"""
        self.client.set_tags({
            'framework': 'sklearn',
            'estimator_name': estimator.__class__.__name__,
            'estimator_class': f'{estimator.__class__.__module__}.{estimator.__class__.__name__}',
        })
        params = estimator.get_params()
        if isinstance(params, Mapping):
            self.client.log_params({
                str(key): self._tracking_value(value)
                for key, value in params.items()
            })

    def log_fit_duration(self, duration_seconds: float) -> None:
        """记录 fit 耗时。"""
        self.client.log_metric('fit_duration_seconds', duration_seconds, step=0, source='framework')

    def log_training_score(self, score: object) -> None:
        """记录训练集 score。"""
        if isinstance(score, (int, float)) and not isinstance(score, bool):
            self.client.log_metric('training_score', score, step=0, source='framework')

    def log_score(self, score: int | float) -> None:
        """记录显式 score 调用的结果。"""
        self.client.log_metric('score', score, step=0, source='framework')

    def log_model_artifact(self, estimator: object, *, model_artifact_path: str = '') -> Path | None:
        """序列化并登记 sklearn 模型 artifact。"""
        path = Path(model_artifact_path) if model_artifact_path else self._default_model_path(estimator)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open('wb') as handle:
            pickle.dump(estimator, handle)
        self.client.log_model(path, logical_path=f'models/{path.name}')
        return path

    def handle_log_error(self, exc: Exception) -> None:
        """按配置处理日志记录错误。"""
        if self.fail_on_log_error:
            raise exc

    def _default_model_path(self, estimator: object) -> Path:
        """返回默认 sklearn 模型 artifact 路径。"""
        offline_dir = self.client.offline_dir
        base_dir = Path(str(offline_dir or '.')) / 'models'
        safe_name = ''.join(
            char if char.isalnum() or char in ('-', '_') else '_'
            for char in estimator.__class__.__name__
        )
        return base_dir / f'{safe_name}-{int(time.time() * 1000)}.pkl'

    def _tracking_value(self, value: object) -> object:
        """把 estimator 参数规整为 JSON 友好的值。"""
        if value is None or isinstance(value, (str, int, float, bool)):
            return value
        return repr(value)


class SklearnEstimatorWrapper:
    """scikit-learn estimator 的显式低侵入追踪包装器。"""

    def __init__(
        self,
        estimator: object,
        *,
        logger: SklearnRunLogger,
        log_model: bool,
        model_artifact_path: str,
        score_after_fit: bool,
    ) -> None:
        """初始化包装器。"""
        self.estimator = estimator
        self.logger = logger
        self.log_model = bool(log_model)
        self.model_artifact_path = str(model_artifact_path or '')
        self.score_after_fit = bool(score_after_fit)

    def __getattr__(self, name: str) -> object:
        """Delegate estimator-specific attributes required by sklearn callers."""
        return getattr(self.estimator, name)

    def fit(self, *args: object, **kwargs: object) -> object:
        """调用 estimator.fit 并记录参数、耗时、score 与模型 artifact。"""
        self._safe_log(lambda: self.logger.log_estimator_metadata(self.estimator))
        start = time.perf_counter()
        result = self.estimator.fit(*args, **kwargs)
        duration = time.perf_counter() - start
        self._safe_log(lambda: self.logger.log_fit_duration(duration))
        if self.score_after_fit:
            self._safe_log(lambda: self._log_training_score(args, kwargs))
        if self.log_model:
            self._safe_log(lambda: self.logger.log_model_artifact(
                self.estimator,
                model_artifact_path=self.model_artifact_path,
            ))
        return self if result is self.estimator else result

    def score(self, *args: object, **kwargs: object) -> object:
        """调用 estimator.score 并记录 score 指标。"""
        result = self.estimator.score(*args, **kwargs)
        if isinstance(result, (int, float)) and not isinstance(result, bool):
            self._safe_log(lambda: self.logger.log_score(result))
        return result

    def _log_training_score(self, args: tuple[object, ...], kwargs: Mapping[str, object]) -> None:
        """从 fit 入参中提取 X/y 并记录训练集 score。"""
        if len(args) >= 2:
            x_value = args[0]
            y_value = args[1]
        elif len(args) == 1 and 'y' in kwargs:
            x_value = args[0]
            y_value = kwargs['y']
        elif 'X' in kwargs and 'y' in kwargs:
            x_value = kwargs['X']
            y_value = kwargs['y']
        else:
            return
        self.logger.log_training_score(self.estimator.score(x_value, y_value))

    def _safe_log(self, callback: object) -> None:
        """执行日志回调；默认不让追踪错误中断训练。"""
        if not callable(callback):
            return
        try:
            callback()
        except Exception as exc:
            self.logger.handle_log_error(exc)

class YoloLogParser:
    """YOLO stdout/log 文件解析适配器。"""

    def __init__(self, client: TrackingClient | None = None) -> None:
        """初始化 parser。"""
        self.client = client or get_default_client()
        self._step = 0

    def feed_line(self, line: str) -> dict[str, float]:
        """解析一行 YOLO 日志并缓存指标。"""
        metrics = parse_yolo_line(line)
        if metrics:
            self._step += 1
            self.client.log_metrics(metrics, step=self._step, source='log_parser')
        return metrics


class YoloCallback:
    """Ultralytics YOLOv5/v8 callback 兼容适配器。

    适用于 Ultralytics ``model.callbacks`` 字典式接入。用户创建适配器后
    调用 :meth:`register` 注入到 YOLO ``model.callbacks``，或手动调用各钩子。

    用法::

        from ultralytics import YOLO

        callback = YoloCallback(client)
        model = YOLO('yolov8n.pt')
        callback.register(model)
        model.train(data='coco.yaml', epochs=10)
    """

    def __init__(
        self,
        client: TrackingClient | None = None,
        *,
        fail_on_log_error: bool = False,
        log_checkpoints: bool = True,
    ) -> None:
        """初始化 YOLO callback。"""
        self.client = client or get_default_client()
        self.fail_on_log_error = bool(fail_on_log_error)
        self.log_checkpoints = bool(log_checkpoints)
        self._epoch: int = 0
        self._logged_checkpoint_paths: set[str] = set()

    def on_pretrain_start(self, trainer: object | None = None, **kwargs: object) -> None:
        """训练开始时记录框架标签与训练超参。"""
        self._safe_log(lambda: self.client.set_tag('framework', 'yolo'))
        params = self._trainer_params(trainer)
        if params:
            self._safe_log(lambda: self.client.log_params(params))

    def on_train_epoch_start(self, trainer: object | None = None, **kwargs: object) -> None:
        """每个 epoch 开始。"""
        self._epoch += 1

    def on_fit_epoch_end(self, trainer: object | None = None, **kwargs: object) -> None:
        """每个 epoch 结束时记录指标。"""
        metrics = self._extract_metrics(trainer)
        if metrics:
            self._safe_log(lambda: self.client.log_metrics(
                metrics,
                step=self._epoch,
                source='framework',
            ))

    def on_train_end(self, trainer: object | None = None, **kwargs: object) -> None:
        """训练结束时登记最终模型 artifact。"""
        if not self.log_checkpoints:
            return
        path = self._resolve_final_model_path(trainer)
        if path is not None:
            self._log_checkpoint(path)

    def register(self, model: object) -> None:
        """将 callback 钩子注册到 Ultralytics ``model.callbacks`` 字典。"""
        callbacks = _framework_attribute(model, 'callbacks')
        if callbacks is None:
            callbacks = {}
            model.callbacks = callbacks
        if not isinstance(callbacks, dict):
            raise TypeError('Ultralytics model.callbacks 必须是字典')
        callbacks['on_pretrain_start'] = self.on_pretrain_start
        callbacks['on_train_epoch_start'] = self.on_train_epoch_start
        callbacks['on_fit_epoch_end'] = self.on_fit_epoch_end
        callbacks['on_train_end'] = self.on_train_end

    def _trainer_params(self, trainer: object | None) -> dict[str, object]:
        """从 Ultralytics trainer 中提取训练超参。"""
        params: dict[str, object] = {}
        if trainer is None:
            return params
        args = _framework_attribute(trainer, 'args', {})
        if isinstance(args, Mapping):
            for key in ('epochs', 'batch', 'imgsz', 'lr0', 'lrf', 'optimizer', 'device', 'workers', 'weight_decay', 'momentum'):
                value = args.get(key)
                if value is not None:
                    params[str(key)] = self._tracking_value(value)
        model_name = (
            _framework_attribute(trainer, 'model_name', '')
            or _framework_attribute(trainer, 'name', '')
        )
        if model_name:
            params['model_name'] = str(model_name)
        return params

    def _extract_metrics(self, trainer: object | None) -> dict[str, float]:
        """从 Ultralytics trainer 的 loss / metrics dict 中提取数字指标。"""
        metrics: dict[str, float] = {}
        if trainer is None:
            return metrics
        loss_dict = _framework_attribute(trainer, 'loss')
        if isinstance(loss_dict, Mapping):
            for key, value in loss_dict.items():
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    metrics[str(key)] = float(value)
        elif isinstance(loss_dict, (int, float)) and not isinstance(loss_dict, bool):
            metrics['loss'] = float(loss_dict)
        trainer_metrics = _framework_attribute(trainer, 'metrics', {})
        if isinstance(trainer_metrics, Mapping):
            for key, value in trainer_metrics.items():
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    metrics[str(key)] = float(value)
        # tloss (total loss) 也可能出现在 trainer.tloss
        tloss = _framework_attribute(trainer, 'tloss')
        if isinstance(tloss, (int, float)) and not isinstance(tloss, bool):
            metrics['tloss'] = float(tloss)
        return metrics

    def _resolve_final_model_path(self, trainer: object | None) -> Path | None:
        """从 trainer 中解析最终模型文件路径。"""
        if trainer is None:
            return None
        save_dir = _framework_attribute(trainer, 'save_dir')
        if not save_dir:
            return None
        save_path = Path(str(save_dir))
        for candidate_name in ('weights/best.pt', 'best.pt', 'weights/last.pt', 'last.pt'):
            candidate = save_path / candidate_name
            if candidate.exists() and candidate.is_file():
                return candidate
        return None

    def _log_checkpoint(self, path: Path) -> None:
        """登记单个 checkpoint 文件。"""
        resolved = str(path.resolve())
        if resolved in self._logged_checkpoint_paths:
            return
        self._logged_checkpoint_paths.add(resolved)
        self._safe_log(lambda: self.client.log_artifact(
            path,
            kind='checkpoint',
            logical_path=f'checkpoints/{path.name}',
        ))

    def _tracking_value(self, value: object) -> object:
        """把训练参数规整为 JSON 友好的值。"""
        if value is None or isinstance(value, (str, int, float, bool)):
            return value
        if isinstance(value, (list, tuple)):
            return [self._tracking_value(item) for item in value]
        if isinstance(value, Mapping):
            return {str(key): self._tracking_value(item) for key, item in value.items()}
        return repr(value)

    def _safe_log(self, callback: object) -> None:
        """执行日志回调；默认不让追踪错误中断 YOLO 训练。"""
        if not callable(callback):
            return
        try:
            callback()
        except Exception as exc:
            if self.fail_on_log_error:
                raise exc


def autolog(framework: str, *, client: TrackingClient | None = None) -> object:
    """按框架名返回低侵入适配器。"""
    name = str(framework or '').strip().lower()
    if name in {'hf', 'huggingface', 'hugging-face', 'transformers'}:
        return HuggingFaceTrainerCallback(client)
    if name in {'lightning', 'pytorch-lightning'}:
        return LightningMetricLogger(client)
    if name in {'pytorch', 'torch'}:
        return PyTorchTrainerCallback(client)
    if name in {'keras', 'tf', 'tensorflow', 'tensorflow-keras'}:
        return KerasTrainingCallback(client)
    if name in {'rllib', 'ray-rllib'}:
        return RLLibCallbacks(client)
    if name in {'sklearn', 'scikit-learn'}:
        return SklearnRunLogger(client)
    if name in {'yolo', 'ultralytics'}:
        return YoloCallback(client)
    if name in {'yolo-log', 'yolo-parser'}:
        return YoloLogParser(client)
    if name in {'tensorboard', 'tb', 'tfevents'}:
        return TensorBoardScalarImporter(client)
    raise ValueError(f'不支持的 autolog framework: {framework}')
