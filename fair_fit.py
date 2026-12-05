#!/usr/bin/env python3
"""Fit the HBAR mixed fair (SOL/USDC MM design: fair = CEX blend(now) x exp(premium)) on one day of history.

premium(t) = weighted median over past pool swaps k OBSERVABLE at t (consensus <= t - OBS_DELAY, mirror-node delay) of
             ln(pool mid after swap k / blend(cons_k - LAG)), weight exp(-(t - cons_k)/tau) * sqrt(usd_k); swaps < $20 ignored.
Candidates: blend choices x tau x lag; baselines: pool mid now, blend alone (no premium), each single venue.
Score on a 1 s grid: target = pool mid at t + h (h = 5, 30, 120 s). Metrics: median |ln(target / fair)| (bp), mean signed (bp).
CEX mids are trade-price mid proxies (analyze.load_venue, exchange timestamps); USDT venues converted to USD (Coinbase USDT-USD 1 m).
Prints each candidate as soon as it is scored.  usage: fair_fit.py DAY
"""
import sys
import numpy as np
import analyze as A, beat2 as B

day = sys.argv[1] if len(sys.argv) > 1 else "2026-12-02"
OBS_DELAY = 3.0; MIN_USD = 20.0; HS = [5, 30, 120]
blob, rows, _ = B.load_day(day)
ts = np.array([r[0] for r in rows]); pm = 100 / np.array([r[3] for r in rows]) ** 2; usd = np.abs(np.array([r[1] for r in rows])) / 1e6
V = {v: A.load_venue(v, day) for v in ["binance_spot", "binance_perp", "okx_perp", "coinbase", "kraken"]}
g = np.arange(blob["t_start"] + 3600, blob["t_end"] - 150, 1.0)  # first hour = premium warm-up
pool_at = lambda t: pm[np.clip(np.searchsorted(ts, t - OBS_DELAY, side="right") - 1, 0, None)]  # observable pool mid
target = {h: pm[np.clip(np.searchsorted(ts, g + h, side="right") - 1, 0, None)] for h in HS}  # true pool mid at t+h
print(f"[{day}] grid {len(g)} s, swaps {len(ts)}, venues " + ", ".join(f"{v}:{len(V[v]['ts'])}" for v in V), flush=True)


def score(name, f):
    out = []
    for h in HS:
        e = np.log(target[h] / f) * 1e4; e = e[np.isfinite(e)]
        out.append(f"h{h:>3}s |err| p50 {np.median(np.abs(e)):5.2f} p90 {np.percentile(np.abs(e), 90):6.2f} mean {e.mean():+6.2f}")
    print(f"  {name:48} " + " | ".join(out), flush=True)


def blend(weights, t):
    return sum(w * A.at(V[v], t) for v, w in weights.items())


def premium(weights, tau, lag):
    m = usd >= MIN_USD
    tk, x, wsz = ts[m], np.log(pm[m] / blend(weights, ts[m] - lag)), np.sqrt(usd[m])
    ok = np.isfinite(x); tk, x, wsz = tk[ok], x[ok], wsz[ok]
    out = np.full(len(g), np.nan)
    for i, t in enumerate(g):
        j1 = np.searchsorted(tk, t - OBS_DELAY, side="right"); j0 = np.searchsorted(tk, t - OBS_DELAY - 6 * tau)
        if j1 - j0 < 5: continue
        xx = x[j0:j1]; w = wsz[j0:j1] * np.exp(-(t - tk[j0:j1]) / tau)
        o = np.argsort(xx); c = np.cumsum(w[o])
        out[i] = xx[o][np.searchsorted(c, 0.5 * c[-1])]
    return out


print("baselines:", flush=True)
score("pool mid now (observable, 3 s old)", pool_at(g))
for v in V:
    score(f"{v} alone", A.at(V[v], g))
BLENDS = {
    "bn_spot": {"binance_spot": 1.0},
    "bn_spot.5+bn_perp.25+okx_perp.25": {"binance_spot": 0.5, "binance_perp": 0.25, "okx_perp": 0.25},
    "bn_perp.5+okx_perp.5": {"binance_perp": 0.5, "okx_perp": 0.5},
    "bn_spot.4+bn_perp.2+okx.2+coinbase.2": {"binance_spot": 0.4, "binance_perp": 0.2, "okx_perp": 0.2, "coinbase": 0.2},
}
for bname, w in BLENDS.items():
    b = blend(w, g)
    print(f"blend {bname}:", flush=True)
    score("  blend alone", b)
    for tau in [30, 120, 600, 3600]:
        for lag in [0.25]:
            p = premium(w, tau, lag)
            score(f"  x exp(premium) tau {tau}s lag {lag}s", b * np.exp(p))
