"""Ekspor satu run dari SQLite dan hasil eksperimen lokal tanpa kredensial."""
import hashlib
import json
import sqlite3
import statistics
import sys
from collections import Counter
from pathlib import Path

here = Path(__file__).resolve().parent
root = here.parents[1]
run_id = sys.argv[1] if len(sys.argv) == 2 else "run-9a35d10de1a815b8ed051eb2ff349987"
with sqlite3.connect((root / "data/ota.db").as_uri() + "?mode=ro", uri=True) as db:
    db.row_factory = sqlite3.Row
    run, = db.execute("SELECT id, started_at_server, completed_at_server FROM tinyml_runs WHERE run_id=?", (run_id,)).fetchall()
    rows = db.execute("""
        SELECT sequence, actual_class, predicted_class, confidence, inference_us,
               free_heap_bytes, other_json
        FROM tinyml_results WHERE run_key=? ORDER BY sequence, server_timestamp, id
    """, (run["id"],)).fetchall()
labels = ["CO", "Clean", "Ethylene+Mix", "Methane"]
counts = Counter((row["actual_class"], row["predicted_class"]) for row in rows)
assert all(a in labels and p in labels for a, p in counts)
quant_dir = root / "enose-ml/results/quantized/co/B-seed42"
base_dir = root / "enose-ml/results/benchmark/co/B-seed42"
quant = json.loads((quant_dir / "metrics.json").read_text())
base = json.loads((base_dir / "metrics.json").read_text())
test = quant["evaluations"]["test"]
latencies = [row["inference_us"] / 1000 for row in rows if row["inference_us"] is not None]
heaps = [row["free_heap_bytes"] for row in rows if row["free_heap_bytes"] is not None]
confidence = [100 * row["confidence"] for row in rows if row["confidence"] is not None]
values = dict(RunSamples=len(rows), RunAccuracy=f"{100*sum(counts[label,label] for label in labels)/sum(counts.values()):.0f}",
              RunConfidence=f"{statistics.mean(confidence):.0f}", RunMean=f"{statistics.mean(latencies):.3f}",
              RunSD=f"{statistics.stdev(latencies):.3f}", MinHeap=min(heaps), MaxHeap=max(heaps),
              TrainEpoch=quant["best_epoch"], TestWindows=test["windows"],
              FPBytes=quant["model_bytes"]["fp32"], IntBytes=quant["model_bytes"]["int8"],
              FPScore=f"{100*test['fp32']['balanced_accuracy']:.2f}", IntScore=f"{100*test['int8']['balanced_accuracy']:.2f}",
              DatasetHash=quant["dataset_sha256"], SplitHash=hashlib.sha256((base_dir / "split.csv").read_bytes()).hexdigest())
for key in ("DatasetHash", "SplitHash"):
    digest = values[key]
    values[key] = r"\texttt{" + r"\allowbreak{}".join(digest[i:i+16] for i in range(0, len(digest), 16)) + "}"
values["MatrixRows"] = "".join(label + " & " + " & ".join(str(counts[label,p]) for p in labels) + r" \\" + "\n" for label in labels)
values["SoftwareVersions"] = ", ".join(f"{key} {val}" for key, val in base["versions"].items() if key in {"python","torch","numpy","pandas","sklearn"})
(here / "nilai.tex").write_text("".join(r"\newcommand{\%s}{%s}" % entry + "\n" for entry in values.items()), encoding="utf-8")
with (here / "dat/replay.dat").open("w", encoding="utf-8") as out:
    out.write(f"# run_id={run_id}\n# started={run['started_at_server']}\n# completed={run['completed_at_server']}\n")
    out.write("# urutan confidence_pct inferensi_ms heap_byte galat_gas_utama_ppm\n")
    for index,row in enumerate(rows, start=1):
        fields = json.loads(row["other_json"])
        values = (index, None if row["confidence"] is None else 100 * row["confidence"],
                  None if row["inference_us"] is None else row["inference_us"] / 1000,
                  row["free_heap_bytes"], fields.get("err_gas1_ppm"))
        out.write(" ".join("NA" if v is None else str(v) for v in values) + "\n")
