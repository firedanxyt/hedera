#!/usr/bin/env python3
"""Hyperliquid HBAR perp taker fills from s3://hl-mainnet-node-data/node_fills_by_block/hourly/YYYYMMDD/H.lz4 (requester pays;
same region as the box -> no transfer charge). Streams each hour (zstd -d --format=lz4), keeps coin == "HBAR" fills with crossed=true
(the aggressor side, one per trade), writes data/cex/hl_perp/YYYY-MM-DD.npz (ts s, px, qty HBAR, side +1 buy aggressor) like fetch_cex.
Prints per hour: taker fills, HBAR volume, VWAP; per day a summary. Resumable (skips days already written).
usage: hlfills.py YYYYMMDD ..."""
import sys, os, json, subprocess, time, datetime as dt
import boto3
import numpy as np
s3 = boto3.client("s3", region_name="ap-northeast-1"); B = "hl-mainnet-node-data"
OUT = "data/cex/hl_perp"; os.makedirs(OUT, exist_ok=True)
for day in sys.argv[1:]:
    iso = f"{day[:4]}-{day[4:6]}-{day[6:]}"; fn = f"{OUT}/{iso}.npz"
    if os.path.exists(fn): print(f"{iso} exists, skip", flush=True); continue
    T, P, Q, S = [], [], [], []; t0 = time.time()
    for h in range(24):
        try: o = s3.get_object(Bucket=B, Key=f"node_fills_by_block/hourly/{day}/{h}.lz4", RequestPayer="requester")
        except Exception as e: print(f"{iso} h{h:02d} MISSING {e}", flush=True); continue
        pr = subprocess.Popen(["zstd", "-d", "--format=lz4", "-c"], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        import threading
        def feed():
            for ch in o["Body"].iter_chunks(1 << 20): pr.stdin.write(ch)
            pr.stdin.close()
        th = threading.Thread(target=feed); th.start(); n = 0; v = 0.0; pv = 0.0
        for line in pr.stdout:
            if b'"coin":"HBAR"' not in line: continue
            for u, f in json.loads(line)["events"]:
                if f["coin"] != "HBAR" or not f["crossed"]: continue
                px, sz = float(f["px"]), float(f["sz"])
                T.append(f["time"] / 1e3); P.append(px); Q.append(sz); S.append(1.0 if f["side"] == "B" else -1.0)
                n += 1; v += sz; pv += sz * px
        th.join(); pr.wait()
        print(f"{iso} h{h:02d}: {n} taker fills, {v:,.0f} HBAR (${pv:,.0f}), vwap {pv/max(v,1):.5f}  [{time.time()-t0:.0f}s]", flush=True)
    o_ = np.argsort(T, kind="stable")
    np.savez(fn, ts=np.array(T)[o_], px=np.array(P)[o_], qty=np.array(Q)[o_], side=np.array(S)[o_])
    print(f"== {iso}: {len(T)} taker fills, ${sum(p*q for p,q in zip(P,Q)):,.0f} -> {fn}", flush=True)
