#!/usr/bin/env python3
"""Is HashPack (retail) flow in the main USDC/HBAR pool worth undercutting? One day of cached main-pool swaps:
fetch each swap tx's memo (cached to data/memo/DAY.json, resumable), class = HashPack (memo "HashPack swap") / other.
Per class: count, $, size quantiles, taker edge vs Binance spot mid at exec time and +10/+60/+300 s ($-weighted bp; LP side = -edge).
Partial results every 500 swaps.  usage: hp_markout.py DAY"""
import json, os, sys, time, base64, urllib.request, threading
from concurrent.futures import ThreadPoolExecutor
import numpy as np
import analyze as A, beat2 as B
day = sys.argv[1]; M = "https://mainnet-public.mirrornode.hedera.com"
blob, rows, ref = B.load_day(day); bn = A.load_venue("binance_spot", day)
cp = f"{A.DATA}/memo/{day}.json"; os.makedirs(os.path.dirname(cp), exist_ok=True)
memo = json.load(open(cp)) if os.path.exists(cp) else {}
ts = np.array([r[0] for r in rows]); usd = np.abs([r[1] / 1e6 for r in rows]); hb = np.array([r[2] / 1e8 for r in rows])
d = np.where(hb < 0, 1, -1); px = usd / np.abs(hb)
H = [0, 10, 60, 300]; edge = {h: d * np.log(A.at(bn, ts + h) / px) * 1e4 for h in H}
keys = [l["timestamp"] for l in sorted([l for l in blob["swaps"] if l["contract_id"] == A.MAIN], key=lambda l: (float(l["timestamp"]), l["index"]))]
assert len(keys) == len(rows)
lock = threading.Lock(); n = [0]
def get(u):
    for k in range(6):
        try: return json.load(urllib.request.urlopen(M + u, timeout=30))
        except Exception as e: print(f"  retry {k} {e}", flush=True); time.sleep(1 + k)
    return {}
def report(tag):
    cls = np.array(["HashPack" if memo.get(k, "").startswith("HashPack") else ("other" if k in memo else "?") for k in keys])
    print(f"[{day}] {tag}: {sum(k in memo for k in keys)}/{len(keys)} memos", flush=True)
    for c in ["HashPack", "other"]:
        m = cls == c
        if m.sum() == 0: continue
        w = usd[m]
        e = " ".join(f"+{h}s {np.nansum(edge[h][m]*w)/w[np.isfinite(edge[h][m])].sum():+6.1f}" for h in H)
        q = np.percentile(w, [10, 50, 90, 99])
        print(f"[{day}]   {c:8} n {m.sum():5d} ${w.sum():10,.0f} size p10/50/90/99 " + "/".join(f"{x:,.0f}" for x in q) + f" | taker edge vs Binance bp ($-wtd): {e}", flush=True)
def one(i):
    k = keys[i]
    if k in memo: return
    tx = get(f"/api/v1/transactions?timestamp={k}").get("transactions", [{}])[0]
    with lock:
        memo[k] = base64.b64decode(tx.get("memo_base64") or "").decode("utf8", "replace"); n[0] += 1
        if n[0] % 500 == 0:
            report(f"partial {n[0]}"); json.dump(memo, open(cp, "w"))
print(f"[{day}] {len(rows)} swaps, ${usd.sum():,.0f}; cached memos {len(memo)}", flush=True)
with ThreadPoolExecutor(6) as ex: list(ex.map(one, range(len(keys))))
json.dump(memo, open(cp, "w")); report("FINAL")
hp = [i for i, k in enumerate(keys) if memo.get(k, "").startswith("HashPack")]
print(f"[{day}] HashPack memos: " + str(sorted(set(memo[keys[i]] for i in hp)))[:600], flush=True)
print(f"[{day}] DONE", flush=True)
