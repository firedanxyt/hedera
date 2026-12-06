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
    def __init__(s): s.off, s.live, s.hb, s.trades, s.dec, s.dev, s.dfull, s.blk = {}, {}, [], [], [], {}, {}, []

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
                        s.dfull[(d["t_ex"], d["dir"], round(d["plan_in_raw"]))] = d
                    elif k == "decision" and d.get("action") == "blocked_cap":
                        s.blk.append((d["t_recv"], d["dir"], d["dev_bp"], d["inv"]))
                    elif k == "sent":
                        du, dh = d["d_usdc_raw"] / 1e6, d["d_whbar_raw"] / 1e8
                        s.trades.append({"t": d["cons_ns"] / 1e9, "t_dec": d["t_ex"], "dev_bp": s.dev.get((d["t_ex"], d["dir"])), "src": "log",
                                         "key": [d["t_ex"], d["dir"], round(d["plan_in_raw"])], "sent": d,
                                         "ok": d["status"] == "SUCCESS", "dir": d["dir"], "usdc": du, "hbar": dh,
                                         "px": abs(du / dh) if dh else None, "fair": d["fair"], "limit": d["Pt"], "gas_hbar": d["fee_hbar"],
                                         "status": d["status"], "txid": d["txid"], "run": os.path.basename(os.path.dirname(f))})
        s.hb.sort(); s.dec.sort(); s.blk.sort(); s.trades.sort(key=lambda x: x["t"])


class Chain:  # our swap transactions straight from the mirror; fills the bot could not log
    def __init__(s): s.par, s.detail, s.t_hi, s.t_lo, s.t_poll = {}, {}, None, None, 0.0

    def update(s, t0, logged):
        wider = s.t_lo is None or t0 < s.t_lo - 1
        if time.time() - s.t_poll < 20 and not wider: return
        s.t_poll = time.time(); lo = t0 if wider else s.t_hi
        if wider: s.t_lo = t0
        u = f"{M}/api/v1/transactions?account.id={ACCT}&transactiontype=CONTRACTCALL&timestamp=gt:{lo:.9f}&timestamp=lte:{time.time() + 60:.0f}&limit=100&order=asc"
        while u:
            d = get(u)
            for t in d["transactions"]:
                k = t["transaction_id"]
                if not k.startswith(ACCT + "-"): continue
                ts = float(t["consensus_timestamp"]); s.t_hi = max(s.t_hi or 0, ts)
                if k not in s.par or ts < s.par[k]["t"]: s.par[k] = {"t": ts, "result": t["result"], "fee": t["charged_tx_fee"] / 1e8}
            nx = d["links"].get("next"); u = M + nx if nx else None
        for k, v in s.par.items():  # token deltas only for swaps the logs do not have (one detail call each, cached)
            if k in logged or k in s.detail or v["t"] < t0: continue
            recs = get(f"{M}/api/v1/transactions/{k}")["transactions"]
            tok = lambda tid: sum(int(z["amount"]) for r in recs for z in r.get("token_transfers", []) if z["account"] == ACCT and z["token_id"] == tid)
            s.detail[k] = (tok(USDC_ID) / 1e6, tok(WH_ID) / 1e8)


pool, bn, bot, chain = Pool(), Binance(), Bot(), Chain(); last_upd = [0.0]; t_boot = [None]; acct = {"t": 0.0}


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
        try: chain.update(t0, {txkey(x["txid"]) for x in bot.trades})
        except Exception as e: print("chain", e, flush=True)
        keep = time.time() - (MAXH + 1) * 3600  # trim memory
        for o in (pool, bn):
            i = bisect.bisect_left(o.t, keep)
            if i > 1000:
                for a in (o.t, o.p) + ((o.bid, o.ask, o.last) if o is bn else ()): del a[:i]
        if a or b > 30: print(f"{time.strftime('%H:%M:%SZ', time.gmtime())} +{a} swaps +{b} binance s, trades {len(bot.trades)}", flush=True)


def txkey(txid):  # bot "0.0.X@S.N" -> mirror "0.0.X-S-N"
    a, b = txid.split("@"); sec, ns = b.split("."); return f"{a}-{sec}-{ns}"


