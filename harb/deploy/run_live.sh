#!/bin/sh
# harb live launcher, run by harblive.service. Every launch gets its own run directory; harb's event log and
# text log go there (appended, so the rotation can truncate them), stderr (panics) goes to the journal.
# Cap baseline = WHBAR balance at launch (12-06 restart: 0 WHBAR, 259 USDC). No fee cap; -stop 20 P&L stop.
set -e
H=/home/ubuntu/harb
R=$H/runs/live_tok_$(date -u +%Y%m%dT%H%M%SZ)
mkdir -p "$R"
exec "$H/harb" run -mode live -m 6 -cap 10000 -stop 20 -maxfly 3 -warm 4 -nodes 0.0.36,0.0.18,0.0.15 \
  -arbers "$H/arbers.json" -out "$R/harb.jsonl" >> "$R/harb.log"
