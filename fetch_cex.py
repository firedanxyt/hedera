#!/usr/bin/env python3
"""HBAR CEX trade tapes, newest UTC day first, one thread per venue.

Venues: binance_spot / binance_perp (data.binance.vision daily aggTrades; the live API is geo-blocked here),
coinbase (HBAR-USD REST), upbit (KRW-HBAR REST, only ~7 days back), okx_perp (HBAR-USDT-SWAP REST).
Each venue/day -> data/cex/<venue>/YYYY-MM-DD.npz with ts (unix seconds, float64), px, qty (HBAR), side (+1 = buyer aggressor).
Prints per venue/day: trades, HBAR volume, VWAP, first/last time as soon as the day is written.

usage: fetch_cex.py [days=7] [venues=binance_spot,binance_perp,coinbase,upbit,okx_perp]
"""
import io, json, os, sys, time, zipfile, threading, datetime as dt, urllib.request, urllib.error
import numpy as np

DATA = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "cex")
LOCK = threading.Lock()


def log(*a):
    with LOCK:
        print(*a, flush=True)


def http(url, tries=8, raw=False):
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=60) as r:
                b = r.read()
                return b if raw else json.loads(b)
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            time.sleep(1.0 * (i + 1))
        except Exception:
            time.sleep(1.0 * (i + 1))
    raise RuntimeError("failed " + url)


def save(venue, day, ts, px, qty, side, note=""):
    os.makedirs(f"{DATA}/{venue}", exist_ok=True)
    ts = np.asarray(ts, float); o = np.argsort(ts, kind="stable")
    ts, px, qty, side = ts[o], np.asarray(px, float)[o], np.asarray(qty, float)[o], np.asarray(side, np.int8)[o]
    np.savez(f"{DATA}/{venue}/{day}.npz", ts=ts, px=px, qty=qty, side=side)
    v = qty.sum()
    vwap = (px * qty).sum() / v if v else float("nan")
    f = lambda x: dt.datetime.fromtimestamp(x, dt.timezone.utc).strftime("%H:%M:%S") if len(ts) else "-"
    log(f"[{venue} {day}] trades={len(ts):,} HBAR={v:,.0f} vwap={vwap:.6f} buy%={100*(side>0).mean() if len(ts) else 0:.0f} "
        f"span {f(ts[0]) if len(ts) else '-'}..{f(ts[-1]) if len(ts) else '-'} {note}")


def have(venue, day):
    return os.path.exists(f"{DATA}/{venue}/{day}.npz")


def binance(days, market):
    venue = "binance_spot" if market == "spot" else "binance_perp"
    base = ("https://data.binance.vision/data/spot/daily/aggTrades/HBARUSDT" if market == "spot"
            else "https://data.binance.vision/data/futures/um/daily/aggTrades/HBARUSDT")
    for day in days:
        if have(venue, day):
            log(f"[{venue} {day}] cached"); continue
        b = http(f"{base}/HBARUSDT-aggTrades-{day}.zip", raw=True)
        if b is None:
            log(f"[{venue} {day}] not published yet"); continue
        z = zipfile.ZipFile(io.BytesIO(b)); txt = z.read(z.namelist()[0]).decode()
        ts, px, qty, side = [], [], [], []
        for line in txt.splitlines():
            c = line.split(",")
            if not c[0].isdigit():
                continue  # header
            t = int(c[5])
            ts.append(t / 1e6 if t > 1e14 else t / 1e3)  # spot is microseconds since 2025
            px.append(float(c[1])); qty.append(float(c[2]))
            side.append(-1 if c[6].strip().lower() == "true" else 1)  # buyer is maker -> seller aggressor
        save(venue, day, ts, px, qty, side)


def coinbase(days):
    venue = "coinbase"
    lo = dt.datetime.strptime(days[-1], "%Y-%m-%d").replace(tzinfo=dt.timezone.utc).timestamp()
    buf = {}; after = None; cur_day = None; n = 0
    todo = [d for d in days if not have(venue, d) or d == days[0]]
    if not todo:
        log(f"[{venue}] all cached"); return
    while True:
        url = "https://api.exchange.coinbase.com/products/HBAR-USD/trades?limit=1000" + (f"&after={after}" if after else "")
        d = http(url); n += 1
        if not d:
            break
        for t in d:
            ts = dt.datetime.fromisoformat(t["time"].replace("Z", "+00:00")).timestamp()
            day = dt.datetime.fromtimestamp(ts, dt.timezone.utc).strftime("%Y-%m-%d")
            buf.setdefault(day, []).append((ts, float(t["price"]), float(t["size"]), 1 if t["side"] == "sell" else -1))  # side = maker side
        after = d[-1]["trade_id"]
        oldest = dt.datetime.fromisoformat(d[-1]["time"].replace("Z", "+00:00")).timestamp()
        oday = dt.datetime.fromtimestamp(oldest, dt.timezone.utc).strftime("%Y-%m-%d")
        for day in sorted([k for k in buf if k > oday], reverse=True):  # every day newer than the oldest seen is complete
            if day in days and (day in todo):
                r = buf[day]; save(venue, day, *zip(*r))
            buf.pop(day)
        if oldest < lo:
            break
        time.sleep(0.12)


