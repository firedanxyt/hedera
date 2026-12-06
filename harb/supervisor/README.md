# harb-supervisor

An LLM supervisor for harb, our lead-lag arb bot on Hedera. harb trades the SaucerSwap V2 USDC/WHBAR pool against Binance's HBAR price. This runs next to it, reads its log, and decides what to do when something breaks. It pays for its own inference over x402 from harb's account and writes every decision, cost and fill to a public HCS topic.

It does not change harb's trading settings. We replayed 11 days of pool data (Nov 25 to Dec 5) and the settings an LLM would tune (margin, cap) did worse when it moved them than when they stayed put. What actually cost money was downtime: early Dec 5 (UTC) the router allowance ran out, 38 trades reverted, and harb didn't trade again for about 40 minutes until someone re-approved it and restarted. That's the job this does.

The model is what makes this monitoring rather than an alarm. Fixed rules detect symptoms (a revert, a frozen price, books off from the chain), but they can't tell a harmless blip from a real incident. The model reads the surrounding numbers, picks the right safe action, and writes down why. On Dec 6 a token approval let another account drain the bot's WHBAR: the rules flagged harb's books off from the chain about 3 minutes later, but the supervisor had no model then, so the only choice it could make was `continue`.

## What it does

Every 2 seconds it reads new lines from harb's log and keeps track of fills, misses, gas, failures and harb's heartbeats. It watches for:

- a failure that isn't a normal price-limit miss (anything but `SPL`)
- harb stopping itself after an unexpected failure
- no heartbeat for 3 minutes
- the Binance price frozen for 10 heartbeats
- no pool swap seen for 15 minutes
- harb's books off from the chain (over 1 USDC or 20 WHBAR) 3 recons in a row

