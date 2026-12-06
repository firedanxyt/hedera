#!/bin/sh
# One-shot: buy native HBAR gas with $AMT USDC at Binance-fair or better (USER 12-06: "swap some more usdc to hbar").
# Every 15 s a FREE mirror simulation of the exact multicall (minimum = fair); when it passes: pause harb (its USDC book would
# go stale), send (gasbuy re-simulates first, same minimum, so a moved pool reverts instead of filling worse), restart harb.
# Gives up after 12 h. Log: ~/harb/gasbuy_wait.log
AMT=${1:-20}
H=/home/ubuntu/harb
end=$(( $(date +%s) + 43200 ))
while [ "$(date +%s)" -lt "$end" ]; do
  if GASBUY_DRY=1 HARB_SETUP=1 $H/harb.new11 setup -gas 400000 -what gasbuy -n "$AMT" 2>&1 | grep -q "simulation OK"; then
    echo "$(date -u +%FT%TZ) simulation passes: pausing harb and sending"
    sudo systemctl stop harblive
    HARB_SETUP=1 $H/harb.new11 setup -gas 400000 -what gasbuy -n "$AMT" 2>&1
    sudo systemctl start harblive
    echo "$(date -u +%FT%TZ) harb restarted: $(systemctl is-active harblive)"
    exit 0
  fi
  echo "$(date -u +%FT%TZ) pool not cheap enough vs fair; waiting"
  sleep 15
done
echo "$(date -u +%FT%TZ) gave up after 12 h; nothing sent"
