import { describe, expect, it } from "vitest";
import { allowedActions, type Situation } from "../src/actions.js";
import { parseChoice, ruleChoice } from "../src/llm.js";
import type { Flags } from "../src/watch.js";

const ok: Flags = { harbSilent: false, binanceStuck: false, poolStuck: false, reconMismatch: false, failureStop: false, intentionalStop: null, nonPriceLimitFailures: 0 };
const sit = (over: Partial<Situation> = {}, flags: Partial<Flags> = {}): Situation => ({
  flags: { ...ok, ...flags },
  allowance: { usdc: 1e6, whbar: 1e7, low: false },
  managed: true,
  harbRunning: true,
  killFileExists: false,
  restartsLastHour: 0,
  maxRestartsPerHour: 3,
  ...over,
});

describe("which actions the facts allow", () => {
  it("a normal hour: only continue", () => {
    expect(allowedActions(sit())).toEqual(["continue"]);
  });
  it("allowance ran out and harb stopped: reapprove, restart, both, or stop", () => {
    expect(allowedActions(sit({ allowance: { usdc: 3, whbar: 0, low: true } }, { failureStop: true }))).toEqual(["continue", "reapprove", "restart", "reapprove_restart", "stop"]);
  });
  it("never restarts after a stop-loss, fee cap or kill file", () => {
    expect(allowedActions(sit({ harbRunning: false }, { intentionalStop: "stop: loss 20.1 > 20" }))).toEqual(["continue"]);
    expect(allowedActions(sit({ harbRunning: false, killFileExists: true }))).toEqual(["continue"]);
  });
  it("stops restarting after the hourly limit", () => {
    expect(allowedActions(sit({ harbRunning: false, restartsLastHour: 3 }))).toEqual(["continue"]);
  });
  it("can't restart what it doesn't run", () => {
    expect(allowedActions(sit({ managed: false }, { failureStop: true }))).toEqual(["continue", "stop"]);
  });
  it("unknown allowance (mirror down) never offers reapprove", () => {
    expect(allowedActions(sit({ allowance: null }))).toEqual(["continue"]);
  });
  it("bad data allows a stop", () => {
    expect(allowedActions(sit({}, { binanceStuck: true }))).toEqual(["continue", "stop"]);
  });
});

describe("reading the model's answer", () => {
  const allowed = allowedActions(sit({ allowance: { usdc: 3, whbar: 0, low: true } }, { failureStop: true }));
  it("takes an allowed action", () => {
    const c = parseChoice('```json\n{"action":"reapprove_restart","reason":"allowance ran out","log":"fixed allowance"}\n```', allowed);
    expect(c).toMatchObject({ action: "reapprove_restart", by: "llm" });
  });
  it("turns an action that isn't allowed into continue", () => {
    expect(parseChoice('{"action":"raise_margin","reason":"x"}', allowed)).toMatchObject({ action: "continue", by: "rule" });
    expect(parseChoice('{"action":"stop","reason":"x"}', ["continue"])).toMatchObject({ action: "continue", by: "rule" });
  });
  it("turns garbage into continue", () => {
    expect(parseChoice("I think you should restart.", allowed)).toMatchObject({ action: "continue", by: "rule" });
  });
  it("with no model, fixes a low allowance and nothing else", () => {
    expect(ruleChoice(allowed, "x").action).toBe("reapprove_restart");
    expect(ruleChoice(["continue", "reapprove"], "x").action).toBe("reapprove");
    expect(ruleChoice(["continue", "restart", "stop"], "x").action).toBe("continue");
  });
});
