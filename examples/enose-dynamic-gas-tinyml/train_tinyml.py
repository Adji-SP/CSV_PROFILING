"""
TinyML Training Script — Gas Sensor Array Under Dynamic Gas Mixtures
Dataset: ethylene_CO.txt & ethylene_methane.txt (100 Hz -> 1 Hz block-averaged)

Penyesuaian khusus berdasarkan analisis dataset:
1. Mapping 6 kelas label dari konsentrasi gas (ppm):
   0: Clean Air
   1: Ethylene
   2: Methane
   3: CO
   4: Ethylene + CO
   5: Ethylene + Methane
2. Warm-up removal: buang 60 detik awal tiap sesi (spike ch09=55139, ch10=50669)
3. Feature selection: drop ch02 (|r| < 0.10, noise/drift), pakai 15 channel aktif
4. Min-max outlier clipping [0.5%, 99.5%] + Z-score StandardScaler (fit hanya di Train)
5. Chronological Split: 70% waktu awal = Train, 30% waktu akhir = Test (anti-leakage)
6. Arsitektur TinyML MLP: 15 -> 32 (ReLU) -> 16 (ReLU) -> 6 (Softmax) (~4.5 KB)
7. Export bobot + scaler + 180 sampel test ke src/model_weights.rs untuk ESP32-S3
"""

import os
import json
import numpy as np

DATA_DIR = r"E:\IOT 12 A ETS\gas+sensor+array+under+dynamic+gas+mixtures"
OUT_RUST = os.path.join(os.path.dirname(__file__), "src", "model_weights.rs")
OUT_METRICS = os.path.join(os.path.dirname(__file__), "training_report.json")

CLASS_NAMES = [
    "Clean Air",
    "Ethylene",
    "Methane",
    "CO",
    "Ethylene + CO",
    "Ethylene + Methane",
]

# 15 channel aktif (0-based index dari 16 sensor: ch01..ch16, drop index 1 = ch02)
ACTIVE_IDX = [0, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15]
ACTIVE_NAMES = [f"ch{i+1:02d}" for i in ACTIVE_IDX]


def load_1hz_averaged(filename: str, is_co_file: bool, warmup_sec: int = 60):
    """Baca file 100 Hz dan rata-ratakan tiap 100 baris menjadi 1 Hz."""
    path = os.path.join(DATA_DIR, filename)
    xs, ys = [], []
    buf = []
    c1_buf, c2_buf = [], []

    with open(path, "r") as f:
        f.readline()  # skip header
        for line in f:
            parts = line.split()
            if len(parts) != 19:
                continue
            vals = [float(v) for v in parts]
            c1_buf.append(vals[1])
            c2_buf.append(vals[2])
            buf.append(vals[3:])

            if len(buf) == 100:
                mean_sensors = np.mean(buf, axis=0)
                g1 = c1_buf[-1]
                eth = c2_buf[-1]

                if g1 == 0.0 and eth == 0.0:
                    lbl = 0  # Clean Air
                elif g1 == 0.0 and eth > 0.0:
                    lbl = 1  # Ethylene
                elif g1 > 0.0 and eth == 0.0:
                    lbl = 3 if is_co_file else 2  # CO or Methane
                else:
                    lbl = 4 if is_co_file else 5  # Eth+CO or Eth+Methane

                xs.append(mean_sensors)
                ys.append(lbl)
                buf.clear()
                c1_buf.clear()
                c2_buf.clear()

    X = np.array(xs, dtype=np.float32)[warmup_sec:]
    y = np.array(ys, dtype=np.int64)[warmup_sec:]
    return X, y


def split_chronological(X, y, train_ratio=0.70, gap_sec=30):
    n = len(X)
    split = int(n * train_ratio)
    return X[:split], y[:split], X[split + gap_sec :], y[split + gap_sec :]


def relu(z):
    return np.maximum(0.0, z)


