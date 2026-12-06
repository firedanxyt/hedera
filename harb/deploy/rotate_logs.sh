#!/bin/sh
# Daily (harb-logs.timer): keeps harb's logs from filling the disk while it runs indefinitely.
#  - finished runs (every run dir except the newest live_tok_*): compress logs with zstd
#  - the running run: when a log passes 150 MB, copy it aside compressed and truncate it (harb appends, so it carries on)
#  - supervisor log: same at 50 MB;  compressed pieces older than 60 days are deleted
H=/home/ubuntu/harb
CUR=$(ls -1d $H/runs/live_tok_* 2>/dev/null | sort | tail -n 1)
for d in $H/runs/*/; do
  d=${d%/}
  [ "$d" = "$CUR" ] && continue
  for f in "$d"/*.jsonl "$d"/*.log; do [ -f "$f" ] && nice -n 19 zstd -q -6 --rm "$f"; done
done
cut() { f=$1; lim=$2; [ -f "$f" ] || return 0
  if [ "$(stat -c %s "$f")" -gt "$lim" ]; then p="$f.$(date -u +%Y%m%dT%H%M%SZ)"; cp "$f" "$p" && : > "$f" && nice -n 19 zstd -q -6 --rm "$p"; fi; }
[ -n "$CUR" ] && { cut "$CUR/harb.jsonl" 157286400; cut "$CUR/harb.log" 157286400; }
cut $H/supervisor/harbsup.log 52428800
find $H/runs $H/supervisor -name '*.zst' -mtime +60 -delete
df -h / | tail -n 1
