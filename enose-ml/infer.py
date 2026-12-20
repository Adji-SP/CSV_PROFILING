"""Run a saved TCN on a NumPy file containing raw 1 Hz sensor windows."""
import argparse
import json
from pathlib import Path

import numpy as np
import torch

from model import predict, restore


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("checkpoint", type=Path)
    parser.add_argument("input", type=Path, help=".npy array or .npz with a window field")
    parser.add_argument("--experiment", choices=["co", "methane"], required=True)
    args = parser.parse_args()
    torch.set_num_threads(2)
    array = np.load(args.input, allow_pickle=False)
    if isinstance(array, np.lib.npyio.NpzFile):
        with array:
            windows = array["window"]
    else:
        windows = array
    if args.checkpoint.suffix == ".ts":
        metadata = json.loads((args.checkpoint.parent / "metrics.json").read_text(encoding="utf8"))
        if metadata["experiment"] != args.experiment:
            parser.error("Model belongs to a different gas experiment")
        if windows.ndim != 3 or not len(windows) or windows.shape[1:] != (63, 16) or not np.isfinite(windows).all():
            parser.error("Expected finite sensor windows with shape [N, 63, 16]")
        if metadata["engine"] not in torch.backends.quantized.supported_engines:
            parser.error("Install a PyTorch build with the saved quantization engine")
        torch.backends.quantized.engine = metadata["engine"]
        model = torch.jit.load(str(args.checkpoint), map_location="cpu").eval()
        with torch.inference_mode():
            ppm, logits = model(torch.as_tensor(windows, dtype=torch.float32))
        ppm, present = ppm.numpy(), logits.numpy() > 0
    else:
        model, metadata = restore(args.checkpoint, args.experiment)
        ppm, present = predict(model, metadata, windows)
    print(json.dumps({
        "target_order": [metadata["experiment"], "ethylene"],
        "estimated_setpoint_ppm": ppm.tolist(),
        "gas_present": present.tolist(),
    }, indent=2))


if __name__ == "__main__":
    main()
