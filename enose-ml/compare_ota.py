"""Compare two Results CSV exports from the same OTA replay cohort."""
import argparse
import csv
import json
from pathlib import Path

import numpy as np


def read(path, variant):
    rows = {}
    with path.open(newline="", encoding="utf-8-sig") as file:
        for row in csv.DictReader(file):
            payload = json.loads(row["other_json"])
            index = int(row["sample_id"])
            if payload["variant"] != variant or index in rows:
                raise ValueError(f"Wrong variant or duplicate sample in {path}")
            rows[index] = (payload, float(row["inference_ms"]), row["predicted"])
    if set(rows) != set(range(32)):
        raise ValueError(f"{path}: expected all 32 unique samples")
    return rows


def compare(float_path, int8_path):
    a, b = read(float_path, "fp32"), read(int8_path, "int8-weights")
    cohorts = {row[0]["cohort"] for run in (a, b) for row in run.values()}
    if len(cohorts) != 1 or any(a[i][0]["actual_ppm"] != b[i][0]["actual_ppm"] for i in a):
        raise ValueError("Results use different checkpoints or replay samples")
    result = {"cohort": cohorts.pop(), "samples": len(a), "variants": {}}
    for label, run in (("fp32", a), ("int8_weights", b)):
        errors = [np.asarray(p["predicted_ppm"]) - p["actual_ppm"] for p, _, _ in run.values()]
        timing = [latency for _, latency, _ in run.values()]
        result["variants"][label] = {
            "mae_ppm_primary_then_ethylene": np.abs(errors).mean(axis=0).tolist(),
            "median_inference_ms": float(np.median(timing)),
            "p95_inference_ms": float(np.percentile(timing, 95)),
        }
    result["class_agreement"] = sum(a[i][2] == b[i][2] for i in a) / len(a)
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("float_results", type=Path)
    parser.add_argument("int8_results", type=Path)
    args = parser.parse_args()
    print(json.dumps(compare(args.float_results, args.int8_results), indent=2))