def chain_trades(t0, FVt, FVv):
    out = []; logged = {txkey(x["txid"]) for x in bot.trades}
    for k, v in chain.par.items():
        if k in logged or v["t"] <= t0 or k not in chain.detail: continue
        du, dh = chain.detail[k]; ok = v["result"] == "SUCCESS" and dh != 0
        i = bisect.bisect_right(FVt, v["t"]) - 1; fv = FVv[i] if i >= 0 else None
        a, sec, ns = k.split("-"); txid = f"{a}@{sec}.{ns}"
        out.append({"t": v["t"], "t_dec": None, "dev_bp": None, "src": "chain", "key": None, "ok": ok,
                    "dir": (1 if dh > 0 else -1) if ok else 0, "usdc": du, "hbar": dh, "px": abs(du / dh) if ok else None,
                    "fair": fv, "limit": None, "gas_hbar": v["fee"], "status": v["result"], "txid": txid, "run": "not logged"})
    return out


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
    T = [{k: v for k, v in x.items() if k != "sent"} for x in bot.trades if x["t"] > t0]
    T += chain_trades(t0, [p[0] for p in FV], [p[1] for p in FV]); T.sort(key=lambda x: x["t"])
    # inventory vs the start baseline: heartbeats set it, fills step it
    ev = [(h[0], 0, h[3]) for h in bot.hb] + [(x["t"], 1, x["hbar"]) for x in T if x["ok"]]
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


def replay(txid):
    """Everything the bot knew and did around one trade, for the step-by-step decision replay."""
    with lock:  # snapshot the bot state; network fetches happen without the lock
        tr = next((x for x in bot.trades if x["txid"] == txid), None)
        if tr is None: return {"error": "This trade is not in the bot logs (it happened while logging was down), so there is no decision record to replay."}
        d = bot.dfull.get(tuple(tr["key"]))
        if d is None: return {"error": "decision record not found"}
        sent = tr["sent"]; te = d["t_ex"]; cons = sent["cons_ns"] / 1e9
        a, b = te - 60, max(cons, te) + 25
        others = [{k: v for k, v in x.items() if k != "sent"} for x in bot.trades if a <= x["t"] <= b and x["txid"] != txid]
        takes = [v for v in list(bot.dfull.values()) if a <= v["t_recv"] <= b]
        blk = [x for x in bot.blk if a <= x[0] <= b]
        pb, u = d["prem_bp"], prem_at(te)[1]
    # Binance trades -> the mid the bot computed (last trade before FIX_T, avg of last aggressive buy/sell after)
    B = "https://api.binance.com/api/v3/aggTrades?symbol=HBARUSDT"; raw = []
    r = get(f"{B}&startTime={int(a * 1000)}&endTime={int(b * 1000)}&limit=1000")
    while r:
        raw += [x for x in r if x["T"] <= b * 1000]
        if len(r) < 1000 or r[-1]["T"] > b * 1000: break
        r = get(f"{B}&fromId={r[-1]['a'] + 1}&limit=1000")
    lb = ls = tb = ts_ = 0.0; out = []
    for x in raw:
        t, px, sell = x["T"] / 1000, float(x["p"]), x["m"]
        if sell: ls, ts_ = px, t
        else: lb, tb = px, t
        both = tb > 0 and ts_ > 0 and t - tb <= 30 and t - ts_ <= 30
        mid = (0.5 * (lb + ls) if both else px) if t >= FIX_T else px
        out.append([round(t, 3), px, -1 if sell else 1, float(x["q"]), mid * u, mid * u * math.exp(pb / 1e4)])
    # pool swaps (price after each), 10 min of history so the level before the window is known
    pl = []; uu = f"{M}/api/v1/contracts/{POOL}/results/logs?topic0={T3}&timestamp=gte:{te - 600:.3f}&timestamp=lte:{b:.3f}&limit=100&order=asc"
    while uu:
        dd = get(uu); logs = dd.get("logs", [])
        for l in logs:
            sq = int(l["data"][2:][128:192], 16) / 2 ** 96; pl.append([float(l["timestamp"]), 100 / sq / sq, l["transaction_hash"]])
        nx = dd.get("links", {}).get("next"); uu = M + nx if nx and logs else None
    return {"trade": {k: v for k, v in tr.items() if k != "sent"}, "decision": d, "sent": sent, "binance": out, "pool": pl,
            "usdt": u, "F": F, "m_bp": 6, "cap": 10000, "fix_t": FIX_T, "other_trades": others, "takes": takes,
            "blocked": blk, "window": [a, b]}


class H(BaseHTTPRequestHandler):
    def log_message(s, *a): pass

    def do_GET(s):
        from urllib.parse import urlparse, parse_qs
        u = urlparse(s.path); q = parse_qs(u.query)
        if u.path in ("/", "/replay.js"):
            fn = "index.html" if u.path == "/" else "replay.js"
            body = open(os.path.join(HERE, fn), "rb").read(); ct = "text/html" if fn.endswith("html") else "text/javascript"
        elif u.path == "/replay":
            try:
                res = replay(q.get("tx", [""])[0])
            except Exception as e: res = {"error": repr(e)[:200]}
            body = json.dumps(res).encode(); ct = "application/json"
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
