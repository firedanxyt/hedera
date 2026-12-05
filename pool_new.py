#!/usr/bin/env python3
"""Will a new SaucerSwap V2 pool get routed flow? (1) factory tiers + existing USDC/WHBAR pools per tier (eth_call on mirror).
(2) newest PoolCreated events: per new pool, creation time, time to first swap, first swaps' entry contract + memo (HashPack/no-memo/bot).
Streams one line per pool. usage: pool_new.py NPOOLS"""
import json, sys, time, base64, urllib.request, datetime as dt
M = "https://mainnet-public.mirrornode.hedera.com"; FAC = "0x" + "%040x" % 0x3c3951
def get(u, data=None):
    for k in range(5):
        try:
            rq = urllib.request.Request(M + u, data=json.dumps(data).encode() if data else None, headers={"content-type": "application/json"})
            return json.load(urllib.request.urlopen(rq, timeout=30))
        except Exception as e: print(f"  retry {k} {e}", flush=True); time.sleep(1 + k)
    return {}
call = lambda to, d: get("/api/v1/contracts/call", {"to": to, "data": d, "block": "latest"}).get("result", "")
fid = int(FAC, 16); print(f"factory 0.0.{fid}", flush=True)
U, W = 456858, 1456986
for fee in [100, 500, 1500, 3000, 10000]:
    ts = call(FAC, "0x22afcccb" + "%064x" % fee); p = call(FAC, "0x1698ee82" + "%064x" % U + "%064x" % W + "%064x" % fee)
    print(f"USDC/WHBAR fee {fee/1e4:.2f}%: tickSpacing {int(ts,16) if ts else '?'} pool {'0x'+p[-40:] if p and int(p,16) else 'NONE'}", flush=True)
T_PC = "0x783cca1c0412dd0d695e784568c96da2e9c22ff989357a2e8b1d9b2b4e6b7118"
T3 = "0xc42079f94a6350d7e6235f29174924f928cc2ac818eb64fed8004e115fbcca67"
N = int(sys.argv[1]) if len(sys.argv) > 1 else 25
now = int(time.time()); logs = []; u = f"/api/v1/contracts/0.0.{fid}/results/logs?timestamp=gte:{now-180*86400}&timestamp=lte:{now}&limit=100&order=desc"
while u and len(logs) < N:
    d = get(u); logs += [x for x in d.get("logs", []) if x["topics"][0] == T_PC]; nx = d.get("links", {}).get("next"); u = nx if nx and d.get("logs") else None
print(f"{len(logs)} PoolCreated in last 180 d (newest first, showing {N})", flush=True)
tok = {}
def sym(a):
    if a not in tok: tok[a] = get(f"/api/v1/tokens/0.0.{a}").get("symbol", "?")
    return tok[a]
for l in logs[:N]:
    t0a, t1a = int(l["topics"][1], 16), int(l["topics"][2], 16); fee = int(l["topics"][3], 16); pool = get("/api/v1/contracts/0x" + l["data"][-40:]).get("contract_id", "0.0.?").split(".")[-1]
    c = float(l["timestamp"])
    sw = []; w0 = int(c)
    while w0 < now and len(sw) < 12:  # logs endpoint needs a <= 7 d range
        sw += get(f"/api/v1/contracts/0.0.{pool}/results/logs?topic0={T3}&timestamp=gte:{w0}&timestamp=lte:{min(w0+7*86400-1, now)}&limit=100&order=asc").get("logs", []); w0 += 7 * 86400
    ctx = get(f"/api/v1/transactions?timestamp={l['timestamp']}").get("transactions", [{}])[0]
    creator = ctx.get("transaction_id", "?").split("-")[0]; cmemo = base64.b64decode(ctx.get("memo_base64") or "").decode("utf8", "replace")
    kinds = []
    for s in sw[:12]:
        tx = get(f"/api/v1/transactions?timestamp={s['timestamp']}").get("transactions", [{}])[0]
        memo = base64.b64decode(tx.get("memo_base64") or "").decode("utf8", "replace")
        k = "HashPack" if memo.startswith("HashPack") else ("router" if tx.get("entity_id") == "0.0.3949434" else f"other:{tx.get('entity_id')}")
        kinds.append((float(s["timestamp"]) - c, k, tx.get("transaction_id", "?").split("-")[0]))
    hp = [x for x in kinds if x[0] >= 0 and x[1] == "HashPack"]
    first = f"first swap +{kinds[0][0]/3600:.1f} h ({kinds[0][1]})" if kinds else "NO swaps"
    print(f"0.0.{pool} {sym(t0a)}/{sym(t1a)} {fee/1e4:.2f}% created {dt.datetime.utcfromtimestamp(c):%Y-%m-%d %H:%MZ} by {creator} via {ctx.get('entity_id')} memo {cmemo[:30]!r} | swaps seen {len(sw)} | {first} | "
          f"first HashPack {'+%.1f h' % (hp[0][0]/3600) if hp else 'none in first 12'} | first12 kinds {dict((k, sum(1 for x in kinds if x[1]==k)) for k in set(x[1] for x in kinds))}", flush=True)
print("DONE", flush=True)
