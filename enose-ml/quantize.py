"""Calibrate a trained TCN for x86 INT8 inference and evaluate held-out windows."""
import argparse
import json
from pathlib import Path

import numpy as np
import pandas as pd
import torch
from torch import nn
from torch.ao.quantization import get_default_qconfig_mapping
from torch.ao.quantization.quantize_fx import convert_fx, prepare_fx

from main import digest, scores
from model import restore
from pipeline import load, windows


class SensorInference(nn.Module):
    """Accept raw 1 Hz sensor windows and return ppm plus presence logits."""

    def __init__(self, network, metadata):
        super().__init__()
        self.network = network
        for name in ("median", "iqr", "ppm_scale"):
            self.register_buffer(name, metadata[name])

    def forward(self, x):
        output = self.network((x - self.median) / self.iqr)
        return (output[:, :2] * self.ppm_scale).clamp_min(0), output[:, 2:]


@torch.no_grad()
def quantize(archive, run, out):
    report = json.loads((run / "metrics.json").read_text(encoding="utf8"))
    with archive.open("rb") as file:
        if digest(file) != report["dataset_sha256"]:
            raise ValueError("ZIP checksum differs from the original training dataset")
    experiment = report["experiment"]
    t, x, y, _ = load(archive, experiment)
    split = pd.read_csv(run / "split.csv")
    np.testing.assert_array_equal(t, split.second.to_numpy())
    owner = split.partition.to_numpy()
    training, _, _ = windows(t, x, y, owner, 0, 5)
    # Evenly sample the time range of the training split. No validation/test data.
    calibration = training[np.linspace(0, len(training)-1, min(512, len(training)), dtype=int)]
    network, metadata = restore(run / "model.pt", experiment)
    example = torch.from_numpy(calibration[:1])
    float_model = SensorInference(network, metadata).eval()
    reference = torch.jit.trace(float_model, example)
    prepared = prepare_fx(network, get_default_qconfig_mapping("x86"),
                          ((example - metadata["median"]) / metadata["iqr"],))
    for batch in torch.from_numpy(calibration).split(32):
        prepared((batch - metadata["median"]) / metadata["iqr"])
    quantized = convert_fx(prepared)
    weighted_layers = [name for name, layer in quantized.named_modules()
                       if callable(getattr(layer, "weight", None))
                       and layer.weight().dtype == torch.qint8]
    if not any(name.startswith("temporal.") for name in weighted_layers):
        raise RuntimeError("Conversion produced no INT8 convolution weights")
    artifact = torch.jit.trace(SensorInference(quantized, metadata).eval(), example)

    out.mkdir(parents=True, exist_ok=False)
    float_path, int8_path = out / "model-fp32.ts", out / "model-int8.ts"
    reference.save(str(float_path))
    artifact.save(str(int8_path))
    reloaded = torch.jit.load(str(int8_path), map_location="cpu").eval()
    for original, saved in zip(artifact(example), reloaded(example)):
        torch.testing.assert_close(original, saved, rtol=0, atol=0)
    comparison = dict(experiment=experiment, method=report["method"], seed=report["seed"],
                      best_epoch=report["best_epoch"], dataset_sha256=report["dataset_sha256"],
                      calibration_windows=len(calibration), engine="x86", torch=str(torch.__version__),
                      quantized_weight_layers=weighted_layers,
                      model_bytes=dict(fp32=float_path.stat().st_size, int8=int8_path.stat().st_size),
                      evaluations={})
    for name, partition in (("test", 2), ("reference", 3)):
        inputs, targets, seconds = windows(t, x, y, owner, partition, 1)
        np.testing.assert_array_equal(seconds, pd.read_csv(run/f"{name}_predictions.csv").second)
        results = {}
        for label, model in (("fp32", reference), ("int8", reloaded)):
            batches = [model(batch) for batch in torch.from_numpy(inputs).split(128)]
            ppm = torch.cat([b[0] for b in batches]).numpy()
            present = torch.cat([b[1] for b in batches]).numpy() > 0
            results[label] = (ppm, present)
        before, after = results["fp32"], results["int8"]
        comparison["evaluations"][name] = dict(
            windows=len(inputs), fp32=scores(targets, *before), int8=scores(targets, *after),
            class_agreement=float(np.all(before[1] == after[1], axis=1).mean()))
        rows = {"second": seconds}
        for i, gas in enumerate((experiment, "ethylene")):
            rows[f"actual_{gas}_ppm"] = targets[:, i]
            for label, (ppm, present) in results.items():
                rows[f"{label}_{gas}_ppm"] = ppm[:, i]
                rows[f"{label}_{gas}_present"] = present[:, i]
        pd.DataFrame(rows).to_csv(out/f"{name}_predictions.csv", index=False)
        np.savez(out/f"{name}_reference_vector.npz", window=inputs[:1],
                 ppm=after[0][:1], presence=after[1][:1])
    (out/"metrics.json").write_text(json.dumps(comparison, indent=2), encoding="utf8")
    print(f"INT8 conversion, reload, and held-out evaluation passed: {out}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("run", type=Path, help="Completed benchmark directory containing model.pt")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.output.exists():
        parser.error("Choose a new output directory")
    if "x86" not in torch.backends.quantized.supported_engines:
        parser.error("An x86 PyTorch CPU build with quantization support is required")
    torch.backends.quantized.engine = "x86"
    torch.set_num_threads(4)
    quantize(args.archive, args.run, args.output)
