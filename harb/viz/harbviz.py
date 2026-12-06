#!/usr/bin/env python3
"""harb visualizer: SaucerSwap V2 USDC/WHBAR pool price, pool bid/ask (after 0.15% fee), Binance HBAR, bot fair,
take thresholds, and the bot's own trades.  Runs on the bot box, binds 127.0.0.1 only; view through an ssh tunnel:
    ssh -N -L 8787:127.0.0.1:8787 solmm-tokyo   ->  http://localhost:8787
Data: pool Swap logs from the public mirror node, Binance 1 s klines, bot events from ~/harb/runs/*/harb.jsonl.
Fetches happen only while a browser is polling (at most once per 2 s).  stdlib only.
usage: harbviz.py [--port 8787] [--selftest HOURS]
"""
import bisect, glob, json, math, os, sys, threading, time, urllib.request
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler

M = "https://mainnet-public.mirrornode.hedera.com"; POOL = "0.0.3964804"
T3 = "0xc42079f94a6350d7e6235f29174924f928cc2ac818eb64fed8004e115fbcca67"  # Uniswap-V3 Swap
F = 0.0015; MAXH = 12.0
FIX_T = 1796511550  # 2026-12-05 22:59:10Z: harb.new8 (Binance side fix) went live; before it the bot's mid was the last trade price
ACCT, USDC_ID, WH_ID = "0.0.10976181", "0.0.456858", "0.0.1456986"
START_USD, HOLD_HBAR, HOLD_USDC = 1138.71, 12845.32, 559.64  # 12-05 02:34 CT start: value at 0.04508, and the coins held then
RUNS = os.path.expanduser("~/harb/runs"); HERE = os.path.dirname(os.path.abspath(__file__))
lock = threading.Lock()


def get(u):
    for k in range(5):
        try:
            return json.load(urllib.request.urlopen(urllib.request.Request(u, headers={"User-Agent": "Mozilla/5.0"}), timeout=20))
        except Exception as e:
            print(f"retry {k} {u[:90]} {e}", flush=True); time.sleep(1 + k)
    raise RuntimeError("fetch failed " + u)


def s256(h):
    v = int(h, 16)
    return v - (1 << 256) if v >> 255 else v


class Pool:  # post-swap pool price per Swap log (token0 USDC 6 dec, token1 WHBAR 8 dec: USD/HBAR = 100 / s^2)
    def __init__(s): s.t, s.p, s.t_hi = [], [], None

    def update(s, t0):
        lo = s.t_hi if s.t_hi is not None else t0
        u = f"{M}/api/v1/contracts/{POOL}/results/logs?topic0={T3}&timestamp=gt:{lo:.9f}&timestamp=lte:{time.time() + 60:.0f}&limit=100&order=asc"
        n = 0
        while u:
            d = get(u); logs = d.get("logs", [])
            for l in logs:
                data = l["data"][2:]; sq = int(data[128:192], 16) / 2 ** 96
                ts = float(l["timestamp"])
                if s.t_hi is None or ts > s.t_hi:
                    s.t.append(ts); s.p.append(100 / sq / sq); s.t_hi = ts; n += 1
            nx = d.get("links", {}).get("next"); u = M + nx if nx and logs else None
        return n


class Binance:  # aggTrades -> the bot's mid: avg(last aggressive buy, last aggressive sell) if both <= 30 s old (main.go onTrade)
    # NOTE the live bot's Go parser folds Binance's "M" (always true) onto "m", so every trade counts as a sell and the
    # bot's mid is simply the LAST TRADE PRICE.  .last reproduces what the bot uses; .p/.bid/.ask are the intended mid.
    def __init__(s): s.t, s.p, s.bid, s.ask, s.last, s.last_id, s.lb, s.ls, s.tb, s.ts = [], [], [], [], [], None, 0.0, 0.0, 0.0, 0.0

    def _on(s, r):
        t, px = r["T"] / 1000, float(r["p"])
        if r["m"]: s.ls, s.ts = px, t  # buyer is maker -> aggressive sell
        else: s.lb, s.tb = px, t
        both = s.tb > 0 and s.ts > 0 and t - s.tb <= 30 and t - s.ts <= 30
        mid = 0.5 * (s.lb + s.ls) if both else px
        if s.p and mid == s.p[-1] and px == s.last[-1]: return 0
        s.t.append(t); s.p.append(mid); s.bid.append(s.ls if both else px); s.ask.append(s.lb if both else px); s.last.append(px); return 1

    def update(s, t0):
        n, B = 0, "https://api.binance.com/api/v3/aggTrades?symbol=HBARUSDT"
        if s.last_id is None:  # bootstrap in <= 1 h windows (API limit), then page by id
            st = int(t0 * 1000) - 60_000
            while True:
                d = get(f"{B}&startTime={st}&endTime={st + 3_599_999}&limit=1000")
                if d: break
                st += 3_600_000
                if st > time.time() * 1000: return 0
            s.last_id = d[0]["a"] - 1
        while True:
            d = get(f"{B}&fromId={s.last_id + 1}&limit=1000")
            for r in d: n += s._on(r); s.last_id = r["a"]
            if len(d) < 1000: return n

