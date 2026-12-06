// The main loop. Reads harb's log every couple of seconds, posts fills to the ledger, and
// calls the LLM only when there's a real choice to make: once per review period, and when
// something breaks. The rules detect; the LLM is the monitor's judgment: the hourly review reads
// the whole hour together (fills, edge, gas, failures, allowance, P&L) and says whether harb is
// trading normally, and an incident call decides what to do about it.
import type { Config } from "./config.js";
import type { HarbEvent } from "./events.js";
import type { Log, Msg } from "./hcs.js";
import { allowedActions, killFileExists, readAllowance, writeKillFile, type Allowance, type HarbProcess } from "./actions.js";
import { decide, ruleChoice, type Action, type Choice, type LlmConfig } from "./llm.js";
import { packFills, paymentUsd } from "./ledger.js";
import { paymentDebits, type Mirror } from "./mirror.js";
import type { Payment } from "./payments.js";
import { Watch, type Flags } from "./watch.js";

export interface Deps {
  cfg: Config;
  read: () => HarbEvent[];
  log: Log;
  mirror: Mirror;
  /** Unset: no model, rules only (alerts are logged but never judged; nothing can choose stop). */
  llm?: LlmConfig;
  /** Re-grants the router allowance; returns the transaction ID. */
  approve?: () => Promise<string>;
  /** Set in managed mode. */
  harb?: HarbProcess;
  /** Payments the paid fetch made, waiting to be priced and logged. */
  payments?: Payment[];
  /** Watch mode: is harb's systemd unit active? (HARB_UNIT). Unset: not checked. */
  unitActive?: () => boolean;
  now?: () => number; // seconds
}

const FLAG_NAMES: (keyof Flags)[] = ["failureStop", "harbSilent", "binanceStuck", "poolStuck", "reconMismatch"];
// Wait this long after the first sign of trouble so a burst of failures, and harb's next
// heartbeat (every 60 s, which says whether it stopped itself), go into one decision.
const DEBOUNCE_S = 70;
const MAX_INCIDENT_CALLS_PER_HOUR = 6;

export class Supervisor {
  watch: Watch;
  private prev: Partial<Record<keyof Flags, boolean>> = {};
  private pending: { reasons: string[]; at: number } | null = null;
  private lastReview: number;
  private lastFlush: number;
  private fillQueue: ReturnType<Watch["takeFills"]> = [];
  private busy = false;
  private incidentCalls: number[] = [];
  private day = "";
  callsToday = 0;
  /** Spent today. A payment counts at its cap the moment it's made and is trued up once the chain prices it,
   *  so a failed price lookup can't let spending past the daily limit. */
  usdToday = 0;
  private unitWasActive = true;
  private lastUnitCheck = 0;
  private now: () => number;

  constructor(private d: Deps) {
    this.now = d.now ?? (() => Date.now() / 1000);
    const t = this.now();
    this.watch = new Watch(t);
    this.lastReview = t;
    this.lastFlush = t;
    if (d.harb) d.harb.onExit = (code) => this.flag(`harb exited (code ${code})`);
  }

  private post(m: Omit<Msg, "v" | "t">) {
    return this.d.log.write({ v: 1, t: new Date(this.now() * 1000).toISOString(), ...m } as Msg).catch((e) => {
      console.error(`[hcs] ${(e as Error).message}`);
      return { seq: null, txId: null };
    });
  }

  private flag(reason: string) {
    if (!this.pending) this.pending = { reasons: [], at: this.now() };
    if (!this.pending.reasons.includes(reason)) this.pending.reasons.push(reason);
  }

