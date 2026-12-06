// Tests for the changes made when integrating with harb on solmm-tokyo (12-06):
// send_err events, record errors, the stop rule, per-run log following, the daily spend cap,
// and the systemd unit check.
import { appendFileSync, mkdirSync, mkdtempSync, utimesSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { describe, expect, it, vi } from "vitest";
import { allowedActions } from "../src/actions.js";
import { loadConfig } from "../src/config.js";
import type { HarbEvent } from "../src/events.js";
import type { Mirror } from "../src/mirror.js";
import type { Payment } from "../src/payments.js";
import { Supervisor } from "../src/supervisor.js";
import { resolveNewest, Tail } from "../src/tail.js";
import { Watch } from "../src/watch.js";
import { hb, MemLog, sent } from "./helpers.js";

const NS = 1e9;
const dir = mkdtempSync(join(tmpdir(), "hs-fix-"));
const cfg = (over: Record<string, string> = {}) =>
  loadConfig({ KILL_FILE: join(dir, `stop-${Math.random()}`), REVIEW_EVERY_MIN: "60", HARB_KEY_FILE: "/nonexistent", ...over } as NodeJS.ProcessEnv);
const mirror = {
  tokenAllowances: async () => ({ "0.0.456858": 9e6 * 1e6, "0.0.1456986": 8e6 * 1e8 }),
  hbarUsd: async () => 0.05,
  movements: async () => {
    throw new Error("mirror down");
  },
} as unknown as Mirror;

describe("harb's failure events", () => {
  it("counts send_err (freeze/execute failed, nothing reached the chain) as a send error", () => {
    const w = new Watch(1000);
    w.add({ kind: "send_err", t_ns: 1001 * NS, err: "exceptional precheck status BUSY" } as HarbEvent);
    w.add({ kind: "send_err", t_ns: 1002 * NS, err: "freeze: no healthy nodes" } as HarbEvent);
    expect(w.win.sendErrors).toBe(2);
    expect(w.flags(1003).nonPriceLimitFailures).toBe(2);
    expect(w.takeFailures()[0]).toMatch(/BUSY/);
  });

  it("counts a sent record with err as a record error, even when the receipt said SUCCESS", () => {
    const w = new Watch(1000);
    w.add(sent(1001, { err: "record: timeout", d_usdc_raw: undefined, d_whbar_raw: undefined, fee_hbar: undefined }));
    expect(w.win.recordErrors).toBe(1);
    expect(w.win.fills).toBe(0);
    expect(w.takeFailures()[0]).toMatch(/record error.*SUCCESS/);
  });

  it("does not offer stop for send/record errors alone (harb halts itself on bad reverts)", () => {
    const w = new Watch(1000);
    for (let i = 0; i < 5; i++) w.add({ kind: "send_err", t_ns: (1001 + i) * NS, err: "BUSY" } as HarbEvent);
    w.add(hb(1010));
    const s = { flags: w.flags(1011), allowance: null, managed: false, harbRunning: true, killFileExists: false, restartsLastHour: 0, maxRestartsPerHour: 3 };
    expect(allowedActions(s)).toEqual(["continue"]);
    expect(allowedActions({ ...s, flags: { ...s.flags, failureStop: true } })).toContain("stop");
    expect(allowedActions({ ...s, flags: { ...s.flags, reconMismatch: true } })).toContain("stop");
  });
});

describe("following harb's per-run logs", () => {
  const root = mkdtempSync(join(tmpdir(), "hs-runs-"));
  const run = (name: string, mtime: number) => {
    mkdirSync(join(root, name), { recursive: true });
    const p = join(root, name, "harb.jsonl");
    writeFileSync(p, JSON.stringify({ kind: "start", t_ns: mtime * NS, mode: "live" }) + "\n");
    utimesSync(p, mtime, mtime);
    return p;
  };

  it("resolves the newest matching run and ignores other run kinds", () => {
    const a = run("live_tok_A", 1000);
    run("shadow8_Z", 3000);
    expect(resolveNewest(join(root, "live_tok_*", "harb.jsonl"))).toBe(a);
  });

  it("switches to a new run and reads it from the first line", () => {
    let t = 0;
    const tail = new Tail(join(root, "live_tok_*", "harb.jsonl"), false, () => t);
    const switched: string[] = [];
    tail.onSwitch = (p) => switched.push(p);
    expect(tail.read()).toEqual([]); // history at startup is skipped
    appendFileSync(join(root, "live_tok_A", "harb.jsonl"), JSON.stringify(hb(1100)) + "\n");
    expect(tail.read().map((e) => e.kind)).toEqual(["heartbeat"]);
    const b = run("live_tok_B", Date.now() / 1000 + 100); // launched after A's last write
    expect(tail.read()).toEqual([]); // not re-resolved yet
    t += 11_000;
    expect(tail.read().map((e) => e.kind)).toEqual(["start"]);
    expect(switched).toEqual([b]);
    expect(tail.current).toBe(b);
  });
});

describe("daily model spend", () => {
  it("counts a payment at its cap when made, so a failed price lookup can't bypass the daily limit", async () => {
    const payments: Payment[] = [];
    const fetchFn = async () => {
      payments.push({ at: "", url: "http://seller/v1", txId: "0.0.10976181@1.1" }); // what the paid fetch reports
      return new Response(JSON.stringify({ choices: [{ message: { content: '{"action":"continue","reason":"ok","log":""}' } }] }), { status: 200 });
    };
    vi.stubGlobal("setTimeout", (fn: () => void) => (fn(), 0)); // skip the mirror's retry waits
    let now = 1000;
    const c = cfg({ LLM_MAX_USD_PER_DAY: "0.05", LLM_MAX_CALLS_PER_DAY: "100", REVIEW_EVERY_MIN: "1" });
    const sup = new Supervisor({ cfg: c, read: () => [hb(now)], log: new MemLog(), mirror, llm: { baseUrl: "http://seller/v1", model: "m", fetchFn }, payments, now: () => now });
    for (let i = 0; i < 10; i++) {
      now += 61;
      await sup.tick();
    }
    // 0.02 per payment against 0.05/day: three calls (0.06 >= 0.05), then the rules take over
    expect(sup.callsToday).toBe(3);
    expect(sup.usdToday).toBeCloseTo(0.06);
    vi.unstubAllGlobals();
  });
});

describe("watch mode unit check", () => {
  it("alerts once when harb's systemd unit goes inactive, with no action offered", async () => {
    let now = 1000;
    let up = true;
    const log = new MemLog();
    const sup = new Supervisor({ cfg: cfg({ REVIEW_EVERY_MIN: "0" }), read: () => [hb(now)], log, mirror, unitActive: () => up, now: () => now });
    await sup.tick();
    up = false;
    for (let i = 0; i < 5; i++) {
      now += 31;
      await sup.tick();
    }
    const alerts = log.msgs.filter((m) => m.kind === "alert");
    expect(alerts).toHaveLength(1);
    expect(alerts[0]).toMatchObject({ triggers: ["harb unit not active"], action: "continue" });
  });
});
