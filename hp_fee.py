#!/usr/bin/env python3
"""HashPack swap fee: 'Rewards + Swap Fee' CRYPTOTRANSFERs to 0.0.1303586 (last HOURS). Pair each with the same payer's
'HashPack swap' tx within +-120 s, value both (payer net deltas at SaucerSwap prices) -> fee rate. Prints each pair as found.
usage: hp_fee.py HOURS"""
import json, sys, time, base64, urllib.request
from collections import defaultdict
M = "https://mainnet-public.mirrornode.hedera.com"; FEE = "0.0.1303586"; H = float(sys.argv[1])
px, dec = {}, {}
for f in ["data/pools/ss_pools.json", "data/pools/ss_full.json"]:
    for p in json.load(open(f)):
        for t in (p["tokenA"], p["tokenB"]):
            if t.get("priceUsd"): px[t["id"]] = float(t["priceUsd"]); dec[t["id"]] = int(t["decimals"])
HB = px["0.0.1456986"]
def get(u):
    for k in range(6):
        try: return json.load(urllib.request.urlopen(M + u, timeout=30))
        except Exception as e: print(f"  retry {k} {e}", flush=True); time.sleep(1 + k)
    return {}
memo = lambda t: base64.b64decode(t.get("memo_base64") or "").decode("utf8", "replace")
def value(t):
    recs = get(f"/api/v1/transactions/{t['transaction_id']}").get("transactions", []); payer = t["transaction_id"].split("-")[0]
    dh = sum(x["amount"] for r in recs for x in r.get("transfers", []) if x["account"] == payer) + t.get("charged_tx_fee", 0)
    dt_ = defaultdict(int)
    for r in recs:
        for x in r.get("token_transfers", []):
            if x["account"] == payer: dt_[x["token_id"]] += x["amount"]
    legs = [(dh / 1e8) * HB] + [a / 10 ** dec.get(k, 0) * px.get(k, 0) for k, a in dt_.items()]
    return max(-sum(v for v in legs if v < 0), sum(v for v in legs if v > 0))
now = int(time.time()); u = f"/api/v1/transactions?account.id={FEE}&transactiontype=CRYPTOTRANSFER&timestamp=gte:{int(now-H*3600)}&limit=100&order=desc"
fees = []
while u:
    d = get(u); tx = d.get("transactions", [])
    for t in tx:
        if "Swap Fee" in memo(t) and t.get("result") == "SUCCESS":
            payer = t["transaction_id"].split("-")[0]
            amt = sum(x["amount"] for x in t["transfers"] if x["account"] == FEE) / 1e8
            tok = [x for x in t.get("token_transfers", []) if x["account"] == FEE and x["amount"] > 0]
            fees.append((payer, float(t["consensus_timestamp"]), amt * HB + sum(x["amount"] / 10 ** dec.get(x["token_id"], 0) * px.get(x["token_id"], 0) for x in tok), memo(t)))
    nx = d.get("links", {}).get("next"); u = nx if nx and tx else None
print(f"{len(fees)} swap-fee txs in {H} h, fee $ total {sum(f[2] for f in fees):,.0f}, payers {len(set(f[0] for f in fees))}; memos {set(f[3] for f in fees)}", flush=True)
rates = []
for payer, ts, fusd, _ in fees[:60]:
    near = get(f"/api/v1/transactions?account.id={payer}&timestamp=gte:{ts-120:.3f}&timestamp=lte:{ts+120:.3f}&limit=50").get("transactions", [])
    sw = [t for t in near if memo(t).startswith("HashPack swap") and t["transaction_id"].startswith(payer + "-")]
    if not sw: print(f"  {payer} fee ${fusd:.2f}: no HashPack swap within 120 s", flush=True); continue
    s = min(sw, key=lambda t: abs(float(t["consensus_timestamp"]) - ts)); v = value(s)
    if v > 0: rates.append(fusd / v)
    print(f"  {payer} fee ${fusd:.2f} | swap {memo(s)[14:]} ${v:,.2f} dt {float(s['consensus_timestamp'])-ts:+.0f}s | rate {100*fusd/v if v else float('nan'):.3f}%", flush=True)
import statistics as st
print(f"fee rate median {100*st.median(rates):.3f}% (n {len(rates)}); implied HashPack swap $ in {H} h = fee$/rate = {sum(f[2] for f in fees)/st.median(rates):,.0f}", flush=True)
