#!/usr/bin/env python3
"""Retail flow size and 'can we beat the arbers' on SaucerSwap V2 USDC/WHBAR 0.15% (0.0.3964804). Newest day first.

Flow classes per real swap (ref = Binance perp, else spot, in USD; dev_pre = pool mid before swap vs ref, bp; d = +1 taker buys HBAR):
  ARB     d*dev_pre < -15   (pool was already beyond the 15 bp fee band in the taker's favour -> profitable vs CEX at entry)
  NONARB  everything else (retail, rebalancers, slow traders)
  LP $ = notional * capture (LP edge vs ref at the trade, fee included); net60 adds the 60 s ref move.

Arb race simulation (exact V3 math inside the current tick range; validated vs real swaps to 1e-10, L constant in 94% of swaps):
  At every ref trade t with mid R the bot computes the optimal swap that moves the pool to the band edge
  R*(1-c)*(1-F) (buy HBAR) or R*(1+c)/(1-F) (sell HBAR), F = 0.15 % pool fee, c = CEX hedge cost; profit
  pi = HBAR*R*(1-+c) -+ USDC - gas ($0.015). If pi > $0.05 it lands at t+lambda (lambda = CEX print -> our consensus
  timestamp). It WINS if no real swap in the same direction lands before t+lambda, else LOSES. At most one shot
  between consecutive real swaps (no double counting); pool state always = real tape (our swap is not fed back).
Arber reaction: for each real ARB swap, age of the opportunity = swap time - first ref trade since the last real swap
  at which pi(c=0) > $0.05.

usage: beat.py [day ...]
"""
import gzip, json, os, sys, glob, datetime as dt
from collections import defaultdict, Counter
import numpy as np
import analyze as A

F = 0.0015; GAS = 0.015; MINPI = 0.05
LAMS = [0.25, 0.5, 1.0, 2.0, 5.0]; COSTS = [0.0, 5e-4, 1e-3]


def swaps(day):
    blob = json.load(gzip.open(f"{A.DATA}/chain/{day}.json.gz"))
    res = {r["hash"]: r for r in blob["results"]}
    L = [l for l in blob["swaps"] if l["contract_id"] == A.MAIN]
    L.sort(key=lambda l: (float(l["timestamp"]), l["index"]))
    rows = []
    for l in L:
        w = l["data"][2:]
        r = res.get(l["transaction_hash"])
        rows.append((float(l["timestamp"]), A.s256(w[0:64]) / 1e6, A.s256(w[64:128]) / 1e8, int(w[128:192], 16) / 2 ** 96,
                     int(w[192:256], 16), A.eid(r["from"]) if r else "?"))
    return blob, rows


def arb(s, L, R, c):
    """optimal arb vs CEX mid R on pool state (s = sqrt(WHBAR_raw/USDC_raw), L raw). returns (pi $, notional $, dir)."""
    P = 100.0 / (s * s)
    Pb = R * (1 - c) * (1 - F)      # buy HBAR from pool up to here
    if P < Pb:
        s1 = (100.0 / Pb) ** 0.5
        h = L * (s - s1) / 1e8; u = L * (1 / s1 - 1 / s) / (1 - F) / 1e6
        return h * R * (1 - c) - u - GAS, u, 1
    Ps = R * (1 + c) / (1 - F)      # sell HBAR into pool down to here
    if P > Ps:
        s1 = (100.0 / Ps) ** 0.5
        h = L * (s1 - s) / (1 - F) / 1e8; u = L * (1 / s - 1 / s1) / 1e6
        return u - h * R * (1 + c) - GAS, u, -1
    return 0.0, 0.0, 0


