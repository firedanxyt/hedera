# harb account ledger (0.0.10976181)

`harb_ledger_0.0.10976181.csv` lists every transaction that touched harb's Hedera account, from its creation
(2026-12-04 06:01 UTC) to 2026-12-06 12:28 UTC: 4,666 rows, oldest first, each row with a HashScan link.
It comes from the public mirror node via `../export_txs.py`; rerun that to refresh it.

Columns: time (UTC and CT), type, result, whether harb paid the fee, harb's HBAR / USDC / WHBAR change, fee, memo,
transaction id, HashScan link.

## Reconciliation
The sum of each change column equals the account's balance on the mirror node at export time:
170.54746989 HBAR, 5,286.830385 WHBAR, 0 USDC.

## Costs (network fees paid by harb: 167.10 HBAR total)
| What | Count | Fees (HBAR) |
|---|---|---|
| Router swaps that filled (CONTRACTCALL SUCCESS) | 1,565 | 128.69 |
| Router swaps that reverted at the price limit (CONTRACT_REVERT_EXECUTED) | 284 | 23.73 |
| Allowance approvals (setup) | 5 | 8.60 |
| Small transfers, mostly zero-value (node latency probes) | 2,663 | 3.49 |
| Token association (setup) | 1 | 2.16 |
| HCS topic create + messages | 3 | 0.43 |

x402 inference payments: hourly transfers from harb to 0.0.10976418 (about 0.21 HBAR each, fee paid by the
facilitator 0.0.10571514), each followed by a partial return from 0.0.10976418 (about 0.10 HBAR).

## Money in and out (transactions paid by others)
- Deposits from 0.0.10976174: 1 + 100 + 2,215.12 + 5,000 + 18,019.00 HBAR (12-04 and 12-05).
- 2026-12-06 00:11 CT (06:11 UTC): 22,535.97 WHBAR taken by 0.0.10393273 through the standing allowance to the
  SaucerSwap WHBAR helper (transaction 0.0.995584-1796537465-659745872). The allowance was revoked at 06:17 UTC.
- Rows with 0.00000001 HBAR from 0.0.10231006 are unsolicited dust, not ours.
