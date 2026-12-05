#!/usr/bin/env python3
"""beat3 (2026-12-04, user: no CEX at all): the beat2 replay with NO hedge. Inventory capped at INVCAP HBAR (cap + clip: a trade
that would push |inventory| past the cap is clipped to the cap; no skew). P&L split: EDGE = each trade vs the ref mid at landing;
INVENTORY = the rest (inventory carried at the ref mid to the end of the day). usage: INVCAPS=0,2e6,1e6 beat3.py DAY...

Retail flow and a counterfactual arb bot on SaucerSwap V2 USDC/WHBAR 0.15% (0.0.3964804). Newest day first.

1) Account classes over all cached days (ref = Binance perp, else spot, USD):
   swap is ARB-class if the pool was already beyond the 15 bp fee band in the taker's favour (d*dev_pre < -15 bp).
   ARBER account = >= 20 swaps and >= 40 % of its swaps ARB-class. RETAIL = every other account.
2) Counterfactual replay of the pool (exact V3 math in the current range, L = real in-range L of the latest real swap):
   - real RETAIL swaps are replayed with their exact input amounts (fee incl.);
   - real ARBER swaps are replayed only if still beyond the fee band in the counterfactual pool, else dropped;
   - our bot: at each Binance mid change t it targets the band edge R(1-c)(1-F) / R(1+c)/(1-F) (c = hedge cost);
     if the optimal swap earns > $0.05 after gas it lands at t+lambda with sqrtPriceLimit = target (trades only what is
     left after any swaps that landed first); hedge fills at Binance mid at land + 3 s (Hedera confirmation), cost c.
   Validation: lambda = inf (no bot) must reproduce the real pool price (drift printed).
usage: beat2.py [day ...]
"""
import gzip, json, os, sys, glob
from collections import defaultdict
import numpy as np
import analyze as A

HEDGE = os.environ.get("HEDGE"); HREF = None  # hedge venue (default: the signal ref)
F = 0.0015; GAS = 0.015; MINPI = 0.05; HEDGE_DELAY = 3.0
LAMS = [float(x) for x in os.environ.get("LAMS", "0.5,1.0,2.0,5.0").split(",")]
CAPS = [float(x) for x in os.environ.get("INVCAPS", "0,2e6,1e6,5e5").split(",")]
COSTS = [float(x) for x in os.environ.get("COSTS", "0,5e-4,1e-3").split(",")]


def load_day(day):
    blob = json.load(gzip.open(f"{A.DATA}/chain/{day}.json.gz"))
    res = {r["hash"]: r for r in blob["results"]}
    L = sorted([l for l in blob["swaps"] if l["contract_id"] == A.MAIN], key=lambda l: (float(l["timestamp"]), l["index"]))
    rows = []
    for l in L:
        w = l["data"][2:]; r = res.get(l["transaction_hash"])
        rows.append((float(l["timestamp"]), A.s256(w[0:64]), A.s256(w[64:128]), int(w[128:192], 16) / 2 ** 96, int(w[192:256], 16),
                     A.eid(r["from"]) if r else "?"))
    ref = None
    for v in ["binance_spot", "binance_perp"]:
        if os.path.exists(f"{A.DATA}/cex/{v}/{day}.npz"):
            ref = (v, A.load_venue(v, day)); break
    return blob, rows, ref


def classify(days):
    cnt = defaultdict(lambda: [0, 0])
    for day in days:
        blob, rows, ref = load_day(day)
        if not ref or len(rows) < 2: continue
        ts = np.array([r[0] for r in rows]); sq = np.array([r[3] for r in rows]); hb = np.array([r[2] for r in rows])
        post = 100 / sq ** 2; pre = np.concatenate([[np.nan], post[:-1]]); d = np.where(hb < 0, 1, -1)
        dev = (pre / A.at(ref[1], ts) - 1) * 1e4
        for i, r in enumerate(rows):
            if np.isfinite(dev[i]):
                cnt[r[5]][0] += 1; cnt[r[5]][1] += int(d[i] * dev[i] < -15)
    return {a for a, (n, k) in cnt.items() if n >= 20 and k / n >= 0.4}, cnt


