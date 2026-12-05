#!/usr/bin/env python3
"""How retail buys: fingerprint every swap in POOL (last HOURS) that entered via the official SaucerSwap V2 router.
Per tx (all records incl. EVM child records): payer, memo, node, max_fee, valid_duration, charged fee, router function selector,
gas limit, and every HBAR/token transfer to a THIRD party (not payer/router/pool/node/0.0.98/0.0.800/0.0.801/WHBAR) = front-end fee.
Prints one line per tx as resolved, running tallies every 25. usage: retail_fp.py POOL HOURS LABEL"""
import json, sys, time, base64, urllib.request, threading
from concurrent.futures import ThreadPoolExecutor
from collections import Counter, defaultdict
M = "https://mainnet-public.mirrornode.hedera.com"; R = "0.0.3949434"; POOL, H, LAB = sys.argv[1], float(sys.argv[2]), sys.argv[3]
T3 = "0xc42079f94a6350d7e6235f29174924f928cc2ac818eb64fed8004e115fbcca67"
SKIP = {R, POOL, "0.0.98", "0.0.800", "0.0.801", "0.0.1456985", "0.0.1456986"}
def get(u):
    for k in range(6):
        try: return json.load(urllib.request.urlopen(M + u, timeout=30))
        except Exception as e: print(f"  retry {k} {e}", flush=True); time.sleep(1 + k)
    return {}
t1 = int(time.time()); t0 = int(t1 - H * 3600); u = f"/api/v1/contracts/{POOL}/results/logs?topic0={T3}&timestamp=gte:{t0}&timestamp=lte:{t1}&limit=100&order=desc"
logs = []
while u:
    d = get(u); logs += d.get("logs", []); nx = d.get("links", {}).get("next"); u = nx if nx and d.get("logs") else None
print(f"[{LAB}] {len(logs)} swaps", flush=True)
tally = defaultdict(Counter); lock = threading.Lock(); n = [0]; rows = []
def one(l):
    p = get(f"/api/v1/transactions?timestamp={l['timestamp']}").get("transactions", [{}])[0]
    if p.get("entity_id") != R: return
    tid = p["transaction_id"]; payer = tid.split("-")[0]; node = p.get("node")
    recs = get(f"/api/v1/transactions/{tid}").get("transactions", [])
    cr = get(f"/api/v1/contracts/{R}/results/{l['timestamp']}")
    sel = (cr.get("function_parameters") or "")[:10]; gl = cr.get("gas_limit")
    memo = base64.b64decode(p.get("memo_base64") or "").decode("utf8", "replace")
    third = []
    for r in recs:
        for t in r.get("transfers", []):
            if t["amount"] > 0 and t["account"] not in SKIP and t["account"] != payer and t["account"] != node: third.append(f"{t['account']}+{t['amount']/1e8:.4f}h")
        for t in r.get("token_transfers", []):
            if t["amount"] > 0 and t["account"] not in SKIP and t["account"] != payer: third.append(f"{t['account']}+{t['amount']}@{t['token_id']}")
    row = dict(payer=payer, typ=p.get("name"), memo=memo, node=node, maxfee=p.get("max_fee"), vd=p.get("valid_duration_seconds"),
               fee=p.get("charged_tx_fee", 0) / 1e8, sel=sel, gas=gl, third=third, nrec=len(recs), ts=l["timestamp"], tid=tid, cd=cr.get("function_parameters"),
               swaps=[(x.get("contract_id") or x.get("address"), x["topics"][0][:10]) for x in cr.get("logs", []) if x["topics"] and x["topics"][0][:10] in ("0xc42079f9", "0xd78ad95f")])
    with lock:
        rows.append(row); n[0] += 1
        for k in ("memo", "node", "maxfee", "vd", "sel", "gas", "typ"): tally[k][str(row[k])] += 1
        tally["third"][";".join(sorted(x.split("+")[0] for x in third)) or "-"] += 1
        print(f"[{LAB}] {payer:12} {p.get('name')[:6]} memo={memo[:40]!r} node={node} maxfee={row['maxfee']} vd={row['vd']} sel={sel} gas={gl} fee={row['fee']:.3f}h third={third} swaps={row['swaps']}", flush=True)
        if n[0] % 25 == 0:
            for k, c in tally.items(): print(f"[{LAB}]   TALLY {k}: {c.most_common(6)}", flush=True)
with ThreadPoolExecutor(6) as ex: list(ex.map(one, logs))
print(f"[{LAB}] FINAL n={n[0]}", flush=True)
for k, c in tally.items(): print(f"[{LAB}]   TALLY {k}: {c.most_common(10)}", flush=True)
json.dump(rows, open(f"data/pools/retail_fp_{LAB}.json", "w")); print(f"[{LAB}] DONE", flush=True)
