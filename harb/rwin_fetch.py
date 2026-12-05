#!/usr/bin/env python3
"""Build lp1 replay inputs for a live-bot window (runs on the box; public APIs only).

Writes ./data/chain/DAY.json.gz (main-pool Swap logs + senders) and ./data/cex/binance_spot/DAY.npz, ./data/cex/usdtusd/DAY.npz
covering [T0, T1].  Senders come from the bot's cache (~/harb/fromcache.txt), the rest from the mirror.
Prints per Binance hour / per mirror page as it goes.
usage: rwin_fetch.py T0_unix T1_unix DAY USDT
"""
import gzip, json, os, sys, time, urllib.request
from concurrent.futures import ThreadPoolExecutor
import numpy as np

T0, T1, DAY, USDT = int(float(sys.argv[1])), int(float(sys.argv[2])), sys.argv[3], float(sys.argv[4])
M = "https://mainnet-public.mirrornode.hedera.com"; POOL = "0.0.3964804"
T3 = "0xc42079f94a6350d7e6235f29174924f928cc2ac818eb64fed8004e115fbcca67"
for d in ("data/chain", "data/cex/binance_spot", "data/cex/usdtusd"): os.makedirs(d, exist_ok=True)


def get(u, base=""):
    for k in range(8):
        try:
            return json.load(urllib.request.urlopen(urllib.request.Request(base + u, headers={"User-Agent": "Mozilla/5.0"}), timeout=30))
        except Exception as e:
            print(f"  retry {k} {e}", flush=True); time.sleep(1 + k)
    raise SystemExit(f"failed {u}")


# Binance aggTrades
ts, px, q, sd = [], [], [], []
for h0 in range(T0 * 1000, T1 * 1000, 3600_000):
    h1 = min(h0 + 3600_000, T1 * 1000); u = f"/api/v3/aggTrades?symbol=HBARUSDT&startTime={h0}&endTime={h1 - 1}&limit=1000"; n = 0
    while True:
        d = get(u, "https://api.binance.com")
        for r in d:
            if r["T"] >= h1: break
            ts.append(r["T"] / 1e3); px.append(float(r["p"])); q.append(float(r["q"])); sd.append(-1 if r["m"] else 1); n += 1
        if len(d) < 1000 or d[-1]["T"] >= h1 - 1: break
        u = f"/api/v3/aggTrades?symbol=HBARUSDT&fromId={d[-1]['a'] + 1}&limit=1000"
    print(f"binance {time.strftime('%H:%MZ', time.gmtime(h0/1e3))}: {n} trades, last px {px[-1] if px else 0}", flush=True)
np.savez(f"data/cex/binance_spot/{DAY}.npz", ts=np.array(ts), px=np.array(px), qty=np.array(q), side=np.array(sd, dtype=float))
np.savez(f"data/cex/usdtusd/{DAY}.npz", ts=np.array([T0 - 86400.0]), px=np.array([USDT]))

# pool swaps
logs = []; u = f"/api/v1/contracts/{POOL}/results/logs?topic0={T3}&timestamp=gte:{T0}&timestamp=lte:{T1}&limit=100&order=asc"
while u:
    d = get(u, M); logs += d.get("logs", []); nx = d.get("links", {}).get("next"); u = nx if nx and d.get("logs") else None
    if len(logs) % 1000 < 100: print(f"mirror: {len(logs)} swap logs, up to {time.strftime('%H:%M:%SZ', time.gmtime(float(logs[-1]['timestamp'])))}", flush=True)
cache = {}
for line in open(os.path.expanduser("~/harb/fromcache.txt")):
    p = line.split()
    if len(p) == 2: cache[p[0]] = p[1]
miss = sorted({l["transaction_hash"] for l in logs} - set(cache))
print(f"mirror: {len(logs)} swaps; senders cached {len(logs) - len(miss)}, fetching {len(miss)}", flush=True)
def frm(h):
    f = get(f"/api/v1/contracts/results/{h}", M).get("from", "")
    return h, f
with ThreadPoolExecutor(24) as ex:
    for k, (h, f) in enumerate(ex.map(frm, miss)):
        a = f.lower().replace("0x", "")
        cache[h] = f"0.0.{int(a, 16)}" if a[:24] == "0" * 24 else "0x" + a
        if k % 100 == 0: print(f"  senders {k}/{len(miss)}", flush=True)
res = []
for h in {l["transaction_hash"] for l in logs}:
    v = cache[h]
    res.append({"hash": h, "from": "0x" + format(int(v[4:]), "040x") if v.startswith("0.0.") else v})
for l in logs: l["contract_id"] = POOL
json.dump({"swaps": logs, "results": res, "t_start": T0, "t_end": T1}, gzip.open(f"data/chain/{DAY}.json.gz", "wt"))
print(f"DONE {len(ts)} Binance trades, {len(logs)} swaps -> data/", flush=True)
