#!/usr/bin/env python3
"""Compare hlat probe results across hosts. Drops each host's first tx per node (cold TCP/TLS setup).
usage: compare.py file.jsonl ..."""
import json, sys, statistics as st
from collections import defaultdict

rows = [json.loads(l) for f in sys.argv[1:] for l in open(f) if l.strip()]
seen = set(); by = defaultdict(list); pre = defaultdict(list); desc = {}; tcp = {}
for r in sorted(rows, key=lambda r: r["send_ns"]):
    k = (r["host"], r["node"])
    if k not in seen:
        seen.add(k); continue  # cold first send
    if r.get("result") != "SUCCESS":
        continue
    by[k].append(r["send_to_cons_ms"]); pre[k].append(r["precheck_ms"]); desc[r["node"]] = r["desc"].replace("Hosted by ", ""); tcp[k] = r["tcp_ms"]
hosts = sorted({h for h, _ in by})
for h in hosts:
    ks = sorted([k for k in by if k[0] == h], key=lambda k: st.median(by[k]))
    allv = [v for k in ks for v in by[k]]
    print(f"\n=== {h}: {len(allv)} warm txs; best node median {st.median(by[ks[0]]):.0f} ms; all-node median {st.median(allv):.0f} ms")
    print(f"  {'node':8} {'where (self-reported)':38} {'n':>2} {'med':>6} {'min':>6} {'max':>6}  precheck  tcp")
    for k in ks[:8]:
        v = by[k]
        print(f"  {k[1]:8} {desc[k[1]][:38]:38} {len(v):2d} {st.median(v):6.0f} {min(v):6.0f} {max(v):6.0f}  {st.median(pre[k]):6.0f}  {tcp[k]:5.0f}")
    print(f"  ... worst: " + ", ".join(f"{k[1]} {st.median(by[k]):.0f}" for k in ks[-3:]))
# per node: which host is fastest
print("\n=== best host per node (median send->consensus, ms)")
nodes = sorted({n for _, n in by}, key=lambda n: min(st.median(by[(h, n)]) for h in hosts if (h, n) in by))
for n in nodes[:10]:
    print(f"  {n:8} {desc[n][:34]:34} " + "  ".join(f"{h} {st.median(by[(h, n)]):5.0f}" for h in hosts if (h, n) in by))
