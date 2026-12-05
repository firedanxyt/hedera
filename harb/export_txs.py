#!/usr/bin/env python3
"""Export every transaction touching a Hedera account to CSV (public mirror node), oldest first.
Columns: time (UTC and CT), type, result, payer (us or other), our HBAR / USDC / WHBAR change, fee, HashScan link.
usage: export_txs.py [ACCOUNT] [OUT.csv]"""
import csv, json, sys, time, urllib.request
A = sys.argv[1] if len(sys.argv) > 1 else "0.0.10976181"
OUT = sys.argv[2] if len(sys.argv) > 2 else f"txs_{A}.csv"
M = "https://mainnet-public.mirrornode.hedera.com"; USDC, WH = "0.0.456858", "0.0.1456986"
c0 = json.load(urllib.request.urlopen(urllib.request.Request(f"{M}/api/v1/accounts/{A}?transactions=false", headers={"User-Agent": "export"})))["created_timestamp"]
u = f"/api/v1/transactions?account.id={A}&limit=100&order=asc&timestamp=gte:{c0}"; n = 0  # from account creation
with open(OUT, "w", newline="") as fo:
    w = csv.writer(fo)
    w.writerow(["time_utc", "time_ct", "type", "result", "paid_by_us", "hbar_change", "usdc_change", "whbar_change",
                "fee_hbar", "memo", "transaction_id", "hashscan"])
    while u:
        for k in range(6):
            try:
                d = json.load(urllib.request.urlopen(urllib.request.Request(M + u, headers={"User-Agent": "export"}), timeout=30)); break
            except Exception as e:
                print("retry", k, e, flush=True); time.sleep(1 + k)
        for t in d["transactions"]:
            ts = float(t["consensus_timestamp"]); ours = t["transaction_id"].startswith(A + "-")
            hb = sum(int(z["amount"]) for z in t.get("transfers", []) if z["account"] == A) / 1e8
            tok = lambda tid: sum(int(z["amount"]) for z in t.get("token_transfers", []) if z["account"] == A and z["token_id"] == tid)
            memo = ""
            try:
                import base64; memo = base64.b64decode(t.get("memo_base64") or "").decode("utf-8", "replace")
            except Exception: pass
            w.writerow([time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(ts)), time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(ts - 6 * 3600)),
                        t["name"], t["result"], "yes" if ours else "no", f"{hb:.8f}", f"{tok(USDC) / 1e6:.6f}", f"{tok(WH) / 1e8:.8f}",
                        f"{t['charged_tx_fee'] / 1e8:.8f}" if ours else "0", memo, t["transaction_id"],
                        f"https://hashscan.io/mainnet/transaction/{t['consensus_timestamp']}"])
            n += 1
        print(f"{n} transactions, up to {time.strftime('%m-%d %H:%MZ', time.gmtime(ts)) if d['transactions'] else '-'}", flush=True)
        nx = d.get("links", {}).get("next"); u = nx if nx else None
print("wrote", OUT, n)
