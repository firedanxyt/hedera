// Pays for inference per request over x402, from harb's own account, with a hard cap per
// payment, so the monitoring model runs with no account or API key to maintain. With HBAR
// preferred it pays only in HBAR (gas balance), never harb's trading USDC.
// Each payment is reported so it can go on the ledger as a cost.
import type { PrivateKey } from "@hiero-ledger/sdk";
import { decodePaymentResponseHeader, wrapFetchWithPaymentFromConfig } from "@x402/fetch";
import { createClientHederaSigner, HBAR_ASSET_ID } from "@x402/hedera";
import { ExactHederaScheme } from "@x402/hedera/exact/client";
import type { FetchLike } from "./mirror.js";

export interface Payment {
  at: string;
  url: string;
  txId?: string;
}

export interface PaidFetchConfig {
  accountId: string;
  key: PrivateKey;
  network: "mainnet" | "testnet";
  /** Max USD per payment in USDC (or another stablecoin the seller asks for). */
  maxUsdPerPayment: number;
  /** Max tinybars per payment in HBAR. */
  maxTinybarPerPayment: bigint;
  /**
   * Which asset to pay in when the seller takes both. HBAR by default: it comes out of the
   * account's gas balance, so harb's trading USDC (and its books) are never touched.
   */
  prefer?: "hbar" | "usdc";
}

export function createPaidFetch(cfg: PaidFetchConfig, onPayment?: (p: Payment) => void): FetchLike {
  const caip = cfg.network === "mainnet" ? "hedera:mainnet" : "hedera:testnet";
  const signer = createClientHederaSigner(cfg.accountId, cfg.key, { network: caip });
  const prefer = cfg.prefer ?? "hbar";
  const paid = wrapFetchWithPaymentFromConfig(fetch, {
    paymentRequirementsSelector: (_v, reqs) => {
      const hbar = reqs.find((r) => r.asset === HBAR_ASSET_ID);
      const other = reqs.find((r) => r.asset !== HBAR_ASSET_ID);
      // HBAR only when preferred: a USDC payment would come out of harb's trading USDC behind its books
      if (prefer === "hbar") {
        if (!hbar) throw new Error("seller offers no HBAR payment; refusing to pay in another asset");
        return hbar;
      }
      return (other ?? hbar) ?? reqs[0];
    },
    schemes: [{ network: "hedera:*", client: new ExactHederaScheme(signer) }],
    spendControls: {
      maxAmountPerPayment: `$${cfg.maxUsdPerPayment.toFixed(4)}`,
      allowedAssets: [{ network: caip, asset: HBAR_ASSET_ID, maxAmountPerPayment: String(cfg.maxTinybarPerPayment) }],
    },
  });
  return async (input: string, init?: RequestInit) => {
    const res = await paid(input, init);
    const header = res.headers.get("PAYMENT-RESPONSE") ?? res.headers.get("X-PAYMENT-RESPONSE");
    if (header && onPayment) {
      let txId: string | undefined;
      try {
        txId = (decodePaymentResponseHeader(header) as { transaction?: string }).transaction;
      } catch {
        // still record that a payment happened
      }
      onPayment({ at: new Date().toISOString(), url: input, txId });
    }
    return res;
  };
}
