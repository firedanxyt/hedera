// Loads harb's key from its key file. The key is never printed or logged.
// harb's key file holds one of: "ecdsa:<hex>", "ed25519:<hex>", a DER hex string ("302..."),
// or bare hex (tried as ECDSA, then ED25519).
import { readFileSync } from "node:fs";
import { PrivateKey } from "@hiero-ledger/sdk";

export function parseKey(text: string): PrivateKey {
  const s = text.trim().replace(/^0x/i, "");
  const m = /^(ecdsa|secp256k1|ed25519)\s*:\s*(?:0x)?(.+)$/i.exec(s);
  if (m) {
    const kind = m[1].toLowerCase();
    const body = m[2].trim();
    if (body.startsWith("302")) return PrivateKey.fromStringDer(body);
    return kind === "ed25519" ? PrivateKey.fromStringED25519(body) : PrivateKey.fromStringECDSA(body);
  }
  if (s.startsWith("302")) return PrivateKey.fromStringDer(s);
  try {
    return PrivateKey.fromStringECDSA(s);
  } catch {
    return PrivateKey.fromStringED25519(s);
  }
}

export function loadKey(path: string): PrivateKey {
  let text: string;
  try {
    text = readFileSync(path, "utf8");
  } catch {
    throw new Error(`Can't read the key file at ${path}. Set HARB_KEY_FILE to harb's key file.`);
  }
  try {
    return parseKey(text);
  } catch {
    throw new Error(`The key file at ${path} isn't in a format this understands (ecdsa:<hex>, ed25519:<hex> or DER hex).`);
  }
}