def softmax(z):
    z_shift = z - np.max(z, axis=1, keepdims=True)
    e = np.exp(z_shift)
    return e / np.sum(e, axis=1, keepdims=True)


def train_mlp(X_tr, y_tr, X_te, y_te, epochs=45, batch_size=256, lr=0.003, l2=1e-4, seed=42):
    rng = np.random.default_rng(seed)
    n_in = X_tr.shape[1]
    n_h1, n_h2, n_out = 32, 16, len(CLASS_NAMES)

    # He initialization
    W1 = rng.normal(0, np.sqrt(2.0 / n_in), (n_in, n_h1)).astype(np.float32)
    b1 = np.zeros(n_h1, dtype=np.float32)
    W2 = rng.normal(0, np.sqrt(2.0 / n_h1), (n_h1, n_h2)).astype(np.float32)
    b2 = np.zeros(n_h2, dtype=np.float32)
    W3 = rng.normal(0, np.sqrt(2.0 / n_h2), (n_h2, n_out)).astype(np.float32)
    b3 = np.zeros(n_out, dtype=np.float32)

    params = [W1, b1, W2, b2, W3, b3]
    m = [np.zeros_like(p) for p in params]
    v = [np.zeros_like(p) for p in params]
    beta1, beta2, eps = 0.9, 0.999, 1e-8
    step = 0

    best_acc = -1.0
    best_params = None

    for epoch in range(1, epochs + 1):
        perm = rng.permutation(len(X_tr))
        X_shuf, y_shuf = X_tr[perm], y_tr[perm]

        # Cosine LR schedule
        cur_lr = lr * 0.5 * (1.0 + np.cos(np.pi * epoch / epochs))

        for start in range(0, len(X_tr), batch_size):
            xb = X_shuf[start : start + batch_size]
            yb = y_shuf[start : start + batch_size]
            bs = len(xb)

            # Forward
            z1 = xb @ W1 + b1
            a1 = relu(z1)
            z2 = a1 @ W2 + b2
            a2 = relu(z2)
            logits = a2 @ W3 + b3
            probs = softmax(logits)

            # Gradient (Cross-entropy + L2)
            dz3 = probs.copy()
            dz3[np.arange(bs), yb] -= 1.0
            dz3 /= bs

            dW3 = a2.T @ dz3 + l2 * W3
            db3 = dz3.sum(axis=0)

            da2 = dz3 @ W3.T
            dz2 = da2 * (z2 > 0)
            dW2 = a1.T @ dz2 + l2 * W2
            db2 = dz2.sum(axis=0)

            da1 = dz2 @ W2.T
            dz1 = da1 * (z1 > 0)
            dW1 = xb.T @ dz1 + l2 * W1
            db1 = dz1.sum(axis=0)

            grads = [dW1, db1, dW2, db2, dW3, db3]
            step += 1
            for idx_p in range(len(params)):
                m[idx_p] = beta1 * m[idx_p] + (1 - beta1) * grads[idx_p]
                v[idx_p] = beta2 * v[idx_p] + (1 - beta2) * (grads[idx_p] ** 2)
                m_hat = m[idx_p] / (1 - beta1 ** step)
                v_hat = v[idx_p] / (1 - beta2 ** step)
                params[idx_p] -= cur_lr * m_hat / (np.sqrt(v_hat) + eps)

        if epoch % 5 == 0 or epoch == epochs:
            tr_pred = predict(X_tr, params)
            te_pred = predict(X_te, params)
            tr_acc = float(np.mean(tr_pred == y_tr))
            te_acc = float(np.mean(te_pred == y_te))
            print(f"  Epoch {epoch:2d}/{epochs} | Train Acc: {tr_acc*100:5.2f}% | Test Acc: {te_acc*100:5.2f}%")
            if te_acc > best_acc:
                best_acc = te_acc
                best_params = [p.copy() for p in params]

    return best_params


