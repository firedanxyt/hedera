// The LLM's part: given what happened and the actions the facts allow, pick one.
// This is what makes the supervisor a monitor rather than an alarm: the rules can say "books off
// from the chain" or "unexpected revert", but only the model reads the surrounding numbers (fills,
// failures, allowance, inventory, P&L) and judges whether that means keep going or stop, and says
// why in plain language for the log. On 12-06 the rules flagged the drain within minutes, but with
// no model the only possible choice was "continue".
// It never sees an action the checks haven't already allowed, and anything it says that
// isn't on the list (or isn't valid JSON) turns into "continue".
import { z } from "zod";
import type { FetchLike } from "./mirror.js";

export const ACTIONS = ["continue", "reapprove", "restart", "reapprove_restart", "stop"] as const;
export type Action = (typeof ACTIONS)[number];

export interface Choice {
  action: Action;
  reason: string;
  log: string;
  by: "llm" | "rule";
}

export interface LlmConfig {
  baseUrl: string;
  model: string;
  apiKey?: string;
  fetchFn?: FetchLike;
  timeoutMs?: number;
}

export const SYSTEM = `You supervise harb, a live arbitrage bot on Hedera mainnet. harb trades the SaucerSwap V2 USDC/WHBAR pool against Binance's HBAR price. Its trading settings (margin, inventory cap) were tested over 11 days of data. You never change them; you only handle failures.

Normal, not a problem: price-limit misses ("SPL" reverts, someone moved the pool first), trades blocked by the inventory cap, quiet periods with few fills, P&L moving with the HBAR price.

Problems: failures other than SPL; harb stopping itself after an unexpected failure; harb going silent; the Binance price frozen; no pool swaps seen for 15+ minutes; harb's books disagreeing with the chain.

Pick exactly one action from "allowed":
- continue: do nothing.
- reapprove: re-grant the swap router's token allowance. Fixes AMOUNT_EXCEEDS_ALLOWANCE and SPENDER_DOES_NOT_HAVE_ALLOWANCE. Only offered when the chain shows the allowance is low.
- restart: restart harb with the same settings. Only restart if the cause is fixed or was temporary (network, node, mirror or timeout errors). Never restart into the same failure.
- reapprove_restart: reapprove, then restart.
- stop: stop harb trading until a human checks it. Use when trades fail for a reason you can't fix, the data looks wrong, or the books disagree with the chain.

Reply with only JSON: {"action":"...","reason":"<one sentence>","log":"<one short public line about this period>"}`;

const Reply = z.object({
  action: z.string(),
  reason: z.string().default(""),
  log: z.string().default(""),
});

export async function chat(cfg: LlmConfig, system: string, user: string): Promise<string> {
  const f = cfg.fetchFn ?? ((i: string, init?: RequestInit) => fetch(i, init));
  const headers: Record<string, string> = { "content-type": "application/json" };
  if (cfg.apiKey) headers.authorization = `Bearer ${cfg.apiKey}`;
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), cfg.timeoutMs ?? 45_000);
  try {
    const res = await f(`${cfg.baseUrl.replace(/\/$/, "")}/chat/completions`, {
      method: "POST",
      headers,
      body: JSON.stringify({
        model: cfg.model,
        messages: [
          { role: "system", content: system },
          { role: "user", content: user },
        ],
        temperature: 0,
        max_tokens: 200,
      }),
      signal: ctrl.signal,
    });
    if (!res.ok) throw new Error(`LLM ${res.status}: ${(await res.text()).slice(0, 200)}`);
    const j = (await res.json()) as { choices?: { message?: { content?: string } }[] };
    const content = j.choices?.[0]?.message?.content;
    if (!content) throw new Error("LLM returned no content");
    return content;
  } finally {
    clearTimeout(timer);
  }
}

/** Pulls the first JSON object out of a reply (models sometimes wrap it in prose or code fences). */
export function extractJson(text: string): unknown {
  const fenced = /```(?:json)?\s*([\s\S]*?)```/i.exec(text);
  const body = fenced ? fenced[1] : text;
  const start = body.indexOf("{");
  if (start < 0) throw new Error("No JSON object in reply");
  let depth = 0;
  let inStr = false;
  let esc = false;
  for (let i = start; i < body.length; i++) {
    const ch = body[i];
    if (inStr) {
      if (esc) esc = false;
      else if (ch === "\\") esc = true;
      else if (ch === '"') inStr = false;
      continue;
    }
    if (ch === '"') inStr = true;
    else if (ch === "{") depth++;
    else if (ch === "}" && --depth === 0) return JSON.parse(body.slice(start, i + 1));
  }
  throw new Error("Unbalanced JSON in reply");
}

/** Turns a model reply into a choice, keeping only allowed actions. */
export function parseChoice(text: string, allowed: Action[]): Choice {
  try {
    const r = Reply.parse(extractJson(text));
    const a = r.action.trim().toLowerCase() as Action;
    if (!allowed.includes(a)) return { action: "continue", reason: `model picked "${r.action}", which wasn't allowed`, log: r.log.slice(0, 200), by: "rule" };
    return { action: a, reason: r.reason.slice(0, 300), log: r.log.slice(0, 200), by: "llm" };
  } catch (e) {
    return { action: "continue", reason: `couldn't read the model's reply (${(e as Error).message.slice(0, 60)})`, log: "", by: "rule" };
  }
}

/**
 * What to do with no model (not configured, down, or over budget): fix the allowance if the
 * chain shows it's low, restart after that fix if a restart is allowed, otherwise nothing.
 * A fallback only: it never stops harb, so a real incident (books off, bad reverts) goes
 * unjudged until the model is back.
 */
export function ruleChoice(allowed: Action[], why: string): Choice {
  if (allowed.includes("reapprove_restart")) return { action: "reapprove_restart", reason: `allowance low and harb down (${why})`, log: "", by: "rule" };
  if (allowed.includes("reapprove")) return { action: "reapprove", reason: `allowance low (${why})`, log: "", by: "rule" };
  return { action: "continue", reason: why, log: "", by: "rule" };
}

export async function decide(cfg: LlmConfig, facts: object, allowed: Action[]): Promise<Choice> {
  const user = JSON.stringify({ ...facts, allowed });
  const text = await chat(cfg, SYSTEM, user);
  return parseChoice(text, allowed);
}