class Bot:  # incremental reader of every live run's harb.jsonl
    def __init__(s): s.off, s.live, s.hb, s.trades, s.dec, s.dev = {}, {}, [], [], [], {}

    def update(s):
        for f in sorted(glob.glob(RUNS + "/*/harb.jsonl")):
            if os.path.getmtime(f) < time.time() - MAXH * 3600 - 3600 and f not in s.off: continue
            with open(f) as fh:
                fh.seek(s.off.get(f, 0))
                while True:
                    line = fh.readline()
                    if not line.endswith("\n"): break
                    s.off[f] = fh.tell()
                    try: d = json.loads(line)
                    except ValueError: continue
                    k = d.get("kind")
                    if k == "start": s.live[f] = d.get("mode") == "live"
                    if not s.live.get(f): continue
                    if k == "heartbeat":
                        s.hb.append((d["t_ns"] / 1e9, d["prem_bp"], d["usdt"], d["inv"], d["pnl_vs_start_at_fair"], d["pool"], d["fair"], f))
                    elif k == "decision" and d.get("action") == "take":
                        s.dec.append((d["t_ex"], d["fair"], d["prem_bp"], d["R"])); s.dev[(d["t_ex"], d["dir"])] = d["dev_bp"]
                    elif k == "sent":
                        du, dh = d["d_usdc_raw"] / 1e6, d["d_whbar_raw"] / 1e8
                        s.trades.append({"t": d["cons_ns"] / 1e9, "t_dec": d["t_ex"], "dev_bp": s.dev.get((d["t_ex"], d["dir"])),
                                         "ok": d["status"] == "SUCCESS", "dir": d["dir"], "usdc": du, "hbar": dh,
                                         "px": abs(du / dh) if dh else None, "fair": d["fair"], "limit": d["Pt"], "gas_hbar": d["fee_hbar"],
                                         "status": d["status"], "txid": d["txid"], "run": os.path.basename(os.path.dirname(f))})
        s.hb.sort(); s.dec.sort(); s.trades.sort(key=lambda x: x["t"])


pool, bn, bot = Pool(), Binance(), Bot(); last_upd = [0.0]; t_boot = [None]; acct = {"t": 0.0}


def balances():  # chain balances of the bot account, at most every 15 s
    if time.time() - acct["t"] < 15: return
    d = get(f"{M}/api/v1/accounts/{ACCT}?transactions=false")
    tok = {t["token_id"]: t["balance"] for t in d["balance"]["tokens"]}
    acct.update(t=time.time(), hbar=d["balance"]["balance"] / 1e8, usdc=tok.get(USDC_ID, 0) / 1e6, whbar=tok.get(WH_ID, 0) / 1e8)


def refresh(hours):
    with lock:
        if time.time() - last_upd[0] < 2: return
        t0 = time.time() - min(hours, MAXH) * 3600
        if t_boot[0] is None or t0 < t_boot[0]:  # (re)bootstrap a longer window from scratch
            pool.__init__(); bn.__init__(); pool.t_hi = t0; t_boot[0] = t0
            print(f"bootstrap {hours} h", flush=True)
        a = pool.update(t0); b = bn.update(t0); bot.update(); last_upd[0] = time.time()
        try: balances()
        except Exception as e: print("balances", e, flush=True)
        keep = time.time() - (MAXH + 1) * 3600  # trim memory
        for o in (pool, bn):
            i = bisect.bisect_left(o.t, keep)
            if i > 1000:
                for a in (o.t, o.p) + ((o.bid, o.ask, o.last) if o is bn else ()): del a[:i]
        if a or b > 30: print(f"{time.strftime('%H:%M:%SZ', time.gmtime())} +{a} swaps +{b} binance s, trades {len(bot.trades)}", flush=True)


def prem_at(t):  # bot premium/USDT in force at t (last heartbeat or take decision at or before t)
    i = bisect.bisect_right(bot.hb, (t, 9e9)) - 1
    h = bot.hb[max(i, 0)] if bot.hb else (0, 0.0, 1.0)
    return h[1], h[2]


