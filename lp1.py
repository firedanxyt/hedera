#!/usr/bin/env python3
"""lp1 (2026-12-04, user: $1k max, no CEX, mixed fair, arb-in/LP-out, one-sided LP on the mispriced side).

Exact counterfactual replay of SaucerSwap V2 USDC/WHBAR 0.15% (beat2 engine: real retail swaps by exact input, real arber swaps
dropped if the pool is no longer as mispriced for them as it really was; in-range pool L = L of the latest real swap) PLUS our
own concentrated position, applied per price segment (our L adds to the pool's while the price is inside our range; we receive
our pro-rata share Lo/(Lp+Lo) of each segment's input and its 15 bp fee).

Coordinates: s = sqrtPriceX96 / 2^96 = sqrt(WHBAR raw per USDC raw); USD/HBAR = 100 / s^2. USDC in -> s falls (HBAR dearer).
Ticks: s = 1.0001^(tick/2); tickSpacing 30 (read on chain) -> range boundaries s_j = 1.0001^(15 j).
Position [sa, sb] (sa < sb), liquidity Lo: USDC = Lo*(1/sc - 1/sb), WHBAR = Lo*(sc - sa), sc = clamp(s, sa, sb).
  ask (sells HBAR as the price rises) = range just below current s (all WHBAR now); bid = range just above current s (all USDC now).

FAIR (mixed, SOL/USDC MM design): fair(t) = Binance spot USD(t) x exp(prem(t)); prem = (median_buy + median_sell)/2 of ln(post-swap
pool mid / Binance spot USD at cons - 0.25 s) over REAL arber arb-class swaps observable at t (cons <= t - 3 s), time weight
exp(-age/tau) x sqrt(usd); a side needs >= 3 swaps in the window, else the last value is carried.

Policies (env POLICY): A = taker arb only; B = taker arb + LP-out of the inventory; C = LP-only on the side away from fair.
Capital: $500 USDC + 10,000 HBAR; inventory = HBAR held (wallet + position) - 10,000, capped at +-CAP (cap + clip, no skew).
Costs: swap $0.015 (measured 0.21-0.34 HBAR); LP move (pull + place, one tx) $0.085 (measured: 1.0 M gas, 1.5-1.7 HBAR, the
pool's existing rebalancer 0xf2239961); LP place alone or pull alone $0.045 (ESTIMATE: half the measured move).
Our txs land LAM s after the decision (Binance print -> consensus).
P&L = end value of everything at the end fair - the start holdings at the end fair (vs hold) = EDGE (every fill vs fair at that
moment, incl. LP fees) - GAS + INVENTORY (the rest). FIFO hold time of inventory.
usage: POLICY=B lp1.py DAY ...
"""
import os, sys, heapq, math, json
from collections import deque
import numpy as np
import analyze as A, beat2 as B

F = 0.0015; LAM = float(os.environ.get("LAM", "0.25")); CAP = float(os.environ.get("CAP", "10000"))
HB0 = float(os.environ.get("HB0", "10000")); USDC0 = float(os.environ.get("USDC0", HB0 * 0.05))  # capital scales with HB0 ($1k at 10k HBAR); USDC0 env = live start
T_GO = float(os.environ.get("T_GO", "0"))  # >0: no decisions before this unix time (live-window replay: pool/premium history before it)
TAKELOG = os.environ.get("TAKELOG") == "1"
HEDGE = os.environ.get("HEDGE") == "1"   # hedge every pool fill on the Hyperliquid HBAR perp (data/cex/hl_perp taker fills), post-hoc P&L
HLAT = float(os.environ.get("HLAT", "1.9"))   # s after our pool tx consensus that the hedge executes (receipt ~1.7 s + send)
HFEE = float(os.environ.get("HFEE", "4.5")) / 1e4  # Hyperliquid base taker fee
HLREF = {}; HLFUND = []
REB_BP = float(os.environ.get("REB_BP", "nan")) / 1e4   # CEX rebalance (Binance.US): when inventory hits the cap, flatten it on the CEX
REB_DELAY = float(os.environ.get("REB_DELAY", "300"))    # s from hitting the cap until the CEX trade (transfer + credit); inventory stays exposed  # print every scheduled/executed/missed take as it happens
EXCL = set(os.environ.get("EXCL", "").split(",")) - {""}  # drop these senders' real swaps (our own live account)
M_EXIT = float(os.environ.get("M_EXIT", "nan")) / 1e4  # exit: flatten whole inventory when its all-in price vs fair >= M_EXIT (bp; -3 = accept 3 bp worse); nan = off
G_SWAP = 0.015; G_MOVE = 0.085; G_ONE = 0.045
M_TAKE = float(os.environ.get("M_TAKE", "3")) / 1e4     # taker acts only beyond fee + this margin
M_LP = float(os.environ.get("M_LP", "0")) / 1e4         # LP fill price (incl. fee) must be beyond fair by this
G_SAFE = float(os.environ.get("G_SAFE", "10")) / 1e4    # policy C: pool must be this far from fair
TAU = float(os.environ.get("TAU", "3600")); OBS = 3.0; MINPI = 0.03; MIN_MOVE_S = float(os.environ.get("MIN_MOVE_S", "20"))
GATE = os.environ.get("GATE", "fair")     # fair: pull when the next fill (incl fee) would be inside fair; none: never pull on price
PLACE = os.environ.get("PLACE", "fair")   # fair: nearest range whose fill price incl fee is beyond fair; touch: the adjacent range
TS = 30; BASE = 1.0001 ** (TS / 2)                      # s ratio between range boundaries
POL = os.environ.get("POLICY", "B")
MAXHOLD = float(os.environ.get("MAXHOLD", "0"))  # >0: flatten the whole inventory with a taker swap once it has been open this long


def bound_below(s):  # largest boundary <= s
    return BASE ** math.floor(math.log(s) / math.log(BASE))


class Pos:
    def __init__(self, sa, sb, Lo, side):
        self.sa, self.sb, self.Lo, self.side = sa, sb, Lo, side; self.fee_u = 0.0; self.fee_h = 0.0
        self.ep = None  # episode record
    def amounts(self, s):  # raw USDC, raw WHBAR
        sc = min(max(s, self.sa), self.sb)
        return self.Lo * (1 / sc - 1 / self.sb), self.Lo * (sc - self.sa)


