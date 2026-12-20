"""Package matched FP32 and INT8-weight CO or methane replays for managed OTA."""
import argparse
import hashlib
import json
from pathlib import Path
from zipfile import ZipFile, ZIP_DEFLATED

import numpy as np
import pandas as pd
import torch

from main import digest
from model import restore
from pipeline import load, windows


def floats(values):
    return np.asarray(values, dtype="<f4").tobytes()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("run", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    report = json.loads((args.run/"metrics.json").read_text(encoding="utf8"))
    gas = report["experiment"]
    with args.archive.open("rb") as f:
        if digest(f) != report["dataset_sha256"]:
            parser.error("Dataset differs from the training run")
    t, x, y, _ = load(args.archive, gas)
    split = pd.read_csv(args.run/"split.csv")
    np.testing.assert_array_equal(t, split.second)
    inputs, labels, seconds = windows(t,x,y,split.partition.to_numpy(),3,1)
    indices = np.linspace(0,len(inputs)-1,min(32,len(inputs)),dtype=int)
    samples = floats(np.column_stack([inputs[indices].reshape(len(indices),-1),labels[indices]]))
    model_hash = hashlib.sha256((args.run/"model.pt").read_bytes()).hexdigest()
    cohort = hashlib.sha256(samples + model_hash.encode()).hexdigest()[:20]
    model, meta = restore(args.run/"model.pt",gas)
    layers = [model.temporal[0]]
    layers.extend(torch.nn.utils.fuse_conv_bn_eval(b.conv,b.norm) for b in list(model.temporal)[1:])
    layers.extend((model.head[0], model.head[3]))
    args.output.mkdir(parents=True,exist_ok=False)
    source = Path(__file__).with_name("ota-replay")
    for variant in ("fp32","int8-weights"):
        weights = bytearray()
        for layer in layers:
            w = layer.weight.detach().numpy().reshape(layer.weight.shape[0],-1)
            weights.extend(floats(layer.bias.detach().numpy()))
            if variant == "fp32":
                weights.extend(floats(w))
            else:
                scale = np.maximum(np.abs(w).max(axis=1)/127,1e-12)
                weights.extend(floats(scale))
                weights.extend(np.rint(w/scale[:,None]).clip(-127,127).astype(np.int8).tobytes())
        with ZipFile(args.output/f"tcn-{gas}-{variant}.zip","x",ZIP_DEFLATED) as z:
            for file in ("Cargo.toml","ota-app.toml","src/main.rs","src/kernel.rs"):
                z.write(source/file,file)
            z.writestr("src/weights.bin",weights)
            z.writestr("src/samples.bin",samples)
            z.writestr("src/scaling.bin",b"".join(floats(meta[k]) for k in ("median","iqr","ppm_scale")))
            z.writestr("src/metadata.txt",f"{gas}\n{variant}\n{cohort}\n")
    print(f"{gas}: {len(indices)} identical held-out windows, cohort {cohort}")


if __name__ == "__main__":
    main()
