#!/usr/bin/env python3
"""Score a harb shadow log against the chain (stdlib only; runs on the box next to the log).

Per logged TAKE decision (Binance print t_ex, local receipt t_recv, limit Pt, direction, planned input):
  - landing time = t_recv + LAND for LAND in LANDS (our send->consensus; Frankfurt probe 94-121 ms, so 0.12 s is the estimate to beat)
  - TRUE pool state at landing = post-swap price of the last real swap with consensus < landing (mirror tape fetched here)
  - fill if the true price is still beyond Pt (limit), else miss (a real tx would revert and pay gas)
  - fill size (single-range approx, pool L at that swap) and value at the logged fair; misses cost $0.015 gas
  - who closed it: first swap after t_ex in the same direction that moved the pool past Pt; its sender and delay (consensus - t_ex)
Also: logged fair vs chain arber-implied fair is NOT recomputed here (replay comparison runs on the Mac on a print-sized table).
Prints per-decision lines + a summary per LAND.  usage: harb_check.py harb.jsonl [hours_back_limit]
"""
import json, sys, time, urllib.request, bisect, math
from concurrent.futures import ThreadPoolExecutor

M = "https://mainnet-public.mirrornode.hedera.com"; POOL = "0.0.3964804"
T3 = "0xc42079f94a6350d7e6235f29174924f928cc2ac818eb64fed8004e115fbcca67"; F = 0.0015; GAS = 0.015
LANDS = [0.12, 0.25, 0.5, 1.0]


def get(u):
    for k in range(6):
        try: return json.load(urllib.request.urlopen(M + u, timeout=30))
        except Exception as e: print(f"  retry {k} {e}", flush=True); time.sleep(1 + k)
    return {}


def s256(h):
    v = int(h, 16); return v - (1 << 256) if v >> 255 else v


def eid(a):
    a = (a or "").lower().replace("0x", "")
    return f"0.0.{int(a, 16)}" if a[:24] == "0" * 24 else "0x" + a[:10]


ev = [json.loads(l) for l in open(sys.argv[1])]
dec = [e for e in ev if e["kind"] == "decision" and e.get("action") == "take"]
blk = [e for e in ev if e["kind"] == "decision" and e.get("action") == "blocked_cap"]
hb = [e for e in ev if e["kind"] == "heartbeat"]
st = [e for e in ev if e["kind"] == "start"]
t0 = st[0]["t_ns"] / 1e9 if st else ev[0]["t_ns"] / 1e9
t1 = ev[-1]["t_ns"] / 1e9
print(f"log {sys.argv[1]}: {(t1-t0)/3600:.2f} h, take decisions {len(dec)}, cap-blocked {len(blk)}, heartbeats {len(hb)}", flush=True)
# chain tape for the window
logs = []; w0 = int(t0) - 30
while w0 < t1 + 30:
    w1 = min(w0 + 6 * 86400, int(t1) + 60)
    u = f"/api/v1/contracts/{POOL}/results/logs?topic0={T3}&timestamp=gte:{w0}&timestamp=lte:{w1}&limit=100&order=asc"
    while u:
        d = get(u); logs += d.get("logs", []); nx = d.get("links", {}).get("next"); u = nx if nx and d.get("logs") else None
    w0 = w1 + 1
logs.sort(key=lambda l: (float(l["timestamp"]), l["index"]))
tape = []
for l in logs:
    w = l["data"][2:]; s = int(w[128:192], 16) / 2 ** 96
    tape.append({"t": float(l["timestamp"]), "u": s256(w[0:64]), "h": s256(w[64:128]), "s": s, "L": int(w[192:256], 16), "tx": l["transaction_hash"]})
with ThreadPoolExecutor(6) as ex:
    froms = list(ex.map(lambda x: eid(get(f"/api/v1/contracts/results/{x['tx']}").get("from")), tape))
for x, f in zip(tape, froms): x["from"] = f
tt = [x["t"] for x in tape]
print(f"chain: {len(tape)} swaps in window", flush=True)
# observed lags (from the bot's own seen_age at decision time and heartbeats)
fd = sorted((e["t_recv"] - e["t_ex"]) * 1e3 for e in dec)
if fd: print(f"Binance print -> bot receipt ms p10/50/90: {fd[len(fd)//10]:.0f}/{fd[len(fd)//2]:.0f}/{fd[9*len(fd)//10]:.0f}", flush=True)

summ = {L: {"fill": 0, "miss": 0, "val": 0.0, "gas": 0.0} for L in LANDS}
closers = []
for e in dec:
    dr, Pt, fv = e["dir"], e["Pt"], e["fair"]
    line = f"{time.strftime('%H:%M:%S', time.gmtime(e['t_ex']))} dir {dr:+d} dev {e['dev_bp']:+6.1f} bp (seen {e['seen_src']} {e['seen_age_s']:.1f}s old) limit {Pt:.5f}"
    for L in LANDS:
        tl = e["t_recv"] + L; k = bisect.bisect_left(tt, tl) - 1
        if k < 0: continue
        s, Lq = tape[k]["s"], tape[k]["L"]; P = 100 / s ** 2
        ok = (P < Pt) if dr > 0 else (P > Pt)
        S = summ[L]
        if not ok:
            S["miss"] += 1; S["gas"] += GAS; line += f" | L{L:.2f}: MISS (pool {P:.5f})"; continue
        s1 = math.sqrt(100 / Pt)
        if dr > 0:
            h = Lq * (s - s1) / 1e8; u = Lq * (1 / s1 - 1 / s) / (1 - F) / 1e6
            u = min(u, e["plan_in_raw"] / 1e6); h = min(h, u * (1 - F) / P)  # plan clip (approx)
            val = h * fv - u
        else:
            h = Lq * (s1 - s) / (1 - F) / 1e8; h = min(h, e["plan_in_raw"] / 1e8); u = h * (1 - F) * P
            val = u - h * fv
        S["fill"] += 1; S["val"] += val; S["gas"] += GAS
        line += f" | L{L:.2f}: FILL ${val:+.2f}"
    # closer: first swap after t_ex in direction dr whose post price passed Pt
    k0 = bisect.bisect_left(tt, e["t_ex"])
    for x in tape[k0:k0 + 200]:
        d = 1 if x["h"] < 0 else -1; P = 100 / x["s"] ** 2
        if d == dr and ((P >= Pt) if dr > 0 else (P <= Pt)):
            closers.append((x["t"] - e["t_ex"], x["from"])); line += f" | closed by {x['from']} +{(x['t']-e['t_ex'])*1e3:.0f} ms"; break
    print(line, flush=True)
print("\nSUMMARY (fill = true pool still beyond our limit at landing; value at the logged fair, ex gas):", flush=True)
for L, S in summ.items():
    n = S["fill"] + S["miss"]
    if n: print(f"  land t_recv+{L:.2f}s: {S['fill']}/{n} fill ({100*S['fill']/n:.0f}%), fill value ${S['val']:+.2f}, gas ${S['gas']:.2f}, net ${S['val']-S['gas']:+.2f} over {(t1-t0)/3600:.2f} h", flush=True)
if closers:
    c = sorted(d for d, _ in closers)
    from collections import Counter
    print(f"  opportunity closed by a real swap after the print: ms p10/50/90 {c[len(c)//10]*1e3:.0f}/{c[len(c)//2]*1e3:.0f}/{c[9*len(c)//10]*1e3:.0f}; by {Counter(f for _, f in closers).most_common(5)}", flush=True)
