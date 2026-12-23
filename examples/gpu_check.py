"""Quick proof that a job got a GPU: times a matrix multiply and saves the numbers."""
import json
import os
import time

import torch

device = "cuda" if torch.cuda.is_available() else "cpu"
size = 4096 if device == "cuda" else 1024
a = torch.randn(size, size, device=device)
start = time.time()
for step in range(10):
    b = a @ a
    if device == "cuda":
        torch.cuda.synchronize()
    print(f"step {step}: {time.time() - start:.2f}s", flush=True)

report = {
    "device": torch.cuda.get_device_name(0) if device == "cuda" else "cpu",
    "gpu_count": torch.cuda.device_count(),
    "torch": torch.__version__,
    "seconds": round(time.time() - start, 3),
    "checksum": float(b.abs().mean()),
}
print(report)
with open(os.path.join(os.environ.get("UCI_OUTPUT_DIR", "."), "report.json"), "w") as fh:
    json.dump(report, fh, indent=2)
