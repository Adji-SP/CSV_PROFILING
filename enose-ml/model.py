"""Compact causal TCN and portable CPU checkpoint inference."""
import numpy as np
import torch
from torch import nn


class Block(nn.Module):
    def __init__(self, dilation):
        super().__init__()
        self.left = 2 * dilation
        self.conv = nn.Conv1d(24, 24, 3, dilation=dilation)
        self.norm = nn.BatchNorm1d(24)

    def forward(self, x):
        return torch.relu(x + self.norm(self.conv(nn.functional.pad(x, (self.left, 0)))))


class TCN(nn.Module):
    def __init__(self):
        super().__init__()
        self.temporal = nn.Sequential(nn.Conv1d(16, 24, 1), *(Block(d) for d in (1,2,4,8,16)))
        self.head = nn.Sequential(nn.Linear(24,32), nn.ReLU(), nn.Dropout(.08), nn.Linear(32,4))

    def forward(self, x):
        return self.head(self.temporal(x.transpose(1,2))[:, :, -1])


def restore(path, expected_experiment=None):
    checkpoint = torch.load(path, map_location="cpu", weights_only=True)
    if expected_experiment and checkpoint["experiment"] != expected_experiment:
        raise ValueError("Checkpoint belongs to a different gas experiment")
    model = TCN()
    model.load_state_dict(checkpoint["weights"])
    return model.eval(), checkpoint


@torch.inference_mode()
def predict(model, checkpoint, windows):
    x = torch.as_tensor(np.asarray(windows), dtype=torch.float32)
    if x.ndim != 3 or not len(x) or x.shape[1:] != (63,16) or not torch.isfinite(x).all():
        raise ValueError("Expected finite windows with shape [N, 63, 16]")
    prediction = torch.cat([model((b-checkpoint["median"])/checkpoint["iqr"]) for b in x.split(256)])
    return (prediction[:, :2]*checkpoint["ppm_scale"]).clamp_min(0).numpy(), (prediction[:, 2:] > 0).numpy()
