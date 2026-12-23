"""Trains a small network on scikit-learn's handwritten digits and saves the model and its scores."""
import json
import os
import time

import torch
from sklearn.datasets import load_digits
from sklearn.model_selection import train_test_split

EPOCHS = 10
out = os.environ.get("UCI_OUTPUT_DIR", ".")            # everything written here comes back to you
device = "cuda" if torch.cuda.is_available() else "cpu"
torch.manual_seed(0)

x, y = load_digits(return_X_y=True)
x_train, x_test, y_train, y_test = train_test_split(x / 16.0, y, test_size=0.2, random_state=0)
x_train, x_test = (torch.tensor(a, dtype=torch.float32, device=device) for a in (x_train, x_test))
y_train, y_test = (torch.tensor(a, dtype=torch.long, device=device) for a in (y_train, y_test))

model = torch.nn.Sequential(torch.nn.Linear(64, 256), torch.nn.ReLU(), torch.nn.Linear(256, 10)).to(device)
optimizer = torch.optim.Adam(model.parameters(), lr=2e-3)
print(f"training on {torch.cuda.get_device_name(0) if device == 'cuda' else 'cpu'}", flush=True)

history, start = [], time.time()
for epoch in range(1, EPOCHS + 1):
    model.train()
    for batch in torch.randperm(len(x_train), device=device).split(64):
        loss = torch.nn.functional.cross_entropy(model(x_train[batch]), y_train[batch])
        optimizer.zero_grad()
        loss.backward()
        optimizer.step()
    model.eval()
    with torch.no_grad():
        accuracy = (model(x_test).argmax(1) == y_test).float().mean().item()
    history.append({"epoch": epoch, "loss": round(loss.item(), 4), "accuracy": round(accuracy, 4)})
    print(f"epoch {epoch:2d}  loss {loss.item():.4f}  accuracy {accuracy:.1%}", flush=True)

torch.save(model.state_dict(), os.path.join(out, "model.pt"))
with open(os.path.join(out, "metrics.json"), "w") as fh:
    json.dump({"seconds": round(time.time() - start, 2), "history": history}, fh, indent=2)
print(f"done in {time.time() - start:.1f}s")
