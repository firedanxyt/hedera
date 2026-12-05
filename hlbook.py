#!/usr/bin/env python3
"""Hyperliquid HBAR perp L2 book snapshots (~0.5 s) from s3://hyperliquid-archive/market_data/YYYYMMDD/H/l2Book/HBAR.lz4
(requester pays, same region as the box). Keeps top N levels per side -> data/cex/hl_book/YYYY-MM-DD.npz
(ts s, bpx/bsz/apx/asz float32 [n, N]). Prints per hour: snapshots, median spread bp, median depth within 5 bp.
usage: hlbook.py YYYYMMDD ..."""
import sys, os, json, subprocess, time
import boto3, numpy as np
N = 10; s3 = boto3.client("s3", region_name="ap-northeast-1"); OUT = "data/cex/hl_book"; os.makedirs(OUT, exist_ok=True)
for day in sys.argv[1:]:
    iso = f"{day[:4]}-{day[4:6]}-{day[6:]}"; fn = f"{OUT}/{iso}.npz"
    if os.path.exists(fn): print(f"{iso} exists", flush=True); continue
    T, BP, BS, AP, AS = [], [], [], [], []
    for h in range(24):
        try: b = s3.get_object(Bucket="hyperliquid-archive", Key=f"market_data/{day}/{h}/l2Book/HBAR.lz4", RequestPayer="requester")["Body"].read()
        except Exception as e: print(f"{iso} h{h:02d} MISSING {e}", flush=True); continue
        lines = subprocess.run(["zstd", "-d", "--format=lz4", "-c"], input=b, capture_output=True).stdout.splitlines()
        sp, dp = [], []
        for l in lines:
            d = json.loads(l)["raw"]["data"]; bids, asks = d["levels"]
            if not bids or not asks: continue
            def pad(L):
                p = [float(x["px"]) for x in L[:N]]; z = [float(x["sz"]) for x in L[:N]]
                return p + [np.nan] * (N - len(p)), z + [0.0] * (N - len(z))
            bp, bs = pad(bids); ap, as_ = pad(asks)
            T.append(d["time"] / 1e3); BP.append(bp); BS.append(bs); AP.append(ap); AS.append(as_)
            m = (bp[0] + ap[0]) / 2; sp.append((ap[0] / bp[0] - 1) * 1e4)
            dp.append(sum(p * z for p, z in zip(bp, bs) if p >= m * (1 - 5e-4)) + sum(p * z for p, z in zip(ap, as_) if p <= m * (1 + 5e-4)))
        print(f"{iso} h{h:02d}: {len(sp)} snapshots, spread p50 {np.median(sp):.2f} bp, depth within 5 bp p50 ${np.median(dp):,.0f}", flush=True)
    o = np.argsort(T, kind="stable"); f = lambda x: np.array(x, dtype=np.float32)[o]
    np.savez(fn, ts=np.array(T)[o], bpx=f(BP), bsz=f(BS), apx=f(AP), asz=f(AS))
    print(f"== {iso}: {len(T)} snapshots -> {fn}", flush=True)
