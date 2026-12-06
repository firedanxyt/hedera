# harb

harb is a trading agent running on Hedera mainnet with real money. It arbitrages the SaucerSwap V2 USDC/WHBAR pool (0.15% fee) against HBAR's price on Binance. Next to it runs an LLM supervisor that watches harb, fixes what breaks, pays for its own inference over x402, and writes every decision and fill to a public HCS topic.

Built by Michael Hu and Danny for ETHGlobal Agentic Markets.

- Demo video: TODO
- Decision replay (every trade from a Dec 5 run, with the numbers harb decided on): https://claude.ai/artifact/3cKptSqD14zjr89zh1JCe4 (also in [`harb/replay/`](harb/replay))
- Trading account: [0.0.10976181 on HashScan](https://hashscan.io/mainnet/account/0.0.10976181)
- Pool: [0.0.3964804](https://hashscan.io/mainnet/contract/0.0.3964804), router: [0.0.3949434](https://hashscan.io/mainnet/contract/0.0.3949434)
- Supervisor's decision log and ledger (HCS topic): [0.0.10979343](https://hashscan.io/mainnet/topic/0.0.10979343)

## Results

Mainnet, Dec 4 to Dec 6, 2026.

We deposited 25,313 HBAR, worth $1,139 when sent. Right before the drain (Dec 6, 06:11 UTC, see below), the account held:

| Holding | Amount | Value |
|---|---|---|
| USDC | 259.09 | $259.09 |
| WHBAR | 22,535.97 | $1,095.70 |
| HBAR (gas) | ~179.2 | $8.71 |
| **Total** | | **$1,363.50** |

HBAR priced at Binance's $0.04862 that minute.

- **Against deposits: +$225.** Part of that is HBAR rising from about $0.044 to $0.0486.
- **Against holding the same 25,313 HBAR ($1,230.70): +$133.** That's what the trading added.

What harb reported for each run:

| Run started (UTC) | Trades | harb's P&L | Gas |
|---|---|---|---|
| Dec 5 00:36 | 2 | +$0.30 | $0.02 |
| Dec 5 00:50 | 56 | +$3.41 | $0.58 |
| Dec 5 08:34 | 194 | +$31.59 | $1.86 |
| Dec 5 17:19 | 131 | +$139.96 | $1.40 |
| Dec 5 22:59 | 262 | about +$42 at the drain | $1.86 |
| **Total** | **645** | **about +$217** | **$5.72** |

harb's own number (+$217) and the chain's (+$225) agree within a few dollars. Trust the chain number: it comes straight from balances, while harb's is its own estimate.

Dec 5 in more detail (on-chain, to 23:16 UTC):

- 503 swap attempts: 370 filled ($117K traded, median $254). 130 reverted: 91 price-limit misses, 38 out of allowance, 1 other.
- harb was 2.8% of the pool's $4.11M volume that day, 4 to 7% in volatile hours.
- Edge on the strategy fills: +$58.83 measured 5 minutes after each fill, after gas (about 5 bp of volume). Median edge at the fill: 6.5 bp.
- From price tick to consensus: 166 to 220 ms in the 22:59 run. Deciding takes 8 to 46 µs; the rest is signing, the network and consensus.

### The drain

At 12:10:56 AM CT on Dec 6 (06:10:56 UTC) the account approved an allowance that included the WHBAR helper contract (0.0.1456985), the contract that wraps and unwraps WHBAR. 13 seconds later, someone else's transaction went through the helper, used that allowance to unwrap all 22,535.97 WHBAR ($1,095.70) in the account, and sent the HBAR to 0.0.10393273. That took the account from $1,363 to about $267. We revoked the helper allowance at 12:17 AM CT, and harb was trading again by 1:07 AM CT.

The supervisor was running rules-only at the time, with no model. It flagged harb's books as off from the chain about 3 minutes later, but with no model the only thing it could do was `continue`.

Transaction: [0.0.995584-1796537465-659745872](https://hashscan.io/mainnet/transaction/1796537469.946723460)

The results above stop right before the drain. It was a security loss, not a trading loss, so we show it on its own instead of mixing it into the trading numbers.

The lesson: the trading account approves the SaucerSwap router and nothing else. `harb setup -what approve` only approves the router (0.0.3949434), the supervisor's allowance fix only re-approves the router, and the WHBAR-helper approval path is gone from the code. To top up HBAR for gas there's now `harb setup -what gasbuy`, which buys HBAR through the router in one transaction using the router allowance that already exists.

## How harb decides

1. **Outside price.** HBAR/USD from Binance's HBARUSDT trade stream (the mean of the last buyer-initiated and seller-initiated trade prices, both under 30 s old) times Coinbase's USDT-USD.
2. **The pool's normal offset.** The pool doesn't sit exactly at Binance's price; it runs at a steady premium or discount. harb measures it from the swaps of known arbitrage bots (the accounts in `arbers.json`): for each one, the log of (pool price right after the swap / Binance price 0.25 s before consensus). It takes a weighted median over their buys and another over their sells (weights: square root of the dollar size times exp(-age / 3600 s), only swaps at least 3 s old, at least 3 per side) and averages the two. Recomputed every 5 s.
3. **Fair price** = outside price x exp(offset).
4. **When to trade.** With F = 0.15% (pool fee) and m = 6 bp (margin):
   - buy HBAR when pool price < fair x (1 - m) x (1 - F)
   - sell HBAR when pool price > fair x (1 + m) / (1 - F)
5. **How much.** Enough to move the pool back to that price, clipped by the inventory cap (how far WHBAR can move from the starting amount) and by balances.
6. **Only if worth it.** The trade's value at fair, minus gas, must be over $0.03.
7. **Send.** An `exactInputSingle` swap on the SaucerSwap V2 router, signed locally and sent straight to three consensus nodes picked with our latency probe ([`hlat/`](hlat)). Every swap carries a price limit (`sqrtPriceLimitX96`) equal to the take price.

harb sees the pool through the mirror node, which runs 4 to 7 s behind consensus, plus its own landed swaps. A stale view can only cause a miss (the swap reverts and we pay gas, about half a cent), never a fill worse than the limit.

Every decision, send and receipt is written to `harb.jsonl` as one JSON line, along with a heartbeat and a check of harb's books against the chain. The replay page reads that file.

### harb's own stops (live mode)

- `-stop 20`: stops sending if P&L since start (at fair) falls below -$20, fees included
- `-feecap`: optional cap on fees paid since start (off by default, since `-stop` already counts fees)
- kill file: stops if `~/harb.stop` exists
- any failure other than a price-limit miss stops it
- live mode refuses to start without `HARB_LIVE=1`; anything in `setup` refuses without `HARB_SETUP=1`

## The supervisor

The supervisor ([`harb/supervisor/`](harb/supervisor), TypeScript) runs next to harb and reads its log every 2 seconds. It watches for:

- a failure other than a normal price-limit miss
- harb stopping itself after an unexpected failure
- no heartbeat for 3 minutes
- the Binance price frozen for 10 heartbeats
- no pool swap seen for 15 minutes
- harb's books off from the chain (over 1 USDC or 20 WHBAR) 3 checks in a row

When one shows up, it waits 70 s so a burst of events lands in one decision, then works out which actions the facts allow:

| Action | Allowed only when |
|---|---|
| continue | always |
| reapprove | the mirror node shows the router allowance below the minimum |
| restart | the supervisor runs harb, harb died or stopped after a failure, no stop-loss / fee cap / kill file, under 3 restarts this hour |
| reapprove_restart | both of the above |
| stop | a real problem is showing (failure stop, frozen data, books off, 2+ unexpected failures) |

If `continue` is the only allowed action, it logs the alert and doesn't call the model. Otherwise the model picks one of the allowed actions. Anything else it says, or a reply that can't be parsed, becomes `continue`. If the model is down or over budget, a fixed rule fixes a low allowance and nothing else. Once an hour it also does a review: one model call with the hour's numbers and one public log line.

This is built for what actually cost us money. Early Dec 5 (UTC) the router allowance ran out, 38 swaps reverted, and harb didn't trade again for about 40 minutes until someone re-approved and restarted it. The supervisor handles that within a couple of minutes: reapprove_restart, logged on HCS with the transaction.

It pays for inference over x402 from harb's account, in HBAR when the seller accepts it, so harb's trading USDC never changes under it. Each call's cost is priced from what actually left the account and logged with the decision.

What goes on the HCS topic (one JSON object per message, under 1024 bytes):

- `start`: harb or the supervisor started (cap, margin, mode)
- `review`: the hour's fills, volume, edge, gas, P&L change, inventory, the action, who decided (`llm` or `rule`), the reason, and what the call cost
- `alert`: what broke, which actions were allowed, what was chosen, what was done (with the transaction), and the cost
- `fill`: harb's fills, about 12 per message: transaction, direction, amounts, gas, value vs fair

With HashScan for the transactions themselves, anyone can rebuild the books from the topic.

### Why the LLM doesn't touch margin or cap

We replayed 11 days of the pool (Nov 25 to Dec 5: 33,932 swaps, Binance 1-second prices) through harb's take logic. Each day starts with harb-sized capital (~$1,330, split 50/50).

| Setting | Value at trade, 11 days | Days better than what ran |
|---|---|---|
| m 6 bp, cap 10K (what ran) | $564 | |
| m 6 bp, cap 15K (uses all the capital) | $725 | 11 of 11 |
| m 10 bp, cap 10K | $569 | 3 of 11 |
| m 6 bp, LLM picks cap 10K or 15K each hour | $659 | |

- A bigger cap won every day, so it should just be set, not decided.
- A wider margin looked better on Dec 5 alone and lost on most other days. Without Dec 5 it's -$12.
- Letting a model pick the cap each hour gave up $66 against just leaving it at 15K.

So the model handles failures, where judgment helps and the actions are narrow and checkable, and the trading settings stay fixed.

Replay assumptions: 5 s mirror lag, 0.2 s to land, single-range pool math, 0.235 HBAR gas per fill and 0.057 per miss. On Dec 5 the replay matched harb's real results within about 20%.

## Architecture

```mermaid
flowchart LR
  BN["Binance HBARUSDT<br/>trade stream"] --> H
  CB["Coinbase USDT-USD"] --> H
  MN["Hedera mirror node<br/>pool swaps, balances"] --> H
  H["harb (Go)"] -->|"signed swaps with a price limit"| CN["Hedera consensus nodes<br/>(3, picked by latency)"]
  CN --> R["SaucerSwap V2 router<br/>0.0.3949434"]
  R --> P["USDC/WHBAR pool<br/>0.0.3964804"]
  H -->|"one JSON line per event"| L[("harb.jsonl")]
  L --> S["harb-supervisor (TypeScript)"]
  MN --> S
  S -->|"chat call, paid over x402"| LLM["LLM endpoint"]
  S -->|"decisions, costs, fills"| HCS["HCS topic"]
  S -->|"re-approve router, restart, kill file"| H
```

## Economic model

**Where the money comes from.** Other traders push the pool away from the outside price. harb trades it back when the gap is bigger than the fee plus its margin, and keeps the difference. Per trade:

profit = (fair price - price paid) x size - gas

The price paid already includes the 0.15% pool fee, and harb only trades when this comes out over $0.03.

**Costs.**

| Cost | Size |
|---|---|
| Pool fee | 0.15% of each trade, built into the trade rule |
| Gas per filled swap | 0.21 to 0.34 HBAR, about 1.2 cents (Dec 5: $4.28 over 370 fills) |
| Missed swap (price moved first) | about half a cent (Dec 5: $0.67 over 130) |
| Router approval | 2.2 to 2.4 HBAR, rarely needed |
| Supervisor inference | about $0.25 a day (about 25 calls; Claude Haiku 4.5 over Rhizo was $0.0103 a call on Dec 6) |
| HCS log | about $0.05 a day (about 55 messages at $0.0008) |

The supervisor costs about $0.30 a day, or about $0.18 with a review every 2 hours. One outage like Dec 5's (about 40 minutes not trading) is roughly $1.50 of missed edge, so catching one pays for about 5 days of it.

**What it depends on.**

- **Volatility.** More and bigger gaps when HBAR moves. On Dec 5, the most volatile hours earned 13 to 27 bp per dollar traded; overnight harb was 0.2% of the pool's volume.
- **Capital.** Each trade is limited by inventory. On Dec 5, 129 of 309 fills ended with harb at its cap, and through the whole 22:59 run harb sat at the cap in every heartbeat, so it could only trade one way. Using all the capital (`-cap 15000` on ~$1,330) won 11 of 11 days in the replay.
- **Speed.** Other bots chase the same gaps. harb lands about 170 to 220 ms after the price tick.

**Risks.**

- **Inventory.** harb holds HBAR and USDC, so price moves change the account's value either way. That's why we report against holding as well as against deposits.
- **Stale pool view.** The price limit turns a stale view into a cheap miss instead of a bad fill.
- **Approvals.** See the drain. Router only.
- **Downtime.** The supervisor's job.

## Setup

Everything for the bot is in [`harb/`](harb).

### harb

Needs Go and a funded Hedera mainnet account.

1. Build:
   ```bash
   cd harb
   go build -o harb .
   ```
2. Key file: the account's private key on one line, as `ecdsa:<hex>`, `ed25519:<hex>` or DER hex. Default path `~/.hlat_key` (change with `-key`). Never commit it.
   ```bash
   chmod 600 ~/.hlat_key
   ```
3. `arbers.json` is the list of accounts harb treats as arbitrage bots when measuring the pool's offset (made with `beat2.py`).
4. Check the account and the node connections (both free):
   ```bash
   ./harb balance -account 0.0.YOUR_ACCOUNT
   ./harb conncheck -account 0.0.YOUR_ACCOUNT
   ```
5. One-time setup. These spend HBAR, so they need `HARB_SETUP=1`:
   ```bash
   # associate USDC and WHBAR with the account
   HARB_SETUP=1 ./harb setup -account 0.0.YOUR_ACCOUNT -what associate
   # wrap HBAR into WHBAR (-n is HBAR); keep ~200 HBAR unwrapped for gas
   HARB_SETUP=1 ./harb setup -account 0.0.YOUR_ACCOUNT -what wrap -n 12000
   # sell part of the WHBAR for USDC so you start about 50/50 (-n is WHBAR;
   # limit 5 bp under the last pool price, change with SWAP_BP; refuses if the pool is already cheap)
   HARB_SETUP=1 ./harb setup -account 0.0.YOUR_ACCOUNT -what swap -n 6000
   # let the SaucerSwap router, and only the router, pull USDC and WHBAR (-n is whole tokens of each)
   HARB_SETUP=1 ./harb setup -account 0.0.YOUR_ACCOUNT -what approve -n 10000000
   ```
   Later, to top up gas: `HARB_SETUP=1 ./harb setup -what gasbuy -n 20` buys HBAR with 20 USDC (at most 50) through the router at Binance fair or better. It runs a free simulation first and reverts rather than fill worse.
6. Paper trade first (no transactions):
   ```bash
   ./harb run -mode shadow -paper_usdc 300 -paper_hbar 6000
   ```
7. Live:
   ```bash
   HARB_LIVE=1 ./harb run -mode live -account 0.0.YOUR_ACCOUNT -m 6 -cap 6000 -stop 20 -out harb.jsonl
   ```
   - `-cap` is how far WHBAR can move from the start, in HBAR. Starting 50/50, set it to about the WHBAR you hold so harb can use all its capital (we'd run 15000 with ~$1,330).
   - After a restart, pass `-hb0` with the original starting WHBAR so the cap and P&L stay measured from the same start.
   - To stop it cleanly: `touch ~/harb.stop`.

Other commands:

- `./harb calldata-test`: re-encodes a real arber swap call and compares it byte for byte with ours
- `./harb simulate -from 0x... -dir buy|sell -amt RAW -limit PRICE`: a free `eth_call` of our swap on the mirror node
- `./harb nodecost`: what a pool query costs at each node (free)

### Running it on a server

[`harb/deploy/`](harb/deploy) has what we run on our box (Ubuntu, systemd):

- `harblive.service` runs `run_live.sh`, which starts live harb with a fresh run folder (`runs/live_tok_<time>/harb.jsonl`) on every launch. A crash loop stops after 5 starts in an hour.
- `harbsup.service` runs the supervisor and restarts it if it dies.
- `harb-logs.timer` and `rotate_logs.sh` rotate the logs daily.
- `gasbuy_wait.sh` waits until a gas top-up can fill at fair, pauses harb, buys, and restarts harb.

### Supervisor

Needs Node 22 or newer, on the same machine as harb.

```bash
cd harb/supervisor
npm install
cp .env.example .env
```

In `.env`, set `HARB_ACCOUNT`, `HARB_KEY_FILE`, `HARB_LOG` (harb's `-out` file), and `LLM_BASE_URL` / `LLM_MODEL` (any OpenAI-compatible endpoint; Rhizo's base URL and model names are on rhizo.reza.dev). Leave the LLM settings empty to run on rules only. Then:

```bash
npm run cli -- topic:create    # paste the topic ID into HCS_TOPIC_ID in .env
npm run cli -- allowance       # check the router allowance
npm run cli -- review-now      # one review on the log so far; prints the decision, does nothing
npm start
```

That watches a harb you run yourself. To let the supervisor start and restart harb, stop harb and set:

```bash
HARB_LOG=../harb.jsonl
HARB_CMD="cd .. && HARB_LIVE=1 ./harb run -mode live -account 0.0.YOUR_ACCOUNT -m 6 -cap 6000 -hb0 STARTING_WHBAR -out harb.jsonl"
```

then `npm start`. Ctrl-C stops both. `DRY_RUN=true` makes it decide and log without acting. Tests: `npm test` (they include the Dec 5 allowance outage end to end). More in [`harb/supervisor/README.md`](harb/supervisor/README.md).

### Seeing the decisions

- [`harb/replay/`](harb/replay): the replay page from the video. Every trade from the Dec 5 22:59 to 23:40 UTC run, with the fair price, pool price, gap and inventory harb decided on.
  ```bash
  cd harb/replay
  python3 -m http.server 8000
  ```
  Open http://localhost:8000. Keys: 1, 2, 3 switch screens; left and right arrows step through trades; Space plays; T opens settings, where you can load a newer `harb.jsonl`.
- [`harb/viz/`](harb/viz): the live chart we watch on the server (pool price, Binance, fair, take thresholds and harb's trades). `python3 harb/viz/harbviz.py --port 8787` on the bot's machine, then open it through an SSH tunnel.

## Repo layout

```
harb/
  main.go, go.mod, go.sum   the bot
  arbers.json               accounts treated as arbitrage bots
  supervisor/               the LLM supervisor (TypeScript)
  deploy/                   systemd units and launch scripts
  replay/                   decision replay page (the one in the video) and its log
  viz/                      live chart
  export_txs.py             full account transaction export to CSV, reconciles to balances
hlat/                       latency probe used to pick consensus nodes
*.py                        research: pool replays (lp1.py), arber classification (beat2.py),
                            mirror lag, latency, markouts
```

## Prize requirements

- **Setup:** [Setup](#setup)
- **Architecture:** [Architecture](#architecture)
- **How the agent decides:** [How harb decides](#how-harb-decides) and [The supervisor](#the-supervisor)
- **Economic model:** [Economic model](#economic-model)
- **Ledger:** every swap is on [HashScan](https://hashscan.io/mainnet/account/0.0.10976181); decisions, costs and fills are on the HCS topic above
- **Video:** linked at the top

## AI usage

We built this with Claude (Anthropic). Most commits in this repo are co-authored with it, as the history shows, and the replay page and this README were written with it from our logs and on-chain data.

## Team

- Michael Hu
- Danny Jiang

Not affiliated with or endorsed by Hedera, the Hiero project or SaucerSwap.
