"""Create a comparison CSV and PDF from measured run results."""
import argparse
import json
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.backends.backend_pdf import PdfPages
import pandas as pd


def make_report(directory):
    rows = []
    for path in sorted(directory.rglob("metrics.json")):
        run = json.loads(path.read_text(encoding="utf-8"))
        for split, evaluation in run["evaluations"].items():
            high = None
            if split == "test" and run["method"] == "C":
                predictions = pd.read_csv(path.parent / "test_predictions.csv")
                high = predictions[predictions.actual_primary_ppm >= run["threshold_ppm"]]
            for model in ("tcn", "baseline"):
                values = evaluation[model]
                rows.append(dict(gas=run["experiment"], method=run["method"], seed=run["seed"],
                                 epochs=run["epochs_requested"], best_epoch=run["best_epoch"],
                                 split=split, model=model, accuracy=values["accuracy"],
                                 primary_mae_ppm=values["mae_ppm"][0],
                                 ethylene_mae_ppm=values["mae_ppm"][1],
                                 class_tvd=evaluation["distribution"]["class_tvd"],
                                 unseen_high_samples=len(high) if high is not None and model == "tcn" else None,
                                 unseen_high_mae_ppm=(high.predicted_primary_ppm - high.actual_primary_ppm).abs().mean()
                                 if high is not None and model == "tcn" else None))
    if not rows:
        raise ValueError("No completed metrics files found")
    results = pd.DataFrame(rows)
    results.to_csv(directory / "comparison.csv", index=False)
    with PdfPages(directory / "comparison.pdf") as pdf:
        for (gas, split), data in results.groupby(["gas", "split"]):
            fig, ax = plt.subplots(figsize=(10, 5))
            table = data.groupby(["method", "model"]).primary_mae_ppm.mean().unstack()
            table.plot.bar(ax=ax, rot=0)
            ax.set(xlabel="Split method", ylabel=f"{gas.upper()} MAE (ppm)",
                   title=f"{gas.upper()} — {split} set")
            note = ("Same final time block for all methods within this gas recording."
                    if split == "reference" else "Each method uses a different test set. Compare these scores as stress tests.")
            fig.text(.1, .02, note, fontsize=9)
            fig.tight_layout(rect=(0,.07,1,1))
            pdf.savefig(fig)
            plt.close(fig)
    print(f"Saved comparison.csv and comparison.pdf from {len(rows)} measured results")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    make_report(parser.parse_args().directory)
