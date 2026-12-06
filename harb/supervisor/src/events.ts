// harb's log lines (one JSON object per line, written by harb's emit()). Only the fields the
// supervisor reads are typed; everything else passes through.

export interface HarbEvent {
  kind: string;
  t_ns: number;
  [k: string]: unknown;
}

export interface Heartbeat extends HarbEvent {
  kind: "heartbeat";
  R: number; // Binance mid (USD)
  fair: number;
  pool: number;
  pool_age_s: number;
  inv: number;
  usdc: number;
  hbar: number;
  pnl_vs_start_at_fair: number;
  fees: number;
  takes: number;
  stopped: string;
}

export interface Sent extends HarbEvent {
  kind: "sent";
  dir: number;
  txid?: string;
  status?: string;
  revert?: string;
  d_usdc_raw?: number;
  d_whbar_raw?: number;
  fee_hbar?: number;
  fill_px?: number;
  fill_val_vs_fair?: number;
  err?: string;
}

export interface Recon extends HarbEvent {
  kind: "recon";
  bot_minus_chain_usdc: number;
  bot_minus_chain_whbar: number;
}

export interface Decision extends HarbEvent {
  kind: "decision";
  action?: string;
  dir: number;
}

export const tsec = (e: HarbEvent) => e.t_ns / 1e9;

export function parseLine(line: string): HarbEvent | null {
  const s = line.trim();
  if (!s) return null;
  try {
    const e = JSON.parse(s) as HarbEvent;
    return typeof e.kind === "string" && typeof e.t_ns === "number" ? e : null;
  } catch {
    return null;
  }
}
