// Public log on Hedera Consensus Service: every review and incident (with the decision, what
// was done and what the inference cost), and harb's fills. Only harb's key can write to it.
// Each message costs $0.0008, so related facts share one message.
import { TopicCreateTransaction, TopicMessageSubmitTransaction, type Client } from "@hiero-ledger/sdk";

export type Kind = "start" | "review" | "pnl" | "alert" | "fill";

export interface Msg {
  v: 1;
  kind: Kind;
  t: string;
  [k: string]: unknown;
}

export interface Log {
  write(m: Msg): Promise<{ seq: number | null; txId: string | null }>;
}

/**
 * HCS caps a message chunk at 1024 bytes. Shrinks the least useful parts first (long text,
 * extra cost lines, failure details) so every message stays one chunk and keeps its numbers.
 */
export function encode(m: Msg, maxBytes = 1024): string {
  const c: Record<string, unknown> = { ...m };
  const fits = () => Buffer.byteLength(JSON.stringify(c)) <= maxBytes;
  const cut = (k: string, n: number) => {
    if (typeof c[k] === "string" && (c[k] as string).length > n) c[k] = (c[k] as string).slice(0, n);
  };
  const steps: (() => void)[] = [
    () => cut("reason", 200),
    () => cut("note", 120),
    () => cut("detail", 120),
    () => Array.isArray(c.cost) && (c.cost = (c.cost as unknown[]).slice(0, 1)),
    () => Array.isArray(c.triggers) && (c.triggers = (c.triggers as string[]).slice(0, 2).map((t) => String(t).slice(0, 80))),
    () => {
      const st = c.stats as Record<string, unknown> | undefined;
      if (st && Array.isArray(st.failures)) c.stats = { ...st, failures: (st.failures as string[]).slice(0, 1).map((f) => String(f).slice(0, 60)) };
    },
    () => cut("reason", 100),
    () => cut("note", 60),
    () => Array.isArray(c.failures) && (c.failures = (c.failures as unknown[]).slice(0, 2)),
    () => cut("reason", 40),
    () => delete c.note,
    () => delete c.stats,
  ];
  for (const step of steps) {
    if (fits()) break;
    step();
  }
  return JSON.stringify(c);
}

export class HcsLog implements Log {
  constructor(
    private client: Client,
    private topic: string,
  ) {}

  async write(m: Msg) {
    const tx = await new TopicMessageSubmitTransaction().setTopicId(this.topic).setMessage(encode(m)).execute(this.client);
    const r = await tx.getReceipt(this.client);
    return { seq: r.topicSequenceNumber ? Number(r.topicSequenceNumber.toString()) : null, txId: tx.transactionId.toString() };
  }
}

/** Used when no topic is set: prints instead of posting. */
export class ConsoleLog implements Log {
  async write(m: Msg) {
    console.log(`[log] ${encode(m)}`);
    return { seq: null, txId: null };
  }
}

export async function createTopic(client: Client, memo: string): Promise<string> {
  const tx = new TopicCreateTransaction().setTopicMemo(memo);
  if (client.operatorPublicKey) tx.setSubmitKey(client.operatorPublicKey);
  const r = await (await tx.execute(client)).getReceipt(client);
  if (!r.topicId) throw new Error("Topic creation returned no topic ID");
  return r.topicId.toString();
}
