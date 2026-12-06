// Reads harb's events and keeps what the supervisor needs: activity since the last review,
// recent heartbeats, and the red flags that make an action allowed.
import { tsec, type Decision, type HarbEvent, type Heartbeat, type Recon, type Sent } from "./events.js";

export interface Fill {
  t: number;
  txid: string;
  dir: number;
  usdc: number; // + received, - paid
  hbar: number; // WHBAR, + received, - paid
  feeHbar: number;
  px?: number;
  valVsFair?: number;
}

export interface Window {
  since: number;
  takes: number;
  blocked: number;
  fills: number;
  fillUsd: number;
  edgeUsd: number; // harb's own value-vs-fair of its fills
  gasHbar: number;
  revertsSpl: number;
  revertsOther: number;
  sendErrors: number;
  recordErrors: number;
  feedErrors: number;
  pnlStart: number | null;
  failures: string[]; // short descriptions of non-price-limit failures
}

export interface Flags {
  harbSilent: boolean; // no heartbeat for 3+ minutes
  binanceStuck: boolean; // Binance price identical across 10+ heartbeats
  poolStuck: boolean; // no pool swap seen for 15+ minutes
  reconMismatch: boolean; // bot's books disagree with the chain 3+ times in a row
  failureStop: boolean; // harb stopped itself after an unexpected failure
  intentionalStop: string | null; // stop-loss, fee cap or kill file: never restart
  nonPriceLimitFailures: number;
}

const emptyWindow = (since: number, pnl: number | null): Window => ({
  since,
  takes: 0,
  blocked: 0,
  fills: 0,
  fillUsd: 0,
  edgeUsd: 0,
  gasHbar: 0,
  revertsSpl: 0,
  revertsOther: 0,
  sendErrors: 0,
  recordErrors: 0,
  feedErrors: 0,
  pnlStart: pnl,
  failures: [],
});

export class Watch {
  win: Window;
  hbs: Heartbeat[] = [];
  lastHb: Heartbeat | null = null;
  lastHbAt = 0;
  lastEventAt = 0;
  reconStreak = 0;
  newFills: Fill[] = [];
  newFailures: string[] = [];

  constructor(now = Date.now() / 1000) {
    this.win = emptyWindow(now, null);
  }

  add(e: HarbEvent) {
    const t = tsec(e);
    this.lastEventAt = Math.max(this.lastEventAt, t);
    switch (e.kind) {
      case "heartbeat": {
        const h = e as Heartbeat;
        this.lastHb = h;
        this.lastHbAt = t;
        this.hbs.push(h);
        if (this.hbs.length > 30) this.hbs.shift();
        if (this.win.pnlStart === null) this.win.pnlStart = h.pnl_vs_start_at_fair;
        break;
      }
      case "decision": {
        const d = e as Decision;
        if (d.action === "take") this.win.takes++;
        else if (d.action === "blocked_cap") this.win.blocked++;
        break;
      }
      case "send_err": {
        // harb could not freeze or submit the swap (main.go "freeze:" / "execute:"); nothing reached the chain
        this.win.sendErrors++;
        this.fail(`send error: ${String(e.err ?? "").slice(0, 120)}`);
        break;
      }
      case "sent": {
        const s = e as Sent;
        if (s.err) {
          // submitted, but harb could not read the record, so this swap is missing from its books (recon will show it)
          this.win.recordErrors++;
          this.fail(`record error on ${s.txid ?? "?"} (status ${s.status ?? "unknown"}): ${String(s.err).slice(0, 100)}`);
          break;
        }
        const du = (s.d_usdc_raw ?? 0) / 1e6;
        const dh = (s.d_whbar_raw ?? 0) / 1e8;
        this.win.gasHbar += s.fee_hbar ?? 0;
        if (s.status === "SUCCESS" && (du !== 0 || dh !== 0)) {
          this.win.fills++;
          this.win.fillUsd += Math.abs(du);
          this.win.edgeUsd += s.fill_val_vs_fair ?? 0;
          this.newFills.push({ t, txid: s.txid ?? "", dir: s.dir, usdc: du, hbar: dh, feeHbar: s.fee_hbar ?? 0, px: s.fill_px, valVsFair: s.fill_val_vs_fair });
        } else if (s.status && s.status !== "SUCCESS") {
          if (s.revert === "SPL") this.win.revertsSpl++;
          else {
            this.win.revertsOther++;
            this.fail(`${s.status} ${s.revert ? `(${String(s.revert).slice(0, 80)})` : ""} tx ${s.txid ?? "?"}`.trim());
          }
        }
        break;
      }
      case "recon": {
        const r = e as Recon;
        const off = Math.abs(r.bot_minus_chain_usdc) > 1 || Math.abs(r.bot_minus_chain_whbar) > 20;
        this.reconStreak = off ? this.reconStreak + 1 : 0;
        break;
      }
      case "feed_err":
      case "mirror_err":
        this.win.feedErrors++;
        break;
    }
  }

  private fail(msg: string) {
    if (this.win.failures.length < 10) this.win.failures.push(msg);
    this.newFailures.push(msg);
  }

  flags(now: number): Flags {
    const stopped = this.lastHb?.stopped ?? "";
    const last10 = this.hbs.slice(-10);
    return {
      harbSilent: this.lastHbAt > 0 ? now - this.lastHbAt > 180 : now - this.win.since > 300,
      binanceStuck: last10.length >= 10 && last10.every((h) => h.R === last10[0].R),
      poolStuck: (this.lastHb?.pool_age_s ?? 0) > 900,
      reconMismatch: this.reconStreak >= 3,
      failureStop: stopped.startsWith("unexpected failure"),
      intentionalStop: /^(stop:|fee cap|kill file)/.test(stopped) ? stopped : null,
      nonPriceLimitFailures: this.win.revertsOther + this.win.sendErrors + this.win.recordErrors,
    };
  }

  /** Compact numbers for the LLM and the public log. */
  snapshot(now: number) {
    const h = this.lastHb;
    const w = this.win;
    return {
      minutes: Math.round((now - w.since) / 60),
      takes: w.takes,
      fills: w.fills,
      volumeUsd: round(w.fillUsd, 0),
      edgeVsFairUsd: round(w.edgeUsd, 2),
      gasHbar: round(w.gasHbar, 3),
      blockedByCap: w.blocked,
      priceLimitMisses: w.revertsSpl,
      otherFailures: w.revertsOther + w.sendErrors + w.recordErrors,
      sendErrors: w.sendErrors,
      recordErrors: w.recordErrors,
      feedErrors: w.feedErrors,
      pnlChangeUsd: h && w.pnlStart !== null ? round(h.pnl_vs_start_at_fair - w.pnlStart, 2) : null,
      pnlSinceStartUsd: h ? round(h.pnl_vs_start_at_fair, 2) : null,
      inventoryHbar: h ? Math.round(h.inv) : null,
      usdc: h ? round(h.usdc, 2) : null,
      whbar: h ? Math.round(h.hbar) : null,
      binance: h?.R ?? null,
      pool: h ? round(h.pool, 5) : null,
      stopped: h?.stopped || "",
      failures: w.failures.slice(0, 5),
    };
  }

  /** Start a new review window. */
  roll(now: number) {
    this.win = emptyWindow(now, this.lastHb?.pnl_vs_start_at_fair ?? null);
  }

  takeFills(): Fill[] {
    const f = this.newFills;
    this.newFills = [];
    return f;
  }

  takeFailures(): string[] {
    const f = this.newFailures;
    this.newFailures = [];
    return f;
  }
}

const round = (x: number, d: number) => Math.round(x * 10 ** d) / 10 ** d;
