// What the supervisor can do, and the checks that decide whether each action is allowed at
// all. The checks only say what is safe; the LLM is the part that weighs the evidence and picks
// which safe action fits (e.g. books off from the chain: keep going or stop harb). The LLM only
// chooses among actions that pass these checks.
import { spawn, type ChildProcess } from "node:child_process";
import { existsSync, writeFileSync } from "node:fs";
import { AccountAllowanceApproveTransaction, Hbar, type Client } from "@hiero-ledger/sdk";
import type { Config } from "./config.js";
import type { Action } from "./llm.js";
import type { Mirror } from "./mirror.js";
import type { Flags } from "./watch.js";

export interface Allowance {
  usdc: number; // whole USDC the router may still spend
  whbar: number; // whole WHBAR
  low: boolean;
}

export async function readAllowance(cfg: Config, mirror: Mirror): Promise<Allowance | null> {
  try {
    const a = await mirror.tokenAllowances(cfg.account, cfg.allowance.router);
    const usdc = (a[cfg.allowance.usdc] ?? 0) / 1e6;
    const whbar = (a[cfg.allowance.whbar] ?? 0) / 1e8;
    return { usdc, whbar, low: usdc < cfg.allowance.minUsdc || whbar < cfg.allowance.minWhbar };
  } catch {
    return null; // unknown: reapprove stays off
  }
}

export interface Situation {
  flags: Flags;
  allowance: Allowance | null;
  managed: boolean; // the supervisor runs harb itself (HARB_CMD set)
  harbRunning: boolean; // managed mode: is the process up
  killFileExists: boolean;
  restartsLastHour: number;
  maxRestartsPerHour: number;
}

/** The actions the facts allow right now. "continue" is always allowed. */
export function allowedActions(s: Situation): Action[] {
  const f = s.flags;
  const out: Action[] = ["continue"];
  const reapprove = !!s.allowance?.low;
  const harbDown = s.managed && (!s.harbRunning || f.failureStop || f.harbSilent);
  const restart = harbDown && !f.intentionalStop && !s.killFileExists && s.restartsLastHour < s.maxRestartsPerHour;
  // Stop only when continuing could trade on wrong inputs (frozen price, stale pool, books off the chain) or harb
  // already stopped itself. Send errors never reach the chain and harb itself halts on any non-price-limit
  // revert, so a failure count alone is an alert for a human, not a reason to halt a working bot.
  const problem = f.failureStop || f.binanceStuck || f.poolStuck || f.reconMismatch;
  if (reapprove) out.push("reapprove");
  if (restart) out.push("restart");
  if (reapprove && restart) out.push("reapprove_restart");
  if (problem && !s.killFileExists && !f.intentionalStop) out.push("stop");
  return out;
}

/** Re-grants the swap router's allowance on USDC and WHBAR. Costs about 0.05 USD in fees. */
export async function reapprove(cfg: Config, client: Client): Promise<string> {
  const a = cfg.allowance;
  const units = BigInt(Math.round(a.topUpUnits));
  const tx = new AccountAllowanceApproveTransaction()
    .approveTokenAllowance(a.usdc, cfg.account, a.router, units * 1_000_000n)
    .approveTokenAllowance(a.whbar, cfg.account, a.router, units * 100_000_000n)
    .setMaxTransactionFee(new Hbar(5));
  const res = await tx.execute(client);
  const r = await res.getReceipt(client);
  if (r.status.toString() !== "SUCCESS") throw new Error(`approve returned ${r.status.toString()}`);
  return res.transactionId.toString();
}

/** harb checks for this file every heartbeat and stops sending while it exists. */
export function writeKillFile(path: string, reason: string) {
  writeFileSync(path, `${new Date().toISOString()} stopped by harb-supervisor: ${reason}\n`);
}

export const killFileExists = (path: string) => existsSync(path);

/** Runs harb in managed mode so it can be restarted. */
export class HarbProcess {
  private child: ChildProcess | null = null;
  private restarts: number[] = [];
  onExit: (code: number | null) => void = () => {};

  constructor(private cmd: string) {}

  get running() {
    return !!this.child && this.child.exitCode === null && this.child.signalCode === null;
  }

  restartsLastHour(now = Date.now()) {
    this.restarts = this.restarts.filter((t) => now - t < 3600_000);
    return this.restarts.length;
  }

  start() {
    // Own process group, so stopping it stops harb and not just the shell around it.
    const child = spawn(this.cmd, { shell: true, detached: true, stdio: ["ignore", "inherit", "inherit"] });
    this.child = child;
    child.on("exit", (code) => {
      if (this.child === child) this.onExit(code);
    });
  }

  async stop(timeoutMs = 10_000) {
    const c = this.child;
    if (!c || c.exitCode !== null || c.signalCode !== null) return;
    const done = new Promise<void>((r) => c.once("exit", () => r()));
    try {
      process.kill(-c.pid!, "SIGTERM");
    } catch {
      c.kill("SIGTERM");
    }
    const t = setTimeout(() => {
      try {
        process.kill(-c.pid!, "SIGKILL");
      } catch {
        c.kill("SIGKILL");
      }
    }, timeoutMs);
    await done;
    clearTimeout(t);
  }

  async restart() {
    this.restarts.push(Date.now());
    const old = this.child;
    this.child = null; // its exit isn't news
    if (old && old.exitCode === null && old.signalCode === null) {
      const done = new Promise<void>((r) => old.once("exit", () => r()));
      try {
        process.kill(-old.pid!, "SIGTERM");
      } catch {
        old.kill("SIGTERM");
      }
      const t = setTimeout(() => {
        try {
          process.kill(-old.pid!, "SIGKILL");
        } catch {
          old.kill("SIGKILL");
        }
      }, 10_000);
      await done;
      clearTimeout(t);
    }
    this.start();
  }
}