  /** Called every couple of seconds. */
  async tick(): Promise<void> {
    const now = this.now();
    for (const e of this.d.read()) {
      this.watch.add(e);
      if (e.kind === "start") {
        void this.post({ kind: "start", who: "harb", mode: e.mode, cap: e.cap, m_bp: e.m_bp, usdt: e.usdt });
      }
    }

    // Ledger: fills, packed several per message.
    if (this.d.cfg.ledgerFills) {
      this.fillQueue.push(...this.watch.takeFills());
      if (this.fillQueue.length >= 12 || (this.fillQueue.length && now - this.lastFlush >= this.d.cfg.fillFlushMin * 60)) await this.flushFills();
    } else this.watch.takeFills();

    // Watch mode: harb's process, independent of its log (a full disk silences the log, not the bot).
    if (this.d.unitActive && now - this.lastUnitCheck >= 30) {
      this.lastUnitCheck = now;
      const up = this.d.unitActive();
      if (!up && this.unitWasActive) this.flag("harb unit not active");
      this.unitWasActive = up;
    }

    // Things that need a decision.
    for (const f of this.watch.takeFailures()) this.flag(f);
    const flags = this.watch.flags(now);
    for (const k of FLAG_NAMES) {
      const on = !!flags[k];
      if (on && !this.prev[k]) this.flag(k);
      this.prev[k] = on;
    }

    if (this.busy) return;
    if (this.pending && now - this.pending.at >= DEBOUNCE_S) {
      const reasons = this.pending.reasons;
      this.pending = null;
      await this.guard(() => this.incident(reasons));
    } else if (this.d.cfg.reviewEveryMin > 0 && now - this.lastReview >= this.d.cfg.reviewEveryMin * 60) {
      await this.guard(() => this.review());
    }
  }

  private async guard(fn: () => Promise<void>) {
    this.busy = true;
    try {
      await fn();
    } catch (e) {
      console.error(`[supervisor] ${(e as Error).message}`);
    } finally {
      this.busy = false;
    }
  }

  async flushFills() {
    const fills = this.fillQueue;
    this.fillQueue = [];
    this.lastFlush = this.now();
    for (const m of packFills(fills, this.d.cfg.account, {})) await this.post({ kind: "fill", ...m });
  }

  private async situation() {
    const now = this.now();
    const flags = this.watch.flags(now);
    const allowance = await readAllowance(this.d.cfg, this.d.mirror);
    const s = {
      flags,
      allowance,
      managed: !!this.d.harb,
      harbRunning: this.d.harb?.running ?? true,
      killFileExists: killFileExists(this.d.cfg.killFile),
      restartsLastHour: this.d.harb?.restartsLastHour() ?? 0,
      maxRestartsPerHour: this.d.cfg.maxRestartsPerHour,
    };
    return { s, allowed: allowedActions(s), flags, allowance, now };
  }

  private budgetLeft() {
    const day = new Date(this.now() * 1000).toISOString().slice(0, 10);
    if (day !== this.day) {
      this.day = day;
      this.callsToday = 0;
      this.usdToday = 0;
    }
    const c = this.d.cfg.llm;
    return this.callsToday < c.maxCallsPerDay && this.usdToday < c.maxUsdPerDay;
  }

  private async choose(trigger: string, facts: object, allowed: Action[]): Promise<Choice> {
    if (!this.d.llm) return ruleChoice(allowed, "no model configured");
    if (!this.budgetLeft()) return ruleChoice(allowed, "daily model budget used up");
    this.callsToday++;
    const paidBefore = this.d.payments?.length ?? 0;
    try {
      return await decide(this.d.llm, { trigger, ...facts }, allowed);
    } catch (e) {
      return ruleChoice(allowed, `model unavailable: ${(e as Error).message.slice(0, 80)}`);
    } finally {
      const made = (this.d.payments?.length ?? 0) - paidBefore;
      if (made > 0) this.usdToday += made * this.d.cfg.x402.maxUsdPerPayment;
    }
  }

  private facts(flags: Flags, allowance: Allowance | null, now: number) {
    const on = Object.fromEntries(Object.entries(flags).filter(([, v]) => v));
    return {
      period: this.watch.snapshot(now),
      problems: on,
      allowance: allowance ? { usdc: Math.round(allowance.usdc), whbar: Math.round(allowance.whbar), low: allowance.low } : "unknown",
      harb: this.d.harb
        ? { managed: true, running: this.d.harb.running, restartsLastHour: this.d.harb.restartsLastHour() }
        : { managed: false, unitActive: this.d.unitActive ? this.unitWasActive : "not checked" },
    };
  }