def swap_in(s, Lp, usdc_in, hb_in, pos, on_fill):
    """exact-input swap through the pool + our position, per segment. Returns (new s, output raw paid to the taker)."""
    out = 0.0
    if usdc_in > 0:  # s falls
        x = usdc_in * (1 - F)
        while x > 1e-12:
            act = pos is not None and pos.sa <= s <= pos.sb and s > pos.sa
            L = Lp + (pos.Lo if act else 0.0)
            # next boundary below s
            b = None
            if pos is not None:
                if s > pos.sb: b = pos.sb
                elif act: b = pos.sa
            need = L * (1 / b - 1 / s) if b is not None else np.inf
            seg = min(x, need)
            s1 = 1 / (1 / s + seg / L) if seg < need else b
            out += L * (s - s1)
            if act:
                sh = pos.Lo / L; u0, h0 = pos.amounts(s); s_old = s
                u1, h1 = pos.amounts(s1)
                pos.fee_u += sh * seg / (1 - F) * F
                on_fill(u1 - u0, h1 - h0, sh * seg / (1 - F) * F, 0.0, s_old, s1)
            x -= seg; s = s1
            if seg >= need and b is None: break
        return s, out
    if hb_in > 0:  # s rises
        x = hb_in * (1 - F)
        while x > 1e-12:
            act = pos is not None and pos.sa <= s < pos.sb
            L = Lp + (pos.Lo if act else 0.0)
            b = None
            if pos is not None:
                if s < pos.sa: b = pos.sa
                elif act: b = pos.sb
            need = L * (b - s) if b is not None else np.inf
            seg = min(x, need)
            s1 = s + seg / L if seg < need else b
            out += L * (1 / s - 1 / s1)
            if act:
                sh = pos.Lo / L; u0, h0 = pos.amounts(s); s_old = s
                u1, h1 = pos.amounts(s1)
                pos.fee_h += sh * seg / (1 - F) * F
                on_fill(u1 - u0, h1 - h0, 0.0, sh * seg / (1 - F) * F, s_old, s1)
            x -= seg; s = s1
        return s, out
    return s, out


