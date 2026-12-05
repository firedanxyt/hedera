#!/usr/bin/env python3
"""Kraken HBAR/USD trades -> data/cex/kraken/DAY.npz (ts s, px, qty HBAR, side +1 buy aggressor / -1 sell). Newest day first,
per-day progress + findings. Public REST /0/public/Trades (1000 trades per call, cursor `since` in ns), 1.1 s between calls.
usage: fetch_kraken.py DAY [DAY ...]"""
import json, os, sys, time, urllib.request, datetime as dt
import numpy as np
import analyze as A

OUT = f"{A.DATA}/cex/kraken"; os.makedirs(OUT, exist_ok=True)
for day in sys.argv[1:]:
    t0 = dt.datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=dt.timezone.utc).timestamp(); t1 = t0 + 86400
    since = int(t0 * 1e9); rows = []; calls = 0
    while True:
        u = f"https://api.kraken.com/0/public/Trades?pair=HBARUSD&since={since}&count=1000"
        try:
            j = json.load(urllib.request.urlopen(u, timeout=20))
        except Exception as e:
            print(f"[{day}] retry ({e})", flush=True); time.sleep(3); continue
        calls += 1
        if j.get("error"):
            print(f"[{day}] api error {j['error']}, waiting", flush=True); time.sleep(5); continue
        tr = j["result"]["HBARUSD"]
        rows += [(float(t[2]), float(t[0]), float(t[1]), 1 if t[3] == "b" else -1) for t in tr if t0 <= float(t[2]) < t1]
        last = int(j["result"]["last"])
        if not tr or float(tr[-1][2]) >= t1 or last == since:
            break
        since = last
        if calls % 10 == 0:
            print(f"[{day}]   {calls} calls, {len(rows)} trades, up to {dt.datetime.utcfromtimestamp(float(tr[-1][2])):%H:%M}Z", flush=True)
        time.sleep(1.1)
    a = np.array(rows)
    np.savez(f"{OUT}/{day}.npz", ts=a[:, 0], px=a[:, 1], qty=a[:, 2], side=a[:, 3])
    usd = (a[:, 1] * a[:, 2]).sum()
    print(f"[{day}] DONE {len(a)} trades, ${usd:,.0f} volume, {calls} calls; median gap between trades {np.median(np.diff(a[:,0])):.1f} s", flush=True)
