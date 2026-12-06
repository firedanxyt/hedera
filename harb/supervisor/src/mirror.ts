// The few mirror node reads the supervisor needs.
export type FetchLike = (input: string, init?: RequestInit) => Promise<Response>;

export interface Movements {
  hbar: { account: string; amount: number }[];
  tokens: { token_id: string; account: string; amount: number }[];
}

export class Mirror {
  constructor(
    private base: string,
    private f: FetchLike = (i, init) => fetch(i, init),
  ) {}

  private async get<T>(path: string): Promise<T> {
    const r = await this.f(this.base.replace(/\/$/, "") + path, { headers: { accept: "application/json" } });
    if (!r.ok) throw new Error(`mirror ${r.status} on ${path}`);
    return (await r.json()) as T;
  }

  /** HBAR and token transfers of a transaction ("0.0.1@123.456" or "0.0.1-123-456"). */
  async movements(txId: string): Promise<Movements> {
    const id = txId.includes("@") ? txId.replace("@", "-").replace(/\.(\d+)$/, "-$1") : txId;
    const j = await this.get<{ transactions?: { transfers?: Movements["hbar"]; token_transfers?: Movements["tokens"] }[] }>(`/api/v1/transactions/${id}`);
    const t = j.transactions?.[0];
    return { hbar: t?.transfers ?? [], tokens: t?.token_transfers ?? [] };
  }

  /** Remaining token allowance (smallest units) the owner has given the spender, per token. */
  async tokenAllowances(owner: string, spender: string): Promise<Record<string, number>> {
    const j = await this.get<{ allowances?: { token_id: string; spender: string; amount: number }[] }>(
      `/api/v1/accounts/${owner}/allowances/tokens?spender.id=${spender}&limit=100`,
    );
    const out: Record<string, number> = {};
    for (const a of j.allowances ?? []) if (a.spender === spender) out[a.token_id] = a.amount;
    return out;
  }

  /** HBAR's USD price from the network's own exchange rate (cents per HBAR). */
  async hbarUsd(): Promise<number | null> {
    try {
      const j = await this.get<{ current_rate?: { cent_equivalent: number; hbar_equivalent: number } }>(`/api/v1/network/exchangerate`);
      const r = j.current_rate;
      return r ? r.cent_equivalent / r.hbar_equivalent / 100 : null;
    } catch {
      return null;
    }
  }
}

/**
 * What the payer actually sent in a payment, read back from the chain. The mirror takes a few
 * seconds to see a new transaction, so this retries. USDC comes back in its smallest unit (6 dp).
 */
export async function paymentDebits(mirror: Mirror, txId: string, payer: string, tries = 5, waitMs = 3000): Promise<{ tinybar: number; tokens: Record<string, number> } | null> {
  for (let i = 0; i < tries; i++) {
    try {
      const m = await mirror.movements(txId);
      if (m.hbar.length || m.tokens.length) {
        const mine = m.hbar.filter((t) => t.account === payer).reduce((a, t) => a + t.amount, 0);
        const tokens: Record<string, number> = {};
        for (const t of m.tokens) if (t.account === payer && t.amount < 0) tokens[t.token_id] = (tokens[t.token_id] ?? 0) - t.amount;
        return { tinybar: Math.abs(Math.min(mine, 0)), tokens };
      }
    } catch {
      // not ingested yet
    }
    if (i < tries - 1) await new Promise((r) => setTimeout(r, waitMs));
  }
  return null;
}
