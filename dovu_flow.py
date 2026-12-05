#!/usr/bin/env python3
"""HBAR/DOVU V2 (0.0.5328590, 100 bp) last 24 h: per swap -> tx payer, direction, USD, other SaucerSwap pools hit in the same tx
(Swap logs of that tx), payer's net DOVU/HBAR change in the tx (token_transfers/transfers). Prints each swap as it is resolved,
then per-payer totals. usage: dovu_flow.py [HOURS]"""
import json, sys, time, urllib.request
from collections import defaultdict
M = "https://mainnet-public.mirrornode.hedera.com"
POOL = "0.0.5328590"; DOVU = "0.0.3716059"; WHBAR = "0.0.1456986"
T3 = "0xc42079f94a6350d7e6235f29174924f928cc2ac818eb64fed8004e115fbcca67"; T2 = "0xd78ad95fa46c994b6551d0da85fc275fe613ce37657fb8d5e3d130840159d822"
PX_H = 0.04940425; PX_D = 0.0004980489780970076
H = float(sys.argv[1]) if len(sys.argv) > 1 else 24
def get(u):
    for k in range(5):
        try: return json.load(urllib.request.urlopen(M + u, timeout=30))
        except Exception: time.sleep(1 + k)
    return {}
def s256(h):
    x = int(h, 16); return x - (1 << 256) if x >> 255 else x
names = {}
def pname(cid):
    return names.get(cid, cid)
for f in ("data/pools/ss_full.json", "data/pools/ss_pools.json"):
    for p in json.load(open(f)): names[p["contractId"]] = ("V2 " if "fee" in p else "V1 ") + p["tokenA"]["symbol"] + "/" + p["tokenB"]["symbol"]
t1 = int(time.time()); t0 = int(t1 - H * 3600)
u = f"/api/v1/contracts/{POOL}/results/logs?topic0={T3}&timestamp=gte:{t0}&timestamp=lte:{t1}&limit=100&order=asc"
logs = []
while u:
    d = get(u); logs += d.get("logs", []); nx = d.get("links", {}).get("next"); u = nx if nx and d.get("logs") else None
print(f"{len(logs)} swaps in the last {H:.0f} h", flush=True)
per = defaultdict(lambda: {"n": 0, "buy": 0.0, "sell": 0.0, "netD": 0.0, "netH": 0.0, "routes": defaultdict(int)})
for k, l in enumerate(logs):
    w = l["data"][2:]; a0, a1 = s256(w[0:64]), s256(w[64:128])  # token0 WHBAR, token1 DOVU (pool amounts: + = into pool)
    usd = max(abs(a0) / 1e8 * PX_H, abs(a1) / 1e8 * PX_D); side = "BUY DOVU" if a1 < 0 else "SELL DOVU"
    tx = get(f"/api/v1/transactions?timestamp={l['timestamp']}").get("transactions", [{}])[0]
    payer = tx.get("transaction_id", "?").split("-")[0]
    dD = sum(t["amount"] for t in tx.get("token_transfers", []) if t["token_id"] == DOVU and t["account"] == payer) / 1e8
    dHt = sum(t["amount"] for t in tx.get("token_transfers", []) if t["token_id"] == WHBAR and t["account"] == payer) / 1e8
    dH = sum(t["amount"] for t in tx.get("transfers", []) if t["account"] == payer) / 1e8 + dHt
    sib = get(f"/api/v1/contracts/results/logs?timestamp={l['timestamp']}&limit=50").get("logs", [])
    pools = [pname(s["contract_id"]) for s in sib if s["topics"] and s["topics"][0] in (T3, T2)]
    route = " -> ".join(pools)
    p = per[payer]; p["n"] += 1; p["buy" if a1 < 0 else "sell"] += usd; p["netD"] += dD; p["netH"] += dH; p["routes"][route] += 1
    print(f"{k+1:4d} {time.strftime('%H:%M:%S', time.gmtime(float(l['timestamp'])))}Z payer {payer:13} {side:9} ${usd:9,.2f} | payer net in tx: DOVU {dD:+14,.0f} HBAR {dH:+12,.2f} (${dD*PX_D+dH*PX_H:+8.2f}) | route {route}", flush=True)
print("\nPER PAYER (sorted by volume): swaps, $ bought DOVU, $ sold DOVU, net DOVU, net HBAR (incl fees), net $ at current prices, routes", flush=True)
for a, p in sorted(per.items(), key=lambda x: -(x[1]["buy"] + x[1]["sell"])):
    print(f"  {a:13} n {p['n']:4d} buy ${p['buy']:10,.0f} sell ${p['sell']:10,.0f} netDOVU {p['netD']:+16,.0f} netHBAR {p['netH']:+12,.0f} net$ {p['netD']*PX_D+p['netH']*PX_H:+9,.2f} | " + "; ".join(f"{r} x{c}" for r, c in sorted(p["routes"].items(), key=lambda x: -x[1])[:3]), flush=True)
print("DONE", flush=True)
