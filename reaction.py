#!/usr/bin/env python3
"""Arber reaction latency and signal venue. Newest day first; prints per day, then cumulative.

For every swap by an ARBER account (beat2 classification) that is ARB-class (pool beyond the 15 bp fee band vs Binance spot USD
in the taker's favour), and for each venue V, delay = swap consensus time - time of V's most recent mid-proxy change in the swap's
direction (taker buys HBAR -> V moved up). Placebo: same statistic at swap time - 20 s. Excess = real share - placebo share per
delay bin; a reacting arber shows a positive excess concentrated at its latency on the venue it watches.
"""
import os, sys, glob
from collections import defaultdict
import numpy as np
import analyze as A, beat2 as B

VEN = ["binance_spot", "binance_perp", "okx_perp", "coinbase"]
BINS = [0, 0.1, 0.2, 0.3, 0.5, 1.0, 2.0, 5.0, 1e9]
LBL = ["0-100ms", "100-200", "200-300", "300-500", "0.5-1s", "1-2s", "2-5s", ">5s"]


def last_move(ts, mid, t, d):
    """time of the last mid change before t in direction d (vectorised over t, d)."""
    ch = np.diff(mid)
    up_t = ts[1:][ch > 0]; dn_t = ts[1:][ch < 0]
    out = np.full(len(t), np.nan)
    for arr, sgn in ((up_t, 1), (dn_t, -1)):
        m = d == sgn
        i = np.searchsorted(arr, t[m], side="left") - 1
        out[m] = np.where(i >= 0, arr[np.clip(i, 0, None)], np.nan)
    return t - out


def hist(x):
    x = x[np.isfinite(x)]
    h, _ = np.histogram(x, BINS)
    return h / max(len(x), 1)


def main():
    days = sorted([os.path.basename(f)[:10] for f in glob.glob(f"{A.DATA}/chain/*.json.gz")], reverse=True)
    arbers, cnt = B.classify(days)
    cum = defaultdict(lambda: [np.zeros(len(LBL)), np.zeros(len(LBL)), 0])
    for day in days:
        if not all(os.path.exists(f"{A.DATA}/cex/{v}/{day}.npz") for v in VEN):
            continue
        blob, rows, ref = B.load_day(day)
        if blob.get("partial"):
            continue
        refs = {v: A.load_venue(v, day) for v in VEN}
        ts = np.array([r[0] for r in rows]); hb = np.array([r[2] for r in rows]); sq = np.array([r[3] for r in rows])
        d = np.where(hb < 0, 1, -1); post = 100 / sq ** 2; pre = np.concatenate([[np.nan], post[:-1]])
        dev = (pre / A.at(refs["binance_spot"], ts) - 1) * 1e4
        frm = np.array([r[5] for r in rows])
        sel = np.isin(frm, list(arbers)) & (d * dev < -15)
        print(f"[{day}] arber ARB-class swaps: {sel.sum()}", flush=True)
        for v in VEN:
            R = refs[v]
            real = last_move(R["ts"], R["mid"], ts[sel], d[sel]); plac = last_move(R["ts"], R["mid"], ts[sel] - 20, d[sel])
            hr, hp = hist(real), hist(plac)
            print(f"[{day}]   {v:12} real%  " + " ".join(f"{l}:{100*a:4.1f}" for l, a in zip(LBL, hr)), flush=True)
            print(f"[{day}]   {'':12} EXCESS " + " ".join(f"{l}:{100*(a-b):+5.1f}" for l, a, b in zip(LBL, hr, hp)), flush=True)
            for a in list(set(frm[sel])) + ["ALL"]:
                m = (frm[sel] == a) if a != "ALL" else np.ones(sel.sum(), bool)
                c = cum[(v, a)]; n = m.sum()
                c[0] += hist(real[m]) * n; c[1] += hist(plac[m]) * n; c[2] += n
    print("\n===== CUMULATIVE (excess = real - placebo, % of swaps; peak = reaction latency on the venue the arber watches)", flush=True)
    top = sorted([a for a in arbers], key=lambda a: -cnt[a][1])[:8]
    for a in ["ALL"] + top:
        print(f"-- {a} (arb-class swaps all days {cnt[a][1] if a != 'ALL' else ''})", flush=True)
        for v in VEN:
            r, p, n = cum[(v, a)]
            if n == 0: continue
            ex = (r - p) / n * 100
            k = int(np.argmax(ex))
            print(f"   {v:12} n={int(n):5d} " + " ".join(f"{l}:{e:+5.1f}" for l, e in zip(LBL, ex)) + f"  | peak {LBL[k]}", flush=True)


if __name__ == "__main__":
    main()
