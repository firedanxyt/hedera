#!/usr/bin/env python3
"""Where swap flow enters: per Swap event in POOL over the last HOURS -> top-level contract the tx called (contract result contract_id),
tx type (CONTRACTCALL = native Hedera wallet/SDK, ETHEREUMTRANSACTION = EVM wallet via JSON-RPC relay), payer, memo, USD.
Running tally printed every 200 swaps; final table per entry contract. usage: entry_scan.py POOL HOURS LABEL"""
import json, sys, time, urllib.request, threading
from concurrent.futures import ThreadPoolExecutor
from collections import defaultdict
M = "https://mainnet-public.mirrornode.hedera.com"
POOL, H, LAB = sys.argv[1], float(sys.argv[2]), sys.argv[3]
T3 = "0xc42079f94a6350d7e6235f29174924f928cc2ac818eb64fed8004e115fbcca67"
pools = {p["contractId"]: p for p in json.load(open("data/pools/ss_full.json"))}
P = pools[POOL]; dA, dB = int(P["tokenA"]["decimals"]), int(P["tokenB"]["decimals"]); pA, pB = float(P["tokenA"]["priceUsd"]), float(P["tokenB"]["priceUsd"])
def get(u):
    for k in range(6):
        try: return json.load(urllib.request.urlopen(M + u, timeout=30))
        except Exception as e: print(f"  retry {k} {e}", flush=True); time.sleep(1 + k)
    return {}
def s256(h):
    x = int(h, 16); return x - (1 << 256) if x >> 255 else x
t1 = int(time.time()); t0 = int(t1 - H * 3600); u = f"/api/v1/contracts/{POOL}/results/logs?topic0={T3}&timestamp=gte:{t0}&timestamp=lte:{t1}&limit=100&order=desc"
logs = []
while u:
    d = get(u); logs += d.get("logs", []); nx = d.get("links", {}).get("next"); u = nx if nx and d.get("logs") else None
print(f"[{LAB}] {len(logs)} swaps in pool {POOL} last {H:.0f} h", flush=True)
agg = defaultdict(lambda: {"n": 0, "usd": 0.0, "types": defaultdict(int), "payers": defaultdict(float), "memo": defaultdict(int)})
lock = threading.Lock(); done = [0]
def one(l):
    w = l["data"][2:]; usd = max(abs(s256(w[0:64])) / 10 ** dA * pA, abs(s256(w[64:128])) / 10 ** dB * pB)
    tx = get(f"/api/v1/transactions?timestamp={l['timestamp']}").get("transactions", [{}])[0]
    entry = tx.get("entity_id") or "?"; typ = tx.get("name", "?"); payer = tx.get("transaction_id", "?").split("-")[0]
    with lock:
        a = agg[entry]; a["n"] += 1; a["usd"] += usd; a["types"][typ] += 1; a["payers"][payer] += usd; a["memo"][(tx.get("memo_base64") or "")[:24]] += 1
        done[0] += 1
        if done[0] % 50 == 0:
            tot = sum(x["usd"] for x in agg.values())
            top = sorted(agg.items(), key=lambda x: -x[1]["usd"])[:6]
            print(f"[{LAB}] {done[0]}/{len(logs)} resolved; by entry contract (share of $): " + ", ".join(f"{k} {100*v['usd']/tot:.0f}% ({len(v['payers'])} payers)" for k, v in top), flush=True)
with ThreadPoolExecutor(6) as ex: list(ex.map(one, logs))
tot = sum(x["usd"] for x in agg.values())
print(f"\n[{LAB}] FINAL per entry contract: swaps, $, share, tx types, payers, top payer share", flush=True)
for k, v in sorted(agg.items(), key=lambda x: -x[1]["usd"]):
    tp = max(v["payers"].values()) / v["usd"] if v["usd"] else 0
    print(f"[{LAB}]  {k:13} n {v['n']:5d} ${v['usd']:11,.0f} {100*v['usd']/tot:5.1f}% | {dict(v['types'])} | payers {len(v['payers'])}, top payer {max(v['payers'], key=v['payers'].get)} {100*tp:.0f}%", flush=True)
json.dump({k: {"n": v["n"], "usd": v["usd"], "types": dict(v["types"]), "payers": dict(v["payers"])} for k, v in agg.items()}, open(f"data/pools/entry_{LAB}.json", "w"))
print(f"[{LAB}] DONE", flush=True)
