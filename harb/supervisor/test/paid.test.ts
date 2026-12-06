// Paying for inference over x402: a stand-in for Rhizo that charges $0.003 in USDC per
// chat call, settled by a stand-in for the Blocky402 facilitator.
import type { AddressInfo } from "node:net";
import { PrivateKey } from "@hiero-ledger/sdk";
import type { FacilitatorClient } from "@x402/core/server";
import { paymentMiddleware, x402ResourceServer } from "@x402/express";
import { ExactHederaScheme } from "@x402/hedera/exact/server";
import express from "express";
import { afterAll, beforeAll, describe, expect, it } from "vitest";
import { loadConfig } from "../src/config.js";
import { decide } from "../src/llm.js";
import type { Mirror } from "../src/mirror.js";
import { createPaidFetch, type Payment } from "../src/payments.js";
import { Supervisor } from "../src/supervisor.js";
import { MemLog } from "./helpers.js";

const AGENT = "0.0.10976181";
const SELLER = "0.0.4444";
const USDC_TESTNET = "0.0.429274";

const settled: unknown[] = [];
let lastAsset: string | undefined;
const facilitator: FacilitatorClient = {
  async getSupported() {
    return {
      kinds: [{ x402Version: 2, scheme: "exact", network: "hedera:testnet", extra: { feePayer: "0.0.7162784" } }],
      extensions: [],
      signers: { "hedera:*": ["0.0.7162784"] },
    };
  },
  async verify(payload) {
    lastAsset = (payload as { accepted?: { asset?: string } }).accepted?.asset;
    return { isValid: true, payer: AGENT };
  },
  async settle() {
    settled.push(1);
    return { success: true, transaction: `${AGENT}@1800000000.00000000${settled.length}`, network: "hedera:testnet", payer: AGENT };
  },
} as FacilitatorClient;

describe("paid inference", () => {
  let base = "";
  let close = () => {};
  beforeAll(async () => {
    const rs = new x402ResourceServer(facilitator).register("hedera:testnet", new ExactHederaScheme());
    const usdc = (amount: string) => ({ accepts: [{ scheme: "exact", network: "hedera:testnet", payTo: SELLER, price: { amount, asset: USDC_TESTNET } }] });
    const app = express();
    const both = { accepts: [usdc("3000").accepts[0], { scheme: "exact", network: "hedera:testnet", payTo: SELLER, price: { amount: "6000000", asset: "0.0.0" } }] };
    app.use(paymentMiddleware({ "POST /v1/chat/completions": usdc("3000"), "POST /pricey/chat/completions": usdc("100000"), "POST /both/chat/completions": both } as never, rs));
    app.post(["/v1/chat/completions", "/pricey/chat/completions", "/both/chat/completions"], (_q, r) => {
      r.json({ choices: [{ message: { content: '{"action":"continue","reason":"normal hour","log":"all good"}' } }] });
    });
    const server = app.listen(0);
    await new Promise((r) => server.once("listening", r));
    base = `http://127.0.0.1:${(server.address() as AddressInfo).port}`;
    close = () => server.close();
  });
  afterAll(() => close());

  const key = PrivateKey.generateECDSA();

  it("pays $0.003 per call from the agent's account and logs the cost from the chain", async () => {
    const payments: Payment[] = [];
    const fetchFn = createPaidFetch({ accountId: AGENT, key, network: "testnet", maxUsdPerPayment: 0.02, maxTinybarPerPayment: 50_000_000n, prefer: "usdc" }, (p) => payments.push(p));
    const c = await decide({ baseUrl: `${base}/v1`, model: "m", fetchFn }, { trigger: "scheduled review" }, ["continue"]);
    expect(c).toMatchObject({ action: "continue", by: "llm" });
    expect(payments).toHaveLength(1);
    expect(payments[0].txId).toMatch(/^0\.0\.10976181@/);

    // The cost line uses what actually left the account, read back from the mirror.
    const cfg = loadConfig({ HEDERA_NETWORK: "testnet", USDC_ID: USDC_TESTNET } as NodeJS.ProcessEnv);
    const mirror = { hbarUsd: async () => 0.05, movements: async () => ({ hbar: [], tokens: [{ token_id: USDC_TESTNET, account: AGENT, amount: -3000 }] }) } as unknown as Mirror;
    const tx = payments[0].txId;
    const sup = new Supervisor({ cfg, read: () => [], log: new MemLog(), mirror, payments });
    sup.usdToday = cfg.x402.maxUsdPerPayment; // the call path charges each payment at its cap when it's made
    const cost = await sup.priceCosts();
    expect(cost).toEqual([{ seller: expect.stringContaining("127.0.0.1"), tx, usd: 0.003, usdc: 0.003, hbar: 0 }]);
    expect(payments).toHaveLength(0);
    expect(sup.usdToday).toBeCloseTo(0.003);
  });

  it("pays in HBAR when the seller takes both, so harb's trading USDC isn't touched", async () => {
    const fetchFn = createPaidFetch({ accountId: AGENT, key, network: "testnet", maxUsdPerPayment: 0.02, maxTinybarPerPayment: 50_000_000n });
    const before = settled.length;
    const c = await decide({ baseUrl: `${base}/both`, model: "m", fetchFn }, {}, ["continue"]);
    expect(c.action).toBe("continue");
    expect(settled.length).toBe(before + 1);
    expect(lastAsset).toBe("0.0.0");
  });

  it("with HBAR preferred, refuses a seller that only takes USDC (harb's trading USDC is never spent)", async () => {
    const fetchFn = createPaidFetch({ accountId: AGENT, key, network: "testnet", maxUsdPerPayment: 0.02, maxTinybarPerPayment: 50_000_000n });
    await expect(decide({ baseUrl: `${base}/v1`, model: "m", fetchFn }, {}, ["continue"])).rejects.toThrow();
  });

  it("refuses to pay more than the cap", async () => {
    const fetchFn = createPaidFetch({ accountId: AGENT, key, network: "testnet", maxUsdPerPayment: 0.02, maxTinybarPerPayment: 50_000_000n });
    await expect(decide({ baseUrl: `${base}/pricey`, model: "m", fetchFn }, {}, ["continue"])).rejects.toThrow(/amount|limit|exceed|spend|max/i);
  });
});
