"""Check saved experiments for leakage and verify CPU inference after reload."""
import argparse
from pathlib import Path

import numpy as np
import pandas as pd
import torch

from model import predict, restore
from pipeline import WINDOW


def verify(run: Path):
    manifest = pd.read_csv(run / "split.csv").set_index("second")
    assigned = manifest[manifest.partition >= 0]
    if assigned.groupby("group").partition.nunique().max() != 1:
        raise ValueError(f"{run}: a group was assigned across partitions")
    reference_seconds = None
    for name, partition in (("test", 2), ("reference", 3)):
        predictions = pd.read_csv(run / f"{name}_predictions.csv")
        seconds = predictions.second.to_numpy()
        if name == "reference":
            reference_seconds = seconds
        positions = (seconds[:, None] - np.arange(WINDOW - 1, -1, -1)).ravel()
        if not np.all(manifest.partition.reindex(positions).to_numpy() == partition):
            raise ValueError(f"{run}: {name} crosses a partition boundary or missing second")
        model, checkpoint = restore(run / "model.pt", run.parent.name)
        with np.load(run / f"{name}_reference_vector.npz", allow_pickle=False) as vector:
            ppm, presence = predict(model, checkpoint, vector["window"])
            np.testing.assert_allclose(ppm, vector["ppm"], rtol=1e-5, atol=1e-5)
            np.testing.assert_array_equal(presence, vector["presence"])
        print(f"{run.parent.name} {run.name} {name}: {len(seconds):,} windows verified")
    return reference_seconds


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    args = parser.parse_args()
    torch.set_num_threads(2)
    completed = sorted(args.directory.rglob("metrics.json"))
    if not completed:
        parser.error("No completed runs containing metrics.json")
    reference = {}
    for metrics in completed:
        seconds = verify(metrics.parent)
        gas = metrics.parent.parent.name
        np.testing.assert_array_equal(seconds, reference.setdefault(gas, seconds))
    print("Common reference timestamps match within each gas experiment.")
