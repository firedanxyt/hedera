#!/usr/bin/env python3
"""HBAR on Hedera: who trades the main pool, LP spread capture, adverse selection, and CEX lead-lag. Newest day first.

Main pool = SaucerSwap V2 USDC/WHBAR 0.15% (0.0.3964804). For every swap (Swap log, consensus timestamp):
  exec  = |USDC| / |HBAR| (gross of the 15 bp fee, pool-perspective signed amounts)
  ref_t = reference CEX mid proxy at time t (mean of last buyer- and seller-aggressor trade prices, both <= 30 s old,
          else last trade); reference venue = first available of binance_perp, binance_spot, okx_perp, coinbase
  LP view per swap, bp of notional, d = +1 taker bought HBAR / -1 sold:
     capture_bp  = d * (exec/ref_0 - 1) * 1e4             (edge LPs got at the moment of the trade, fee included)
     adverse_h   = d * (ref_h/ref_0 - 1) * 1e4            (how far the CEX price moved in the taker's favour after h)
     net_h       = capture_bp - adverse_h                 (LP mark-to-CEX P&L at horizon h)
     dev_pre     = (pool_mid_before/ref_0 - 1) * 1e4      (pool mispricing vs CEX before the swap)
Lead-lag: 250 ms grid of log mid proxies, cross-correlation of returns between venues for lags +-30 s (peak lag > 0 =
the reference venue leads); pool vs reference on a 1 s grid: cumulative response IR(k) = sum_{j<=k} cov(r_pool[t+j], r_ref[t]) / var(r_ref)
(share of a reference move that is in the pool price k seconds later) and the reverse (reference responding to pool moves).

usage: analyze.py [day ...]   (default: every cached chain day, newest first)
"""
import gzip, json, os, sys, glob, datetime as dt
from collections import defaultdict, Counter
import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__)); DATA = f"{HERE}/data"
MAIN = "0.0.3964804"
REF_ORDER = ["binance_perp", "binance_spot", "okx_perp", "coinbase"]
VENUES = ["binance_perp", "binance_spot", "okx_perp", "coinbase", "upbit"]
USDT_VENUES = {"binance_perp", "binance_spot", "okx_perp"}
H = [1, 5, 30, 60, 300]
KNOWN_TO = {"0.0.3949434": "SS_V2_Router", "0.0.3045981": "SS_V1_RouterV3", "0.0.6755814": "SS_RouterWithFee",
            "0.0.10527650": "SS_V3_Reactor"}
V3SWAP = "0xc42079f94a6350d7e6235f29174924f928cc2ac818eb64fed8004e115fbcca67"


def eid(a):
    a = a.lower().replace("0x", "")
    return f"0.0.{int(a, 16)}" if a[:24] == "0" * 24 else "0x" + a[:10]


def s256(h):
    v = int(h, 16); return v - (1 << 256) if v >= 1 << 255 else v


def load_venue(v, day):
    """trades of the day plus the neighbouring days (for horizons crossing midnight)."""
    d0 = dt.datetime.strptime(day, "%Y-%m-%d")
    parts = []
    for k in (-1, 0, 1):
        fn = f"{DATA}/cex/{v}/{(d0 + dt.timedelta(days=k)).strftime('%Y-%m-%d')}.npz"
        if os.path.exists(fn):
            z = np.load(fn); parts.append((z["ts"], z["px"], z["qty"], z["side"]))
    if not any(os.path.exists(f"{DATA}/cex/{v}/{day}.npz") for _ in [0]):
        return None
    ts, px, q, s = (np.concatenate(x) for x in zip(*parts))
    o = np.argsort(ts, kind="stable"); ts, px, q, s = ts[o], px[o], q[o], s[o]
    # mid proxy: mean of last buy-aggressor and last sell-aggressor prices when both <= 30 s old
    idx = np.arange(len(ts))
    lb = np.where(s > 0, idx, -1); lb = np.maximum.accumulate(lb)
    ls = np.where(s < 0, idx, -1); ls = np.maximum.accumulate(ls)
    mid = px.copy()
    ok = (lb >= 0) & (ls >= 0)
    both = ok.copy()
    both[ok] = (ts[ok] - ts[lb[ok]] <= 30) & (ts[ok] - ts[ls[ok]] <= 30)
    mid[both] = 0.5 * (px[lb[both]] + px[ls[both]])
    if v in USDT_VENUES:  # HBAR/USDT -> HBAR/USD with Coinbase USDT-USD 1m closes (pool is USDC ~ USD)
        u = [np.load(f) for f in sorted(glob.glob(f"{DATA}/cex/usdtusd/*.npz"))]
        uts = np.concatenate([z["ts"] for z in u]); upx = np.concatenate([z["px"] for z in u]); o = np.argsort(uts)
        uts, upx = uts[o], upx[o]
        j = np.clip(np.searchsorted(uts, ts, side="right") - 1, 0, None)
        conv = np.where(np.searchsorted(uts, ts, side="right") - 1 >= 0, upx[j], upx[0])
        mid = mid * conv; px = px * conv
    return {"ts": ts, "mid": mid, "px": px, "qty": q, "side": s}