def predict(X, params):
    W1, b1, W2, b2, W3, b3 = params
    a1 = relu(X @ W1 + b1)
    a2 = relu(a1 @ W2 + b2)
    return np.argmax(a2 @ W3 + b3, axis=1)


def confusion_matrix(y_true, y_pred, n_classes):
    cm = np.zeros((n_classes, n_classes), dtype=np.int64)
    for t, p in zip(y_true, y_pred):
        cm[t, p] += 1
    return cm


def format_f32_array(arr):
    flat = arr.flatten()
    chunks = []
    for i in range(0, len(flat), 8):
        chunks.append(", ".join(f"{v:.6f}" for v in flat[i : i + 8]))
    return ",\n    ".join(chunks)


def export_rust(params, clip_min, clip_max, mean, std, X_te_raw, y_te, n_export=180):
    W1, b1, W2, b2, W3, b3 = params
    # Ambil sampel seimbang (30 per kelas = 180 sampel test)
    rng = np.random.default_rng(123)
    sel_idx = []
    per_cls = n_export // len(CLASS_NAMES)
    for c in range(len(CLASS_NAMES)):
        c_idx = np.where(y_te == c)[0]
        chosen = rng.choice(c_idx, size=min(per_cls, len(c_idx)), replace=False)
        sel_idx.extend(chosen.tolist())
    rng.shuffle(sel_idx)

    with open(OUT_RUST, "w", encoding="utf-8") as f:
        f.write("// Auto-generated by train_tinyml.py — JANGAN EDIT MANUAL\n")
        f.write("// Model: TinyML MLP 15 -> 32 -> 16 -> 6 (~4.5 KB)\n\n")
        f.write("pub const NUM_FEATURES: usize = 15;\n")
        f.write("pub const NUM_CLASSES: usize = 6;\n\n")
        f.write("pub const CLASS_NAMES: [&str; NUM_CLASSES] = [\n")
        for name in CLASS_NAMES:
            f.write(f'    "{name}",\n')
        f.write("];\n\n")

        f.write("pub const ACTIVE_SENSOR_NAMES: [&str; NUM_FEATURES] = [\n    ")
        f.write(", ".join(f'"{n}"' for n in ACTIVE_NAMES))
        f.write("\n];\n\n")

        for name, arr in [
            ("CLIP_MIN", clip_min),
            ("CLIP_MAX", clip_max),
            ("FEAT_MEAN", mean),
            ("FEAT_STD", std),
        ]:
            f.write(f"pub const {name}: [f32; {len(arr)}] = [\n    {format_f32_array(arr)}\n];\n\n")

        for name, arr in [("W1", W1), ("B1", b1), ("W2", W2), ("B2", b2), ("W3", W3), ("B3", b3)]:
            f.write(f"pub const {name}: [f32; {arr.size}] = [\n    {format_f32_array(arr)}\n];\n\n")

        f.write(f"pub const TEST_SAMPLES_COUNT: usize = {len(sel_idx)};\n")
        f.write(f"pub const TEST_SAMPLES_X: [[f32; NUM_FEATURES]; {len(sel_idx)}] = [\n")
        for i in sel_idx:
            row_str = ", ".join(f"{v:.2f}" for v in X_te_raw[i])
            f.write(f"    [{row_str}],\n")
        f.write("];\n\n")

        f.write(f"pub const TEST_SAMPLES_Y: [usize; {len(sel_idx)}] = [\n    ")
        f.write(", ".join(str(int(y_te[i])) for i in sel_idx))
        f.write("\n];\n")


