// Turns harb's fills and the supervisor's own costs into compact HCS ledger lines, so anyone
// can rebuild the agent's books from the topic plus HashScan.
import type { Fill } from "./watch.js";

/** One fill as a short array: [tx (without the account prefix), dir, usdc, whbar, gas hbar, value vs fair usd]. */
export function compactFill(f: Fill, account: string): [string, number, number, number, number, number | null] {
  const tx = f.txid.startsWith(account + "@") ? f.txid.slice(account.length + 1) : f.txid;
  return [tx, f.dir, r(f.usdc, 4), r(f.hbar, 4), r(f.feeHbar, 5), f.valVsFair === undefined ? null : r(f.valVsFair, 4)];
}

/** Packs fills into as few messages as fit under the HCS size limit. */
export function packFills(fills: Fill[], account: string, header: Record<string, unknown>, maxBytes = 1000): Record<string, unknown>[] {
  const msgs: Record<string, unknown>[] = [];
  let cur: ReturnType<typeof compactFill>[] = [];
  const size = (rows: unknown[]) => Buffer.byteLength(JSON.stringify({ ...header, cols: COLS, rows }));
  for (const f of fills) {
    const row = compactFill(f, account);
    if (cur.length && size([...cur, row]) > maxBytes) {
      msgs.push({ ...header, cols: COLS, rows: cur });
      cur = [];
    }
    cur.push(row);
  }
  if (cur.length) msgs.push({ ...header, cols: COLS, rows: cur });
  return msgs;
}

export const COLS = ["tx", "dir", "usdc", "whbar", "gas_hbar", "edge_usd"];

/** USD cost of a payment from what actually left the account. */
export function paymentUsd(debits: { tinybar: number; tokens: Record<string, number> }, usdcId: string, hbarUsd: number | null): number | null {
  const usdc = (debits.tokens[usdcId] ?? 0) / 1e6;
  if (debits.tinybar === 0) return usdc;
  if (hbarUsd === null) return null;
  return usdc + (debits.tinybar / 1e8) * hbarUsd;
}

const r = (x: number, d: number) => Math.round(x * 10 ** d) / 10 ** d;
