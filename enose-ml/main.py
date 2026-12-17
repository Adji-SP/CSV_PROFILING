"""Train without firmware or dashboard dependencies."""
import argparse
import hashlib
import json
from pathlib import Path
import platform

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
import torch
from sklearn.linear_model import Ridge, LogisticRegression
from sklearn.metrics import accuracy_score, balanced_accuracy_score, classification_report, confusion_matrix, r2_score

from model import TCN, predict, restore
from pipeline import FILES, classes, distributions, load, split, windows


def scores(y, ppm, labels):
    true = classes(y)
    pred = 2*labels[:,0].astype(int)+labels[:,1]
    err = ppm-y
    return dict(accuracy=accuracy_score(true,pred), balanced_accuracy=balanced_accuracy_score(true,pred),
                classification=classification_report(true,pred,labels=[0,1,2,3],zero_division=0,output_dict=True),
                confusion_matrix=confusion_matrix(true,pred,labels=[0,1,2,3]).tolist(),
                mae_ppm=np.abs(err).mean(0).tolist(), rmse_ppm=np.sqrt((err**2).mean(0)).tolist(),
                bias_ppm=err.mean(0).tolist(), r2=r2_score(y,ppm,multioutput="raw_values").tolist())


def train(args, experiment, method, dataset):
    torch.manual_seed(args.seed)
    t,x,y,stats = dataset
    threshold = args.threshold if args.threshold is not None else {"co":533.33,"methane":243.33}[experiment]
    group, owner = split(t,y,method,args.seed,args.group_seconds,args.embargo,threshold)
    folds = [windows(t,x,y,owner,i,5 if i<2 else 1) for i in range(4)]
    out = args.output / experiment / f"{method}-seed{args.seed}"
    out.mkdir(parents=True, exist_ok=False)
    pd.DataFrame({"second":t,"group":group,"partition":owner}).to_csv(out/"split.csv",index=False)
    fit = x[owner == 0]
    median = torch.tensor(np.median(fit,axis=0))
    q = np.percentile(fit,[25,75],axis=0)
    iqr = torch.tensor(np.maximum(q[1]-q[0],1e-6),dtype=torch.float32)
    scale = torch.tensor(np.maximum(folds[0][1].max(0),1))
    model = TCN().to(args.device)
    opt = torch.optim.AdamW(model.parameters(),lr=.001,weight_decay=.0001)
    history = []
    best = np.inf
    no_improvement = 0

    def loss(a,b):
        a = ((torch.from_numpy(a)-median)/iqr).to(args.device)
        ppm = (torch.from_numpy(b)/scale).to(args.device)
        presence = torch.from_numpy((b>0).astype(np.float32)).to(args.device)
        o = model(a)
        return (torch.nn.functional.huber_loss(o[:,:2],ppm)
                + .05*torch.nn.functional.binary_cross_entropy_with_logits(o[:,2:],presence))

    training, target, _ = folds[0]
    validation, validation_target, _ = folds[1]
    for epoch in range(1,args.epochs+1):
        model.train()
        train_total = 0
        for idx in torch.randperm(len(target)).split(128):
            opt.zero_grad()
            value = loss(training[idx],target[idx])
            value.backward()
            opt.step()
            train_total += value.item()*len(idx)
        model.eval()
        with torch.no_grad():
            val = sum(loss(validation[i:i+128],validation_target[i:i+128]).item()
                      *len(validation_target[i:i+128]) for i in range(0,len(validation),128))/len(validation)
        history.append((epoch,train_total/len(target),val))
        if val < best:
            best = val
            no_improvement = 0
            torch.save(dict(weights=model.state_dict(),median=median,iqr=iqr,ppm_scale=scale,
                            experiment=experiment,epoch=epoch),out/"model.pt")
        else:
            no_improvement += 1
            if no_improvement >= 8:
                break

    model, checkpoint = restore(out/"model.pt",experiment)
    history = pd.DataFrame(history,columns=["epoch","train_loss","validation_loss"])
    history.to_csv(out/"history.csv",index=False)
    ax = history.plot(x="epoch",title=f"{experiment.upper()} TCN {method} training")
    ax.set_ylabel("Multitask loss")
    for extension in ("png","svg"):
        ax.figure.savefig(out/f"loss.{extension}",bbox_inches="tight")
    plt.close(ax.figure)
    # A lightweight baseline on causal window summaries, with training-only scaling.
    def features(a):
        x = (a-median.numpy())/iqr.numpy()
        return np.concatenate((x[:,-1],x.mean(1),x.std(1),x[:,-1]-x[:,0]),axis=1)
    base = features(training)
    ridge = Ridge().fit(base,target)
    heads = [LogisticRegression(max_iter=500).fit(base,b) if len(np.unique(b))>1 else bool(b[0])
             for b in (target>0).T]
    report = dict(dataset=stats, method=method, seed=args.seed, epochs_requested=args.epochs,
                  best_epoch=checkpoint["epoch"], experiment=experiment, embargo=args.embargo,
                  group_seconds=args.group_seconds, threshold_ppm=threshold, device=args.device,
                  windows=[len(f[1]) for f in folds], parameters=sum(p.numel() for p in model.parameters()),
                  weights_bytes=sum(p.numel()*p.element_size() for p in model.parameters()),
                  input_buffer_bytes=63*16*4, dataset_sha256=args.digest,
                  versions=dict(python=platform.python_version(),torch=torch.__version__,numpy=np.__version__,
                                pandas=pd.__version__), evaluations={})
    for name,(a,b,seconds) in zip(("test","reference"),folds[2:]):
        ppm,presence = predict(model,checkpoint,a)
        np.savez(out/f"{name}_reference_vector.npz",window=a[:1],ppm=ppm[:1],presence=presence[:1])
        f = features(a)
        base_presence = np.column_stack([np.full(len(f),h) if isinstance(h,bool) else h.predict(f) for h in heads])
        report["evaluations"][name] = dict(tcn=scores(b,ppm,presence),
            baseline=scores(b,ridge.predict(f).clip(min=0),base_presence),
            distribution=distributions(target,b))
        pd.DataFrame(dict(second=seconds,actual_primary_ppm=b[:,0],actual_ethylene_ppm=b[:,1],
                          predicted_primary_ppm=ppm[:,0],predicted_ethylene_ppm=ppm[:,1],
                          actual_class=classes(b),predicted_class=presence[:,0].astype(int)*2+presence[:,1])
                     ).to_csv(out/f"{name}_predictions.csv",index=False)
        fig, ax = plt.subplots()
        ax.scatter(b[:,0],ppm[:,0],s=2,alpha=.2)
        ax.set(xlabel=f"Actual {experiment} setpoint (ppm)",ylabel="Predicted setpoint (ppm)",
               title=f"TCN {method} / {name}")
        for extension in ("png","svg"):
            fig.savefig(out/f"{name}_ppm.{extension}",bbox_inches="tight")
        plt.close(fig)
    (out/"metrics.json").write_text(json.dumps(report,indent=2),encoding="utf8")
    print(f"Completed {out}",flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive",type=Path)
    parser.add_argument("--output",type=Path,default=Path(__file__).parent/"results")
    parser.add_argument("--experiment",choices=[*FILES,"both"],default="both")
    parser.add_argument("--methods",nargs="+",choices=["A","B","C"],default=["A","B","C"])
    parser.add_argument("--epochs",type=int,default=35)
    parser.add_argument("--seed",type=int,default=42)
    parser.add_argument("--group-seconds",type=int,default=600)
    parser.add_argument("--embargo",type=int,default=60)
    parser.add_argument("--threshold",type=float)
    parser.add_argument("--device",choices=["cpu","cuda"],default="cpu")
    parser.add_argument("--threads",type=int,default=4)
    args = parser.parse_args()
    if args.epochs < 1 or args.threads < 1 or args.embargo < 0 or args.group_seconds < 63+2*args.embargo:
        parser.error("Use positive epochs/threads and groups large enough for the window and embargo")
    torch.set_num_threads(args.threads)
    with args.archive.open("rb") as f:
        args.digest = hashlib.file_digest(f,"sha256").hexdigest() if hasattr(hashlib,"file_digest") else digest(f)
    for experiment in FILES if args.experiment=="both" else (args.experiment,):
        print(f"Reading {experiment} recording",flush=True)
        dataset = load(args.archive,experiment)
        for method in args.methods:
            train(args,experiment,method,dataset)


def digest(file):
    sha = hashlib.sha256()
    for block in iter(lambda:file.read(1024*1024),b""):
        sha.update(block)
    return sha.hexdigest()


if __name__ == "__main__":
    main()