def at(ref, t):
    i = np.searchsorted(ref["ts"], t, side="right") - 1
    out = np.where(i >= 0, ref["mid"][np.clip(i, 0, None)], np.nan)
    out = np.where(t > ref["ts"][-1] + 1, np.nan, out)  # beyond the data -> unknown
    return out


def grid(ref, t0, t1, step):
    g = np.arange(t0, t1, step)
    return g, np.log(at(ref, g))


def xcorr(a, b, maxlag):
    """corr(a[t], b[t+lag]) for lag in [-maxlag, maxlag]; positive peak lag = a leads b."""
    m = np.isfinite(a) & np.isfinite(b)
    a = np.where(m, a, 0.0); b = np.where(m, b, 0.0)
    a = a - a[m].mean(); b = b - b[m].mean()
    sa, sb = a.std(), b.std()
    out = []
    n = len(a)
    for L in range(-maxlag, maxlag + 1):
        if L >= 0: c = np.dot(a[:n - L], b[L:]) / n
        else: c = np.dot(a[-L:], b[:n + L]) / n
        out.append(c / (sa * sb) if sa > 0 and sb > 0 else np.nan)
    return np.array(out)


def main_swaps(blob):
    res = {r["hash"]: r for r in blob["results"]}
    pools_in_tx = defaultdict(set)
    for l in blob["swaps"]:
        pools_in_tx[l["transaction_hash"]].add(l["contract_id"])
    rows = []
    for l in blob["swaps"]:
        if l["contract_id"] != MAIN: continue
        w = l["data"][2:]
        usdc = s256(w[0:64]) / 1e6; hbar = s256(w[64:128]) / 1e8
        sq = int(w[128:192], 16); post = 100.0 / ((sq / 2 ** 96) ** 2)
        r = res.get(l["transaction_hash"])
        to = eid(r["to"]) if r else "?"
        rows.append({"ts": float(l["timestamp"]), "idx": l["index"], "hash": l["transaction_hash"], "usdc": usdc, "hbar": hbar,
                     "post": post, "from": eid(r["from"]) if r else "?", "to": KNOWN_TO.get(to, to),
                     "npools": len(pools_in_tx[l["transaction_hash"]]), "sender": eid("0x" + l["topics"][1][-40:])})
    rows.sort(key=lambda x: (x["ts"], x["idx"]))
    return rows


def wavg(x, w):
    x = np.asarray(x, float); w = np.asarray(w, float); m = np.isfinite(x)
    return (x[m] * w[m]).sum() / w[m].sum() if w[m].sum() > 0 else float("nan")


