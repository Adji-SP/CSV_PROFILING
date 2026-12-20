# E-nose training and evaluation

Train and test the dynamic gas model on a laptop before adapting it to the
ESP32-S3. This experiment uses separate CO and methane models. Each takes 63
seconds of readings from all 16 sensors and estimates the primary gas and
ethylene setpoints in ppm, plus two gas-presence labels. The Rust firmware
example still uses its existing six-class MLP.

## Run on Windows

From the repository root, use the Python environment where the requirements
are installed. The commands below use the Windows Python launcher.

```powershell
py -3 -m pip install -r .\enose-ml\requirements.txt
$archive = 'E:\download\gas+sensor+array+under+dynamic+gas+mixtures.zip'
py -3 .\enose-ml\main.py $archive --epochs 35 --output enose-ml/results/benchmark
py -3 .\enose-ml\verify.py enose-ml/results/benchmark
py -3 .\enose-ml\report.py enose-ml/results/benchmark
py -3 -m unittest discover -s enose-ml
```

The script reads the ZIP in chunks. For a quick trial add `--experiment co
--methods A --epochs 2` and choose a fresh output directory. Each run refuses to
overwrite an existing experiment. Use `--seed 123` or `--seed 2026` and a separate
output folder to measure variability. `--device cuda` requires CUDA-enabled PyTorch.

## What each split measures

- **A** holds out the later portion of each recording chronologically.
- **B** assigns whole 600-second groups while minimizing gas-class imbalance.
- **C** holds out whole groups containing high primary-gas targets. The default
  thresholds are 533.33 ppm CO and 243.33 ppm methane. Use `--threshold` to override.

All methods reserve the same final block per recording as an internal reference
set. The pipeline removes a 60-second buffer at partition boundaries and builds
each window entirely within one partition. Medians, IQRs and concentration scales
come from training data. Validation selects the TCN checkpoint. Compare models
on the common reference set when comparing across protocols. It comes from the
same recording, so it provides an internal test of generalization.

Each experiment writes the split manifest, checkpoint, training history,
prediction CSVs, metrics JSON, charts and reference inference vectors. The
verification command checks test windows against the manifest and reloads each
checkpoint on CPU to reproduce its saved reference predictions.

## Before embedding

Run one saved held-out vector through the checkpoint:

```powershell
$run = 'enose-ml/results/benchmark/co/A-seed42'
py -3 .\enose-ml\infer.py "$run/model.pt" "$run/test_reference_vector.npz" --experiment co
```

For your own samples, supply a float array of shape `[N, 63, 16]` in a
`.npy` file. The values are 1 Hz sensor averages in channel order S1 to S16.
Use the matching CO or methane checkpoint.

Use a saved `*_reference_vector.npz` to verify preprocessing and predictions in
the eventual Rust implementation. The report lists weight and input-buffer
sizes. Peak working RAM, flash use, and inference latency require measurements
with the selected embedded runtime and board. Concentrations here are programmed
setpoints from the dataset. Treat the models as research prototypes.

This first benchmark covers chronological, grouped and high-concentration
holdouts, a compact TCN, and a ridge/logistic baseline. Interior-concentration
holdout, other architectures, sensor ablation, broad tuning, and embedded export
remain separate experiments.

## INT8 laptop benchmark

Convert a completed run using training-only calibration. The script evaluates
both formats on the original test and reference timestamps and writes paired
CSV predictions, metrics JSON, model sizes and two reloadable TorchScript files.

```powershell
$run = 'enose-ml/results/benchmark/co/B-seed42'
$out = 'enose-ml/results/quantized/co/B-seed42'
py -3 .\enose-ml\quantize.py $archive $run --output $out
py -3 .\enose-ml\infer.py "$out/model-int8.ts" "$out/test_reference_vector.npz" --experiment co
```

Use a fresh output folder when rerunning. For methane use the methane run and
`--experiment methane`. This is x86 post-training quantization with INT8 weights
and quantized activations on supported operators. Sensor normalization and ppm
rescaling use floats. The TorchScript packages are for laptop verification.
ESP32 deployment requires a target-compatible export and numerical verification
on the board.

## Compare two ESP32-S3 boards over OTA

The comparison uses one CO checkpoint and the same 32 held-out input windows
on both boards. FP32 stores float weights. INT8-weights stores signed 8-bit
weights with per-output scales and uses float arithmetic. This measures a
portable weight-compression approach distinct from the x86 INT8 experiment.

1. Confirm both boards have fresh OTA heartbeats and distinct OTA and MQTT
   identities. The server's managed build takes its target identity from
   `.env`. Build separately with the credential pair of the intended board.
   Keep each board's working credentials and use a new firmware version.
2. Upload the two ZIPs from `results/ota-comparison` under OTA Firmware.
   Deploy the FP32 build to the first board and INT8-weights to the second.
3. In Reporting, select each device and press **Run on ESP32**. Once both
   runs are complete, export their Results CSV files.
4. Compare paired predictions and measured board latency:

```powershell
py -3 .\enose-ml\compare_ota.py .\fp32-results.csv .\int8-results.csv
```

Rebuild the pair with `export_ota.py` using the dataset ZIP, the benchmark run
directory and a fresh output directory as positional arguments. For a fairer
latency comparison, repeat with the variants swapped between boards.