def premium_fn(rows, ref, arbers):
    ts = np.array([r[0] for r in rows]); post = 100 / np.array([r[3] for r in rows]) ** 2
    hb = np.array([r[2] for r in rows]); d = np.where(hb < 0, 1, -1); usd = np.abs(np.array([r[1] for r in rows])) / 1e6
    pre = np.concatenate([[np.nan], post[:-1]]); acct = np.array([r[5] for r in rows])
    R = A.at(ref, ts - 0.25); R0 = A.at(ref, ts)
    arb = np.isin(acct, list(arbers)) & (d * (pre / R0 - 1) * 1e4 < -15) & np.isfinite(R)
    x = np.log(post / R); w0 = np.sqrt(usd)
    grid = np.arange(ts[0], ts[-1] + 600, 5.0); out = np.full(len(grid), np.nan); last = 0.0
    def wmed(xx, ww):
        o = np.argsort(xx); c = np.cumsum(ww[o]); return xx[o][np.searchsorted(c, 0.5 * c[-1])]
    for i, t in enumerate(grid):
        m = arb & (ts <= t - OBS) & (ts >= t - OBS - 5 * TAU)
        mb, ms = m & (d > 0), m & (d < 0)
        if mb.sum() >= 3 and ms.sum() >= 3:
            wb = w0[mb] * np.exp(-(t - ts[mb]) / TAU); ws = w0[ms] * np.exp(-(t - ts[ms]) / TAU)
            last = 0.5 * (wmed(x[mb], wb) + wmed(x[ms], ws))
        out[i] = last
    return lambda t: out[min(max(int((t - grid[0]) // 5), 0), len(grid) - 1)]


ARB_TARGET = os.environ.get("ARB_TARGET", "0") == "1"  # 1: arber swaps move the pool to their REAL post-swap price (input re-sized through our liquidity)


def input_to(s, s_t, Lp, pos):
    """raw input (USDC if s falls, WHBAR if s rises) that moves the pool from s to s_t through pool L + our position."""
    lo, hi = min(s, s_t), max(s, s_t); cuts = [lo, hi]
    if pos is not None:
        cuts += [c for c in (pos.sa, pos.sb) if lo < c < hi]
    cuts = sorted(cuts); tot = 0.0
    for a, b in zip(cuts[:-1], cuts[1:]):
        L = Lp + (pos.Lo if (pos is not None and pos.sa <= a and b <= pos.sb) else 0.0)
        tot += L * (1 / a - 1 / b) if s_t < s else L * (b - a)
    return tot / (1 - F)


OBS_POOL = float(os.environ.get("OBS_POOL", "0"))  # >0: decide on the pool state as seen OBS_POOL s ago (mirror lag) + our own landed takes;
# the take carries a limit price (Pt) and the planned input: at landing it fills only up to Pt, a miss still pays gas (Hedera charges >= 80% of the gas limit)
USE_V1 = os.environ.get("V1", "0") == "1"; V1POOL = "0.0.1462797"; F1 = 0.003; V1EV = {}


def load_v1(day, ref):
    """V1 (UniV2) USDC/HBAR pool: events (t, 'swap', a0in, a1in, q0_after, q1_after, to) / (t, 'liq', q0, q1); init reserves;
    arber recipients = 'to' with >= 5 swaps, >= 60% of them reducing a pre-swap deviation vs Binance beyond the 30 bp fee."""
    import gzip, json
    from collections import defaultdict
    L = json.load(gzip.open(f"data/chain_v1/{V1POOL}_{day}.json.gz", "rt"))["logs"]
    L.sort(key=lambda l: (float(l["timestamp"]), l["index"]))
    SY, SW = "0x1c411e9a", "0xd78ad95f"; ev = []; init = None; prevq = None
    for k, l in enumerate(L):
        if l["topics"][0][:10] != SY: continue
        w = l["data"][2:]; q0, q1 = int(w[0:64], 16), int(w[64:128], 16); t = float(l["timestamp"])
        nx = L[k + 1] if k + 1 < len(L) else None
        if nx is not None and nx["topics"][0][:10] == SW and nx["transaction_hash"] == l["transaction_hash"]:
            z = nx["data"][2:]; a0i, a1i, a0o, a1o = (int(z[j:j + 64], 16) for j in (0, 64, 128, 192))
            if init is None: init = (q0 - a0i + a0o, q1 - a1i + a1o)
            ev.append((t, "swap", a0i, a1i, q0, q1, nx["topics"][2]))
        else:
            if init is None: init = (q0, q1)
            ev.append((t, "liq", q0, q1))
    # arber recipients
    st_ = defaultdict(lambda: [0, 0]); q = init
    for e in ev:
        if e[1] == "swap":
            R = float(A.at(ref, np.array([e[0]]))[0]); P = q[0] / q[1] * 100; d = 1 if e[2] > 0 else -1
            st_[e[6]][0] += 1; st_[e[6]][1] += int(np.isfinite(R) and -d * (P / R - 1) * 1e4 > F1 * 1e4)
        q = (e[4], e[5]) if e[1] == "swap" else (e[2], e[3])
    arb = {a for a, (n_, k_) in st_.items() if n_ >= 5 and k_ / n_ >= 0.6}
    print(f"[{day}] V1 pool: {sum(e[1]=='swap' for e in ev)} swaps, {sum(e[1]=='liq' for e in ev)} liquidity events, init ${init[0]/1e6:,.0f} + {init[1]/1e8:,.0f} HBAR, "
          f"arber recipients {len(arb)} ({sum(st_[a][0] for a in arb)} swaps)", flush=True)
    return {"ev": ev, "init": init, "arb": arb}


def v1_out(rin, rout, x):  # UniV2 output for input x (fee on input)
    return rout * x * (1 - F1) / (rin + x * (1 - F1))


def v1_to_target(r0, r1, pt, dr):
    """input (raw) that moves the V1 mid r0/r1*100 to pt: dr>0 USDC in (mid rises), dr<0 HBAR in (mid falls). Bisection."""
    lo, hi = 0.0, (r0 if dr > 0 else r1) * 0.5
    for _ in range(60):
        x = 0.5 * (lo + hi)
        if dr > 0: o = v1_out(r0, r1, x); mid = (r0 + x) / (r1 - o) * 100; go = mid < pt
        else: o = v1_out(r1, r0, x); mid = (r0 - o) / (r1 + x) * 100; go = mid > pt
        lo, hi = (x, hi) if go else (lo, x)
    return lo


def run(day, rows, rts, rmid, ref, arbers, prem, t_end):
    n = len(rows); s = rows[0][3]; i = 1
    v1 = V1EV.get(day) if USE_V1 else None; j1 = 0
    fair = lambda t, R: R * math.exp(prem(t))
    st = {"u": USDC0 * 1e6, "h": HB0 * 1e8, "pos": None, "gas": 0.0, "edge": 0.0, "edge_take": 0.0, "edge_lp": 0.0, "fees": 0.0,
          "ntake": 0, "nlp_act": 0, "lpfill_usd": 0.0, "take_usd": 0.0, "last_move": -1e9, "fills": [], "t_open": None, "nflat": 0, "flat_cost": 0.0, "eps": [], "R": float(rmid[0]), "t": rows[0][0], "blk_n": 0, "blk_v": 0.0, "r0": (v1["init"][0] if v1 else 0), "r1": (v1["init"][1] if v1 else 0), "q0": (v1["init"][0] if v1 else 0), "q1": (v1["init"][1] if v1 else 0),
          "edge_v1": 0.0, "nmiss": 0, "hist_t": [], "hist_s": [], "self_t": -1e18, "self_s": None, "att": [], "ex": [], "cur_from": "?", "ntake_v1": 0, "take_usd_v1": 0.0, "v1_skipped_arbs": 0, "blk_on": {1: False, -1: False}, "capT": 0.0, "lastT": None, "nexit": 0, "hq": [], "reb_n": 0, "reb_usd": 0.0, "reb_cost": 0.0, "cex_usd": 0.0, "cex_min": 0.0, "cex_max": 0.0, "reb_days": {}}
    pend = []  # heap (t_land, seq, action)
    seq = [0]; drift = []

    def inv_hb():  # HBAR inventory deviation (units)
        h = st["h"] + (st["pos"].amounts(s)[1] + st["pos"].fee_h if st["pos"] else 0.0)
        return h / 1e8 - HB0

    def on_fill(du, dh, fu, fh, s_old, s1):  # du/dh = change of our position's raw tokens; fees raw
        fv = fair(st["t"], st["R"])
        val = du / 1e6 + dh / 1e8 * fv + fu / 1e6 + fh / 1e8 * fv
        st["edge"] += val; st["edge_lp"] += val; st["fees"] += fu / 1e6 + fh / 1e8 * fv
        st["lpfill_usd"] += abs(du) / 1e6; st["fills"].append((st["t"], dh / 1e8))
        st["att"].append((st["cur_from"], st["t"], du / 1e6, dh / 1e8, fu / 1e6 + fh / 1e8 * fv, fv))
        if os.environ.get("EXAMPLES"): st["ex"].append((st["cur_from"], st.get("cur_frm"), st["t"], du / 1e6, dh / 1e8, fu / 1e6 + fh / 1e8 * fv, fv, st["R"], st["pos"].sa, st["pos"].sb, st["pos"].ep["t0"] if st["pos"].ep else None))

    def real_swap(k, s):
        t, u, h, sq_real, Lr, frm = rows[k]; Lp = rows[k - 1][4]
        P = 100 / s ** 2; R = float(A.at(ref, np.array([t]))[0]); d = 1 if h < 0 else -1
        dev_real = d * (100 / rows[k - 1][3] ** 2 / R - 1) * 1e4
        st["cur_from"] = "arber" if frm in arbers else "other"; st["cur_frm"] = (frm, k)
        if ARB_TARGET and frm in arbers:
            if (d > 0 and s <= sq_real) or (d < 0 and s >= sq_real): return s   # pool already at/through their target
            x = input_to(s, sq_real, Lp, st["pos"])
            return swap_in(s, Lp, x if d > 0 else 0, x if d < 0 else 0, st["pos"], on_fill)[0]
        if frm in arbers and np.isfinite(R) and d * (P / R - 1) * 1e4 > dev_real + 1.0:
            return s
        return swap_in(s, Lp, u if u > 0 else 0, h if h > 0 else 0, st["pos"], on_fill)[0]

    def pull(t, reason="end"):
        p = st["pos"]
        if p is None: return
        u, h = p.amounts(s)
        if p.ep is not None:
            e = p.ep; e.update(reason=reason, life=t - e["t0"], filled_frac=(abs(h - e["h0"]) / e["h0"] if e["h0"] > 0 else abs(u - e["u0"]) / max(e["u0"], 1)),
                               fees=p.fee_u / 1e6 + p.fee_h / 1e8 * 100 / s ** 2, t_end=t); st["eps"].append(e)
        st["u"] += u + p.fee_u; st["h"] += h + p.fee_h; st["pos"] = None

    def place(side, j_s, amount_raw):
        sa, sb = j_s, j_s * BASE
        if side == "ask":  # all WHBAR: needs s >= sb
            Lo = amount_raw / (sb - sa); st["h"] -= amount_raw
        else:              # all USDC: needs s <= sa
            Lo = amount_raw / (1 / sa - 1 / sb); st["u"] -= amount_raw
        st["pos"] = Pos(sa, sb, Lo, side)
        P = 100 / s ** 2; fv = fair(st["t"], st["R"]); near = 100 / sb ** 2 if side == "ask" else 100 / sa ** 2
        u0, h0 = st["pos"].amounts(s)
        st["pos"].ep = {"t0": st["t"], "side": side, "dist_pool_bp": (near / P - 1) * 1e4 * (1 if side == "ask" else -1),
                        "dist_fair_bp": (near * (1 + F if side == "ask" else 1 - F) / fv - 1) * 1e4 * (1 if side == "ask" else -1),
                        "usd0": u0 / 1e6 + h0 / 1e8 * P, "h0": h0, "u0": u0, "min_gap_bp": 1e9, "reason": "end"}

    def desired(t, R):
        """the LP position we want now: (side, s_lower_boundary, amount_raw) or None"""
        fv = fair(t, R); P = 100 / s ** 2; inv = inv_hb()
        sb0 = bound_below(s)
        if POL == "B":
            if inv > 50:  side, amt = "ask", min(inv * 1e8, st["h"] + (st["pos"].amounts(s)[1] if st["pos"] else 0))
            elif inv < -50: side, amt = "bid", min(-inv * fv * 1e6, st["u"] + (st["pos"].amounts(s)[0] if st["pos"] else 0))
            else: return None
        elif POL == "C":
            if P > fv * (1 + G_SAFE): side = "ask"; amt = min((CAP - max(-inv, 0)) * 1e8, st["h"])
            elif P < fv * (1 - G_SAFE): side = "bid"; amt = min((CAP - max(inv, 0)) * fv * 1e6, st["u"])
            else: return None
            if amt <= 0: return None
        else:
            return None
        if PLACE == "touch":
            return ("ask", (sb0 if sb0 < s else sb0 / BASE) / BASE, amt) if side == "ask" else ("bid", sb0 * BASE, amt)
        if side == "ask":  # ranges below current s; nearest whose LOW sale price (at sb) x (1+F) >= fair (1+M_LP)
            sb_ = sb0 if sb0 < s else sb0 / BASE
            for _ in range(8):
                if 100 / sb_ ** 2 * (1 + F) >= fv * (1 + M_LP): return ("ask", sb_ / BASE, amt)
                sb_ /= BASE
        else:              # ranges above current s; nearest whose HIGH buy price (at sa) x (1-F) <= fair (1-M_LP)
            sa_ = sb0 * BASE
            for _ in range(8):
                if 100 / sa_ ** 2 * (1 - F) <= fv * (1 - M_LP): return ("bid", sa_, amt)
                sa_ *= BASE
        return None

    def gate_ok(t, R):
        """the price of our NEXT fill (incl. fee) is still beyond fair"""
        p = st["pos"]
        if p is None: return True
        fv = fair(t, R)
        if p.side == "ask":   # sells as s falls through [sa, sb]; next sale at s_c = min(s, sb)
            return 100 / min(s, p.sb) ** 2 * (1 + F) >= fv * (1 + M_LP) or s <= p.sa
        return 100 / max(s, p.sa) ** 2 * (1 - F) <= fv * (1 - M_LP) or s >= p.sb

    def schedule(t, act):
        seq[0] += 1; heapq.heappush(pend, (t + LAM, seq[0], act))

    def execute(act, t):
        nonlocal s
        kind = act[0]; st["cur_from"] = "self"
        if kind == "take":
            _, Pt, dr, qmax = act[:4]; plan = act[4] if len(act) > 4 else None; P = 100 / s ** 2; L = rows[i - 1][4]
            if not ((dr > 0 and P < Pt) or (dr < 0 and P > Pt)):
                if plan is not None: st["gas"] += G_SWAP; st["nmiss"] += 1   # limit already reached: tx reverts, gas still paid
                if TAKELOG: print(f"RTAKE t {t:.3f} dir {dr:+d} Pt {Pt:.6f} MISS pool {P:.6f}", flush=True)
                return
            s1t = (100 / Pt) ** 0.5
            inv = inv_hb()
            if dr > 0:   # buy HBAR: USDC in, s falls to s1t
                hb_out = L * (s - s1t) / 1e8; room = CAP - inv
                if qmax is not None: room = min(room, qmax)
                if room <= 1: return
                if hb_out > room: s1t = s - room * 1e8 / L
                usdc_in = L * (1 / s1t - 1 / s) / (1 - F)
                usdc_in = min(usdc_in, st["u"], plan if plan is not None else np.inf)
                if usdc_in <= 0: return
                s_new, hb_recv = swap_in(s, L, usdc_in, 0, st["pos"], on_fill)  # our own position may be in the path
                st["u"] -= usdc_in; st["h"] += hb_recv; s = s_new
                du, dh = -usdc_in / 1e6, hb_recv / 1e8
            else:        # sell HBAR: WHBAR in, s rises
                room = CAP + inv
                if qmax is not None: room = min(room, qmax)
                if room <= 1: return
                hb_in = L * (s1t - s) / (1 - F)
                hb_in = min(hb_in, room * 1e8, st["h"], plan if plan is not None else np.inf)
                if hb_in <= 0: return
                s_new, usdc_recv = swap_in(s, L, 0, hb_in, st["pos"], on_fill)
                st["h"] -= hb_in; st["u"] += usdc_recv; s = s_new
                du, dh = usdc_recv / 1e6, -hb_in / 1e8
            R = st["R"]; fv = fair(t, R)
            val = du + dh * fv
            st["edge"] += val; st["edge_take"] += val; st["gas"] += G_SWAP; st["ntake"] += 1
            st["self_t"], st["self_s"] = t, s
            st["take_usd"] += abs(du); st["fills"].append((t, dh)); st["hq"].append((t, -dh))
            if TAKELOG: print(f"RTAKE t {t:.3f} dir {dr:+d} Pt {Pt:.6f} FILL dU {du:+.4f} dH {dh:+.2f} px {abs(du/dh):.6f} fair {fv:.6f} R {R:.6f} inv {inv_hb():+.1f}", flush=True)
        elif kind == "take1":
            _, Pt, dr = act; r0, r1 = st["r0"], st["r1"]; P1 = r0 / r1 * 100
            if not ((dr > 0 and P1 < Pt) or (dr < 0 and P1 > Pt)): return
            x = v1_to_target(r0, r1, Pt, dr); inv = inv_hb(); fv = fair(t, st["R"])
            if dr > 0:   # USDC in, HBAR out
                room = (CAP - inv) * 1e8
                if room <= 1e8: return
                if v1_out(r0, r1, x) > room: x = room * r0 / ((r1 - room) * (1 - F1))
                x = min(x, st["u"]); o = v1_out(r0, r1, x)
                if x <= 0: return
                st["r0"] += x; st["r1"] -= o; st["u"] -= x; st["h"] += o; du, dh = -x / 1e6, o / 1e8
            else:        # HBAR in, USDC out
                room = (CAP + inv) * 1e8
                if room <= 1e8: return
                x = min(x, room, st["h"]); o = v1_out(r1, r0, x)
                if x <= 0: return
                st["r1"] += x; st["r0"] -= o; st["h"] -= x; st["u"] += o; du, dh = o / 1e6, -x / 1e8
            val = du + dh * fv
            st["edge"] += val; st["edge_take"] += val; st["edge_v1"] += val; st["gas"] += G_SWAP; st["ntake_v1"] += 1
            st["take_usd_v1"] += abs(du); st["fills"].append((t, dh)); st["hq"].append((t, -dh))
        elif kind == "reb":
            inv = inv_hb()
            if abs(inv) < 50: return
            R = st["R"]; q = -inv          # CEX trade: q HBAR bought (>0) or sold (<0) at Binance mid +- REB_BP, HBAR moved to/from Hedera
            usd = abs(q) * R; cost = usd * REB_BP
            st["h"] += q * 1e8; st["u"] -= (q * R + cost) * 1e6
            st["reb_n"] += 1; st["reb_usd"] += usd; st["reb_cost"] += cost
            st["cex_usd"] -= q * R; st["cex_min"] = min(st["cex_min"], st["cex_usd"]); st["cex_max"] = max(st["cex_max"], st["cex_usd"])
            if TAKELOG: print(f"RREB t {t:.0f} q {q:+.0f} R {R:.5f} cost ${cost:.3f}", flush=True)
        elif kind == "flat":
            inv = inv_hb(); L = rows[i - 1][4]
            if abs(inv) < 50: return
            fv = fair(t, st["R"])
            if inv > 0:
                hb_in = min(inv * 1e8, st["h"]); s_new, usdc_recv = swap_in(s, L, 0, hb_in, st["pos"], on_fill)
                st["h"] -= hb_in; st["u"] += usdc_recv; s = s_new; du, dh = usdc_recv / 1e6, -hb_in / 1e8
            else:
                need_hb = -inv * 1e8; s1t = s - need_hb / L
                usdc_in = min(L * (1 / s1t - 1 / s) / (1 - F), st["u"]); s_new, hb_recv = swap_in(s, L, usdc_in, 0, st["pos"], on_fill)
                st["u"] -= usdc_in; st["h"] += hb_recv; s = s_new; du, dh = -usdc_in / 1e6, hb_recv / 1e8
            val = du + dh * fv
            st["edge"] += val; st["edge_take"] += val; st["gas"] += G_SWAP; st["nflat"] += 1; st["flat_cost"] += val
            st["fills"].append((t, dh)); st["hq"].append((t, -dh))
        elif kind == "lp":
            _, want, why = act
            cur = st["pos"]
            if want is None:
                if cur is not None: pull(t, why); st["gas"] += G_ONE; st["nlp_act"] += 1
                return
            side, sa, amt = want
            if cur is not None: pull(t, why)
            # re-check feasibility at landing: ask range must be below s, bid above
            if side == "ask" and sa * BASE > s: return
            if side == "bid" and sa < s: return
            amt = min(amt, st["h"] if side == "ask" else st["u"])
            if amt <= 0: return
            place(side, sa, amt); st["gas"] += G_MOVE if cur is not None else G_ONE; st["nlp_act"] += 1
            st["last_move"] = t

    ri = 0; nr = len(rts); lp_pending = False
    while True:
        tn_swap = rows[i][0] if i < n else np.inf
        tn_ref = rts[ri] if ri < nr else np.inf
        tn_exec = pend[0][0] if pend else np.inf
        tn_v1 = v1["ev"][j1][0] if (v1 and j1 < len(v1["ev"])) else np.inf
        t = min(tn_swap, tn_ref, tn_exec, tn_v1)
        if t == np.inf: break
        st["t"] = t
        if t == tn_exec:
            _, _, act = heapq.heappop(pend)
            if act[0] == "lp": lp_pending = False
            execute(act, t); continue
        if t == tn_swap:
            s = real_swap(i, s); i += 1; st["hist_t"].append(t); st["hist_s"].append(s); continue
        if t == tn_v1:
            e = v1["ev"][j1]; j1 += 1
            if e[1] == "liq":
                st["r0"] += e[2] - st["q0"]; st["r1"] += e[3] - st["q1"]; st["q0"], st["q1"] = e[2], e[3]; continue
            _, _, a0i, a1i, q0a, q1a, to = e
            Pr = st["q0"] / st["q1"] * 100; st["q0"], st["q1"] = q0a, q1a
            d = 1 if a0i > 0 else -1; Rn = float(A.at(ref, np.array([t]))[0]); P1 = st["r0"] / st["r1"] * 100
            if to in v1["arb"] and np.isfinite(Rn) and d * (P1 / Rn - 1) * 1e4 > d * (Pr / Rn - 1) * 1e4 + 1.0:
                st["v1_skipped_arbs"] += 1; continue   # we already took this mispricing: the arber does not trade
            if a0i > 0: o = v1_out(st["r0"], st["r1"], a0i); st["r0"] += a0i; st["r1"] -= o
            else: o = v1_out(st["r1"], st["r0"], a1i); st["r1"] += a1i; st["r0"] -= o
            continue
        R = float(rmid[ri]); ri += 1; st["R"] = R
        if i == 0: continue
        fv = fair(t, R); P = 100 / s ** 2; L = rows[i - 1][4]
        s_true = s
        if OBS_POOL > 0:  # what a live bot sees: mirror state OBS_POOL s old, or our own last landed take if more recent
            k_ = np.searchsorted(st["hist_t"], t - OBS_POOL, side="right") - 1 if st["hist_t"] else -1
            t_seen, s_seen = (st["hist_t"][k_], st["hist_s"][k_]) if k_ >= 0 else (-1e18, rows[0][3])
            if st["self_t"] > t_seen and st["self_t"] <= t: s_seen = st["self_s"]
            P = 100 / s_seen ** 2; s = s_seen
        inv_now = inv_hb()
        if st["lastT"] is not None and abs(inv_now) >= CAP - 1: st["capT"] += t - st["lastT"]
        st["lastT"] = t
        if abs(inv_now) < 50: st["t_open"] = None
        elif st["t_open"] is None: st["t_open"] = t
        if MAXHOLD > 0 and st["t_open"] is not None and t - st["t_open"] >= MAXHOLD and not any(a[0] == "flat" for _, _, a in pend):
            schedule(t, ("flat",)); st["t_open"] = t
            continue
        # taker
        if T_GO > 0 and t < T_GO: s = s_true; continue
        if not math.isnan(REB_BP) and abs(inv_now) >= CAP - 1 and not any(a[0] == "reb" for _, _, a in pend):
            seq[0] += 1; heapq.heappush(pend, (t + REB_DELAY, seq[0], ("reb",)))
        if POL in ("A", "B") and not any(a[0] == "take" for _, _, a in pend):
            for dr in (1, -1):
                reduce_ = (dr > 0 and inv_now < -50) or (dr < 0 and inv_now > 50)
                if reduce_ and not math.isnan(M_EXIT) and not any(a[0] == "flat" for _, _, a in pend):
                    # exit rule: flatten the WHOLE inventory when its all-in price (fee + impact, single-range approx) is within M_EXIT of fair
                    H = abs(inv_now) * 1e8
                    if inv_now > 0: s2 = s + H * (1 - F) / L; val = L * (1 / s - 1 / s2) / 1e6 - abs(inv_now) * fv
                    else: s2 = s - H / L; val = abs(inv_now) * fv - L * (1 / s2 - 1 / s) / (1 - F) / 1e6
                    if val / (abs(inv_now) * fv) >= M_EXIT: schedule(t, ("flat",)); st["nexit"] += 1; break
                Pt = fv * (1 - M_TAKE) * (1 - F) if dr > 0 else fv * (1 + M_TAKE) / (1 - F)
                if not (P < Pt if dr > 0 else P > Pt): st["blk_on"][dr] = False; continue
                _, du, dh = B.swap_to(s, L, Pt)
                room = CAP - inv_now if dr > 0 else CAP + inv_now
                if room <= 1:  # opportunity blocked by the cap: count once per episode, value at first sight (before any rival)
                    if not st["blk_on"][dr]: st["blk_n"] += 1; st["blk_v"] += max(du + dh * fv - G_SWAP, 0.0)
                    st["blk_on"][dr] = True; continue
                st["blk_on"][dr] = False
                if du + dh * fv - G_SWAP > MINPI:
                    if TAKELOG: print(f"RDEC t {t:.3f} dir {dr:+d} pool {P:.6f} fair {fv:.6f} R {R:.6f} prem {math.log(fv/R)*1e4:+.2f} dev {(P/fv-1)*1e4:+.1f} Pt {Pt:.6f}", flush=True)
                    schedule(t, ("take", Pt, dr, None, (-du * 1e6 if dr > 0 else -dh * 1e8)) if OBS_POOL > 0 else ("take", Pt, dr, None))
        s = s_true; P = 100 / s ** 2  # back to the true state for everything else
        if v1 and POL == "A" and not any(a[0] == "take1" for _, _, a in pend):
            r0, r1 = st["r0"], st["r1"]; P1 = r0 / r1 * 100; inv1 = inv_hb()
            for dr in (1, -1):
                Pt = fv * (1 - M_TAKE) * (1 - F1) if dr > 0 else fv * (1 + M_TAKE) / (1 - F1)
                if not (P1 < Pt if dr > 0 else P1 > Pt): continue
                if (CAP - inv1 if dr > 0 else CAP + inv1) <= 1: continue
                x = v1_to_target(r0, r1, Pt, dr)
                val = (v1_out(r0, r1, x) / 1e8 * fv - x / 1e6) if dr > 0 else (v1_out(r1, r0, x) / 1e6 - x / 1e8 * fv)
                if val - G_SWAP > MINPI: schedule(t, ("take1", Pt, dr))
        # LP
        if POL in ("B", "C") and not lp_pending:
            want = desired(t, R); cur = st["pos"]
            curkey = None if cur is None else (cur.side, round(math.log(cur.sa), 9))
            wkey = None if want is None else (want[0], round(math.log(want[1]), 9))
            if cur is not None and cur.ep is not None:  # how close the pool got to the range's near edge
                near = 100 / cur.sb ** 2 if cur.side == "ask" else 100 / cur.sa ** 2; P = 100 / s ** 2
                cur.ep["min_gap_bp"] = min(cur.ep["min_gap_bp"], (near / P - 1) * 1e4 * (1 if cur.side == "ask" else -1))
            if GATE == "fair" and not gate_ok(t, R):
                schedule(t, ("lp", want if (want is not None and wkey != curkey) else None, "gate")); lp_pending = True
            elif GATE == "none" and cur is not None and want is not None and want[0] == cur.side:
                pass  # keep the exit order until the inventory flips side or closes
            elif wkey != curkey and (cur is None or t - st["last_move"] >= MIN_MOVE_S):
                schedule(t, ("lp", want, "rekey" if want is not None else "inv_closed")); lp_pending = True
    pull(t_end, "end")
    E = st["eps"]
    if E:
        from collections import Counter
        why = Counter(e["reason"] for e in E)
        ff = np.array([e["filled_frac"] for e in E]); life = np.array([e["life"] for e in E])
        dp = np.array([e["dist_pool_bp"] for e in E]); df = np.array([e["dist_fair_bp"] for e in E]); mg = np.array([e["min_gap_bp"] for e in E])
        # blocked fills: gate pulls after which the pool reached the range's near edge within 60 s
        P_at = lambda tq: 100 / rows[max(np.searchsorted(np.array([r[0] for r in rows]), tq, side="right") - 1, 0)][3] ** 2
        print(f"[{day}]   LP episodes {len(E)}: ended by {dict(why)}; life p50 {np.median(life):.0f}s; placed range near edge vs pool p50 {np.median(dp):+.1f} bp "
              f"(p10 {np.percentile(dp,10):+.1f}, p90 {np.percentile(dp,90):+.1f}); fill price incl fee vs fair p50 {np.median(df):+.1f} bp; closest pool approach p50 {np.median(mg):+.1f} bp; "
              f"episodes with any fill {np.mean(ff > 1e-6)*100:.0f}%, fully filled {np.mean(ff > 0.99)*100:.0f}%", flush=True)
    if st["att"]:  # who filled our LP: price edge vs fair at fill (ex fee), fee, and value vs fair 60 s / 600 s later
        from collections import defaultdict
        g = defaultdict(lambda: np.zeros(6))
        for c, tf, du, dh, fee, fv in st["att"]:
            f60 = fair(tf + 60, float(A.at(ref, np.array([tf + 60]))[0])); f600 = fair(tf + 600, float(A.at(ref, np.array([tf + 600]))[0]))
            g[c] += [abs(du), du + dh * fv, fee, du + dh * f60 if np.isfinite(f60) else du + dh * fv, du + dh * f600 if np.isfinite(f600) else du + dh * fv, 1]
        for c, v in g.items():
            print(f"[{day}]   LP fills by {c:6}: ${v[0]:8,.0f} in {int(v[5])} fill segments | price vs fair at fill ${v[1]:+7.2f} ({1e4*v[1]/max(v[0],1):+.1f} bp) + fee ${v[2]:6.2f} | "
                  f"price vs fair +60 s ${v[3]:+7.2f} ({1e4*v[3]/max(v[0],1):+.1f} bp), +600 s ${v[4]:+7.2f}", flush=True)
    if os.environ.get("EXAMPLES") and st["ex"]:  # biggest arber-filled swaps: aggregate our fill per real swap
        from collections import defaultdict
        agg = defaultdict(lambda: [0, 0, 0, 0, None])
        for c, fk, tf, du, dh, fee, fv, R, sa, sb, t0 in st["ex"]:
            if c != "arber": continue
            a = agg[fk]; a[0] += du; a[1] += dh; a[2] += fee; a[3] = fv; a[4] = (tf, R, sa, sb, t0)
        for fk, (du, dh, fee, fv, (tf, R, sa, sb, t0)) in sorted(agg.items(), key=lambda z: -abs(z[1][0]))[:4]:
            R0 = float(A.at(ref, np.array([t0]))[0]) if t0 else float("nan"); fv0 = fair(t0, R0) if t0 else float("nan")
            px = abs(du / dh) if dh else float("nan")
            print(f"[{day}]   EXAMPLE swap #{fk[1]} by {fk[0]} at {tf:.3f}: our range {100/sb**2:.5f}-{100/sa**2:.5f} placed {tf-t0:.0f} s earlier when fair was {fv0:.5f} | "
                  f"we {'sold' if dh<0 else 'bought'} {abs(dh):,.0f} HBAR at avg {px:.5f} (+fee ${fee:.2f}); fair at fill {fv:.5f} (Binance {R:.5f}) -> price vs fair {1e4*(du+dh*fv)/abs(du):+.1f} bp; "
                  f"fair moved {1e4*(fv/fv0-1):+.1f} bp since placement", flush=True)
    t_val = min(t_end, float(ref["ts"][-1]))  # value at the last observed Binance price (next day's file may not exist yet)
    Re = fair(t_val, float(A.at(ref, np.array([t_val]))[0]))
    val_end = st["u"] / 1e6 + st["h"] / 1e8 * Re; val_hold = USDC0 + HB0 * Re
    total = val_end - val_hold - st["gas"]
    # FIFO hold
    q = deque(); held = []
    for tf, dh in st["fills"]:
        x = dh
        while abs(x) > 1e-9 and q and np.sign(q[0][1]) != np.sign(x):
            t0, h0 = q[0]; m = min(abs(h0), abs(x))
            held.append((tf - t0, m)); x = x + m if x < 0 else x - m; h0 = h0 - m if h0 > 0 else h0 + m
            if abs(h0) < 1e-9: q.popleft()
            else: q[0] = (t0, h0)
        if abs(x) > 1e-9: q.append((tf, x))
    if held:
        hs = np.array(held); o = np.argsort(hs[:, 0]); c = np.cumsum(hs[o, 1]) / hs[:, 1].sum()
        hold = (float(hs[o, 0][np.searchsorted(c, 0.5)]), float(hs[hs[:, 0] <= 60, 1].sum() / hs[:, 1].sum()), float(hs[hs[:, 0] <= 600, 1].sum() / hs[:, 1].sum()))
    else:
        hold = (np.nan, np.nan, np.nan)
    H = hedge_pnl(day, st["hq"], t_val, fair, ref) if HEDGE else None
    if HEDGE:
        H["bn"] = hedge_pnl(day, st["hq"], t_val, fair, ref, venue="binance", fee_bp=0.0)            # CHECK: same hedges on Binance, no fee
        H["bn0"] = hedge_pnl(day, st["hq"], t_val, fair, ref, venue="binance", fee_bp=0.0, lat=0.0)  # ... and with zero delay
    return {"hedge": H, "total": total, "edge": st["edge"], "edge_take": st["edge_take"], "edge_lp": st["edge_lp"], "fees": st["fees"], "gas": st["gas"],
            "inv": total - st["edge"] + st["gas"], "ntake": st["ntake"], "take_usd": st["take_usd"], "nlp": st["nlp_act"], "lp_usd": st["lpfill_usd"],
            "hold": hold, "end_inv": st["h"] / 1e8 - HB0, "nflat": st["nflat"], "flat_cost": st["flat_cost"],
            "blk_n": st["blk_n"], "blk_v": st["blk_v"], "capfrac": st["capT"] / max(t_end - rows[0][0], 1), "nexit": st["nexit"],
            "edge_v1": st["edge_v1"], "reb_n": st["reb_n"], "reb_usd": st["reb_usd"], "reb_cost": st["reb_cost"], "cex_min": st["cex_min"], "cex_max": st["cex_max"], "nmiss": st["nmiss"], "ntake_v1": st["ntake_v1"], "take_usd_v1": st["take_usd_v1"], "v1skip": st["v1_skipped_arbs"]}


HLBOOK = {}


def hedge_pnl(day, hq, t_end, fair, ref, venue="book", fee_bp=None, lat=None):
    """Hedge each pool fill dh with q = -dh HBAR on the HL perp at t + lat (default HLAT).
    venue "book": HL L2 snapshot (~12 s apart) at or before th; its levels are shifted by Binance's move since the snapshot
      (measured: next-snapshot error sd 3-4 bp vs 4-6 unshifted); fill = size-weighted walk of the shifted book; fee HFEE.
    venue "binance": Binance mid proxy at th, no spread, fee_bp (CHECK of the accounting).
    Funding hourly on the open position (HL history from 11-26; earlier hours 0). End mark at the (shifted) HL mid."""
    hfee = HFEE if fee_bp is None else fee_bp / 1e4; lat = HLAT if lat is None else lat
    Rat = lambda t: float(A.at(ref, np.array([t]))[0])
    if venue == "book":
        bk = HLBOOK[day]; bts = bk["ts"]
        def snap(t):
            k = np.searchsorted(bts, t, side="right") - 1
            return max(k, 0)
        def midat(t):
            k = snap(t); m = (float(bk["bpx"][k, 0]) + float(bk["apx"][k, 0])) / 2
            return m * Rat(t) / Rat(bts[k]), k
        def fill(t, q):
            m, k = midat(t); m0 = (float(bk["bpx"][k, 0]) + float(bk["apx"][k, 0])) / 2; sc = m / m0
            P, Z = (bk["apx"][k], bk["asz"][k]) if q > 0 else (bk["bpx"][k], bk["bsz"][k])
            need = abs(q); cost = 0.0
            for p_, z_ in zip(P, Z):
                if not np.isfinite(p_) or need <= 0: break
                x = min(need, float(z_)); cost += x * float(p_); need -= x
            if need > 0: cost += need * float(P[np.isfinite(P)][-1]) * (1.002 if q > 0 else 0.998)   # beyond 10 levels: last level +-20 bp
            return cost / abs(q) * sc, t - bts[k]
    else:
        midat = lambda t: (Rat(t), 0)
        fill = lambda t, q: (Rat(t), 0.0)
    cash = 0.0; fee = 0.0; Q = 0.0; basis = []; ages = []; slip = []
    ev = sorted((t + lat, q) for t, q in hq)
    fund = 0.0; fi = [x for x in HLFUND if x[0] <= t_end and (not ev or x[0] >= ev[0][0])]; k = 0
    for th, q in ev:
        while k < len(fi) and fi[k][0] <= th:
            fund -= Q * midat(fi[k][0])[0] * fi[k][1]; k += 1
        p, age = fill(th, q); m = midat(th)[0]
        cash -= q * p; fee += abs(q) * p * hfee; Q += q; ages.append(age); slip.append((p / m - 1) * 1e4 * np.sign(q))
        R = Rat(th)
        if np.isfinite(R): basis.append((m / R - 1) * 1e4)
    while k < len(fi):
        fund -= Q * midat(fi[k][0])[0] * fi[k][1]; k += 1
    mE = midat(t_end)[0]; price = cash + Q * mE
    return {"price": price, "fee": fee, "fund": fund, "net": price - fee + fund, "n": len(ev), "endQ": Q,
            "usd": sum(abs(q) for _, q in ev) * mE, "basis": (np.mean(basis), np.std(basis)) if basis else (np.nan, np.nan),
            "age_p50": float(np.median(ages)) if ages else np.nan, "age_p90": float(np.percentile(ages, 90)) if ages else np.nan,
            "slip": float(np.mean(slip)) if slip else np.nan}


def main():
    days = sys.argv[1:]
    arbers = set(json.load(open(os.environ["ARBERS"]))) if os.environ.get("ARBERS") else B.classify(days)[0]
    cum = {}; nd = 0
    for day in days:
        blob, rows, (refname, rv) = B.load_day(day)
        if EXCL: n0 = len(rows); rows = [r for r in rows if r[5] not in EXCL]; print(f"[{day}] dropped {n0-len(rows)} real swaps by {sorted(EXCL)}", flush=True)
        t0, t1 = blob["t_start"], blob["t_end"]
        k = (rv["ts"] >= t0) & (rv["ts"] < t1); rts, rmid = rv["ts"][k], rv["mid"][k]
        ch = np.concatenate([[True], np.diff(rmid) != 0]); rts, rmid = rts[ch], rmid[ch]
        prem = premium_fn(rows, rv, arbers)
        pg = np.array([prem(t) for t in np.arange(t0, t1, 600)]) * 1e4
        if USE_V1: V1EV[day] = load_v1(day, rv)
        if HEDGE:
            z = np.load(f"{A.DATA}/cex/hl_book/{day}.npz"); HLBOOK[day] = {k: z[k] for k in z.files}
            if not HLFUND and os.path.exists(f"{A.DATA}/cex/hl_funding.json"):
                HLFUND.extend(sorted((x["time"] / 1e3, float(x["fundingRate"])) for x in json.load(open(f"{A.DATA}/cex/hl_funding.json"))))
        r = run(day, rows, rts, rmid, rv, arbers, prem, t1)
        nd += 1
        for kk in ("total", "edge_take", "edge_lp", "fees", "gas", "inv", "blk_v", "capfrac", "edge_v1"): cum[kk] = cum.get(kk, 0) + r[kk]
        print(f"[{day}] POLICY {POL} lam {LAM}s cap {CAP:,.0f} tau {TAU:.0f}s premium p10/p50/p90 {np.percentile(pg,10):+.1f}/{np.median(pg):+.1f}/{np.percentile(pg,90):+.1f} bp | "
              f"TOTAL ${r['total']:+.2f} = taker edge ${r['edge_take']:+.2f} + LP edge ${r['edge_lp']:+.2f} (of which fees ${r['fees']:.2f}) - gas ${r['gas']:.2f} + inventory ${r['inv']:+.2f} | "
              f"flattens {r['nflat']} (vs fair ${r['flat_cost']:+.2f}), takes {r['ntake']} (${r['take_usd']:,.0f}), LP actions {r['nlp']}, LP fills ${r['lp_usd']:,.0f} | hold p50 {r['hold'][0]:.0f}s, closed <=60s {100*r['hold'][1]:.0f}% <=10min {100*r['hold'][2]:.0f}% | end inv {r['end_inv']:+,.0f} HBAR | at cap {100*r['capfrac']:.0f}% of day, cap-blocked arbs {r['blk_n']} worth ${r['blk_v']:.2f} (first-sight, upper bound) | exit-margin takes {r['nexit']} | missed takes (limit reached, gas paid) {r['nmiss']}" + (f" | V1: takes {r['ntake_v1']} (${r['take_usd_v1']:,.0f}) edge ${r['edge_v1']:+.2f}, real V1 arbs pre-empted {r['v1skip']}" if USE_V1 else ""), flush=True)
        if not math.isnan(REB_BP):
            cum["reb_cost"] = cum.get("reb_cost", 0) + r["reb_cost"]; cum["reb_usd"] = cum.get("reb_usd", 0) + r["reb_usd"]
            print(f"[{day}] REBAL via CEX at {REB_BP*1e4:.0f} bp after {REB_DELAY:.0f}s: {r['reb_n']} rebalances ${r['reb_usd']:,.0f} cost ${r['reb_cost']:.2f} (inside TOTAL) | CEX USD balance swing ${r['cex_min']:+,.0f}..${r['cex_max']:+,.0f} | TOTAL ${r['total']:+.2f} takes {r['ntake']} (${r['take_usd']:,.0f}) inv ${r['inv']:+.2f}", flush=True)
            print(f"[CUM {nd} days, per day] REBAL total ${cum['total']/nd:+.2f} | rebalance ${cum['reb_usd']/nd:,.0f}/day costing ${cum['reb_cost']/nd:.2f}", flush=True)
        if r["hedge"]:
            h = r["hedge"]; cum["hedged"] = cum.get("hedged", 0) + r["total"] + h["net"]; cum["hfee"] = cum.get("hfee", 0) + h["fee"]; cum["hprice"] = cum.get("hprice", 0) + h["price"]; cum["hfund"] = cum.get("hfund", 0) + h["fund"]
            print(f"[{day}] HEDGE (HL perp, +{HLAT}s, fee {HFEE*1e4:.1f}bp): {h['n']} hedges ${h['usd']:,.0f} | hedge price P&L ${h['price']:+.2f} fee -${h['fee']:.2f} funding ${h['fund']:+.2f} -> HEDGED TOTAL ${r['total']+h['net']:+.2f} (unhedged ${r['total']:+.2f}, of which inventory ${r['inv']:+.2f}) | HL mid vs Binance mid at hedges {h['basis'][0]:+.1f} bp (sd {h['basis'][1]:.1f}) | book snapshot age p50/p90 {h['age_p50']:.1f}/{h['age_p90']:.1f}s, fill vs mid {h['slip']:+.2f} bp | end perp pos {h['endQ']:+,.0f} || CHECK same hedges on Binance, 0 fee: price P&L ${h['bn']['price']:+.2f} -> total ${r['total']+h['bn']['price']:+.2f}, at 0 s delay ${r['total']+h['bn0']['price']:+.2f} (ideal ~ unhedged - inventory = ${r['total']-r['inv']:+.2f})", flush=True)
            print(f"[CUM {nd} days, per day] HEDGED ${cum['hedged']/nd:+.2f} vs unhedged ${cum['total']/nd:+.2f} | hedge price ${cum['hprice']/nd:+.2f} fee -${cum['hfee']/nd:.2f} funding ${cum['hfund']/nd:+.2f}", flush=True)
        print(f"[CUM {nd} days, per day] POLICY {POL}: total ${cum['total']/nd:+.2f} = taker ${cum['edge_take']/nd:+.2f} + LP ${cum['edge_lp']/nd:+.2f} (fees ${cum['fees']/nd:.2f}) - gas ${cum['gas']/nd:.2f} + inventory ${cum['inv']/nd:+.2f} | at cap {100*cum['capfrac']/nd:.0f}%, cap-blocked ${cum['blk_v']/nd:.2f}/day | V1 edge ${cum['edge_v1']/nd:+.2f}/day", flush=True)


if __name__ == "__main__":
    main()