def series(since, hours):
    t0 = max(since, time.time() - min(hours, MAXH) * 3600)
    i = bisect.bisect_right(pool.t, t0); j = bisect.bisect_right(bn.t, t0)
    P = [[round(t, 3), p] for t, p in zip(pool.t[i:], pool.p[i:])]
    if i > 0 and since == 0: P.insert(0, [t0, pool.p[i - 1]])
    B, FV, BB, BA = [], [], [], []
    for t, p, b, a, lp in zip(bn.t[j:], bn.p[j:], bn.bid[j:], bn.ask[j:], bn.last[j:]):
        pb, u = prem_at(t); t = round(t, 3)
        B.append([t, p * u]); BB.append([t, b * u]); BA.append([t, a * u])
        FV.append([t, (lp if t < FIX_T else p) * u * math.exp(pb / 1e4)])  # the fair the bot actually used
    T = [x for x in bot.trades if x["t"] > t0]
    # inventory vs the start baseline: heartbeats set it, fills step it
    ev = [(h[0], 0, h[3]) for h in bot.hb] + [(x["t"], 1, x["hbar"]) for x in bot.trades if x["ok"]]
    ev.sort(); inv, I = None, []
    for t, k, v in ev:
        inv = v if k == 0 else (inv + v if inv is not None else None)
        if inv is not None and t > t0: I.append([round(t, 3), round(inv, 1)])
    A = None
    if "hbar" in acct and FV:
        fv = FV[-1][1]; hb = acct["hbar"] + acct["whbar"]; val = hb * fv + acct["usdc"]
        A = {"value": val, "vs_start": val - START_USD, "vs_hold": val - (HOLD_HBAR * fv + HOLD_USDC), "hbar": hb, "usdc": acct["usdc"]}
    return {"now": time.time(), "pool": P, "binance": B, "bn_bid": BB, "bn_ask": BA, "fair": FV, "trades": T, "F": F,
            "m_bp": 6, "cap": 10000, "inv": I, "acct": A, "hb": [h[:5] for h in bot.hb if h[0] > t0]}


class H(BaseHTTPRequestHandler):
    def log_message(s, *a): pass

    def do_GET(s):
        from urllib.parse import urlparse, parse_qs
        u = urlparse(s.path); q = parse_qs(u.query)
        if u.path == "/":
            body = open(os.path.join(HERE, "index.html"), "rb").read(); ct = "text/html"
        elif u.path == "/data":
            hours = float(q.get("hours", ["2"])[0]); since = float(q.get("since", ["0"])[0])
            try: refresh(hours)
            except Exception as e: print("refresh error", e, flush=True)
            with lock: body = json.dumps(series(since, hours)).encode()
            ct = "application/json"
        else:
            s.send_response(404); s.end_headers(); return
        s.send_response(200); s.send_header("Content-Type", ct); s.send_header("Content-Length", str(len(body))); s.end_headers()
        s.wfile.write(body)


def selftest(hours):
    """Instrument check: our reconstructed pool price / fair vs the bot's own logged values."""
    refresh(hours); t0 = time.time() - hours * 3600
    dp, df = [], []
    for t, pb, u, inv, pnl, ppool, pfair, f in bot.hb:
        if t < t0: continue
        i = bisect.bisect_right(pool.t, t) - 1
        if i >= 0: dp.append((pool.p[i] / ppool - 1) * 1e4)  # true chain price at the heartbeat; the bot's own view lags (mirror)
    for t, fair, pb, R in bot.dec:
        if t < t0: continue
        a, b = bisect.bisect_left(bn.t, t - 1e-4), bisect.bisect_right(bn.t, t + 1e-4)  # any trade in the bot's ms
        c = [((bn.last[k] if t < FIX_T else bn.p[k]) * prem_at(t)[1] * math.exp(pb / 1e4) / fair - 1) * 1e4 for k in range(a, b)]
        if c: df.append(min(c, key=abs))
    q = lambda a, p: sorted(a)[int(p * (len(a) - 1))] if a else float("nan")
    print(f"pool vs heartbeat pool ({len(dp)}): p5 {q(dp,.05):+.2f} p50 {q(dp,.5):+.2f} p95 {q(dp,.95):+.2f} bp; |d|>0.5bp: {sum(abs(x)>0.5 for x in dp)}")
    print(f"fair (last trade, any trade in that ms) vs bot fair at takes ({len(df)}): exact(<0.05bp) {sum(abs(x)<0.05 for x in df)}, p5 {q(df,.05):+.2f} p50 {q(df,.5):+.2f} p95 {q(df,.95):+.2f} bp")
    T = [x for x in bot.trades if x["t"] > t0]
    print(f"trades {len(T)} ({sum(x['ok'] for x in T)} ok), swaps {len(pool.t)}, binance s {len(bn.t)}")


if __name__ == "__main__":
    a = sys.argv
    if "--selftest" in a: selftest(float(a[a.index("--selftest") + 1])); sys.exit()
    port = int(a[a.index("--port") + 1]) if "--port" in a else 8787
    print(f"harbviz on 127.0.0.1:{port}", flush=True)
    ThreadingHTTPServer(("127.0.0.1", port), H).serve_forever()
