#!/usr/bin/env python3
"""own_pool (2026-12-05, user: "create our own pool to LP off retail flow - I want the real number").

Counterfactual: we create a NEW SaucerSwap V2 USDC/WHBAR pool at fee FO (0.05% tier is enabled and empty; 0.15% is the main
pool's tier) and are its only LP with capital CAP_USD, one range of half-width W bp centred on fair.

Event replay (real main-pool swaps + Binance spot trades, time ordered):
  - RETAIL = a real main-pool swap by a non-arber sender (scenario ALL) or only HashPack memo swaps (scenario HP).
    Router picks ONE path (HashPack observed never to split): if our pool gives MORE output for the swap's exact input than the
    main pool at its real pre-swap state, the swap goes to us (main-pool counterfactual effect ignored: <=1 bp for these sizes).
  - ARBERS vs Binance: at every Binance mid change, if our price is beyond fair by more than our fee, an arber trades our pool to
    fair*(1-+FO) IF its profit at fair > ARB_MIN ($ gas+margin). Instant (no latency) = conservative for us.
  - ATOMIC pool-pool arb: after every main swap / our fill, if our price is beyond the main pool's by both fees, an arber cycles
    through both pools (target = main px*(1-+F)(1-+FO)) if profit > ARB_MIN.
  - RE-CENTRE: when fair leaves our range: burn, move the empty pool's price to fair, mint at fair with what we hold (excess idle);
    cost G_RC ($0.085 measured burn+collect+mint + $0.015 price-move swap).
P&L vs holding the starting 50/50 at the end fair = retail edge (incl fee) + arber fills + gas + inventory (rest). Values at fair at fill.
Prints one line per day per config as soon as it is done.
usage: [SCEN=ALL|HP] [W=10,25,50,100] [FO=0.0005] [CAP_USD=1000] own_pool.py DAY ...
"""
import os, sys, math, json
import numpy as np
import analyze as A, beat2 as B
from lp1 import premium_fn

F = 0.0015
FOS = [float(x) for x in os.environ.get("FO", "0.0005").split(",")]
WS = [float(x) for x in os.environ.get("W", "10,25,50,100").split(",")]
SCENS = os.environ.get("SCEN", "ALL,HP").split(",")
CAP_USD = float(os.environ.get("CAP_USD", "1000")); ARB_MIN = float(os.environ.get("ARB_MIN", "0.03")); G_RC = 0.10
DBG = int(os.environ.get("DBG", "0"))


def b0(usd): return "<$100" if usd < 100 else "$100-1k" if usd < 1000 else "$1-5k" if usd < 5000 else ">$5k"


def sP(P): return math.sqrt(100.0 / P)          # USD/HBAR -> s
def Ps(s): return 100.0 / s ** 2


def main_out(s, L, u_in, h_in):  # single-range exact-input output of the main pool (raw)
    if u_in > 0:
        s1 = 1 / (1 / s + u_in * (1 - F) / L); return L * (s - s1)
    s1 = s + h_in * (1 - F) / L; return L * (1 / s - 1 / s1)


