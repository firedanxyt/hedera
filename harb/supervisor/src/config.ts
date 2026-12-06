// Settings from the environment (.env). See .env.example for each one.
import "dotenv/config";
import { homedir } from "node:os";

const home = (p: string) => p.replace(/^~(?=$|\/)/, homedir());
const num = (v: string | undefined, d: number) => (v === undefined || v === "" ? d : Number(v));
const bool = (v: string | undefined, d: boolean) => (v === undefined || v === "" ? d : v.toLowerCase() === "true");

export interface Config {
  network: "mainnet" | "testnet";
  mirrorUrl: string;
  /** The agent's own account (harb's account): it signs HCS messages and pays for inference. */
  account: string;
  keyFile: string;
  /** harb's event log (its -out file). */
  harbLog: string;
  /** harb stops sending when this file exists (it checks every heartbeat). */
  killFile: string;
  /** Optional: the exact command that starts harb. When set, the supervisor runs harb and can restart it. */
  harbCmd?: string;
  /** Watch mode: harb's systemd unit, checked with `systemctl is-active` (alerts only, never restarted). */
  harbUnit?: string;
  hcsTopic?: string;
  llm: { baseUrl?: string; model: string; apiKey?: string; payWithX402: boolean; timeoutMs: number; maxCallsPerDay: number; maxUsdPerDay: number };
  x402: { maxUsdPerPayment: number; maxTinybarPerPayment: bigint; prefer: "hbar" | "usdc" };
  /** Minutes between routine reviews: the model's hourly check that harb is trading normally. Each review is one LLM call. */
  reviewEveryMin: number;
  /** Post every harb fill to HCS (packed several per message). */
  ledgerFills: boolean;
  /** Minutes between fill-ledger posts. */
  fillFlushMin: number;
  allowance: { router: string; usdc: string; whbar: string; topUpUnits: number; minUsdc: number; minWhbar: number };
  maxRestartsPerHour: number;
  /** Log decisions but never act (no kill file, no approvals, no restarts). */
  dryRun: boolean;
}

export function loadConfig(env: NodeJS.ProcessEnv = process.env): Config {
  const network = (env.HEDERA_NETWORK ?? "mainnet").toLowerCase() === "testnet" ? "testnet" : "mainnet";
  return {
    network,
    mirrorUrl: env.MIRROR_URL || (network === "mainnet" ? "https://mainnet-public.mirrornode.hedera.com" : "https://testnet.mirrornode.hedera.com"),
    account: env.HARB_ACCOUNT || "0.0.10976181",
    keyFile: home(env.HARB_KEY_FILE || "~/.hlat_key"),
    harbLog: home(env.HARB_LOG || "harb.jsonl"),
    killFile: home(env.KILL_FILE || "~/harb.stop"),
    harbCmd: env.HARB_CMD || undefined,
    harbUnit: env.HARB_UNIT || undefined,
    hcsTopic: env.HCS_TOPIC_ID || undefined,
    llm: {
      baseUrl: env.LLM_BASE_URL || undefined,
      model: env.LLM_MODEL || "",
      apiKey: env.LLM_API_KEY || undefined,
      payWithX402: bool(env.LLM_PAY_WITH_X402, true),
      timeoutMs: num(env.LLM_TIMEOUT_MS, 45_000),
      maxCallsPerDay: num(env.LLM_MAX_CALLS_PER_DAY, 60),
      maxUsdPerDay: num(env.LLM_MAX_USD_PER_DAY, 0.5),
    },
    x402: {
      maxUsdPerPayment: num(env.X402_MAX_USD_PER_PAYMENT, 0.02),
      maxTinybarPerPayment: BigInt(env.X402_MAX_TINYBAR_PER_PAYMENT || 50_000_000),
      prefer: (env.X402_PAY_IN ?? "hbar").toLowerCase() === "usdc" ? "usdc" : "hbar",
    },
    reviewEveryMin: num(env.REVIEW_EVERY_MIN, 60),
    ledgerFills: bool(env.LEDGER_FILLS, true),
    fillFlushMin: num(env.FILL_FLUSH_MIN, 10),
    allowance: {
      router: env.ROUTER_ID || "0.0.3949434",
      usdc: env.USDC_ID || "0.0.456858",
      whbar: env.WHBAR_ID || "0.0.1456986",
      topUpUnits: num(env.ALLOWANCE_TOPUP_UNITS, 20_000_000),
      minUsdc: num(env.ALLOWANCE_MIN_USDC, 50_000),
      minWhbar: num(env.ALLOWANCE_MIN_WHBAR, 1_000_000),
    },
    maxRestartsPerHour: num(env.MAX_RESTARTS_PER_HOUR, 3),
    dryRun: bool(env.DRY_RUN, false),
  };
}
