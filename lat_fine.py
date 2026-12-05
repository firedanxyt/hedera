"""1 ms excess histogram of build - CEX tick (same direction), fixed-backdate arbers. Reuses lat_exact's loaded state."""
import sys; sys.argv = ["x", "2026-12-02"]
import io, contextlib
with contextlib.redirect_stdout(io.StringIO()):
    exec(open("lat_exact.py").read().split("arbers, cnt = B.classify")[0])
import numpy as np
for a, Bk, win in (("0.0.10911832", 5000, (0, 40)), ("0.0.1686527", 3000, (0, 40)), ("0.0.10964753", 2000, (60, 120))):
    m = acct == a; an = vs[m] / 1e6 + Bk
    for v in ["binance_perp", "binance_spot", "okx_perp"]:
        tm, up, dn = cex[v]
        def h(anc):
            out = np.zeros(win[1] - win[0])
            for x0, dd in zip(anc, d[m]):
                mm = up if dd > 0 else dn
                i0, i1 = np.searchsorted(tm, x0 - win[1]), np.searchsorted(tm, x0 - win[0])
                x = x0 - tm[i0:i1][mm[i0:i1]]
                out += np.histogram(x, np.arange(win[0], win[1] + 1))[0]
            return out
        ex = (h(an) - h(an - 7300)) / m.sum()
        print(f"{a} B={Bk/1000:.0f}s {v:12} excess per 1 ms bin {win[0]}..{win[1]} ms:", " ".join(f"{x:+.2f}" for x in ex), flush=True)
        # swap-level: fraction of swaps with a same-direction tick in the window, real vs placebo
        def frac(anc, lo, hi):
            k = 0
            for x0, dd in zip(anc, d[m]):
                mm = up if dd > 0 else dn
                i0, i1 = np.searchsorted(tm, x0 - hi), np.searchsorted(tm, x0 - lo)
                k += mm[i0:i1].any()
            return k / m.sum()
        lo, hi = (2, 20) if win[0] == 0 else (75, 105)
        print(f"   swaps with a same-direction {v} tick {lo}-{hi} ms before build: {100*frac(an,lo,hi):.0f}% vs placebo {100*frac(an-7300,lo,hi):.0f}%", flush=True)
