#!/usr/bin/env python3
"""Hedera DEX tape fetcher (public mirror node), newest UTC day first.

Per day it caches data/chain/YYYY-MM-DD.json.gz with:
  swaps   : every Uniswap-v2 (V1) and Uniswap-v3 (V2) Swap log on Hedera (raw topics/data kept)
  results : every top-level contract result (from / to / selector / gas) -> who sent each tx
and prints that day's findings for the main HBAR/USD pool (SaucerSwap V2 USDC/WHBAR 0.15%, 0.0.3964804)
as soon as the day is complete. Pool metadata (token0/token1/fee/decimals) via eth_call -> data/pools.json.

usage: fetch_chain.py [days=14]
"""
import gzip, json, os, sys, time, datetime as dt, urllib.request, urllib.error
from concurrent.futures import ThreadPoolExecutor
from collections import Counter, defaultdict

M = "https://mainnet-public.mirrornode.hedera.com"
V3SWAP = "0xc42079f94a6350d7e6235f29174924f928cc2ac818eb64fed8004e115fbcca67"  # UniV3 Swap (SaucerSwap V2 + forks)
V2SWAP = "0xd78ad95fa46c994b6551d0da85fc275fe613ce37657fb8d5e3d130840159d822"  # UniV2 Swap (SaucerSwap V1 + forks)
MAIN = "0.0.3964804"
DATA = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
os.makedirs(f"{DATA}/chain", exist_ok=True)
KNOWN_TO = {  # SaucerSwap docs, developers/contracts (mainnet)
    "0.0.3949434": "SS_V2_SwapRouter", "0.0.3045981": "SS_V1_RouterV3", "0.0.6755814": "SS_RouterWithFee",
    "0.0.1461860": "SS_V1_RouterV2", "0.0.1062787": "SS_V1_RouterV1", "0.0.10527650": "SS_V3_Reactor",
    "0.0.4053945": "SS_V2_PosMgr", "0.0.3949448": "SS_V2_PosMgrV1", "0.0.5808826": "SS_WhbarHelper",
}


def get(path, tries=8):
    url = path if path.startswith("http") else M + path
    for i in range(tries):
        try:
            with urllib.request.urlopen(url, timeout=40) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code in (429, 500, 502, 503, 504):
                time.sleep(1.5 * (i + 1)); continue
            raise
        except Exception:
            time.sleep(1.5 * (i + 1))
    raise RuntimeError("failed " + url)


def post_call(to, data):
    body = json.dumps({"data": data, "to": to, "estimate": False, "block": "latest"}).encode()
    req = urllib.request.Request(M + "/api/v1/contracts/call", data=body, headers={"Content-Type": "application/json"})
    for i in range(5):
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.load(r).get("result")
        except Exception:
            time.sleep(1 + i)
    return None


def paged(path):
    out = []
    while path:
        d = get(path)
        key = "logs" if "logs" in d else "results"
        out += d[key]
        path = d.get("links", {}).get("next")
    return out


def eid(addr):  # long-zero evm address -> 0.0.N (None if a real EVM alias)
    a = addr.lower().replace("0x", "")
    return f"0.0.{int(a, 16)}" if a[:24] == "0" * 24 else None


POOLS_F = f"{DATA}/pools.json"
POOLS = json.load(open(POOLS_F)) if os.path.exists(POOLS_F) else {}
TOK = {}


def token_meta(addr):
    tid = eid(addr)
    if tid is None:
        return {"id": addr, "sym": "?", "dec": 18}
    if tid not in TOK:
        try:
            t = get(f"/api/v1/tokens/{tid}")
            TOK[tid] = {"id": tid, "sym": t.get("symbol"), "dec": int(t.get("decimals") or 0)}
        except Exception:
            TOK[tid] = {"id": tid, "sym": "?", "dec": 0}
    return TOK[tid]


def pool_meta(cid, evm, kind):
    if cid in POOLS:
        return POOLS[cid]
    t0 = post_call(evm, "0x0dfe1681"); t1 = post_call(evm, "0xd21220a7")
    fee = post_call(evm, "0xddca3f43") if kind == "v3" else None
    m = {"cid": cid, "evm": evm, "kind": kind}
    if t0 and t1:
        m["t0"] = token_meta("0x" + t0[-40:]); m["t1"] = token_meta("0x" + t1[-40:])
    m["fee"] = int(fee, 16) if fee and fee != "0x" else None
    POOLS[cid] = m
    return m


def s256(h):
    v = int(h, 16)
    return v - (1 << 256) if v >= 1 << 255 else v


