#!/usr/bin/env python3
"""Full transaction record (node, payer, validStart, type, valid duration, max fee) for every main-pool swap, newest day first.
Cache: data/txmeta/DAY.json.gz  {consensus_ts: {...}}. Prints per-day findings per account as each day completes.
usage: fetch_txmeta.py [day ...]
"""
import gzip, json, os, sys, glob, time, urllib.request
from collections import defaultdict, Counter
from concurrent.futures import ThreadPoolExecutor
import numpy as np
import analyze as A

M = "https://mainnet-public.mirrornode.hedera.com/api/v1/transactions?timestamp="
OUT = f"{A.DATA}/txmeta"


def get(ts):
    for k in range(6):
        try:
            t = json.load(urllib.request.urlopen(M + ts, timeout=20))["transactions"]
            t = [x for x in t if x["consensus_timestamp"] == ts and not x.get("parent_consensus_timestamp")] or t
            x = t[0]
            return ts, {"node": x["node"], "txid": x["transaction_id"], "name": x["name"], "vs": x["valid_start_timestamp"],
                        "vdur": x["valid_duration_seconds"], "max_fee": x["max_fee"], "fee": x["charged_tx_fee"], "res": x["result"]}
        except Exception as e:
            time.sleep(0.5 * 2 ** k)
    return ts, None


def ns(s):
    a, b = s.split("."); return int(a) * 10 ** 9 + int((b + "000000000")[:9])


def report(day, swaps, meta):
    acc = defaultdict(list)
    for s in swaps:
        m = meta.get(s["timestamp"])
        if m: acc[s["from"]].append((s["timestamp"], m))
    print(f"[{day}] per account (top 12 by swaps): node mix | payer | type | vdur | sdk window: cons-validStart ms p0.5/p5/p50/p95/p99.5 | validStart ns-digit resolution", flush=True)
    for a, L in sorted(acc.items(), key=lambda kv: -len(kv[1]))[:12]:
        d = np.array([(ns(t) - ns(m["vs"])) / 1e6 for t, m in L])
        nodes = Counter(m["node"] for _, m in L).most_common(3)
        payer = Counter(m["txid"].split("-")[0] for _, m in L).most_common(1)[0][0]
        typ = Counter(m["name"][:8] for _, m in L).most_common(1)[0][0]
        vdur = Counter(m["vdur"] for _, m in L).most_common(1)[0][0]
        nn = [int(m["vs"].split(".")[1]) for _, m in L]
        res = "1ns" if any(x % 10 for x in nn) else "10ns" if any(x % 100 for x in nn) else "100ns" if any(x % 1000 for x in nn) else "us/ms"
        q = np.percentile(d, [0.5, 5, 50, 95, 99.5])
        print(f"[{day}]   {a:13} n={len(L):5d} nodes " + ",".join(f"{n}:{100*c//len(L)}%" for n, c in nodes) +
              f" | payer {payer}{'(self)' if payer == a else ''} | {typ} | vdur {vdur} | " + "/".join(f"{x:.0f}" for x in q) + f" | {res}", flush=True)


def main():
    os.makedirs(OUT, exist_ok=True)
    days = sys.argv[1:] or sorted([os.path.basename(f)[:10] for f in glob.glob(f"{A.DATA}/chain/*.json.gz")], reverse=True)
    for day in days:
        blob = json.load(gzip.open(f"{A.DATA}/chain/{day}.json.gz"))
        res = {r["hash"]: r for r in blob["results"]}
        swaps = [{"timestamp": s["timestamp"], "from": A.eid(res[s["transaction_hash"]]["from"]) if s["transaction_hash"] in res else "?"}
                 for s in blob["swaps"] if s["contract_id"] == A.MAIN]
        f = f"{OUT}/{day}.json.gz"
        meta = json.load(gzip.open(f)) if os.path.exists(f) else {}
        todo = sorted({s["timestamp"] for s in swaps} - set(meta), reverse=True)
        t0 = time.time()
        print(f"[{day}] swaps {len(swaps)}, cached {len(meta)}, to fetch {len(todo)}", flush=True)
        with ThreadPoolExecutor(12) as ex:
            for k, (ts, m) in enumerate(ex.map(get, todo)):
                if m: meta[ts] = m
                if (k + 1) % 500 == 0:
                    print(f"[{day}]   fetched {k+1}/{len(todo)} ({(k+1)/(time.time()-t0):.0f}/s)", flush=True)
                    json.dump(meta, gzip.open(f, "wt"))
        json.dump(meta, gzip.open(f, "wt"))
        miss = sum(1 for s in swaps if s["timestamp"] not in meta)
        print(f"[{day}] done {len(meta)} records, missing {miss}, {time.time()-t0:.0f} s", flush=True)
        report(day, swaps, meta)


if __name__ == "__main__":
    main()
