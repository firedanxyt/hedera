import { PrivateKey } from "@hiero-ledger/sdk";
import { describe, expect, it } from "vitest";
import { parseKey } from "../src/key.js";

describe("reading harb's key file formats", () => {
  const ec = PrivateKey.generateECDSA();
  const ed = PrivateKey.generateED25519();
  it.each([
    ["ecdsa:<hex>", `ecdsa:${ec.toStringRaw()}\n`, ec],
    ["ECDSA: 0x<hex>", `ECDSA: 0x${ec.toStringRaw()}`, ec],
    ["ed25519:<hex>", `ed25519:${ed.toStringRaw()}`, ed],
    ["DER", ec.toStringDer(), ec],
    ["DER ed25519", ed.toStringDer(), ed],
    ["bare hex", ec.toStringRaw(), ec],
  ])("%s", (_name, text, want) => {
    expect(parseKey(text).publicKey.toStringRaw()).toBe(want.publicKey.toStringRaw());
  });
});
