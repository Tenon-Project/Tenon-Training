# Tenon Training SDK

轻量训练追踪 SDK，用于训练脚本通过 `SM_TRACKING_URI`、`SM_RUN_ID`、`SM_TRACKING_TOKEN` 写入 Tenon TrackingRun。

## 最小用法

```python
import tenon_training as smt

smt.log_param("lr", 0.001)
smt.log_metric("loss", 0.42, step=1)
smt.set_tag("framework", "pytorch")
smt.log_artifact("./outputs/model.pt", kind="model", logical_path="models/model.pt")
smt.flush()
```

Runner 会注入必要环境变量。非 Runner 场景可用 `SM_TRACKING_URI`、`SM_AUTH_TOKEN`、`SM_PROJECT_ID`、`SM_EXPERIMENT_ID` 调用 `start_run()` 创建 run。

CLI 的 `start-run` 默认会把短期 tracking context 保存到 `~/.tenon/training/context.json`，后续 `log-metric`、`log-artifact`、`flush` 等命令会自动读取。该文件权限会设置为 `0600`，且不会保存 `SM_AUTH_TOKEN`。可以通过 `SM_TRACKING_CONTEXT` 指定路径，或用 `--no-save-context` 禁止保存。

## Run 生命周期

`start_run()` 返回的对象既能按 dict 使用，也能作为 context manager。进入 `with` 后会成为当前 `active_run()`，模块级 `log_metric()`、`log_param()` 等函数会写入这个 active run；正常退出自动写 `finished`，异常退出自动写 `failed` 且不吞掉原异常。

```python
import tenon_training as smt

with smt.start_run(project_id="...", experiment_id="...", framework="pytorch") as run:
    smt.log_param("lr", 0.001)
    smt.log_metric("loss", 0.42, step=1)

assert run["status"] == "finished"
```

## 框架适配

SDK 根包提供低侵入框架适配器。Keras/TensorFlow 侧当前采用 callback-first 接入，不强制安装 TensorFlow，也不 monkeypatch 用户训练代码：

```python
import tenon_training as smt

callback = smt.autolog("keras")
model.fit(train_ds, validation_data=val_ds, callbacks=[callback])
```

如需记录 batch 指标或训练结束后的模型文件，可显式创建 callback：

```python
import tenon_training as smt

callback = smt.KerasTrainingCallback(
    log_batch_metrics=True,
    model_artifact_path="./outputs/model.keras",
)
model.fit(train_ds, callbacks=[callback])
```

`model_artifact_path` 指向的文件存在时，训练结束会通过 `log_model()` 登记到 `models/<文件名>`。其他框架可用 `smt.autolog("huggingface")`、`smt.autolog("lightning")`、`smt.autolog("rllib")`、`smt.autolog("sklearn")`、`smt.autolog("yolo")` 获取对应适配器。

Hugging Face Trainer 可直接把 callback 加到 `Trainer`：

```python
import tenon_training as smt
from transformers import Trainer

callback = smt.autolog("huggingface")
trainer = Trainer(..., callbacks=[callback])
trainer.train()
```

当前 callback 会在 `on_train_begin` 记录 TrainingArguments 参数和 `framework=huggingface`，在 `on_log` / `on_evaluate` 记录数值指标，在 `on_save` 将当前 checkpoint 目录内的直接文件登记为 `checkpoint` artifact。由于 SDK artifact 上传当前是单文件边界，checkpoint 目录不会递归打包上传；子目录和大量分片管理留给后续 Runner/Artifact 阶段。

Lightning 适配器同时兼容 logger 和 callback 形态：

```python
import lightning as L
import tenon_training as smt

sm_logger = smt.autolog("lightning")
trainer = L.Trainer(logger=sm_logger, callbacks=[sm_logger])
trainer.fit(model, train_loader, val_loader)
```

它会处理 `log_hyperparams()`、`log_metrics()`，在 `on_fit_start` 记录 `framework=lightning` 和 trainer/module 参数，并通过 `after_save_checkpoint()` / `on_train_end()` 读取 ModelCheckpoint 暴露的 checkpoint 文件路径后登记为 `checkpoint` artifact。当前不会 patch Lightning 的 `Trainer.save_checkpoint()`。

scikit-learn 侧采用显式 wrapper，不做全局 monkeypatch。wrapper 会在 `fit()` 前记录 estimator 参数和标签，在 `fit()` 后记录 `fit_duration_seconds`、可选训练集 `training_score`，并把 pickle 模型文件通过 `log_model()` 登记为模型 artifact；显式调用 `score()` 时会记录 `score`。

```python
import tenon_training as smt

logger = smt.autolog("sklearn")
model = logger.wrap(estimator, model_artifact_path="./outputs/sklearn-model.pkl")
model.fit(X_train, y_train)
model.score(X_val, y_val)
```

追踪写入失败默认不打断训练；如需 fail-closed，可使用 `smt.SklearnRunLogger(fail_on_log_error=True)`。

已有训练代码如果只写 TensorBoard event 文件，可安装可选依赖并导入 scalar 指标：

```bash
pip install 'tenon-training[tensorboard]'
sm-training import-tensorboard ./runs/exp1 --rank 0 --flush
```

Python 中也可以直接调用：

```python
import tenon_training as smt

smt.log_tensorboard_scalars("./runs/exp1", rank=0, flush=True)
```

当前导入器读取 legacy scalar 和 TensorBoard v2 tensor scalar，统一写入 Tracking metric，`source="tensorboard"`；非 scalar tensor 会被跳过。TensorBoard 原生 UI、HParams 和 Profiler summary 属于后续 Phase B。

## Artifact 上传

`log_artifact(local_path)` 会先向 Tenon 获取受控 S3存储 预签名 PUT URL，再由 SDK 直接上传文件，最后回调 `complete-upload` 登记 `TrainingArtifact` 并绑定当前 `TrackingRun`。Django 不代理大文件流。

```python
client = smt.get_default_client()
client.log_artifact("checkpoints/step-100.pt", kind="checkpoint", logical_path="checkpoints/step-100.pt")
```

如果传入的字符串不是本地文件路径，SDK 会保留兼容行为：把它当成已登记的 `artifact_id`，等待下一次 `flush()` 通过 `artifact_refs` 绑定。当前真实文件上传要求 run 已绑定训练任务，因为平台现有 `TrainingArtifact` 仍以 job 为归属边界。

上传网络失败时，SDK 会把本地文件路径、logical path、metadata、size 和 sha256 写入当前 run 的 artifact 离线 spool。`flush-offline` 会先校验本地文件仍存在且 sha256 未变化，再重新执行 `prepare-upload -> PUT -> complete-upload`；文件丢失、内容变化、JSON 损坏或结构不合法的记录会移入同目录的 `*.dead-letter.jsonl`，避免阻塞后续重放。缓存文件以 `fcntl.flock` 串行化写入和重放，默认容量上限为 1 GiB，可通过 `SM_TRACKING_OFFLINE_MAX_BYTES` 调整。

## CLI

```bash
sm-training start-run --project-id <project> --experiment-id <experiment> --framework pytorch
sm-training log-metric loss 0.42 --step 1 --flush
sm-training log-param lr 0.001 --flush
sm-training set-tag framework pytorch --flush
sm-training log-artifact ./outputs/model.pt --kind model --logical-path models/model.pt
sm-training import-tensorboard ./runs/exp1 --flush
sm-training log-input-dataset <dataset-version-id> --role train --flush
sm-training flush
sm-training flush-offline
sm-training end-run --status finished
sm-training clear-context
```
