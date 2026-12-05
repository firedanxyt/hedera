#!/usr/bin/env python3
"""All SaucerSwap pools: TVL (SaucerSwap API snapshot, data/pools/) + 24 h swap count / USD volume / turnover / distinct
swap counterparties from chain Swap events (mirror node). One line per pool as it finishes, sorted by TVL descending.
V2 = Uniswap-v3 Swap(sender, recipient, int256 a0, int256 a1, ...); V1 = Uniswap-v2 Swap(sender, a0in, a1in, a0out, a1out, to).
usage: pool_scan.py [HOURS] [MIN_TVL_V1]"""
import json, sys, time, urllib.request
M = "https://mainnet-public.mirrornode.hedera.com/api/v1"
T3 = "0xc42079f94a6350d7e6235f29174924f928cc2ac818eb64fed8004e115fbcca67"
T2 = "0xd78ad95fa46c994b6551d0da85fc275fe613ce37657fb8d5e3d130840159d822"
H = float(sys.argv[1]) if len(sys.argv) > 1 else 24; MINV1 = float(sys.argv[2]) if len(sys.argv) > 2 else 20000
D = "/Users/dannyjiang/Documents/claude/crypto/live/hedera/data/pools"
v2 = json.load(open(f"{D}/ss_full.json")); v1 = json.load(open(f"{D}/ss_pools.json"))
def get(u):
    for k in range(5):
        try: return json.load(urllib.request.urlopen(u if u.startswith("http") else M + u, timeout=30))
        except Exception as e: time.sleep(1 + k)
    return {}
def s256(h):
    x = int(h, 16); return x - (1 << 256) if x >> 255 else x
def tok(t): return t["symbol"], int(t["decimals"]), float(t.get("priceUsd") or 0)
pools = []
for p in v2:
    a, b = tok(p["tokenA"]), tok(p["tokenB"])
    tvl = int(p["amountA"]) / 10 ** a[1] * a[2] + int(p["amountB"]) / 10 ** b[1] * b[2]  # amounts may be odd-signed in API; recomputed below
    pools.append(("V2", p["contractId"], a, b, p["fee"] / 1e4, abs(tvl)))
for p in v1:
    a, b = tok(p["tokenA"]), tok(p["tokenB"])
    tvl = int(p["tokenReserveA"]) / 10 ** a[1] * a[2] + int(p["tokenReserveB"]) / 10 ** b[1] * b[2]
    if tvl >= MINV1: pools.append(("V1", p["contractId"], a, b, 30.0, tvl))
pools.sort(key=lambda x: -x[5])
t1 = int(time.time()); t0 = int(t1 - H * 3600)
print(f"{len(pools)} pools (all {len(v2)} V2 + V1 with TVL >= ${MINV1:,.0f}); window last {H:.0f} h; TVL from SaucerSwap API snapshot", flush=True)
print(f"{'ver':3} {'pool':12} {'pair':22} {'fee bp':>6} {'TVL $':>11} {'swaps':>6} {'vol $':>11} {'vol/TVL':>7} {'med swap $':>10} {'callers':>7} top-caller-share", flush=True)
for ver, cid, a, b, fee, tvl in pools:
    u = f"/contracts/{cid}/results/logs?topic0={T3 if ver == 'V2' else T2}&timestamp=gte:{t0}&timestamp=lte:{t1}&limit=100&order=desc"
    n = 0; vol = 0.0; sizes = []; callers = {}
    while u:
        d = get(u); L = d.get("logs", [])
        for l in L:
            w = l["data"][2:]
            if ver == "V2":
                a0, a1 = s256(w[0:64]), s256(w[64:128])
            else:
                a0 = int(w[0:64], 16) + int(w[128:192], 16); a1 = int(w[64:128], 16) + int(w[192:256], 16)
            usd = max(abs(a0) / 10 ** a[1] * a[2], abs(a1) / 10 ** b[1] * b[2])
            n += 1; vol += usd; sizes.append(usd)
            snd = l["topics"][1][-40:] if len(l["topics"]) > 1 else "?"
            callers[snd] = callers.get(snd, 0) + usd
        nx = d.get("links", {}).get("next"); u = ("https://mainnet-public.mirrornode.hedera.com" + nx) if nx and L else None
    sizes.sort(); med = sizes[len(sizes) // 2] if sizes else 0
    top = max(callers.values()) / vol if vol else 0
    print(f"{ver:3} {cid:12} {a[0]+'/'+b[0]:22} {fee:6.1f} {tvl:11,.0f} {n:6d} {vol:11,.0f} {vol/tvl if tvl else 0:7.2f} {med:10,.1f} {len(callers):7d} {100*top:.0f}% (router/sender topic)", flush=True)
print("DONE", flush=True)
