"""浏览器 GPU 提交流程的最小真实训练脚本：读数据集、在 CUDA 上拟合直线并落盘检查点。"""
import csv
from pathlib import Path
import torch
files = list(Path('/workspace/datasets').rglob('samples.csv'))
assert len(files) == 1, files
with files[0].open() as stream: rows = list(csv.DictReader(stream))
assert len(rows) == 8
assert torch.cuda.is_available()
torch.manual_seed(7)
x = torch.tensor([[float(row['x'])] for row in rows], device='cuda')
y = torch.tensor([[float(row['y'])] for row in rows], device='cuda')
model = torch.nn.Linear(1, 1).cuda()
optimizer = torch.optim.SGD(model.parameters(), lr=0.01)
initial = torch.nn.functional.mse_loss(model(x), y).item()
for step in range(200):
    optimizer.zero_grad()
    loss = torch.nn.functional.mse_loss(model(x), y)
    loss.backward()
    optimizer.step()
final = torch.nn.functional.mse_loss(model(x), y).item()
assert final < initial * 0.05, (initial, final)
torch.save(model.state_dict(), '/workspace/checkpoints/model.pt')
print(f'BROWSER_GPU_SUBMIT_READY rows={len(rows)} device={x.device} loss={final:.6f}', flush=True)