def day_run(day):
    blob, sw = swaps(day)
    refname = next((v for v in ["binance_perp", "binance_spot"] if os.path.exists(f"{A.DATA}/cex/{v}/{day}.npz")), None)
    if not sw or not refname:
        print(f"[{day}] skip (swaps {len(sw)}, ref {refname})", flush=True); return None
    ref = A.load_venue(refname, day)
    t0, t1 = blob["t_start"], blob["t_end"]; hrs = (t1 - t0) / 3600
    ts = np.array([x[0] for x in sw]); usdc = np.array([x[1] for x in sw]); hb = np.array([x[2] for x in sw])
    sq = np.array([x[3] for x in sw]); Ls = np.array([x[4] for x in sw], float); frm = [x[5] for x in sw]
    post = 100.0 / sq ** 2; pre = np.concatenate([[np.nan], post[:-1]])
    d = np.where(hb < 0, 1, -1); notional = np.abs(usdc); exe = notional / np.abs(hb)
    r0 = A.at(ref, ts); r60 = A.at(ref, ts + 60)
    cap = d * (exe / r0 - 1) * 1e4; net60 = cap - d * (r60 / r0 - 1) * 1e4
    dev = (pre / r0 - 1) * 1e4
    isarb = d * dev < -15
    tag = f"[{day}{' PARTIAL' if blob.get('partial') else ''}]"
    out = {"day": day, "hrs": hrs}
    print(f"{tag} ===== ref={refname} swaps={len(sw)} vol=${notional.sum():,.0f}", flush=True)
    for name, m in [("ARB", isarb), ("NONARB", ~isarb & np.isfinite(dev))]:
        w = notional[m]
        lp = np.nansum(w * cap[m]) / 1e4; lp60 = np.nansum(w * net60[m]) / 1e4
        out[name] = (w.sum(), lp, lp60)
        print(f"{tag}   {name:6} n={m.sum():5d} ${w.sum():>11,.0f} ({100*w.sum()/notional.sum():4.1f}%) median ${np.median(w) if len(w) else 0:,.0f} | "
              f"LP edge {A.wavg(cap[m], w):+6.1f} bp = ${lp:+,.0f}, net60 {A.wavg(net60[m], w):+6.1f} bp = ${lp60:+,.0f} | accounts {len(set(np.array(frm)[m]))}", flush=True)
    # non-arb by who
    m = ~isarb & np.isfinite(dev)
    acc = defaultdict(lambda: [0.0, 0.0, 0])
    for i in np.where(m)[0]:
        acc[frm[i]][0] += notional[i]; acc[frm[i]][1] += notional[i] * cap[i] / 1e4; acc[frm[i]][2] += 1
    top = sorted(acc.items(), key=lambda kv: -kv[1][0])[:6]
    print(f"{tag}   NONARB top accounts: " + "; ".join(f"{a} n={v[2]} ${v[0]:,.0f} LP${v[1]:+,.0f}" for a, v in top), flush=True)
    # ---- arb race
    rts, rmid = ref["ts"], ref["mid"]
    k = (rts >= t0) & (rts < t1); rts, rmid = rts[k], rmid[k]
    chg = np.concatenate([[True], np.diff(rmid) != 0]); rts, rmid = rts[chg], rmid[chg]
    nxt_same = {}  # for each swap index i: next index j>=i with same direction
    res = {}
    for c in COSTS:
        for lam in LAMS:
            j = np.searchsorted(ts, rts[0], side="right") - 1
            win = lose = 0; pi_w = 0.0; not_w = 0.0; pi_l = 0.0; fired_after = -2
            for t, R in zip(rts, rmid):
                while j + 1 < len(ts) and ts[j + 1] <= t:
                    j += 1
                if j < 0 or fired_after == j:
                    continue
                pi, u, dr = arb(sq[j], Ls[j], R, c)
                if pi <= MINPI:
                    continue
                fired_after = j
                q = j + 1
                while q < len(ts) and d[q] != dr:
                    q += 1
                if q < len(ts) and ts[q] < t + lam:
                    lose += 1; pi_l += pi
                else:
                    win += 1; pi_w += pi; not_w += u
            res[(c, lam)] = (win, lose, pi_w, not_w, pi_l)
    out["race"] = res
    for c in COSTS:
        print(f"{tag}   bot @hedge {c*1e4:.0f}bp: " + " | ".join(
            f"lam {lam}s win {res[(c, lam)][0]}/{res[(c, lam)][0]+res[(c, lam)][1]} ${res[(c, lam)][2]:,.0f} on ${res[(c, lam)][3]:,.0f}"
            for lam in LAMS), flush=True)
    # arber reaction age (c = 0)
    ages = []; who = defaultdict(list)
    j = -1; open_t = None; ri = 0
    for i in np.where(isarb)[0]:
        lo = ts[i - 1] if i > 0 else t0
        sel = np.where((rts > lo) & (rts <= ts[i]))[0]
        o = None
        for q in sel:
            if arb(sq[i - 1], Ls[i - 1], rmid[q], 0.0)[0] > MINPI:
                o = rts[q]; break
        if o is not None:
            ages.append(ts[i] - o); who[frm[i]].append(ts[i] - o)
    if ages:
        a = np.array(ages)
        print(f"{tag}   real ARB opportunity age at fill (s): n {len(a)} p10 {np.percentile(a,10):.1f} median {np.median(a):.1f} p90 {np.percentile(a,90):.1f}; "
              f"<0.5s {100*np.mean(a<0.5):.0f}% <1s {100*np.mean(a<1):.0f}% <2s {100*np.mean(a<2):.0f}% <5s {100*np.mean(a<5):.0f}%", flush=True)
        tw = sorted(who.items(), key=lambda kv: -len(kv[1]))[:6]
        print(f"{tag}   per arber median age: " + "; ".join(f"{a} n={len(v)} {np.median(v):.1f}s" for a, v in tw), flush=True)
    return out


def main():
    days = sys.argv[1:] or sorted([os.path.basename(f)[:10] for f in glob.glob(f"{A.DATA}/chain/*.json.gz")], reverse=True)
    tot = defaultdict(float); n = 0; race = defaultdict(lambda: np.zeros(5))
    for day in days:
        o = day_run(day)
        if not o or o["hrs"] < 23: continue
        n += 1
        for kk in ("ARB", "NONARB"):
            for z, v in enumerate(o[kk]): tot[(kk, z)] += v
        for key, v in o["race"].items(): race[key] += np.array(v)
        print(f"[CUM {n} full days] per day: ARB ${tot[('ARB',0)]/n:,.0f} (LP ${tot[('ARB',1)]/n:+,.0f}) | NONARB ${tot[('NONARB',0)]/n:,.0f} (LP edge ${tot[('NONARB',1)]/n:+,.0f}, net60 ${tot[('NONARB',2)]/n:+,.0f}) | "
              f"bot lam1s hedge5bp ${race[(5e-4,1.0)][2]/n:,.0f}/day, lam0.5s hedge0 ${race[(0.0,0.5)][2]/n:,.0f}/day", flush=True)
    print("DONE", flush=True)


if __name__ == "__main__":
    main()