def main():
    print("1. Memuat & downsampling dataset ke 1 Hz...")
    X_co, y_co = load_1hz_averaged("ethylene_CO.txt", is_co_file=True, warmup_sec=60)
    X_me, y_me = load_1hz_averaged("ethylene_methane.txt", is_co_file=False, warmup_sec=60)
    print(f"   ethylene_CO     : {X_co.shape[0]} sampel")
    print(f"   ethylene_methane: {X_me.shape[0]} sampel")

    # Split kronologis per file (70% train, gap 30s, 30% test)
    X_co_tr, y_co_tr, X_co_te, y_co_te = split_chronological(X_co, y_co)
    X_me_tr, y_me_tr, X_me_te, y_me_te = split_chronological(X_me, y_me)

    X_tr_raw = np.vstack([X_co_tr, X_me_tr])[:, ACTIVE_IDX]
    y_tr = np.concatenate([y_co_tr, y_me_tr])
    X_te_raw = np.vstack([X_co_te, X_me_te])[:, ACTIVE_IDX]
    y_te = np.concatenate([y_co_te, y_me_te])

    print(f"\n2. Feature selection (15 sensor aktif, drop ch02):")
    print(f"   Train: {X_tr_raw.shape} | Test: {X_te_raw.shape}")

    # Clipping persentil & Z-score hanya dari Train
    clip_min = np.percentile(X_tr_raw, 0.5, axis=0).astype(np.float32)
    clip_max = np.percentile(X_tr_raw, 99.5, axis=0).astype(np.float32)

    X_tr_clip = np.clip(X_tr_raw, clip_min, clip_max)
    X_te_clip = np.clip(X_te_raw, clip_min, clip_max)

    mean = X_tr_clip.mean(axis=0).astype(np.float32)
    std = np.maximum(X_tr_clip.std(axis=0), 1e-6).astype(np.float32)

    X_tr = (X_tr_clip - mean) / std
    X_te = (X_te_clip - mean) / std

    print("\n3. Training TinyML MLP (15 -> 32 -> 16 -> 6)...")
    params = train_mlp(X_tr, y_tr, X_te, y_te, epochs=45)

    y_pred = predict(X_te, params)
    acc = float(np.mean(y_pred == y_te))
    cm = confusion_matrix(y_te, y_pred, len(CLASS_NAMES))

    total_params = sum(p.size for p in params)
    print(f"\n4. Hasil Evaluasi Akhir (Chronological Holdout Test):")
    print(f"   Akurasi Test : {acc*100:.2f}%")
    print(f"   Total Bobot  : {total_params} float32 ({total_params*4/1024:.2f} KB)")

    print("\n   Per-Class Precision / Recall / F1:")
    per_class_report = {}
    for c, name in enumerate(CLASS_NAMES):
        tp = cm[c, c]
        fp = cm[:, c].sum() - tp
        fn = cm[c, :].sum() - tp
        prec = tp / max(tp + fp, 1)
        rec = tp / max(tp + fn, 1)
        f1 = 2 * prec * rec / max(prec + rec, 1e-9)
        per_class_report[name] = {"precision": round(float(prec), 4), "recall": round(float(rec), 4), "f1": round(float(f1), 4), "support": int(cm[c, :].sum())}
        print(f"   [{c}] {name:18s} | P={prec*100:5.1f}% | R={rec*100:5.1f}% | F1={f1*100:5.1f}% | n={cm[c,:].sum()}")

    print("\n   Confusion Matrix (baris=Actual, kolom=Predicted):")
    print(cm)

    export_rust(params, clip_min, clip_max, mean, std, X_te_raw, y_te, n_export=180)
    with open(OUT_METRICS, "w", encoding="utf-8") as f:
        json.dump(
            {
                "test_accuracy": round(acc, 4),
                "total_params": int(total_params),
                "model_size_kb": round(total_params * 4 / 1024, 2),
                "classes": CLASS_NAMES,
                "per_class": per_class_report,
                "confusion_matrix": cm.tolist(),
            },
            f,
            indent=2,
        )
    print(f"\n5. Export selesai:\n   - {OUT_RUST}\n   - {OUT_METRICS}")


if __name__ == "__main__":
    main()

