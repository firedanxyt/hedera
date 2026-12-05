#!/usr/bin/env python3
"""Exact arber latency from chain records + CEX exchange timestamps (one day).

Per arber account:
  backdate B: if its consensus - validStart spread (p0.5..p99.5) < 1.5 s it uses a FIXED backdate; B = whole seconds below p0.5
              (assumption, validated by causality below). Else SDK-random window -> no per-tx build time.
  build = validStart + B (their clock), cons = consensus timestamp (median of node receipt times).
  build -> cons = their submit+gossip+consensus time (includes their clock offset).
Event-level cross-correlogram (no grid), per CEX trade stream (exchange timestamps: Binance spot T in us, perp T in ms):
  for every swap and every CEX trade in [anchor - 1 s, anchor) whose price moved in the swap's direction vs the previous trade
  (taker buys HBAR -> uptick), histogram anchor - trade_time in 2 ms bins. Placebo: anchor - 7.3 s. EXCESS = real - placebo per swap.
  A bot reacting to that stream shows a spike at its reaction delay; onset = first bin with excess > 3 sd of the placebo.
usage: lat_exact.py DAY
"""
import gzip, json, sys
from collections import Counter, defaultdict
import numpy as np
import analyze as A, beat2 as B

day = sys.argv[1] if len(sys.argv) > 1 else "2026-12-02"
STREAMS = ["binance_perp", "binance_spot", "okx_perp", "coinbase"]
BW = 2.0; MAXMS = 1000.0; PLACEBO = 7300.0
edges = np.arange(0, MAXMS + BW, BW)


def ns(s):
    a, b = s.split("."); return int(a) * 10 ** 9 + int((b + "000000000")[:9])


blob, rows, _ = B.load_day(day)
meta = json.load(gzip.open(f"{A.DATA}/txmeta/{day}.json.gz"))
res = {r["hash"]: r for r in blob["results"]}
sw = [s for s in blob["swaps"] if s["contract_id"] == A.MAIN]
sw.sort(key=lambda l: (float(l["timestamp"]), l["index"]))
assert len(sw) == len(rows)
acct = np.array([r[5] for r in rows]); hb = np.array([r[2] for r in rows]); d = np.where(hb < 0, 1, -1)
cons = np.array([ns(s["timestamp"]) for s in sw], dtype=np.int64)
vs = np.array([ns(meta[s["timestamp"]]["vs"]) if s["timestamp"] in meta else 0 for s in sw], dtype=np.int64)
node = np.array([meta.get(s["timestamp"], {}).get("node", "?") for s in sw])

cex = {}
for v in STREAMS:
    R = A.load_venue(v, day)  # ts seconds (exchange time), px
    t = R["ts"]; p = R["px"]
    up = np.concatenate([[False], np.diff(p) > 0]); dn = np.concatenate([[False], np.diff(p) < 0])
    cex[v] = (t * 1e3, up, dn)
    dt_ = np.diff(t * 1e3); print(f"[{day}] {v}: {len(t)} trades, timestamp resolution: min nonzero gap {dt_[dt_ > 0].min():.4f} ms", flush=True)


def correlogram(anchor_ms, dirs, v):
    tm, up, dn = cex[v]
    out = np.zeros(len(edges) - 1)
    for a, dd in zip(anchor_ms, dirs):
        m = up if dd > 0 else dn
        i0, i1 = np.searchsorted(tm, a - MAXMS), np.searchsorted(tm, a)
        x = a - tm[i0:i1][m[i0:i1]]
        out += np.histogram(x, edges)[0]
    return out


arbers, cnt = B.classify([day])
top = sorted(set(acct), key=lambda a: -np.sum(acct == a))[:9]
print(f"\n[{day}] per account: B = fixed backdate (assumed whole s), build->consensus ms (p1/p10/p50/p90/p99), nodes", flush=True)
for a in top:
    m = acct == a
    if m.sum() < 15: continue
    cv = (cons[m] - vs[m]) / 1e6
    lo, hi = np.percentile(cv, [0.5, 99.5])
    fixed = hi - lo < 1500
    Bk = np.floor(lo / 1000) * 1000 if fixed else None
    nodes = ",".join(f"{n}:{100*c//m.sum()}%" for n, c in Counter(node[m]).most_common(2))
    if fixed:
        bc = cv - Bk
        print(f"[{day}] {a:13} n={m.sum():4d} B={Bk/1000:.0f}s build->cons " + "/".join(f"{x:.0f}" for x in np.percentile(bc, [1, 10, 50, 90, 99])) + f" | {nodes}", flush=True)
    else:
        print(f"[{day}] {a:13} n={m.sum():4d} SDK-random backdate (spread {hi-lo:.0f} ms): no per-tx build time | {nodes}", flush=True)
    anchors = [("cons", cons[m] / 1e6)] + ([("build", (vs[m] / 1e6) + Bk)] if fixed else [])
    for nm, an in anchors:
        for v in STREAMS:
            real = correlogram(an, d[m], v) / m.sum(); plac = correlogram(an - PLACEBO, d[m], v) / m.sum()
            ex = real - plac
            sd = np.std(plac[len(plac)//2:]) if plac.any() else 0
            # 3-sd onset over the placebo noise, on 10 ms smoothing
            k5 = np.convolve(ex, np.ones(5) / 5, "same")
            on = np.where(k5 > 3 * max(sd, 1e-9) / np.sqrt(5))[0]
            pk = int(np.argmax(k5))
            mass = lambda lo_, hi_: ex[int(lo_ / BW):int(hi_ / BW)].sum()
            print(f"[{day}]     anchor={nm:5} {v:12} peak {edges[pk]:5.0f}-{edges[pk]+10:.0f} ms (excess {k5[pk]*5:.3f}/swap per 10 ms) | onset {edges[on[0]] if len(on) else float('nan'):5.0f} ms | "
                  f"excess mass 0-20 {mass(0,20):+.2f} 20-100 {mass(20,100):+.2f} 100-300 {mass(100,300):+.2f} 300-1000 {mass(300,1000):+.2f}", flush=True)
