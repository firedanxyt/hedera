import { mkdtempSync, existsSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { describe, expect, it } from "vitest";
import type { HarbProcess } from "../src/actions.js";
import { loadConfig } from "../src/config.js";
import type { HarbEvent } from "../src/events.js";
import type { Mirror } from "../src/mirror.js";
import { Supervisor } from "../src/supervisor.js";
import { hb, MemLog, sent, slice } from "./helpers.js";

const dir = mkdtempSync(join(tmpdir(), "hs-sup-"));
const cfg = (over: Record<string, string> = {}) =>
  loadConfig({ KILL_FILE: join(dir, `stop-${Math.random()}`), REVIEW_EVERY_MIN: "60", HARB_KEY_FILE: "/nonexistent", ...over } as NodeJS.ProcessEnv);

function mirror(allow: { usdc: number; whbar: number }) {
  return {
    tokenAllowances: async () => ({ "0.0.456858": allow.usdc * 1e6, "0.0.1456986": allow.whbar * 1e8 }),
    hbarUsd: async () => 0.05,
    movements: async () => ({ hbar: [], tokens: [{ token_id: "0.0.456858", account: "0.0.10976181", amount: -3000 }] }),
  } as unknown as Mirror;
}

function fakeHarb() {
  const h = { running: true, restarts: 0, onExit: (_: number | null) => {}, restartsLastHour: () => h.restarts, restart: async () => void h.restarts++ };
  return h;
}

/** A model that answers with whatever `reply` returns and remembers what it was asked. */
function model(reply: (asked: { trigger: string; allowed: string[] }) => object) {
  const asked: { trigger: string; allowed: string[] }[] = [];
  const fetchFn = async (_url: string, init?: RequestInit) => {
    const body = JSON.parse(String(init?.body));
    const facts = JSON.parse(body.messages[1].content);
    asked.push(facts);
    return new Response(JSON.stringify({ choices: [{ message: { content: JSON.stringify(reply(facts)) } }] }), { status: 200 });
  };
  return { llm: { baseUrl: "http://model", model: "m", fetchFn }, asked };
}

function feeder() {
  const q: HarbEvent[] = [];
  return { q, read: () => q.splice(0, q.length) };
}

describe("the supervisor", () => {
  it("allowance runs out, harb stops itself: the model reapproves and restarts, and it all goes on the log", async () => {
    let now = 1000;
    const f = feeder();
    const log = new MemLog();
    const harb = fakeHarb();
    let approvals = 0;
    const { llm, asked } = model((a) => ({ action: a.allowed.includes("reapprove_restart") ? "reapprove_restart" : "continue", reason: "allowance ran out", log: "re-granted allowance" }));
    const sup = new Supervisor({ cfg: cfg(), read: f.read, log, mirror: mirror({ usdc: 2, whbar: 0 }), llm, approve: async () => (approvals++, "0.0.10976181@1.2"), harb: harb as unknown as HarbProcess, now: () => now });

    f.q.push(hb(1000), sent(1010), sent(1020, { status: "CONTRACT_REVERT_EXECUTED", revert: "AMOUNT_EXCEEDS_ALLOWANCE", d_usdc_raw: 0, d_whbar_raw: 0 }));
    await sup.tick();
    now = 1060;
    f.q.push(hb(1060, { stopped: "unexpected failure: CONTRACT_REVERT_EXECUTED AMOUNT_EXCEEDS_ALLOWANCE" }));
    await sup.tick(); // still collecting the burst
    expect(asked).toHaveLength(0);
    now = 1075;
    await sup.tick();

    expect(asked).toHaveLength(1);
    expect(asked[0].allowed).toContain("reapprove_restart");
    expect(asked[0].trigger).toMatch(/AMOUNT_EXCEEDS_ALLOWANCE/);
    expect(approvals).toBe(1);
    expect(harb.restarts).toBe(1);
    // One public message: what broke, what was allowed, what the model chose, what was done.
    const alerts = log.msgs.filter((m) => m.kind === "alert");
    expect(alerts).toHaveLength(1);
    expect(alerts[0]).toMatchObject({ action: "reapprove_restart", by: "llm", ok: true, tx: "0.0.10976181@1.2" });
    expect(alerts[0].triggers).toEqual(expect.arrayContaining([expect.stringMatching(/AMOUNT_EXCEEDS_ALLOWANCE/), "failureStop"]));
  });

  it("a model that wants to do something it isn't allowed to gets 'continue'", async () => {
    let now = 1000;
    const f = feeder();
    const log = new MemLog();
    const harb = fakeHarb();
    const { llm } = model(() => ({ action: "restart", reason: "why not" }));
    const sup = new Supervisor({ cfg: cfg({ REVIEW_EVERY_MIN: "1" }), read: f.read, log, mirror: mirror({ usdc: 1e6, whbar: 1e7 }), llm, harb: harb as unknown as HarbProcess, now: () => now });
    f.q.push(hb(1000));
    await sup.tick();
    now = 1061;
    f.q.push(hb(1060));
    await sup.tick();
    const review = log.msgs.find((m) => m.kind === "review")!;
    expect(review).toMatchObject({ action: "continue", by: "rule" });
    expect(harb.restarts).toBe(0);
  });

  it("the hourly review on the real log: one model call, a review line with the period's numbers", async () => {
    const ev = slice();
    const t0 = ev[0].t_ns / 1e9;
    let now = t0;
    const f = feeder();
    const log = new MemLog();
    const { llm, asked } = model(() => ({ action: "continue", reason: "normal: pinned at cap, one price-limit miss", log: "14 fills, +$4.64 edge" }));
    const sup = new Supervisor({ cfg: cfg({ REVIEW_EVERY_MIN: "40" }), read: f.read, log, mirror: mirror({ usdc: 1e6, whbar: 1e7 }), llm, now: () => now });
    f.q.push(...ev);
    await sup.tick();
    expect(asked).toHaveLength(0); // nothing broke, not time yet
    now = t0 + 41 * 60;
    await sup.tick();
    expect(asked).toHaveLength(1);
    const r = log.msgs.find((m) => m.kind === "review")!;
    expect(r).toMatchObject({ action: "continue", by: "llm", note: "14 fills, +$4.64 edge" });
    expect((r.stats as { fills: number }).fills).toBe(14);
    expect(log.msgs.filter((m) => m.kind === "fill").flatMap((m) => m.rows as unknown[])).toHaveLength(14);
  });

  it("doesn't call the model when there's nothing to decide", async () => {
    let now = 1000;
    const f = feeder();
    const log = new MemLog();
    const { llm, asked } = model(() => ({ action: "continue" }));
    // Watching only, allowance fine: a failure gets logged, but there's no choice to make.
    const sup = new Supervisor({ cfg: cfg(), read: f.read, log, mirror: mirror({ usdc: 1e6, whbar: 1e7 }), llm, now: () => now });
    f.q.push(hb(1000), sent(1010, { status: "INSUFFICIENT_PAYER_BALANCE", d_usdc_raw: 0, d_whbar_raw: 0 }));
    await sup.tick();
    now = 1080;
    await sup.tick();
    expect(asked).toHaveLength(0);
    expect(log.msgs.find((m) => m.kind === "alert")).toMatchObject({ action: "continue", by: "rule" });
  });

  it("stop writes harb's kill file; dry run doesn't", async () => {
    for (const dry of [false, true]) {
      let now = 1000;
      const f = feeder();
      const c = cfg({ DRY_RUN: String(dry) });
      const { llm } = model(() => ({ action: "stop", reason: "Binance price frozen" }));
      const sup = new Supervisor({ cfg: c, read: f.read, log: new MemLog(), mirror: mirror({ usdc: 1e6, whbar: 1e7 }), llm, now: () => now });
      for (let i = 0; i < 10; i++) f.q.push(hb(1000 + i * 30, { R: 0.05 }));
      await sup.tick();
      now = 1350;
      await sup.tick();
      expect(existsSync(c.killFile)).toBe(!dry);
    }
  });

  it("falls back to the rule when the model is down", async () => {
    let now = 1000;
    const f = feeder();
    const harb = fakeHarb();
    let approvals = 0;
    const llm = { baseUrl: "http://model", model: "m", fetchFn: async () => new Response("down", { status: 503 }) };
    const sup = new Supervisor({ cfg: cfg(), read: f.read, log: new MemLog(), mirror: mirror({ usdc: 0, whbar: 0 }), llm, approve: async () => (approvals++, "tx"), harb: harb as unknown as HarbProcess, now: () => now });
    f.q.push(hb(1000, { stopped: "unexpected failure: SPENDER_DOES_NOT_HAVE_ALLOWANCE" }));
    await sup.tick();
    now = 1075;
    await sup.tick();
    expect(approvals).toBe(1);
    expect(harb.restarts).toBe(1);
  });
});