def price(s):
    return 100.0 / (s * s)


def s_of(P):
    return (100.0 / P) ** 0.5


def apply_input(s, L, usdc_raw, hb_raw):
    """real swap replayed by its exact input (pool-perspective raw amounts, input > 0)."""
    if usdc_raw > 0:   # USDC in, HBAR out: 1/s rises
        return 1.0 / (1.0 / s + usdc_raw * (1 - F) / L)
    return s + hb_raw * (1 - F) / L  # WHBAR in


def swap_to(s, L, Pt):
    """our swap moving the pool to price Pt; returns (s1, usdc $ signed for us (+ received), hbar signed for us)."""
    s1 = s_of(Pt)
    if s1 < s:  # buy HBAR: WHBAR out, USDC in
        h = L * (s - s1) / 1e8; u = L * (1 / s1 - 1 / s) / (1 - F) / 1e6
        return s1, -u, h
    h = L * (s1 - s) / (1 - F) / 1e8; u = L * (1 / s - 1 / s1) / 1e6
    return s1, u, -h


def run(rows, rts, rmid, ref, arbers, lam, c, cap=0.0, t_end=None):
    """counterfactual replay; lam = None -> no bot."""
    n = len(rows); s = rows[0][3]; i = 1
    pend = None  # (t_exec, Ptarget, dir)
    pnl = 0.0; vol = 0.0; ntr = 0; inv = 0.0; maxinv = 0.0; drop = 0; drop_usd = 0.0; edge = 0.0; cash = 0.0; nclip = 0; fills = []
    drift = []
    ri = 0; nr = len(rts)

    def real_swap(k, s):
        nonlocal drop, drop_usd
        t, u, h, sq_real, Lr, frm = rows[k]
        Lp = rows[k - 1][4]
        P = price(s); R = float(A.at(ref, np.array([t]))[0])
        d = 1 if h < 0 else -1
        # an arber trades in the counterfactual only if the pool is at least as mispriced for them as it really was
        dev_real = d * (price(rows[k - 1][3]) / R - 1) * 1e4
        if frm in arbers and np.isfinite(R) and d * (P / R - 1) * 1e4 > dev_real + 1.0:
            drop += 1; drop_usd += abs(u) / 1e6
            return s
        return apply_input(s, Lp, u if u > 0 else 0, h if h > 0 else 0)

    while True:
        tn_swap = rows[i][0] if i < n else np.inf
        tn_ref = rts[ri] if ri < nr else np.inf
        tn_exec = pend[0] if pend else np.inf
        t = min(tn_swap, tn_ref, tn_exec)
        if t == np.inf: break
        if t == tn_swap:
            s = real_swap(i, s)
            if lam is None: drift.append(abs(price(s) / price(rows[i][3]) - 1) * 1e4)
            i += 1; continue
        if t == tn_exec:
            _, Pt, dr, Rd = pend; pend = None
            P = price(s); L = rows[i - 1][4]
            if (dr > 0 and P < Pt) or (dr < 0 and P > Pt):
                if cap > 0:  # clip so |inventory| <= cap
                    _, _, dh0 = swap_to(s, L, Pt)
                    room = cap - inv if dh0 > 0 else cap + inv
                    if room <= 1.0: continue
                    if abs(dh0) > room:
                        nclip += 1
                        s1 = s - room * 1e8 / L if dh0 > 0 else s + room * (1 - F) * 1e8 / L
                        Pt = price(s1)
                s, du, dh = swap_to(s, L, Pt)
                Rl = float(A.at(ref, np.array([t]))[0])
                if not np.isfinite(Rl): Rl = Rd
                edge += du + dh * Rl - GAS          # value at the ref mid at landing
                cash += du - GAS
                vol += abs(du); ntr += 1; inv += dh; maxinv = max(maxinv, abs(inv)); fills.append((t, dh))
            continue
        # ref update
        R = rmid[ri]; ri += 1
        if lam is None or pend or i == 0: continue
        P = price(s); L = rows[i - 1][4]
        Pb = R * (1 - c) * (1 - F); Ps = R * (1 + c) / (1 - F)
        for Pt, dr, ok in ((Pb, 1, P < Pb), (Ps, -1, P > Ps)):
            if ok:
                _, du, dh = swap_to(s, L, Pt)
                pi = du + dh * R * (1 - c if dh > 0 else 1 + c) - GAS
                if pi > MINPI:
                    pend = (t + lam, Pt, dr, R)
    # FIFO hold time: each HBAR of inventory from the time it was opened to the time an opposite fill closed it (HBAR-weighted)
    from collections import deque
    q = deque(); held = []  # q: (t_open, signed hbar); held: (seconds, hbar)
    for tf, dh in fills:
        x = dh
        while x != 0 and q and np.sign(q[0][1]) != np.sign(x):
            t0, h0 = q[0]; m = min(abs(h0), abs(x))
            held.append((tf - t0, m)); x += np.sign(h0) * m * (1 if np.sign(x) < 0 else 1) * (-1 if np.sign(x) > 0 else 1) * -1 if False else 0
            x = x + m if x < 0 else x - m
            h0 = h0 - m if h0 > 0 else h0 + m
            if abs(h0) < 1e-9: q.popleft()
            else: q[0] = (t0, h0)
        if abs(x) > 1e-9: q.append((tf, x))
    if held:
        hs = np.array(held); o = np.argsort(hs[:, 0]); c = np.cumsum(hs[o, 1]) / hs[:, 1].sum()
        hq = lambda p: float(hs[o, 0][np.searchsorted(c, p)])
        hold = (hq(0.5), hq(0.9), float(hs[hs[:, 0] <= 60, 1].sum() / hs[:, 1].sum()), float(hs[hs[:, 0] <= 600, 1].sum() / hs[:, 1].sum()))
    else:
        hold = (np.nan, np.nan, np.nan, np.nan)
    Re = float(A.at(ref, np.array([t_end]))[0]) if t_end else np.nan
    pnl = cash + inv * Re  # inventory marked at the end-of-day ref mid
    return {"hold": hold, "pnl": pnl, "edge": edge, "invpnl": pnl - edge, "nclip": nclip, "vol": vol, "n": ntr, "maxinv_hbar": maxinv, "endinv": inv, "drop": drop, "drop_usd": drop_usd,
            "drift_med": float(np.median(drift)) if drift else None, "drift_p99": float(np.percentile(drift, 99)) if drift else None}