def upbit(days):
    venue = "upbit"
    buf = {}
    for k in range(0, 8):
        cursor = None; got = 0
        while True:
            url = f"https://api.upbit.com/v1/trades/ticks?market=KRW-HBAR&count=500" + (f"&days_ago={k}" if k else "") + (f"&cursor={cursor}" if cursor else "")
            d = http(url)
            if not d:
                break
            for t in d:
                ts = t["timestamp"] / 1e3
                day = dt.datetime.fromtimestamp(ts, dt.timezone.utc).strftime("%Y-%m-%d")
                buf.setdefault(day, {})[t["sequential_id"]] = (ts, float(t["trade_price"]), float(t["trade_volume"]), 1 if t["ask_bid"] == "BID" else -1)
            got += len(d); cursor = d[-1]["sequential_id"]
            if len(d) < 500:
                break
            time.sleep(0.11)
        log(f"[upbit] days_ago={k} pulled {got:,} ticks")
        # pages walk back in time: every UTC day newer than the oldest tick seen so far is complete -> write it now
        if buf:
            oldest_day = min(min(v[0] for v in b.values()) for b in buf.values())
            oday = dt.datetime.fromtimestamp(oldest_day, dt.timezone.utc).strftime("%Y-%m-%d")
            for day in sorted([d for d in buf if d > oday], reverse=True):
                if day in days:
                    save(venue, day, *zip(*buf[day].values()), note="(KRW)")
                buf.pop(day)
    for day in sorted(buf, reverse=True):
        if day in days:
            r = list(buf[day].values()); save(venue, day, *zip(*r), note="(KRW)")


def okx_perp(days):
    venue = "okx_perp"
    inst = http("https://www.okx.com/api/v5/public/instruments?instType=SWAP&instId=HBAR-USDT-SWAP")
    ctval = float(inst["data"][0]["ctVal"]) if inst and inst.get("data") else 1.0
    lo = dt.datetime.strptime(days[-1], "%Y-%m-%d").replace(tzinfo=dt.timezone.utc).timestamp()
    buf = {}; after = None
    todo = [d for d in days if not have(venue, d) or d == days[0]]
    if not todo:
        log(f"[{venue}] all cached"); return
    while True:
        url = "https://www.okx.com/api/v5/market/history-trades?instId=HBAR-USDT-SWAP&type=2&limit=100" + (f"&after={after}" if after else "")
        d = http(url)
        rows = (d or {}).get("data") or []
        if not rows:
            break
        for t in rows:
            ts = int(t["ts"]) / 1e3
            day = dt.datetime.fromtimestamp(ts, dt.timezone.utc).strftime("%Y-%m-%d")
            buf.setdefault(day, {})[t["tradeId"]] = (ts, float(t["px"]), float(t["sz"]) * ctval, 1 if t["side"] == "buy" else -1)
        after = rows[-1]["ts"]
        oldest = int(rows[-1]["ts"]) / 1e3
        oday = dt.datetime.fromtimestamp(oldest, dt.timezone.utc).strftime("%Y-%m-%d")
        for day in sorted([k for k in buf if k > oday], reverse=True):
            if day in todo:
                save(venue, day, *zip(*buf[day].values()), note=f"(ctVal {ctval})")
            buf.pop(day)
        if oldest < lo:
            break
        time.sleep(0.11)


def usdtusd(days):
    """Coinbase USDT-USD 1-minute closes (to put USDT venues in USD; the pool is USDC). ts = minute close."""
    venue = "usdtusd"
    for day in days:
        if have(venue, day) and day != days[0]:
            log(f"[{venue} {day}] cached"); continue
        d0 = dt.datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=dt.timezone.utc)
        rows = {}
        for k in range(5):  # 300 candles per call
            a = d0 + dt.timedelta(minutes=300 * k); b = min(a + dt.timedelta(minutes=299), d0 + dt.timedelta(minutes=1439))
            now = dt.datetime.now(dt.timezone.utc)
            if a >= now:
                break
            b = min(b, now)
            f = lambda x: x.strftime("%Y-%m-%dT%H:%M:%SZ")
            d = http(f"https://api.exchange.coinbase.com/products/USDT-USD/candles?granularity=60&start={f(a)}&end={f(b)}") or []
            for r in d:
                rows[r[0]] = (r[0] + 60.0, r[4], r[5], 0)
            time.sleep(0.15)
        if rows:
            save(venue, day, *zip(*rows.values()), note="(USDT-USD 1m close)")


def main():
    ndays = int(sys.argv[1]) if len(sys.argv) > 1 else 7
    venues = (sys.argv[2] if len(sys.argv) > 2 else "binance_spot,binance_perp,coinbase,upbit,okx_perp").split(",")
    today = dt.datetime.now(dt.timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    days = [(today - dt.timedelta(days=k)).strftime("%Y-%m-%d") for k in range(ndays)]  # newest first
    fns = {"binance_spot": lambda: binance(days, "spot"), "binance_perp": lambda: binance(days, "um"),
           "coinbase": lambda: coinbase(days), "upbit": lambda: upbit(days), "okx_perp": lambda: okx_perp(days),
           "usdtusd": lambda: usdtusd(days)}
    th = [threading.Thread(target=fns[v], name=v) for v in venues]
    for t in th: t.start()
    for t in th: t.join()
    log("DONE")


if __name__ == "__main__":
    main()