def run(day, rows, memo, ref, arbers, prem, scen, FO, W):
    fair = lambda t, R: R * math.exp(prem(t))
    rts = ref["ts"]; rmid = ref["mid"]
    k0 = np.searchsorted(rts, rows[0][0]); fv0 = fair(rows[0][0], float(rmid[max(k0 - 1, 0)]))
    st = dict(u=CAP_USD / 2 * 1e6, h=CAP_USD / 2 / fv0 * 1e8, Lo=0.0, sa=0, sb=0, s=sP(fv0), gas=0.0, n_rc=0,
              ret_n=0, ret_usd=0.0, ret_val=0.0, ret_fee=0.0, rebal=0.0, n_rebal=0, why={}, sz={}, arb_n=0, arb_usd=0.0, arb_val=0.0, at_n=0, at_val=0.0, miss_n=0, miss_usd=0.0)
    U0, H0 = st["u"], st["h"]

    def amounts():  # position raw tokens at current s
        sc = min(max(st["s"], st["sa"]), st["sb"])
        return st["Lo"] * (1 / sc - 1 / st["sb"]), st["Lo"] * (sc - st["sa"])

    def recentre(fv, charge=True):
        P_before = Ps(st["s"])
        if st["Lo"] > 0:
            u, h = amounts(); st["u"] += u; st["h"] += h
        # rebalance the free balance to 50/50 at fair through the MAIN pool: 15 bp fee + impact (~$450 per bp depth) + swap gas
        excess = (st["u"] / 1e6 - st["h"] / 1e8 * fv) / 2   # >0: too much USDC -> buy HBAR
        if charge and abs(excess) > 1:
            x = abs(excess); cost = x * (F + 0.5 * x / 450 / 1e4) + 0.015
            st["rebal"] += cost; st["n_rebal"] += 1
            if excess > 0: st["u"] -= x * 1e6; st["h"] += (x - cost) / fv * 1e8
            else: st["h"] -= x / fv * 1e8; st["u"] += (x - cost) * 1e6
        sa, sb = sP(fv * math.exp(W / 1e4)), sP(fv * math.exp(-W / 1e4))   # higher price -> lower s
        sc = sP(fv)
        Lo = min(st["u"] / (1 / sc - 1 / sb), st["h"] / (sc - sa))
        st.update(Lo=Lo, sa=sa, sb=sb, s=sc)
        u, h = amounts(); st["u"] -= u; st["h"] -= h
        if charge: st["gas"] += G_RC; st["n_rc"] += 1
        if DBG and st["n_rc"] <= DBG: print(f"  RC#{st['n_rc']} fv {fv:.6f} pool-before {P_before:.6f} ({(P_before/fv-1)*1e4:+.1f} bp vs fv) arbs so far {st['arb_n']} u {st['u']/1e6:.2f} h {st['h']/1e8:.1f} Lo {Lo:.3e}", flush=True)

    def our_swap(u_in, h_in, dry=False):
        """exact input through our range; returns (output raw, new s). Output stops at the range edge (rest gets nothing)."""
        s, Lo = st["s"], st["Lo"]
        if Lo <= 0: return 0.0, s
        if u_in > 0:  # s falls toward sa
            s1 = max(1 / (1 / s + u_in * (1 - FO) / Lo), st["sa"]); return Lo * (s - s1), s1
        s1 = min(s + h_in * (1 - FO) / Lo, st["sb"]); return Lo * (1 / s - 1 / s1), s1

    def to_target(Pt):
        """input needed to move our pool to price Pt (clamped to range): returns (u_in, h_in, out, s1)"""
        s, Lo = st["s"], st["Lo"]; st_ = min(max(sP(Pt), st["sa"]), st["sb"])
        if st_ < s:   # USDC in (HBAR bought from us), price rises
            u_in = Lo * (1 / st_ - 1 / s) / (1 - FO); return u_in, 0.0, Lo * (s - st_), st_
        if st_ > s:
            h_in = Lo * (st_ - s) / (1 - FO); return 0.0, h_in, Lo * (1 / s - 1 / st_), st_
        return 0.0, 0.0, 0.0, s

    def apply(u_in, h_in, out, s1):  # a taker trades with us: position moves along the curve, fee stays with us
        # position amounts follow s; the fee part of the input is extra (collected) -> credit it to free balance
        if u_in > 0: st["u"] += u_in * FO
        else: st["h"] += h_in * FO
        st["s"] = s1

    def arb_check(Pref, t, fv, kind):
        P = Ps(st["s"])
        if kind == "bin": lo, hi = Pref * (1 - FO), Pref / (1 - FO)
        else: lo, hi = Pref * (1 - F) * (1 - FO), Pref / ((1 - F) * (1 - FO))
        if lo <= P <= hi: return
        Pt = lo if P < lo else hi
        u_in, h_in, out, s1 = to_target(Pt)
        if u_in <= 0 and h_in <= 0: return
        if kind == "bin": prof = (out / 1e8 * Pref - u_in / 1e6) if u_in > 0 else (out / 1e6 - h_in / 1e8 * Pref)
        else: prof = (out / 1e8 * Pref * (1 - F) - u_in / 1e6) if u_in > 0 else (out / 1e6 * (1 - F) - h_in / 1e8 * Pref)
        if prof < ARB_MIN: return
        apply(u_in, h_in, out, s1)
        val = (u_in / 1e6 - out / 1e8 * fv) if u_in > 0 else (h_in / 1e8 * fv - out / 1e6)   # ours, at fair
        if kind == "bin": st["arb_n"] += 1; st["arb_usd"] += (u_in / 1e6 if u_in > 0 else out / 1e6); st["arb_val"] += val
        else: st["at_n"] += 1; st["at_val"] += val

    recentre(fv0, charge=True)
    n = len(rows); i = 1; j = k0; R = float(rmid[max(k0 - 1, 0)])
    while i < n or j < len(rts):
        tn_s = rows[i][0] if i < n else np.inf; tn_r = rts[j] if j < len(rts) else np.inf
        if tn_s == np.inf and tn_r > rows[-1][0] + 1: break
        if tn_r < tn_s:
            R = float(rmid[j]); j += 1; t = tn_r
            fv = fair(t, R)
            arb_check(fv, t, fv, "bin")   # arbers are at least as fast as our burn tx: they trade the range edge first
            if not (st["sa"] <= sP(fv) <= st["sb"]): recentre(fv)
            continue
        t, u, h, s_post, Lr, frm, tx = rows[i]; s_pre, L_pre = rows[i - 1][3], rows[i - 1][4]; i += 1
        fv = fair(t, R)
        retail = scen != "NONE" and frm not in arbers and (scen == "ALL" or memo.get(tx, "").startswith("HashPack"))
        if retail:
            u_in, h_in = (u, 0) if u > 0 else (0, h)
            mo = main_out(s_pre, L_pre, u_in, h_in); oo, s1 = our_swap(u_in, h_in)
            usd = u_in / 1e6 if u_in > 0 else mo / 1e6
            if oo > mo:
                val = (u_in / 1e6 - oo / 1e8 * fv) if u_in > 0 else (h_in / 1e8 * fv - oo / 1e6)
                apply(u_in, h_in, oo, s1)
                st["ret_n"] += 1; st["ret_usd"] += usd; st["ret_val"] += val
                st["ret_fee"] += (u_in / 1e6 if u_in > 0 else h_in / 1e8 * fv) * FO
            else:
                st["miss_n"] += 1; st["miss_usd"] += usd
                # why: would a tiny ($1) swap the same way have come to us? no -> main simply had the better price; yes -> too big for us
                tu, th = (1e6, 0) if u_in > 0 else (0, 1e6 / Ps(s_pre) * 1e8 / 1e6)
                why = "price" if our_swap(tu, th)[0] <= main_out(s_pre, L_pre, tu, th) else "size"
                b = "<$100" if usd < 100 else "$100-1k" if usd < 1000 else "$1-5k" if usd < 5000 else ">$5k"
                st["why"][(why, b)] = st["why"].get((why, b), 0) + usd
            st["sz"][b0(usd)] = st["sz"].get(b0(usd), 0) + usd
        arb_check(Ps(s_post), t, fv, "atomic")
    # end: value everything at the end fair
    tE = rows[-1][0]; RE = float(A.at(ref, np.array([tE]))[0]); fvE = fair(tE, RE)
    u, h = amounts(); vE = (st["u"] + u) / 1e6 + (st["h"] + h) / 1e8 * fvE; vH = U0 / 1e6 + H0 / 1e8 * fvE
    total = vE - vH - st["gas"]
    st["total"] = total; st["inv"] = total - st["ret_val"] - st["arb_val"] - st["at_val"] + st["gas"] + st["rebal"]
    return st


