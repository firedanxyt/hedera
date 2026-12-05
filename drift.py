"""Is there an on-chain level that the CEX does not explain? Per hour: where arbers STOP the pool (post-swap mid) vs each CEX USD mid
at consensus - 0.25 s (their measured reaction). Taker-buys-HBAR arbs stop below fair, taker-sells above; centre = mean of the two
medians = arb-implied fair offset; half = band half-width. usage: drift.py DAY..."""
import sys, numpy as np, analyze as A, beat2 as B
days = sys.argv[1:]
arbers, _ = B.classify(days)
for day in days:
    blob, rows, _ = B.load_day(day)
    ts = np.array([r[0] for r in rows]); hb = np.array([r[2] for r in rows]); post = 100 / np.array([r[3] for r in rows]) ** 2
    pre = np.concatenate([[np.nan], post[:-1]]); d = np.where(hb < 0, 1, -1); acct = np.array([r[5] for r in rows])
    V = {v: A.load_venue(v, day) for v in ["binance_spot", "coinbase", "kraken", "binance_perp"]}
    R0 = A.at(V["binance_spot"], ts - 0.25)
    isarb = np.isin(acct, list(arbers)) & (d * (pre / R0 - 1) * 1e4 < -15)
    print(f"[{day}] arb swaps {isarb.sum()} | per hour: centre (arb-implied fair - CEX, bp) vs binance_spot / coinbase / kraken / binance_perp ; band half-width ; n buy/sell", flush=True)
    cen_all = {v: [] for v in V}
    for h0 in np.arange(blob["t_start"], blob["t_end"], 3600):
        m = isarb & (ts >= h0) & (ts < h0 + 3600)
        parts = []; half = None
        for v in V:
            x = np.log(post / A.at(V[v], ts - 0.25)) * 1e4
            b, s = x[m & (d > 0)], x[m & (d < 0)]
            if len(b) >= 3 and len(s) >= 3:
                c = (np.median(b) + np.median(s)) / 2; cen_all[v].append(c); parts.append(f"{c:+6.1f}")
                if v == "binance_spot": half = (np.median(s) - np.median(b)) / 2
            else:
                parts.append("   n/a")
        print(f"[{day}]  {np.datetime64(int(h0), 's')}  centre " + " / ".join(parts) + f" ; half {half if half is None else round(half,1)} ; n {np.sum(m&(d>0))}/{np.sum(m&(d<0))}", flush=True)
    print(f"[{day}] hourly centre spread: " + " | ".join(f"{v} median {np.median(c):+.1f} sd {np.std(c):.1f} range {min(c):+.1f}..{max(c):+.1f}" for v, c in cen_all.items() if c), flush=True)
