# Pascal（Tesla P4 / CC 6.1）训练镜像

Tesla P4 是 Compute Capability **6.1**，比当前主流 wheel 支持的架构老两代。
它不是「环境不可用」——正确选镜像并在老架构上关掉两个 kernel 就能真实训练。
下面四层任一没做对，任务都会失败在不同位置，报错还互不相似。

## 一、算力支持：看 `get_arch_list()`，不看 CUDA 大版本号

| torch 构建 | arch list | P4 |
|---|---|---|
| `2.15.0+cu132`（CUDA 13.2） | `sm_75 sm_80 sm_86 sm_90 sm_100 sm_120` | 不支持，`no kernel image is available` |
| `2.4.1+cu121`（CUDA 12.1） | `sm_50 sm_60 sm_70 sm_75 sm_80 sm_86 sm_90` | 支持（`sm_60` 的 PTX 覆盖 `sm_61`） |
| `2.1.x+cu118`（CUDA 11.8） | 含 `sm_60` | 支持 |

CUDA 13.x 才移除 Pascal；11.8 与 12.1 都还带 `sm_60`。选镜像是第一步，**不需要**从 `download.pytorch.org` 单独拉 wheel。

## 二、装 ultralytics 会把 torch 升级掉

`ultralytics` 只声明 `torch>=1.8.0`，pip 会解析到最新版（并连带拉整套 `nvidia-*-cu13`，总量 >1.7GB）。
先装 ultralytics 再强制回退：

```dockerfile
RUN pip install --no-cache-dir ultralytics==8.4.216
RUN pip install --no-cache-dir --force-reinstall --no-deps torch==2.4.1
```

`torchvision` 必须同步配对（torch 2.4.1 ↔ torchvision 0.19.1），否则
`RuntimeError: operator torchvision::nms does not exist`。

## 三、cuDNN 9 在 Pascal 上没有卷积引擎

```
RuntimeError: GET was unable to find an engine to execute this computation
```

`torch.backends.cudnn.enabled = False` 后同一 `conv2d` 立刻可跑（本例实测 `NOCUDNN_CONV_OK`）。

## 四、fused AdamW 在 Pascal 上校验失败

前向反向都过，卡在优化器步进：

```
RuntimeError: params, grads, exp_avgs, and exp_avg_sqs must have same dtype, device, and layout
```

ultralytics 默认用 fused AdamW。强制 `fused=False` 即可。

三、四两处由 `training_image/sitecustomize.py` 在解释器启动时按算力门控处理，
CC ≥ 7.5 的卡不受影响。

## 五、验证清单

```bash
# 1) 架构是否覆盖目标卡
docker run --rm --gpus '"device=0"' --entrypoint python3 <img> -c \
  "import torch;print(torch.__version__,torch.version.cuda);print(torch.cuda.get_arch_list())"
# 2) 卷积与优化器是否真能跑（MATMUL_OK 不代表能训练）
docker run --rm --gpus '"device=0"' --entrypoint python3 <img> -c \
  "import torch;x=torch.randn(1,3,64,64,device='cuda');w=torch.randn(8,3,3,3,device='cuda');print(torch.nn.functional.conv2d(x,w,padding=1).shape)"
```

实测通过判据（本仓库 `training-yolo-p4:pascal`，20.8GB）：

```
1 epochs completed
Ultralytics 8.4.216 torch-2.4.1+cu121 CUDA:0 (Tesla P4, 7599MiB)
best.pt 6190307 字节
box_loss 6.0812  cls_loss 3.3549  dfl_loss 3.9905
```

走仓库验收路径（`Dockerfile.training-acceptance` + `gpu_smoke_training.py`）时的成功判据是脚本自己打印的行：

```
CUDA_TRAINING_VERIFIED {'device': 'cuda:0',
 'losses': {'box_loss': 6.0812, 'cls_loss': 3.3549, 'dfl_loss': 3.9905},
 'peak_allocated_bytes': 145933312}
```

## 七、验收基础镜像

`Dockerfile.training-acceptance` 默认 `FROM tenon/ultralytics-e2e:8.3.0-readable`，
该镜像只存在于内部构建机，仓库中没有构建定义。其它机器用 `TRAINING_E2E_BASE_IMAGE`
指向本地等价镜像即可（`disposable_job_setup.build_training_image` 会透传成
`--build-arg TRAINING_BASE=...`）：

```bash
export TRAINING_E2E_BASE_IMAGE=training-yolo-p4:pascal   # 或任何含 ultralytics 的镜像
```

## 八、构建时踩过的工具坑

- **镜像源**：`pypi.tuna.tsinghua.edu.cn` 比 aliyun 快 3–15 倍；aliyun 上个别大 wheel（实测 opencv 79MB）会卡死无进展。
- **容器内 pip**：容器默认网桥访问 pypi 可能 `ReadTimeout`，构建用 `docker build --network host`。
- **不要 `pkill -f "docker build"`**：会连带杀掉自己的 `nohup ... docker build` 整条命令行，构建在安装中途消失。
- **判断构建活跃**：`docker build | tail` 会缓冲进度，只能靠 日志 mtime + `ps aux | grep -c "[d]ocker build"` + `df -h` 三件套，不能看最后一行。
- 大镜像导出层阶段可能数分钟无日志但磁盘持续增长；剩余空间 < 30G 先 `docker builder prune -f --keep-storage 8GB`。
