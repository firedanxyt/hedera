import { mkdtempSync, appendFileSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { describe, expect, it } from "vitest";
import { encode } from "../src/hcs.js";
import { packFills, paymentUsd } from "../src/ledger.js";
import { Tail } from "../src/tail.js";
import { Watch } from "../src/watch.js";
import { sent, slice } from "./helpers.js";

describe("ledger messages", () => {
  it("packs real fills into single-chunk HCS messages", () => {
    const w = new Watch(0);
    for (const e of slice()) w.add(e);
    const fills = w.takeFills();
    const msgs = packFills(fills, "0.0.10976181", {});
    expect(msgs.length).toBeGreaterThanOrEqual(1);
    for (const m of msgs) expect(Buffer.byteLength(encode({ v: 1, kind: "fill", t: new Date().toISOString(), ...m }))).toBeLessThanOrEqual(1024);
    const rows = msgs.flatMap((m) => m.rows as unknown[][]);
    expect(rows).toHaveLength(14);
    expect(String(rows[0][0])).not.toContain("0.0.10976181@");
  });

  it("keeps any message under 1024 bytes", () => {
    const big = encode({ v: 1, kind: "review", t: "x", reason: "a".repeat(3000), failures: Array(50).fill("CONTRACT_REVERT_EXECUTED something long") });
    expect(Buffer.byteLength(big)).toBeLessThanOrEqual(1024);
  });

  it("a busy review keeps its numbers and trims the words", () => {
    const w = new Watch(0);
    for (const e of slice()) w.add(e);
    const stats = { ...w.snapshot(Date.now() / 1000), failures: Array(5).fill("CONTRACT_REVERT_EXECUTED (SOMETHING_LONG_HERE) tx 0.0.10976181@1796513831.749688742") };
    const cost = Array(3).fill({ seller: "rhizo.example.com", tx: "0.0.10976181@1796513831.749688742", usd: 0.00312, hbar: 0.06, usdc: 0 });
    const text = encode({ v: 1, kind: "review", t: new Date().toISOString(), stats, problems: ["failureStop"], action: "reapprove_restart", by: "llm", reason: "r".repeat(300), note: "n".repeat(200), ok: true, tx: "0.0.10976181@1796513831.749688742", cost, llm_calls_today: 12, llm_usd_today: 0.036 });
    expect(Buffer.byteLength(text)).toBeLessThanOrEqual(1024);
    const m = JSON.parse(text);
    expect(m.stats.fills).toBe(14);
    expect(m.action).toBe("reapprove_restart");
    expect(m.cost).toHaveLength(1);
  });

  it("prices a payment from what left the account", () => {
    expect(paymentUsd({ tinybar: 0, tokens: { "0.0.456858": 3000 } }, "0.0.456858", null)).toBeCloseTo(0.003);
    expect(paymentUsd({ tinybar: 5_000_000, tokens: {} }, "0.0.456858", 0.05)).toBeCloseTo(0.0025);
    expect(paymentUsd({ tinybar: 5_000_000, tokens: {} }, "0.0.456858", null)).toBeNull();
  });
});

describe("following harb's log file", () => {
  it("reads appended lines, waits for partial ones, and restarts after truncation", () => {
    const p = join(mkdtempSync(join(tmpdir(), "hs-")), "harb.jsonl");
    writeFileSync(p, JSON.stringify(sent(1)) + "\n");
    const t = new Tail(p); // starts at the end: old runs are skipped
    expect(t.read()).toHaveLength(0);
    const line = JSON.stringify(sent(2));
    appendFileSync(p, line.slice(0, 20));
    expect(t.read()).toHaveLength(0);
    appendFileSync(p, line.slice(20) + "\nnot json\n");
    expect(t.read()).toHaveLength(1);
    writeFileSync(p, JSON.stringify(sent(3)) + "\n");
    expect(t.read().map((e) => e.t_ns)).toEqual([3e9]);
  });
});