def main():
    days = sys.argv[1:]
    arbers, _ = B.classify(days)
    cum = {}
    for day in days:
        blob, rows0, (refname, ref) = B.load_day(day)
        keys = [l["timestamp"] for l in sorted([l for l in blob["swaps"] if l["contract_id"] == A.MAIN], key=lambda l: (float(l["timestamp"]), l["index"]))]
        rows = [r + (k,) for r, k in zip(rows0, keys)]
        mp = f"{A.DATA}/memo/{day}.json"; memo = json.load(open(mp)) if os.path.exists(mp) else {}
        prem = premium_fn(rows0, ref, arbers)
        nonarb = sum(r[5] not in arbers for r in rows); hp = sum(memo.get(r[6], "").startswith("HashPack") for r in rows)
        print(f"[{day}] swaps {len(rows)}, non-arber {nonarb}, HashPack memo {hp} (memos {'yes' if memo else 'NO'})", flush=True)
        for scen in SCENS:
            if scen == "HP" and not memo: continue
            for FO in FOS:
                for W in WS:
                    r = run(day, rows, memo, ref, arbers, prem, scen, FO, W)
                    k = (scen, FO, W); c = cum.setdefault(k, {"d": 0}); c["d"] += 1
                    for kk in ("total", "ret_val", "ret_fee", "ret_usd", "arb_val", "at_val", "gas", "rebal", "inv", "ret_n", "miss_usd"): c[kk] = c.get(kk, 0) + r[kk]
                    print(f"[{day}] {scen:3} fee {FO*1e4:.0f}bp W {W:3.0f}bp | TOTAL ${r['total']:+7.2f} = retail ${r['ret_val']:+6.2f} ({r['ret_n']} swaps ${r['ret_usd']:,.0f}, fee ${r['ret_fee']:.2f}; lost to main {r['miss_n']} ${r['miss_usd']:,.0f}) "
                          f"+ Binance-arbers ${r['arb_val']:+6.2f} ({r['arb_n']}, ${r['arb_usd']:,.0f}) + atomic ${r['at_val']:+6.2f} ({r['at_n']}) - gas ${r['gas']:.2f} ({r['n_rc']} recentres) - rebalance ${r['rebal']:.2f} ({r['n_rebal']}) + inventory ${r['inv']:+6.2f}", flush=True)
                    if os.environ.get("WHY"): print(f"   WHY all non-arber $ by size {dict(sorted(r['sz'].items()))} | lost $ {dict(sorted((f'{a}:{b}', round(v)) for (a, b), v in r['why'].items()))}", flush=True)
                    print(f"   [CUM {c['d']}d per day] {scen} fee {FO*1e4:.0f} W {W:.0f}: total ${c['total']/c['d']:+.2f} retail ${c['ret_val']/c['d']:+.2f} (${c['ret_usd']/c['d']:,.0f}/day won, fee ${c['ret_fee']/c['d']:.2f}) arb ${c['arb_val']/c['d']:+.2f} atomic ${c['at_val']/c['d']:+.2f} gas ${c['gas']/c['d']:.2f} rebal ${c['rebal']/c['d']:.2f} inv ${c['inv']/c['d']:+.2f}", flush=True)


if __name__ == "__main__":
    main()