When one of those shows up it waits 70 seconds (so a burst of failures and harb's next heartbeat land in one decision), then works out which actions the facts allow:

| Action | Allowed only when |
|---|---|
| continue | always |
| reapprove | the mirror node shows the router allowance below the minimum |
| restart | the supervisor runs harb (`HARB_CMD` set), harb died or stopped after a failure, no stop-loss / fee cap / kill file, under 3 restarts this hour |
| reapprove_restart | both of the above |
| stop | a real problem is showing (failure stop, frozen data, books off, 2+ unexpected failures) |

If the only allowed action is `continue`, it doesn't call the model at all; it just logs the alert. Otherwise it asks the model to pick one of the allowed actions. Anything else the model says, or a reply it can't parse, becomes `continue`. If the model is down or over budget, a fixed rule takes over: fix a low allowance (and restart after it if allowed), nothing else.

Once an hour (`REVIEW_EVERY_MIN`) it also does a scheduled review: one model call with the hour's numbers, and one public log line. In a normal hour the only allowed action is `continue`, so the review can't do anything harmful; it is the routine health check (are fills beating fair, is P&L moving with price or with something else, is anything failing) and puts the agent's reasoning on the record.

It never touches margin, cap or size, and never restarts harb after an intentional stop.

## What goes on HCS

One topic, written only by harb's key. Every message is one JSON object under 1024 bytes. Each HCS message costs $0.0008, so related facts share a message:

- `start`: the supervisor or harb started (harb's cap, margin, mode)
- `review`: the hour's numbers (fills, volume, edge vs fair, gas, P&L change, inventory), the action, who decided (`llm` or `rule`), the reason, the model's one-line note, what was done (with the transaction if any), and what that model call cost, priced from what actually left the account
- `pnl`: the same numbers when no model is set
- `alert`: what broke, which actions were allowed, what was chosen and by whom, what was done, and what the call cost
- `fill`: harb's fills, about 12 per message: transaction, direction, USDC, WHBAR, gas, value vs fair

With HashScan for the transactions themselves, that's enough for anyone to rebuild the books.

## Costs

- Inference: about 25 calls a day (24 reviews plus a few incidents). On mainnet Claude Haiku 4.5 costs $0.0103 a call (0.21 HBAR, Dec 6), about $0.25 a day; Sonnet 5.5 was $0.0165. Paid in HBAR only. `REVIEW_EVERY_MIN=120` halves it. Capped by `LLM_MAX_CALLS_PER_DAY` and `LLM_MAX_USD_PER_DAY`.
- HCS: about 55 messages a day (24 reviews, about 30 fill messages at harb's current pace, a few alerts) at $0.0008 each, so about $0.05 a day. `LEDGER_FILLS=false` drops it to about $0.02 (every fill is on HashScan anyway).
- Allowance fix: about $0.05, only when needed.

All in, about $0.13 a day. One outage like Dec 5's (about 40 minutes with no trading) is roughly $1.50 of missed edge at harb's average pace, so catching one pays for about 12 days of this. On days with nothing to catch, it's a small cost.

Payments go out in HBAR when the seller takes HBAR, so they come from the gas balance and harb's trading USDC never changes under it.

## Setup

Node 22 or newer, on the same machine as harb.

```bash
npm install
cp .env.example .env
```

In `.env`:

1. `HARB_KEY_FILE` points at harb's key file (default `~/.hlat_key`). Accepted formats: `ecdsa:<hex>`, `ed25519:<hex>`, DER hex, or bare hex. The key is only loaded into memory, never printed.
2. `HARB_LOG` is the file harb writes its JSON lines to.
3. Make the topic and paste the ID into `HCS_TOPIC_ID`:
   ```bash
   npm run cli -- topic:create
   ```
4. Set `LLM_BASE_URL` and `LLM_MODEL` (for Rhizo, from rhizo.reza.dev). Leave them empty to run rules only.
5. Check the router allowance:
   ```bash
   npm run cli -- allowance
   ```
6. Try one review on the log so far. It prints the decision and executes nothing:
   ```bash
   npm run cli -- review-now
   ```

## Running

Watching only (you keep running harb yourself; the supervisor can alert and fix the allowance, not restart):

```bash
npm start
```

Managed (the supervisor starts harb and can restart it). Stop your current harb first, then put your usual command in `.env` with the new cap, for example:

```bash
HARB_CMD="./harb -mode live -m 6 -cap 15000 -hb0 12537.75"
```

and run `npm start`. Ctrl-C stops both. Keep `-hb0` the same so P&L stays measured from the original start.

To try it without acting, set `DRY_RUN=true`: it decides and logs but writes no kill file, sends no approvals and restarts nothing.

To run it under systemd or pm2, run `npm start` from this folder; it reads `.env` from the working directory.

## Tests

```bash
npm test
npm run typecheck
```

38 tests. They use a slice of harb's real log from Dec 5 (14 fills, one price-limit miss, pinned at the cap) and cover: the stats and red flags, which actions are allowed when, reading the model's reply (including a model that picks something it isn't allowed to), the Dec 5 allowance incident end to end (model picks reapprove_restart, approval and restart run, one public message records it), the fallback when the model is down, stop writing harb's kill file, HCS message sizes (a busy review keeps its numbers), following the log file, key formats, and paying for a chat call over x402 against a local stand-in for Rhizo (pays in HBAR when offered, refuses over the cap).

## Files

- `src/watch.ts` reads harb's events, keeps the period's numbers and the red flags
- `src/actions.ts` what each action is allowed to do and when, the allowance approval, running and restarting harb
- `src/llm.ts` the prompt, the model call, reading the reply, the fallback rule
- `src/supervisor.ts` the loop: when to ask, what to log
- `src/ledger.ts` packs fills into messages, prices payments
- `src/hcs.ts`, `src/mirror.ts`, `src/payments.ts`, `src/key.ts`, `src/tail.ts` plumbing
- `src/cli.ts` commands: `run`, `review-now`, `allowance`, `topic:create`
