"""Read one recording at a time and partition before constructing windows."""
from pathlib import Path
import zipfile

import numpy as np
import pandas as pd
from scipy.spatial.distance import jensenshannon
from scipy.stats import wasserstein_distance

FILES = {"co": "ethylene_CO.txt", "methane": "ethylene_methane.txt"}
WINDOW = 63


def load(archive, experiment):
    sums, counts, targets = [], [], []
    previous = None
    stats = dict(rows=0, columns=19, duplicate_timestamps=0, adjacent_duplicate_rows=0,
                 gaps=0, negative_sensors=[0]*16)
    mins, maxs = np.full(18, np.inf), np.full(18, -np.inf)
    first = last = None
    with zipfile.ZipFile(archive) as z, z.open(FILES[experiment]) as f:
        for chunk in pd.read_csv(f, sep=r"\s+", skiprows=1, header=None, chunksize=200_000):
            a = chunk.to_numpy(dtype=np.float64)
            if a.shape[1] != 19 or not np.isfinite(a).all():
                raise ValueError("Expected 19 finite columns in every observation")
            t = a[:, 0]
            delta = np.diff(t, prepend=previous[0] if previous is not None else t[0] - .01)
            if np.any(delta < 0) or np.any(a[:, 1:3] < 0):
                raise ValueError("Timestamps must be ordered and setpoints nonnegative")
            stats["rows"] += len(a)
            stats["duplicate_timestamps"] += int(np.sum(delta == 0))
            stats["gaps"] += int(np.sum(delta > .015))
            stats["adjacent_duplicate_rows"] += int(np.sum(np.all(a[1:] == a[:-1], axis=1)))
            if previous is not None and np.array_equal(previous, a[0]):
                stats["adjacent_duplicate_rows"] += 1
            stats["negative_sensors"] = (np.asarray(stats["negative_sensors"]) + np.sum(a[:, 3:] < 0, axis=0)).tolist()
            mins = np.minimum(mins, a[:, 1:].min(0))
            maxs = np.maximum(maxs, a[:, 1:].max(0))
            first = t[0] if first is None else first
            last, previous = t[-1], a[-1].copy()
            sec = np.floor(t).astype(int)
            edges = np.r_[0, np.flatnonzero(np.diff(sec)) + 1]
            end = np.r_[edges[1:] - 1, len(t) - 1]
            sums.append(pd.DataFrame(np.add.reduceat(a[:, 3:], edges, axis=0), index=sec[edges]))
            counts.append(pd.Series(end - edges + 1, index=sec[edges]))
            targets.append(pd.DataFrame(a[end, 1:3], index=sec[edges]))
    x = pd.concat(sums).groupby(level=0).sum()
    count = pd.concat(counts).groupby(level=0).sum()
    x = x.div(count, axis=0)
    y = pd.concat(targets).groupby(level=0).last().reindex(x.index)
    stats.update(duration_seconds=float(last-first), effective_hz=float((stats["rows"]-1)/(last-first)),
                 raw_min=mins.tolist(), raw_max=maxs.tolist(), missing_values=0,
                 setpoint_levels=[np.unique(y[i]).tolist() for i in range(2)],
                 sensor_mean_1hz=x.mean().tolist(), sensor_std_1hz=x.std().tolist(),
                 sensor_median_1hz=x.median().tolist(),
                 sensor_iqr_1hz=(x.quantile(.75)-x.quantile(.25)).tolist())
    return x.index.to_numpy(), x.to_numpy(np.float32), y.to_numpy(np.float32), stats


def classes(y):
    return (y[:, 0] > 0).astype(int)*2 + (y[:, 1] > 0)


def split(t, y, method, seed, group_seconds, embargo, threshold):
    group = (t - t[0]) // group_seconds
    groups = np.unique(group)
    # Reserve the same final block across every protocol and seed.
    reference, candidates = groups[-max(1, len(groups)//10):], groups[:-max(1, len(groups)//10)]
    rng = np.random.default_rng(seed)
    if method == "B":
        hist = np.array([np.bincount(classes(y[group == g]), minlength=4) for g in candidates])
        overall = hist.sum(0) / hist.sum()
        best = float("inf")
        for _ in range(128):
            order = rng.permutation(len(candidates))
            blocks = np.split(order, [int(len(order)*.70), int(len(order)*.85)])
            score = sum(np.abs(hist[b].sum(0)/hist[b].sum()-overall).sum() for b in blocks)
            if score < best:
                best, partitions = score, [candidates[b] for b in blocks]
    elif method == "C":
        excluded = np.unique(group[y[:, 0] >= threshold])
        eligible = candidates[~np.isin(candidates, excluded)]
        cut = int(len(eligible)*.82)
        partitions = [eligible[:cut], eligible[cut:], candidates[np.isin(candidates, excluded)]]
    else:
        partitions = np.split(candidates, [int(len(candidates)*.70), int(len(candidates)*.85)])
    owner = np.full(len(t), -1, dtype=int)
    for index, members in enumerate([*partitions, reference]):
        owner[np.isin(group, members)] = index
    boundaries = np.flatnonzero(np.diff(owner)) + 1
    for b in boundaries:
        owner[(t >= t[b]-embargo) & (t < t[b]+embargo)] = -1
    return group, owner


def windows(t, x, y, owner, partition, stride):
    selected = np.flatnonzero(owner == partition)
    cuts = np.flatnonzero((np.diff(selected) != 1) | (np.diff(t[selected]) != 1)) + 1
    ends = np.concatenate([block[WINDOW-1::stride] for block in np.split(selected, cuts)])
    if not len(ends):
        raise ValueError(f"No complete windows for partition {partition}")
    indices = ends[:, None] - np.arange(WINDOW-1, -1, -1)
    assert np.all(owner[indices] == partition)
    assert np.all(t[ends]-t[indices[:, 0]] == WINDOW-1)
    return x[indices], y[ends], t[ends]


def distributions(train, test):
    a, b = [np.bincount(classes(y), minlength=4)/len(y) for y in (train, test)]
    return {"class_tvd": float(np.abs(a-b).sum()/2), "train_classes": a.tolist(),
            "test_classes": b.tolist(), "ppm_wasserstein": [float(wasserstein_distance(x,z)) for x,z in zip(train.T,test.T)],
            "joint_js_divergence": float(jensenshannon(*[
                np.bincount(i, minlength=levels) for i in _joint(train, test)
            ])**2) if (levels := len(np.unique(np.vstack((train,test)),axis=0))) else 0}


def _joint(train, test):
    _, indices = np.unique(np.vstack((train, test)), axis=0, return_inverse=True)
    return np.split(indices, [len(train)])
