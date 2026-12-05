#!/usr/bin/env python3
"""Total HashPack in-wallet swap flow across ALL SaucerSwap pools (HashPack swaps enter via V2 router 0.0.3949434 or V1 router 0.0.3045981,
memo "HashPack swap X to Y"). Last HOURS, 1 h chunks newest first. Per HashPack tx: all records (incl. EVM child records) -> payer's net
token deltas (HBAR net of tx fee) valued at SaucerSwap API prices; trade $ = max(paid, received). Prints each hour's totals as it goes.
usage: hp_total.py HOURS"""
import json, sys, time, base64, urllib.request
from concurrent.futures import ThreadPoolExecutor
from collections import Counter, defaultdict
M = "https://mainnet-public.mirrornode.hedera.com"; ROUT = {"0.0.3949434": "V2", "0.0.3045981": "V1"}; H = int(sys.argv[1])
px, sym, dec = {}, {}, {}
for f in ["data/pools/ss_pools.json", "data/pools/ss_full.json"]:
    for p in json.load(open(f)):
        for t in (p["tokenA"], p["tokenB"]):
            if t.get("priceUsd"): px[t["id"]] = float(t["priceUsd"]); sym[t["id"]] = t["symbol"]; dec[t["id"]] = int(t["decimals"])
HB = px["0.0.1456986"]; print(f"HBAR ${HB:.4f}, {len(px)} token prices", flush=True)
def get(u):
    for k in range(6):
        try: return json.load(urllib.request.urlopen(M + u, timeout=30))
        except Exception as e: print(f"  retry {k} {e}", flush=True); time.sleep(1 + k)
    return {}
def value(t):
    recs = get(f"/api/v1/transactions/{t['transaction_id']}").get("transactions", []); payer = t["transaction_id"].split("-")[0]
    dh = sum(x["amount"] for r in recs for x in r.get("transfers", []) if x["account"] == payer) + t.get("charged_tx_fee", 0)
    dt_ = defaultdict(int)
    for r in recs:
        for x in r.get("token_transfers", []):
            if x["account"] == payer: dt_[x["token_id"]] += x["amount"]
    legs = [(dh / 1e8) * HB] + [a / 10 ** dec.get(k, 0) * px.get(k, 0) for k, a in dt_.items()]
    unpriced = [k for k, a in dt_.items() if a and k not in px]
    return max(-sum(v for v in legs if v < 0), sum(v for v in legs if v > 0)), unpriced
now = int(time.time()); tot = defaultdict(float); cnt = Counter(); pairs = defaultdict(float); users = set(); allc = Counter(); unp = Counter(); skipped = Counter()
for h in range(H):
    t1 = now - h * 3600; t0 = t1 - 3600; hp = []
    for R in ROUT:
        res = []; u = f"/api/v1/contracts/{R}/results?timestamp=gte:{t0}&timestamp=lt:{t1}&limit=100&order=desc"
        while u:
            d = get(u); rr = d.get("results", []); res += [r for r in rr if not r.get("error_message")]
            nx = d.get("links", {}).get("next"); u = nx if nx and rr else None
        allc[ROUT[R]] += len(res); byf = defaultdict(list)
        for r in res: byf[r["from"]].append(r["timestamp"])
        # payers with >= 20 router txs this hour: memo-check 3; skip the rest only if none is HashPack (measured exclusion)
        def txof(ts): return get(f"/api/v1/transactions?timestamp={ts}").get("transactions", [{}])[0]
        todo = []
        for f, tss in byf.items():
            if len(tss) >= 20:
                smp = [txof(x) for x in tss[:3]]
                if not any(base64.b64decode(t.get("memo_base64") or "").decode("utf8", "replace").startswith("HashPack") for t in smp):
                    skipped[ROUT[R]] += len(tss); continue
            todo += tss
        with ThreadPoolExecutor(6) as ex: txs = list(ex.map(txof, todo))
        for t in txs:
            m = base64.b64decode(t.get("memo_base64") or "").decode("utf8", "replace")
            if m.startswith("HashPack swap") and t.get("result") == "SUCCESS": hp.append((R, m, t))
    with ThreadPoolExecutor(6) as ex: vals = list(ex.map(lambda z: value(z[2]), hp))
    hh = defaultdict(float)
    for (R, m, t), (v, un) in zip(hp, vals):
        tot[ROUT[R]] += v; hh[ROUT[R]] += v; cnt[ROUT[R]] += 1; pairs[m.replace("HashPack swap ", "")] += v; users.add(t["transaction_id"].split("-")[0])
        for k in un: unp[k] += 1
    big = sorted(((v, m) for (R, m, t), (v, un) in zip(hp, vals)), reverse=True)[:3]
    print(f"hour -{h+1}: HashPack swaps {len(hp)} ${sum(hh.values()):,.0f} (V2 ${hh['V2']:,.0f}, V1 ${hh['V1']:,.0f}) | router txs cum V2 {allc['V2']} V1 {allc['V1']} (bot-skipped V2 {skipped['V2']} V1 {skipped['V1']}) | biggest {[(round(v), m[14:]) for v, m in big]}", flush=True)
    if (h + 1) % 4 == 0 or h == H - 1:
        print(f"  CUM {h+1} h: HashPack {sum(cnt.values())} swaps, ${sum(tot.values()):,.0f} (V2 ${tot['V2']:,.0f} n{cnt['V2']}, V1 ${tot['V1']:,.0f} n{cnt['V1']}), {len(users)} users; "
              f"top pairs {[(k, round(v)) for k, v in sorted(pairs.items(), key=lambda z: -z[1])[:10]]}; unpriced tokens {dict(unp)}", flush=True)
print("DONE", flush=True)
