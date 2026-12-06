import { describe, expect, it } from "vitest";
import { tsec } from "../src/events.js";
import { Watch } from "../src/watch.js";
import { hb, sent, slice } from "./helpers.js";

describe("reading harb's real log (Dec 5, 22:59 to 23:40 UTC)", () => {
  const ev = slice();
  const w = new Watch(tsec(ev[0]));
  for (const e of ev) w.add(e);
  const end = tsec(ev[ev.length - 1]);

  it("counts fills, misses, gas and edge the way harb logged them", () => {
    expect(w.win.fills).toBe(14);
    expect(w.win.revertsSpl).toBe(1);
    expect(w.win.revertsOther).toBe(0);
    expect(w.win.edgeUsd).toBeCloseTo(4.643, 2);
    expect(w.win.gasHbar).toBeCloseTo(3.354, 2);
    expect(w.takeFills()).toHaveLength(14);
    expect(w.takeFailures()).toHaveLength(0);
  });

  it("sees nothing wrong (price-limit misses and cap blocks are normal)", () => {
    const f = w.flags(end);
    expect(f).toMatchObject({ harbSilent: false, binanceStuck: false, poolStuck: false, reconMismatch: false, failureStop: false, intentionalStop: null, nonPriceLimitFailures: 0 });
  });

  it("summarizes the period", () => {
    const s = w.snapshot(end);
    expect(s.pnlChangeUsd).toBeCloseTo(26.23, 1);
    expect(s.fills).toBe(14);
    expect(s.inventoryHbar).toBeGreaterThan(9000);
    expect(s.blockedByCap).toBeGreaterThan(0);
  });
});

describe("red flags", () => {
  it("harb stopping after an unexpected failure", () => {
    const w = new Watch(1000);
    w.add(hb(1060));
    w.add(sent(1070, { status: "CONTRACT_REVERT_EXECUTED", revert: "AMOUNT_EXCEEDS_ALLOWANCE", d_usdc_raw: 0, d_whbar_raw: 0, fee_hbar: 0.057 }));
    w.add(hb(1120, { stopped: "unexpected failure: CONTRACT_REVERT_EXECUTED AMOUNT_EXCEEDS_ALLOWANCE" }));
    const f = w.flags(1125);
    expect(f.failureStop).toBe(true);
    expect(f.intentionalStop).toBeNull();
    expect(f.nonPriceLimitFailures).toBe(1);
    expect(w.takeFailures()[0]).toMatch(/AMOUNT_EXCEEDS_ALLOWANCE/);
  });

  it("intentional stops are recognized (never restarted)", () => {
    for (const s of ["stop: loss 20.1 > 20", "fee cap 5.01", "kill file /home/x/harb.stop"]) {
      const w = new Watch(1000);
      w.add(hb(1060, { stopped: s }));
      expect(w.flags(1061).intentionalStop).toBe(s);
    }
  });

  it("silence, a frozen Binance price, a stale pool and books off from the chain", () => {
    const w = new Watch(1000);
    for (let i = 0; i < 10; i++) w.add(hb(1000 + i * 60, { R: 0.05, pool_age_s: 950 }));
    for (let i = 0; i < 3; i++) w.add({ kind: "recon", t_ns: (1600 + i) * 1e9, bot_minus_chain_usdc: 5, bot_minus_chain_whbar: 0 });
    const f = w.flags(1540 + 200);
    expect(f.binanceStuck).toBe(true);
    expect(f.poolStuck).toBe(true);
    expect(f.reconMismatch).toBe(true);
    expect(f.harbSilent).toBe(true);
    expect(w.flags(1545).harbSilent).toBe(false);
  });

  it("one recon blip doesn't count", () => {
    const w = new Watch(1000);
    w.add({ kind: "recon", t_ns: 1001e9, bot_minus_chain_usdc: 5, bot_minus_chain_whbar: 0 });
    w.add({ kind: "recon", t_ns: 1002e9, bot_minus_chain_usdc: 0, bot_minus_chain_whbar: 0 });
    w.add({ kind: "recon", t_ns: 1003e9, bot_minus_chain_usdc: 5, bot_minus_chain_whbar: 0 });
    expect(w.flags(1004).reconMismatch).toBe(false);
  });
});
