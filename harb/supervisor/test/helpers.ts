import { readFileSync } from "node:fs";
import { join } from "node:path";
import { parseLine, type HarbEvent } from "../src/events.js";
import type { Log, Msg } from "../src/hcs.js";

export const slice = (): HarbEvent[] =>
  readFileSync(join(import.meta.dirname, "fixtures/harb-slice.jsonl"), "utf8")
    .split("\n")
    .map(parseLine)
    .filter((e): e is HarbEvent => e !== null);

export class MemLog implements Log {
  msgs: Msg[] = [];
  async write(m: Msg) {
    this.msgs.push(m);
    return { seq: this.msgs.length, txId: null };
  }
}

const NS = 1e9;
export const hb = (t: number, over: Record<string, unknown> = {}): HarbEvent => ({
  kind: "heartbeat",
  t_ns: t * NS,
  R: 0.0515,
  fair: 0.0514,
  pool: 0.0513,
  pool_age_s: 20,
  inv: 5000,
  usdc: 400,
  hbar: 17000,
  pnl_vs_start_at_fair: 1,
  fees: 0.1,
  takes: 3,
  stopped: "",
  ...over,
});

export const sent = (t: number, over: Record<string, unknown> = {}): HarbEvent => ({
  kind: "sent",
  t_ns: t * NS,
  dir: 1,
  txid: `0.0.10976181@${t}.000000001`,
  status: "SUCCESS",
  revert: "",
  d_usdc_raw: -20_000_000,
  d_whbar_raw: 39_000_000_000,
  fee_hbar: 0.235,
  fill_px: 0.0513,
  fill_val_vs_fair: 0.05,
  ...over,
});
