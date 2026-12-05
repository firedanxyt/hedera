#!/usr/bin/env python3
"""SaucerSwap V1 (UniV2-style) pool logs for one UTC day -> data/chain_v1/POOL_DAY.json.gz (all logs: Swap, Sync, Mint, Burn).
Progress per page.  usage: fetch_v1.py POOL DAY [DAY ...]"""
import json, gzip, os, sys, time, urllib.request, datetime as dt
M = "https://mainnet-public.mirrornode.hedera.com"; POOL = sys.argv[1]; os.makedirs("data/chain_v1", exist_ok=True)
def get(u):
    for k in range(6):
        try: return json.load(urllib.request.urlopen(M + u, timeout=30))
        except Exception as e: print(f"  retry {k} {e}", flush=True); time.sleep(1 + k)
    raise SystemExit("fetch failed")
for day in sys.argv[2:]:
    t0 = int(dt.datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=dt.timezone.utc).timestamp()); t1 = t0 + 86400 - 1
    u = f"/api/v1/contracts/{POOL}/results/logs?timestamp=gte:{t0}&timestamp=lte:{t1}.999999999&limit=100&order=asc"; L = []
    while u:
        d = get(u); L += d.get("logs", []); nx = d.get("links", {}).get("next"); u = nx if nx and d.get("logs") else None
        if len(L) % 500 == 0: print(f"[{day}] {len(L)} logs", flush=True)
    from collections import Counter
    c = Counter(l["topics"][0][:10] for l in L)
    json.dump({"t_start": t0, "t_end": t0 + 86400, "logs": L}, gzip.open(f"data/chain_v1/{POOL}_{day}.json.gz", "wt"))
    print(f"[{day}] DONE {len(L)} logs, topics {dict(c)}", flush=True)