def main():
    all_days = sorted([os.path.basename(f)[:10] for f in glob.glob(f"{A.DATA}/chain/*.json.gz")], reverse=True)
    days = sys.argv[1:] or all_days
    arbers, cnt = classify(all_days)
    print(f"ARBER accounts ({len(arbers)}): " + ", ".join(f"{a}({cnt[a][0]},{100*cnt[a][1]//cnt[a][0]}%)" for a in sorted(arbers, key=lambda a: -cnt[a][0])), flush=True)
    global HREF
    cum = defaultdict(float); nd = 0
    for day in days:
        blob, rows, ref = load_day(day)
        if not ref or len(rows) < 10:
            print(f"[{day}] skip", flush=True); continue
        refname, rv = ref
        if HEDGE:
            HREF = A.load_venue(HEDGE, day)
            if HREF is None:
                print(f"[{day}] skip: no {HEDGE} data", flush=True); continue
            hv = (HREF["px"] * HREF["qty"])[(HREF["ts"] >= blob["t_start"]) & (HREF["ts"] < blob["t_end"])].sum() if "qty" in HREF else float("nan")
            print(f"[{day}] hedge venue {HEDGE}: day volume ${hv:,.0f}", flush=True)
        ts = np.array([r[0] for r in rows]); usdc = np.array([r[1] for r in rows]) / 1e6; hb = np.array([r[2] for r in rows]) / 1e8
        sq = np.array([r[3] for r in rows]); post = 100 / sq ** 2; pre = np.concatenate([[np.nan], post[:-1]])
        d = np.where(hb < 0, 1, -1); notional = np.abs(usdc); exe = notional / np.abs(hb)
        r0 = A.at(rv, ts); cap = d * (exe / r0 - 1) * 1e4; net60 = cap - d * (A.at(rv, ts + 60) / r0 - 1) * 1e4
        isarber = np.array([r[5] in arbers for r in rows])
        tag = f"[{day}{' PARTIAL' if blob.get('partial') else ''}]"
        for name, m in (("RETAIL", ~isarber), ("ARBERS", isarber)):
            w = notional[m]
            print(f"{tag} {name:6} n={m.sum():5d} accts={len(set(r[5] for r, k in zip(rows, m) if k)):3d} ${w.sum():>10,.0f} ({100*w.sum()/notional.sum():4.1f}%) median ${np.median(w) if len(w) else 0:,.0f} | "
                  f"LP edge {A.wavg(cap[m], w):+6.1f} bp = ${np.nansum(w*cap[m])/1e4:+,.0f}  net60 {A.wavg(net60[m], w):+6.1f} bp = ${np.nansum(w*net60[m])/1e4:+,.0f}", flush=True)
            if blob.get("partial") is False or not blob.get("partial"):
                cum[(name, "usd")] += w.sum(); cum[(name, "lp")] += np.nansum(w * cap[m]) / 1e4; cum[(name, "lp60")] += np.nansum(w * net60[m]) / 1e4
        t0, t1 = blob["t_start"], blob["t_end"]
        k = (rv["ts"] >= t0) & (rv["ts"] < t1); rts, rmid = rv["ts"][k], rv["mid"][k]
        ch = np.concatenate([[True], np.diff(rmid) != 0]); rts, rmid = rts[ch], rmid[ch]
        base = run(rows, rts, rmid, rv, arbers, None, 0.0)
        print(f"{tag} replay check (no bot): price drift vs real median {base['drift_med']:.2f} bp p99 {base['drift_p99']:.2f} bp; arber swaps dropped {base['drop']} (${base['drop_usd']:,.0f})", flush=True)
        for cap in CAPS:
            for lam in LAMS:
                r = run(rows, rts, rmid, rv, arbers, lam, 0.0, cap, t1)
                print(f"{tag} UNHEDGED cap {cap:,.0f} HBAR lam {lam}s: TOTAL ${r['pnl']:+,.0f} = edge ${r['edge']:+,.0f} + inventory ${r['invpnl']:+,.0f} | "
                      f"{r['n']} tx ${r['vol']:,.0f}, clipped {r['nclip']}, max|inv| {r['maxinv_hbar']:,.0f} end {r['endinv']:+,.0f} HBAR | hold p50 {r['hold'][0]:.0f}s p90 {r['hold'][1]:.0f}s, closed <=60s {100*r['hold'][2]:.0f}% <=10min {100*r['hold'][3]:.0f}%", flush=True)
                if not blob.get("partial"):
                    for k in ("pnl", "edge", "invpnl"): cum[(k, cap, lam)] += r[k]
        if not blob.get("partial"):
            nd += 1
            for cap in CAPS:
                print(f"[CUM {nd} days, per day] cap {cap:,.0f}: " + " ".join(f"lam {l}s total ${cum[('pnl',cap,l)]/nd:+,.0f} (edge ${cum[('edge',cap,l)]/nd:+,.0f}, inv ${cum[('invpnl',cap,l)]/nd:+,.0f})" for l in LAMS), flush=True)
            if False: print(f"[CUM {nd} full days, per day] RETAIL ${cum[('RETAIL','usd')]/nd:,.0f} LP edge ${cum[('RETAIL','lp')]/nd:+,.0f} net60 ${cum[('RETAIL','lp60')]/nd:+,.0f} | "
                  f"ARBERS ${cum[('ARBERS','usd')]/nd:,.0f} LP ${cum[('ARBERS','lp')]/nd:+,.0f} | BOT hedge5bp lam1s ${cum[('bot',5e-4,1.0)]/nd:+,.0f} lam2s ${cum[('bot',5e-4,2.0)]/nd:+,.0f} "
                  f"hedge10bp lam1s ${cum[('bot',1e-3,1.0)]/nd:+,.0f}", flush=True)
    print("DONE", flush=True)


if __name__ == "__main__":
    main()