def fetch_hour(t0):
    t1 = t0 + 3600
    q = f"timestamp=gte:{t0}&timestamp=lt:{t1}&limit=100&order=asc"
    sw = paged(f"/api/v1/contracts/results/logs?topic0={V3SWAP}&{q}") + paged(f"/api/v1/contracts/results/logs?topic0={V2SWAP}&{q}")
    res = paged(f"/api/v1/contracts/results?{q}")
    sw = [{k: l[k] for k in ("timestamp", "transaction_hash", "transaction_index", "contract_id", "address", "topics", "data", "index", "block_number")} for l in sw]
    res = [{"ts": r["timestamp"], "hash": r["hash"], "from": r["from"], "to": r["to"], "cid": r.get("contract_id"),
            "sel": (r.get("function_parameters") or "")[:10], "gas_used": r.get("gas_used"), "gas_limit": r.get("gas_limit"),
            "amount": r.get("amount"), "result": r.get("result"), "status": r.get("status")} for r in res]
    return sw, res


def decode_main(l):
    w = l["data"][2:]
    a0 = s256(w[0:64]); a1 = s256(w[64:128])
    usdc = a0 / 1e6; hbar = a1 / 1e8  # pool perspective: + = into pool
    return usdc, hbar


def day_report(day, sw, res):
    byhash = {r["hash"]: r for r in res}
    main = [l for l in sw if l["contract_id"] == MAIN]
    vol = 0.0; to_c = Counter(); to_v = defaultdict(float); fr_v = defaultdict(float); fr_n = Counter()
    buys = sells = 0; npool = Counter(l["transaction_hash"] for l in sw)
    multi = 0; sizes = []
    for l in main:
        usdc, hbar = decode_main(l)
        v = abs(usdc); vol += v; sizes.append(v)
        if usdc > 0: buys += 1
        else: sells += 1
        r = byhash.get(l["transaction_hash"])
        to = KNOWN_TO.get(eid(r["to"]) if r and eid(r["to"]) else "", (eid(r["to"]) or r["to"][:12]) if r else "NO_RESULT")
        fr = (eid(r["from"]) or r["from"][:12]) if r else "NO_RESULT"
        to_c[to] += 1; to_v[to] += v; fr_v[fr] += v; fr_n[fr] += 1
        if npool[l["transaction_hash"]] > 1: multi += 1
    sizes.sort()
    med = sizes[len(sizes) // 2] if sizes else 0
    pools = Counter(l["contract_id"] for l in sw)
    print(f"[{day}] ALL-HEDERA swaps={len(sw)} txs={len(npool)} contract_results={len(res)} | MAIN V2 USDC/HBAR swaps={len(main)} "
          f"vol=${vol:,.0f} buyHBAR={buys} sellHBAR={sells} median=${med:,.0f} p90=${sizes[int(.9*len(sizes))] if sizes else 0:,.0f} "
          f"multi-pool-tx={multi} unmatched_results={to_c.get('NO_RESULT',0)}", flush=True)
    print(f"[{day}]   main by tx.to : " + "; ".join(f"{k} n={to_c[k]} ${to_v[k]:,.0f}" for k, _ in sorted(to_v.items(), key=lambda x: -x[1])[:8]), flush=True)
    print(f"[{day}]   main by from  : " + "; ".join(f"{k} n={fr_n[k]} ${fr_v[k]:,.0f}" for k, _ in sorted(fr_v.items(), key=lambda x: -x[1])[:8]), flush=True)
    print(f"[{day}]   top pools(all): " + ", ".join(f"{p}:{n}" for p, n in pools.most_common(8)), flush=True)


def main():
    ndays = int(sys.argv[1]) if len(sys.argv) > 1 else 14
    now = int(time.time())
    today = dt.datetime.fromtimestamp(now, dt.timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    for k in range(ndays):
        d0 = today - dt.timedelta(days=k)
        day = d0.strftime("%Y-%m-%d")
        fn = f"{DATA}/chain/{day}.json.gz"
        partial = (k == 0)
        if os.path.exists(fn) and not partial:
            blob = json.load(gzip.open(fn))
            print(f"[{day}] cached", flush=True); day_report(day, blob["swaps"], blob["results"]); continue
        t_start = int(d0.timestamp()); t_end = min(t_start + 86400, now)
        hours = list(range(t_start, t_end, 3600))
        t = time.time()
        with ThreadPoolExecutor(6) as ex:
            parts = list(ex.map(fetch_hour, hours))
        sw = [x for p in parts for x in p[0]]; res = [x for p in parts for x in p[1]]
        for l in sw:
            pool_meta(l["contract_id"], l["address"], "v3" if l["topics"][0] == V3SWAP else "v2")
        json.dump(POOLS, open(POOLS_F, "w"))
        blob = {"day": day, "t_start": t_start, "t_end": t_end, "partial": t_end < t_start + 86400, "swaps": sw, "results": res}
        tmp = fn + ".tmp"
        with gzip.open(tmp, "wt") as f: json.dump(blob, f)
        os.replace(tmp, fn)
        print(f"[{day}] fetched {len(hours)} h in {time.time()-t:.0f}s{' (PARTIAL day)' if blob['partial'] else ''}", flush=True)
        day_report(day, sw, res)
    print("DONE", flush=True)


if __name__ == "__main__":
    main()
