#!/usr/bin/env python3
"""Mirror-node visibility lag for main-pool Swap logs: poll every 0.3 s for DUR s; per new log print first-seen wall time - consensus ts.
Local clock offset printed from an HTTP Date-free method: none -> Mac clock assumed NTP-synced (sntp check printed). usage: mirror_lag.py DUR"""
import json, sys, time, urllib.request, statistics as stt
M = "https://mainnet-public.mirrornode.hedera.com"; T3 = "0xc42079f94a6350d7e6235f29174924f928cc2ac818eb64fed8004e115fbcca67"
DUR = float(sys.argv[1]); seen = {}; lags = []; t_end = time.time() + DUR
while time.time() < t_end:
    t0 = time.time()
    try:
        d = json.load(urllib.request.urlopen(f"{M}/api/v1/contracts/0.0.3964804/results/logs?topic0={T3}&timestamp=gte:{int(t0)-60}&timestamp=lte:{int(t0)+60}&limit=10&order=desc", timeout=5))
        now = time.time()
        for l in d.get("logs", []):
            k = (l["timestamp"], l["index"])
            if k not in seen and len(seen) > 0 or (k not in seen and False):
                lag = now - float(l["timestamp"]); lags.append(lag)
                print(f"swap cons {l['timestamp']} first seen +{lag:.2f} s (poll rtt {now-t0:.2f} s)", flush=True)
            seen.setdefault(k, now)
        if len(seen) and not lags and len(seen) <= 10: pass
    except Exception as e: print("err", e, flush=True)
    time.sleep(max(0, 0.3 - (time.time() - t0)))
if lags: print(f"DONE n {len(lags)} lag p10/p50/p90 {sorted(lags)[len(lags)//10]:.2f}/{stt.median(lags):.2f}/{sorted(lags)[9*len(lags)//10]:.2f} s", flush=True)
else: print("DONE no new swaps", flush=True)
