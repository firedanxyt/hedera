#!/usr/bin/env python3
"""Is the loss inventory drift or selection? (runs next to the log)
1) fair-free realized P&L: sum USDC deltas of fills + net HBAR delta x final fair (net HBAR ~0 when flat) - gas
2) per-fill value decay vs fair at +2/+5/+10/+30 s: dU + dH*fair(t+h) minus edge-at-fill (dU + dH*fair(t)); mean, se, share negative
3) fair noise: bot's logged decision fair vs Binance VWAP over [t-5 s, t] and [t-30 s, t] (USDT x prem applied), in bp, signed in trade direction
Prints per fill as computed, then totals."""
import json, sys, bisect, urllib.request, math, statistics as st, time
ev = [json.loads(l) for l in open(sys.argv[1])]
sends = [e for e in ev if e["kind"] == "sent"]; fills = [e for e in sends if e.get("status") == "SUCCESS"]
hb = [e for e in ev if e["kind"] == "heartbeat"]; start = [e for e in ev if e["kind"] == "start"][0]
usdt = start["usdt"]; ht = [e["t_ns"] / 1e9 for e in hb]; hp = [e["prem_bp"] / 1e4 for e in hb]
prem = lambda t: hp[max(bisect.bisect_right(ht, t) - 1, 0)] if hp else start["prem_bp"] / 1e4
t0 = min(e["t_ex"] for e in fills) - 60; t1 = max(e["cons_ns"] for e in fills) / 1e9 + 60
bt, bp, bq = [], [], []; s = int(t0 * 1000)
while s < t1 * 1000:
    d = json.load(urllib.request.urlopen(f"https://api.binance.com/api/v3/aggTrades?symbol=HBARUSDT&startTime={s}&endTime={min(s+3600000,int(t1*1000))}&limit=1000", timeout=20))
    if not d: s += 3600000; continue
    for x in d: bt.append(x["T"] / 1000); bp.append(float(x["p"])); bq.append(float(x["q"]))
    s = d[-1]["T"] + 1
def last(t):
    k = bisect.bisect_right(bt, t) - 1; return bp[k] * usdt * math.exp(prem(t))
def vwap(a, b):
    i, j = bisect.bisect_left(bt, a), bisect.bisect_right(bt, b)
    if j <= i: return float("nan")
    q = sum(bq[i:j]); return sum(p * w for p, w in zip(bp[i:j], bq[i:j])) / q * usdt * math.exp(prem(b))
H = [2, 5, 10, 30]; dec = {h: [] for h in H}; n5, n30 = [], []
sumU = sum(e["d_usdc_raw"] for e in fills) / 1e6; netH = sum(e["d_whbar_raw"] for e in fills) / 1e8
gasH = sum(e.get("fee_hbar", 0) for e in sends)
for e in fills:
    tc = e["cons_ns"] / 1e9; dU = e["d_usdc_raw"] / 1e6; dH = e["d_whbar_raw"] / 1e8; sg = 1 if dH > 0 else -1
    v0 = dU + dH * last(tc); row = []
    for h in H:
        dv = (dU + dH * last(tc + h)) - v0; dec[h].append(dv); row.append(f"+{h}s {dv:+.3f}")
    # fair noise at decision: positive = our fair was more favourable to the trade than the smoother price (we 'saw' extra edge)
    td = e["t_ex"]; fb = e["fair"]
    a5 = (fb / vwap(td - 5, td) - 1) * 1e4 * sg; a30 = (fb / vwap(td - 30, td) - 1) * 1e4 * sg
    n5.append(a5); n30.append(a30)
    print(f"{time.strftime('%H:%M:%S', time.gmtime(tc))} {'BUY ' if sg>0 else 'SELL'} edge ${v0:+.3f} | decay " + " ".join(row) + f" | logged fair vs VWAP5s {a5:+.1f} bp, VWAP30s {a30:+.1f} bp", flush=True)
fe = last(max(e['cons_ns'] for e in fills) / 1e9)
print(f"\n1) fair-free: sum USDC {sumU:+.3f}, net HBAR {netH:+.2f} x {fe:.5f} = {netH*fe:+.3f} -> trading P&L ${sumU+netH*fe:+.3f}; gas {gasH:.3f} HBAR = ${gasH*fe:.3f}; net ${sumU+netH*fe-gasH*fe:+.3f}", flush=True)
for h in H:
    v = dec[h]; m = st.mean(v); se = st.stdev(v) / math.sqrt(len(v))
    print(f"2) decay +{h:>2}s: total ${sum(v):+.3f}, mean ${m:+.4f} se {se:.4f} (t {m/se:+.1f}), negative {sum(x<0 for x in v)}/{len(v)}", flush=True)
print(f"3) logged fair - Binance VWAP, signed in trade direction (+ = we saw extra edge): 5 s mean {st.mean(n5):+.1f} bp (se {st.stdev(n5)/math.sqrt(len(n5)):.1f}), 30 s mean {st.mean(n30):+.1f} bp (se {st.stdev(n30)/math.sqrt(len(n30)):.1f})", flush=True)