def analyze_day(day):
    fn = f"{DATA}/chain/{day}.json.gz"
    blob = json.load(gzip.open(fn))
    sw = main_swaps(blob)
    # previous day's last post price for the first swap's pre-mid
    prev_fn = f"{DATA}/chain/{(dt.datetime.strptime(day, '%Y-%m-%d') - dt.timedelta(days=1)).strftime('%Y-%m-%d')}.json.gz"
    prev_post = None
    if os.path.exists(prev_fn):
        ps = main_swaps(json.load(gzip.open(prev_fn)))
        prev_post = ps[-1]["post"] if ps else None
    refs = {v: load_venue(v, day) for v in VENUES}
    refs = {v: r for v, r in refs.items() if r is not None}
    refname = next((v for v in REF_ORDER if v in refs), None)
    tag = f"[{day}{' PARTIAL' if blob.get('partial') else ''}]"
    hrs = (blob["t_end"] - blob["t_start"]) / 3600
    if not sw or refname is None:
        print(f"{tag} swaps={len(sw)} ref={refname} -> skip", flush=True); return
    ref = refs[refname]
    ts = np.array([r["ts"] for r in sw]); usdc = np.array([r["usdc"] for r in sw]); hbar = np.array([r["hbar"] for r in sw])
    post = np.array([r["post"] for r in sw]); notional = np.abs(usdc)
    d = np.where(hbar < 0, 1, -1)  # HBAR left the pool -> taker bought HBAR
    exe = np.abs(usdc) / np.abs(hbar)
    pre = np.concatenate([[prev_post if prev_post else np.nan], post[:-1]])
    r0 = at(ref, ts)
    cap = d * (exe / r0 - 1) * 1e4
    dev = (pre / r0 - 1) * 1e4
    adv = {h: d * (at(ref, ts + h) / r0 - 1) * 1e4 for h in H}
    net = {h: cap - adv[h] for h in H}
    vol = notional.sum()
    print(f"{tag} ===== ref={refname} | swaps={len(sw)} ({len(sw)/hrs:.0f}/h) volume=${vol:,.0f} (${vol/hrs:,.0f}/h) "
          f"takerBuyHBAR ${notional[d>0].sum():,.0f} / takerSell ${notional[d<0].sum():,.0f} median ${np.median(notional):,.0f}", flush=True)
    print(f"{tag} LP view, vol-weighted bp: capture {wavg(cap, notional):+.1f} (fee 15.0) | adverse " +
          " ".join(f"{h}s {wavg(adv[h], notional):+.1f}" for h in H) + " | NET " +
          " ".join(f"{h}s {wavg(net[h], notional):+.1f}" for h in H) +
          f" | LP $ net@60s ${np.nansum(net[60] * notional) / 1e4:,.0f} @300s ${np.nansum(net[300] * notional) / 1e4:,.0f}", flush=True)
    print(f"{tag} pool vs {refname} before swaps: |dev| median {np.nanmedian(np.abs(dev)):.1f} bp p90 {np.nanpercentile(np.abs(dev), 90):.1f}; "
          f"swaps trading TOWARD the CEX price (d*dev<0): {100*np.nanmean(d*dev < 0):.0f}% of n, "
          f"{100*notional[d*dev < 0].sum()/vol:.0f}% of $", flush=True)
    # by sender account
    by = defaultdict(list)
    for i, r in enumerate(sw): by[r["from"]].append(i)
    rows = sorted(by.items(), key=lambda kv: -notional[kv[1]].sum())
    print(f"{tag} by FROM account (top 12 by $): acct | n | $ | med$ | via | buy% | capture | adv5s adv60s adv300s | net60s | dev_pre*d | multi-pool%", flush=True)
    for a, ix in rows[:12]:
        ix = np.array(ix); w = notional[ix]
        via = Counter(sw[i]["to"] for i in ix).most_common(1)[0][0]
        print(f"{tag}   {a:>13} | {len(ix):4d} | ${w.sum():>9,.0f} | ${np.median(w):>6,.0f} | {via:>12} | {100*(d[ix]>0).mean():3.0f}% | "
              f"{wavg(cap[ix], w):+6.1f} | {wavg(adv[5][ix], w):+6.1f} {wavg(adv[60][ix], w):+6.1f} {wavg(adv[300][ix], w):+6.1f} | "
              f"{wavg(net[60][ix], w):+6.1f} | {wavg(d[ix]*dev[ix], w):+6.1f} | {100*np.mean([sw[i]['npools']>1 for i in ix]):3.0f}%", flush=True)
    rest = np.array([i for a, ix in rows[12:] for i in ix], int)
    if len(rest):
        w = notional[rest]
        print(f"{tag}   {'others('+str(len(rows)-12)+')':>13} | {len(rest):4d} | ${w.sum():>9,.0f} | ${np.median(w):>6,.0f} | {'':>12} | {100*(d[rest]>0).mean():3.0f}% | "
              f"{wavg(cap[rest], w):+6.1f} | {wavg(adv[5][rest], w):+6.1f} {wavg(adv[60][rest], w):+6.1f} {wavg(adv[300][rest], w):+6.1f} | "
              f"{wavg(net[60][rest], w):+6.1f} | {wavg(d[rest]*dev[rest], w):+6.1f} |", flush=True)
    # by size
    for lo, hi in [(0, 100), (100, 1000), (1000, 5000), (5000, 1e12)]:
        ix = np.where((notional >= lo) & (notional < hi))[0]
        if len(ix) == 0: continue
        w = notional[ix]
        print(f"{tag}   size ${lo:,.0f}-{hi if hi < 1e12 else 'inf'}: n {len(ix)} ${w.sum():,.0f} capture {wavg(cap[ix], w):+.1f} adv60 {wavg(adv[60][ix], w):+.1f} net60 {wavg(net[60][ix], w):+.1f} net300 {wavg(net[300][ix], w):+.1f}", flush=True)
    # lead-lag between CEX venues (250 ms grid)
    t0, t1 = blob["t_start"], blob["t_end"]
    base = refname
    gb, lb = grid(refs[base], t0, t1, 0.05); rb = np.diff(lb)
    out = []
    for v in refs:
        if v == base: continue
        _, lv = grid(refs[v], t0, t1, 0.05); rv = np.diff(lv)
        c = xcorr(rb, rv, 100)
        k = int(np.nanargmax(c)); lag = (k - 100) * 0.05
        lead = np.nansum(c[101:]) ; lagg = np.nansum(c[:100])  # mass of corr where base leads vs where v leads
        out.append(f"{v}: peak {lag:+.2f}s corr {c[k]:.3f} (lag0 {c[100]:.3f}); corr-mass {base}-leads {lead:.2f} vs {v}-leads {lagg:.2f}")
    print(f"{tag} CEX lead-lag vs {base} (lag>0 = {base} leads): " + " | ".join(out), flush=True)
    # pool response to reference moves (1 s grid)
    g = np.arange(t0, t1, 1.0)
    pi = np.searchsorted(ts, g, side="right") - 1
    lp = np.where(pi >= 0, np.log(post[np.clip(pi, 0, None)]), np.nan)
    rp = np.diff(lp); rr = np.diff(np.log(at(ref, g)))
    m = np.isfinite(rp) & np.isfinite(rr); rp = np.where(m, rp, 0); rr = np.where(m, rr, 0)
    vr = rr.var(); vp = rp.var()
    n = len(rr)
    fwd = [np.dot(rr[:n - j], rp[j:]) / n / vr for j in range(0, 121)]  # pool after ref
    bwd = [np.dot(rp[:n - j], rr[j:]) / n / vp for j in range(1, 121)]  # ref after pool
    cf = np.cumsum(fwd)
    print(f"{tag} pool absorbs {refname} move: IR(0s) {cf[0]:.2f} 1s {cf[1]:.2f} 3s {cf[3]:.2f} 5s {cf[5]:.2f} 10s {cf[10]:.2f} 30s {cf[30]:.2f} 60s {cf[60]:.2f} 120s {cf[120]:.2f}", flush=True)
    ab = []
    for v, rv in refs.items():
        rrv = np.diff(np.log(at(rv, g))); mm = np.isfinite(rp) & np.isfinite(rrv); rrv = np.where(mm, rrv, 0); vv = rrv.var()
        cfv = np.cumsum([np.dot(rrv[:n - j], rp[j:]) / n / vv for j in range(0, 31)])
        ab.append(f"{v} 5s {cfv[5]:.2f} 30s {cfv[30]:.2f}")
    print(f"{tag} pool absorption by venue (higher = pool tracks that venue more): " + " | ".join(ab), flush=True)
    # who closes a gap (error correction): gap_t = log pool - log ref; regress each venue's move over h on gap_t (5 s sampling)
    lr = np.log(at(ref, g))
    gap = lp - lr
    parts = []
    for h in (5, 30, 120):
        i = np.arange(0, len(g) - h, 5)
        x = gap[i]; dp = lp[i + h] - lp[i]; dr = lr[i + h] - lr[i]
        m = np.isfinite(x) & np.isfinite(dp) & np.isfinite(dr)
        x, dp, dr = x[m], dp[m], dr[m]
        bp_ = np.polyfit(x, dp, 1)[0]; br_ = np.polyfit(x, dr, 1)[0]
        parts.append(f"{h}s: pool {bp_:+.2f} ref {br_:+.2f} (share closed by ref {br_/(br_-bp_) if br_-bp_ else float('nan'):.0%})")
    print(f"{tag} gap closing (slope of move on gap; pool -1 = pool fully converges to {refname}, ref +1 = CEX converges to pool): " + " | ".join(parts), flush=True)
    # robustness: same LP numbers against every venue as the reference (basis check)
    rob = []
    for v, rv in refs.items():
        if v == "upbit": continue
        q0 = at(rv, ts); c_ = d * (exe / q0 - 1) * 1e4; a_ = d * (at(rv, ts + 60) / q0 - 1) * 1e4; dv = (pre / q0 - 1) * 1e4
        rob.append(f"{v}: capture {wavg(c_, notional):+.1f} adv60 {wavg(a_, notional):+.1f} net60 {wavg(c_ - a_, notional):+.1f} signed-dev median {np.nanmedian(dv):+.1f}")
    print(f"{tag} by reference venue: " + " | ".join(rob), flush=True)


def main():
    days = sys.argv[1:] or sorted([os.path.basename(f)[:10] for f in glob.glob(f"{DATA}/chain/*.json.gz")], reverse=True)
    for day in days:
        try:
            analyze_day(day)
        except Exception as e:
            import traceback; traceback.print_exc(); print(f"[{day}] ERROR {e}", flush=True)
    print("DONE", flush=True)


if __name__ == "__main__":
    main()
