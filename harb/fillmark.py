#!/usr/bin/env python3
"""Per-fill markouts for a live harb run (runs next to the log). Fair(t) = Binance HBARUSDT last trade x USDT x exp(prem),
prem = the bot's own heartbeat premium nearest before t. Pool(t) = real pool price (mirror tape).
Per fill: edge at fill vs logged fair, then $ markout of the fill at +10/+60/+300/+900 s and at run end, vs fair and vs pool.
Then run P&L vs hold split: edge at fill + move on held inventory - gas. Prints each fill as computed."""
import json, sys, bisect, urllib.request, time, math
ev = [json.loads(l) for l in open(sys.argv[1])]
fills = [e for e in ev if e["kind"] == "sent" and e.get("status") == "SUCCESS"]
sends = [e for e in ev if e["kind"] == "sent"]
hb = [e for e in ev if e["kind"] == "heartbeat"]
st = [e for e in ev if e["kind"] == "start"][0]
usdt = st["usdt"]; tEnd = ev[-1]["t_ns"] / 1e9
ht = [e["t_ns"] / 1e9 for e in hb]; hp = [e["prem_bp"] / 1e4 for e in hb]
def prem(t):
    k = bisect.bisect_right(ht, t) - 1
    return hp[max(k, 0)] if hp else st["prem_bp"] / 1e4
t0 = min(e["t_ex"] for e in fills) - 60; t1 = tEnd + 960
bt, bp = [], []
s = int(t0 * 1000)
while s < t1 * 1000:
    u = f"https://api.binance.com/api/v3/aggTrades?symbol=HBARUSDT&startTime={s}&endTime={min(s+3600000, int(t1*1000))}&limit=1000"
    d = json.load(urllib.request.urlopen(u, timeout=20))
    if not d: s += 3600000; continue
    for x in d: bt.append(x["T"] / 1000); bp.append(float(x["p"]))
    s = d[-1]["T"] + 1
now = time.time()
def fair(t):
    k = bisect.bisect_right(bt, t) - 1
    return bp[k] * usdt * math.exp(prem(t)) if k >= 0 else float("nan")
M = "https://mainnet-public.mirrornode.hedera.com"; T3 = "0xc42079f94a6350d7e6235f29174924f928cc2ac818eb64fed8004e115fbcca67"
logs = []; u = f"/api/v1/contracts/0.0.3964804/results/logs?topic0={T3}&timestamp=gte:{t0:.0f}&timestamp=lte:{min(t1, now):.0f}&limit=100&order=asc"
while u:
    d = json.load(urllib.request.urlopen(M + u, timeout=30)); logs += d.get("logs", []); nx = d.get("links", {}).get("next"); u = nx if nx and d.get("logs") else None
tape = sorted((float(l["timestamp"]), 100 / (int(l["data"][2:][128:192], 16) / 2**96) ** 2) for l in logs)
pt = [x[0] for x in tape]
def pool(t):
    k = bisect.bisect_right(pt, t) - 1
    return tape[k][1] if k >= 0 else float("nan")
print(f"Binance trades {len(bt)} (last {time.strftime('%H:%M:%S', time.gmtime(bt[-1]))}), pool swaps {len(tape)}, run end {time.strftime('%H:%M:%S', time.gmtime(tEnd))} UTC", flush=True)
H = [10, 60, 300, 900]
tot = {h: 0.0 for h in H}; totp = {h: 0.0 for h in H}; edge = 0.0
for e in fills:
    tc = e["cons_ns"] / 1e9; dH = e["d_whbar_raw"] / 1e8; dU = e["d_usdc_raw"] / 1e6
    f0 = fair(tc); ed = dU + dH * f0; edge += ed
    line = f"{time.strftime('%H:%M:%S', time.gmtime(tc))} {'BUY ' if dH > 0 else 'SELL'} {abs(dH):7.1f} HBAR @ {abs(dU/dH):.6f} fair {f0:.6f} pool-after {pool(tc+0.001):.6f} | edge ${ed:+.3f} ({ed/abs(dU)*1e4:+.1f} bp)"
    for h in H:
        if tc + h > bt[-1]: line += f" | +{h}s n/a"; continue
        mf = dU + dH * fair(tc + h); mp = dU + dH * pool(tc + h)
        tot[h] += mf; totp[h] += mp
        line += f" | +{h}s fair ${mf:+.3f} pool ${mp:+.3f}"
    print(line, flush=True)
print(f"\nsum over {len(fills)} fills: edge at fill ${edge:+.3f}; markout vs fair " + ", ".join(f"+{h}s ${tot[h]:+.3f}" for h in H) + "; vs pool " + ", ".join(f"+{h}s ${totp[h]:+.3f}" for h in H), flush=True)
# P&L vs hold at run end: edge + move on each fill's inventory from its fill until run end
fe = fair(tEnd); move = sum((e["d_whbar_raw"] / 1e8) * (fe - fair(e["cons_ns"] / 1e9)) for e in fills)
gas = sum(e.get("fee_hbar", 0) for e in sends) * fe
print(f"run P&L vs hold at stop (fair {fe:.6f}): edge ${edge:+.3f} + inventory move ${move:+.3f} - gas ${gas:.3f} = ${edge+move-gas:+.3f}", flush=True)
