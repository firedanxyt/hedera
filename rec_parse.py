#!/usr/bin/env python3
"""Parse bbo_rec --set hbar raw frames -> per (venue, kind) rows: rn_ns (local receive, chrony-synced), ex_ms (exchange event/match
time as the venue stamps it), px (trade price or mid), side/qty. Prints per stream: count, feed delay = rn - ex (ms) p1/p10/p50/p90/p99.
Which exchange field is used, per venue (exact):
  binance spot  trade: T (trade time); bookTicker: NO timestamp in the spot stream -> ex = None
  binance perp  aggTrade: T; bookTicker: T (transaction time) and E (event time)
  bybit         orderbook.1: cts (matching-engine time) ; publicTrade: data[].T
  okx           bbo-tbt: data[0].ts ; trades: data[].ts
  coinbase      ticker/match: time (ISO, us)
  upbit         orderbook/trade: tms (message time) / ttms (trade time)
  bitget        books1: data[0].ts ; trade: data[].ts
  hl            bbo: data.time ; trades: data[].time
  gate          futures.book_ticker: result.t
usage: rec_parse.py DIR [DIR ...]   (bbo_*.tsv.zst files)
"""
import sys, glob, json, io, datetime as dt
from collections import defaultdict
try:
    import numpy as np
except ImportError:  # boxes without numpy: the CLI summary only needs percentiles
    np = None


def pct(v, qs):
    v = sorted(v); n = len(v)
    out = []
    for q in qs:
        x = (n - 1) * q / 100; i = int(x); f = x - i
        out.append(v[i] + (v[min(i + 1, n - 1)] - v[i]) * f)
    return out
import subprocess


def iso_ms(s):
    return dt.datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp() * 1e3


def parse(conn, j):
    """yield (stream, ex_ms, px, qty, side)"""
    if conn.startswith("binance"):
        d = j.get("data") or {}; e = d.get("e"); s = d.get("s", "")
        if e in ("trade", "aggTrade"):
            yield f"{conn}:{s}:trade", float(d["T"]), float(d["p"]), float(d["q"]), -1 if d["m"] else 1
        elif "b" in d and "a" in d:  # bookTicker
            ex = float(d["T"]) if "T" in d else None
            yield f"{conn}:{s}:bbo", ex, (float(d["b"]) + float(d["a"])) / 2, 0.0, 0
    elif conn.startswith("bybit"):
        t = j.get("topic", ""); d = j.get("data")
        if t.startswith("orderbook") and d and d.get("b") and d.get("a"):
            yield f"{conn}:{d['s']}:bbo", float(j.get("cts") or j["ts"]), (float(d["b"][0][0]) + float(d["a"][0][0])) / 2, 0.0, 0
        elif t.startswith("publicTrade"):
            for x in d:
                yield f"{conn}:{x['s']}:trade", float(x["T"]), float(x["p"]), float(x["v"]), 1 if x["S"] == "Buy" else -1
    elif conn == "okx":
        a = j.get("arg") or {}; d = j.get("data")
        if not d: return
        if a.get("channel") == "bbo-tbt":
            x = d[0]
            if x.get("bids") and x.get("asks"):
                yield f"okx:{a['instId']}:bbo", float(x["ts"]), (float(x["bids"][0][0]) + float(x["asks"][0][0])) / 2, 0.0, 0
        elif a.get("channel") == "trades":
            for x in d:
                yield f"okx:{a['instId']}:trade", float(x["ts"]), float(x["px"]), float(x["sz"]), 1 if x["side"] == "buy" else -1
    elif conn == "coinbase":
        ty = j.get("type")
        if ty in ("match", "last_match") or (ty == "ticker" and "trade_id" in j):
            k = "trade" if ty != "ticker" else "ticker"
            yield f"coinbase:{j['product_id']}:{k}", iso_ms(j["time"]), float(j["price"]), float(j.get("size") or j.get("last_size") or 0), 1 if j["side"] == "buy" else -1
    elif conn == "upbit":
        ty = j.get("type"); code = j.get("code")
        if ty == "orderbook" and j.get("orderbook_units"):
            u = j["orderbook_units"][0]
            yield f"upbit:{code}:bbo", float(j["timestamp"]), (u["bid_price"] + u["ask_price"]) / 2, 0.0, 0
        elif ty == "trade":
            yield f"upbit:{code}:trade", float(j["trade_timestamp"]), float(j["trade_price"]), float(j["trade_volume"]), 1 if j["ask_bid"] == "BID" else -1
    elif conn == "bitget_perp":
        a = j.get("arg") or {}; d = j.get("data")
        if not d: return
        if a.get("channel") == "books1":
            x = d[0]
            if x.get("bids") and x.get("asks"):
                yield f"bitget_perp:{a['instId']}:bbo", float(x["ts"]), (float(x["bids"][0][0]) + float(x["asks"][0][0])) / 2, 0.0, 0
        elif a.get("channel") == "trade":
            for x in d:
                yield f"bitget_perp:{a['instId']}:trade", float(x["ts"]), float(x["price"]), float(x["size"]), 1 if x["side"] == "buy" else -1
    elif conn == "hl":
        ch = j.get("channel"); d = j.get("data")
        if ch == "bbo" and d and d.get("bbo") and all(d["bbo"]):
            b, a = d["bbo"]
            yield "hl:HBAR:bbo", float(d["time"]), (float(b["px"]) + float(a["px"])) / 2, 0.0, 0
        elif ch == "trades":
            for x in d:
                yield "hl:HBAR:trade", float(x["time"]), float(x["px"]), float(x["sz"]), 1 if x["side"] == "B" else -1
    elif conn == "gate_perp":
        r = j.get("result")
        if j.get("channel") == "futures.book_ticker" and isinstance(r, dict) and r.get("b") and r.get("a"):
            yield "gate_perp:HBAR_USDT:bbo", float(r["t"]), (float(r["b"]) + float(r["a"])) / 2, 0.0, 0


def load(dirs):
    rows = defaultdict(list); bad = defaultdict(int)
    for d in dirs:
        for f in sorted(glob.glob(f"{d}/bbo_*.tsv.zst")):
            pr = subprocess.Popen(["zstd", "-dcq", f], stdout=subprocess.PIPE)  # tolerates an unfinished last frame (live file)
            for line in io.TextIOWrapper(pr.stdout, encoding="utf-8", errors="replace"):
                p = line.rstrip("\n").split("\t", 2)
                if len(p) < 3: continue
                try:
                    j = json.loads(p[2])
                except Exception:
                    bad[p[1]] += 1; continue
                for st, ex, px, q, sd in parse(p[1], j):
                    rows[st].append((int(p[0]), ex if ex is not None else float('nan'), px, q, sd))
    return ({k: np.array(v, dtype=float) for k, v in rows.items()} if np else dict(rows)), bad


if __name__ == "__main__":
    rows, bad = load(sys.argv[1:])
    print(f"{'stream':34} {'n':>7}  feed delay rn - exchange ts (ms): p1 / p10 / p50 / p90 / p99   (unparsed frames: {dict(bad)})")
    for k in sorted(rows):
        r = rows[k]; d = [x[0] / 1e6 - x[1] for x in r if x[1] == x[1]]
        q = " / ".join(f"{x:7.1f}" for x in pct(d, [1, 10, 50, 90, 99])) if len(d) else "no exchange timestamp"
        print(f"{k:34} {len(r):7d}  {q}")