  async review() {
    const { allowed, flags, allowance, now } = await this.situation();
    const facts = this.facts(flags, allowance, now);
    const c = this.d.llm ? await this.choose("scheduled review", facts, allowed) : ruleChoice(allowed, "scheduled review");
    const done = await this.act(c);
    const cost = await this.priceCosts();
    // One message per review: the numbers, the decision, what was done, what the decision cost.
    await this.post({
      kind: this.d.llm ? "review" : "pnl",
      stats: facts.period,
      problems: Object.keys(facts.problems),
      action: c.action,
      by: c.by,
      reason: c.reason,
      note: c.log || undefined,
      ...done,
      cost,
      llm_calls_today: this.callsToday,
      llm_usd_today: round(this.usdToday, 4),
    });
    this.watch.roll(now);
    this.lastReview = now;
  }

  async incident(reasons: string[]) {
    const { allowed, flags, allowance, now } = await this.situation();
    const facts = { ...this.facts(flags, allowance, now), triggers: reasons.slice(0, 5) };
    // Only ask when there's a real choice; otherwise just record what happened.
    this.incidentCalls = this.incidentCalls.filter((t) => now - t < 3600);
    let c: Choice;
    if (allowed.length === 1) c = { action: "continue", reason: "nothing the supervisor can do; logged for a human", log: "", by: "rule" };
    else if (this.incidentCalls.length >= MAX_INCIDENT_CALLS_PER_HOUR) c = ruleChoice(allowed, "incident call limit reached this hour");
    else {
      this.incidentCalls.push(now);
      c = await this.choose(reasons.join("; "), facts, allowed);
    }
    const done = await this.act(c);
    const cost = await this.priceCosts();
    await this.post({ kind: "alert", triggers: reasons.slice(0, 5), allowed, action: c.action, by: c.by, reason: c.reason, ...done, cost });
  }

  /** Carries out the choice. Returns what happened, for the log message. */
  async act(c: Choice): Promise<{ ok?: boolean; tx?: string; detail?: string }> {
    if (c.action === "continue") return {};
    if (this.d.cfg.dryRun) return { ok: false, detail: "dry run, not executed" };
    const done: { ok?: boolean; tx?: string; detail?: string } = {};
    try {
      if (c.action === "stop") writeKillFile(this.d.cfg.killFile, c.reason);
      if (c.action === "reapprove" || c.action === "reapprove_restart") {
        if (!this.d.approve) throw new Error("no signer for approvals");
        done.tx = await this.d.approve();
      }
      if (c.action === "restart" || c.action === "reapprove_restart") {
        if (!this.d.harb) throw new Error("not managing harb");
        await this.d.harb.restart();
      }
      done.ok = true;
    } catch (e) {
      done.ok = false;
      done.detail = (e as Error).message.slice(0, 200);
    }
    console.log(`[action] ${c.action} by ${c.by}: ${JSON.stringify(done)}`);
    return done;
  }

  /**
   * Prices the inference payments made since the last call from what actually left the
   * account (read back from the mirror node). Returns them for the log message.
   */
  async priceCosts(): Promise<{ tx?: string; usd: number | null; hbar: number | null; usdc: number | null; seller: string }[] | undefined> {
    const q = this.d.payments;
    if (!q?.length) return undefined;
    const items = q.splice(0, q.length);
    const hbarUsd = await this.d.mirror.hbarUsd();
    const out = [];
    for (const p of items) {
      const debits = p.txId ? await paymentDebits(this.d.mirror, p.txId, this.d.cfg.account) : null;
      const usd = debits ? paymentUsd(debits, this.d.cfg.allowance.usdc, hbarUsd) : null;
      // already counted at the cap when made; replace with the real cost when known
      if (usd !== null) this.usdToday += usd - this.d.cfg.x402.maxUsdPerPayment;
      out.push({
        seller: safeHost(p.url),
        tx: p.txId,
        usd: usd === null ? null : round(usd, 5),
        hbar: debits ? debits.tinybar / 1e8 : null,
        usdc: debits ? (debits.tokens[this.d.cfg.allowance.usdc] ?? 0) / 1e6 : null,
      });
    }
    return out;
  }
}

const round = (x: number, d: number) => Math.round(x * 10 ** d) / 10 ** d;
const safeHost = (u: string) => {
  try {
    return new URL(u).host;
  } catch {
    return "";
  }
};
