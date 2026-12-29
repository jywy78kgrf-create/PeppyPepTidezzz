#!/bin/sh
# ATLAS: pull fresh option chains + daily prices from Alpha Vantage into the
# desk's stores, then restart research on a clean slate so its first sweep sees
# current markets. Safe to re-run: the importer skips days already stored.
#
#   cd /root/optionsdesk && sh deploy/refresh_run.sh --bg   # start in the background
#   tail -5 /root/optionsdesk/data/refresh.log               # progress
#
# WARNING: a successful run ENDS BY RESETTING THE PAPER BOOK (backed up first),
# so research restarts on the fresh data. For a routine top-up without a reset,
# run the importer directly (see deploy/README.md, "Keeping research data fresh").
#
# Two passes: the main import (each empty/failed day already gets one retry),
# then a sweep that retries whatever is still missing. If the main import
# succeeds it then: backs up the paper state to /root/atlas-state-pre-refresh.tgz,
# clears the autopilot + paper book, restarts the stack, re-enables the
# autopilot, installs a nightly top-up (06:30 UTC Tue-Sat, before the US open;
# it also re-checks the last 14 days for holes), and pings ntfy. If the main
# import stops early, the autopilot is left OFF and ntfy says so.
# ntfy topic: NTFY_TOPIC in /root/optionsdesk/.env (kept out of git).
set -u
SELF="$(cd "$(dirname "$0")" && pwd)/$(basename "$0")"
DIR=/root/optionsdesk
LOG="$DIR/data/refresh.log"
NTFY_TOPIC="${NTFY_TOPIC:-$(sed -n 's/^NTFY_TOPIC=//p' "$DIR/.env" 2>/dev/null | tail -1 | tr -d "\"'")}"
TOPIC="https://ntfy.sh/${NTFY_TOPIC}"
# re-check every trading day from here on (the original dump ends late June
# 2026), so holes from an interrupted or flaky run get filled too.
# Override for a later backfill: FILL_FROM=2027-01-04 sh deploy/refresh_run.sh --bg
FILL_FROM="${FILL_FROM:-2026-06-26}"
IMPORT="docker compose exec -T backend python -m optdesk.data.refresh_av"
# the nightly also extends the live-rules IV history before the restart (a
# failure there never blocks the restart that loads the new chains)
NIGHTLY="30 6 * * 2-6 cd $DIR && $IMPORT --recheck-days 14 > data/refresh-nightly.log 2>&1 && (docker compose exec -T backend python -m optdesk.rules.ivhist >> data/refresh-nightly.log 2>&1; docker compose restart backend >> data/refresh-nightly.log 2>&1)"
cd "$DIR" || exit 1

if [ "${1:-}" = "--bg" ]; then
  nohup sh "$SELF" < /dev/null > /dev/null 2>&1 &
  echo "full refresh running in the background (pid $!). Progress: tail -5 $LOG"
  exit 0
fi

ts() { date -u '+%F %T UTC'; }
notify() { [ -n "$NTFY_TOPIC" ] || return 0; curl -s -H "Title: $1" -H "Tags: $2" -d "$3" "$TOPIC" > /dev/null 2>&1; }

echo "== refresh start $(ts)" > "$LOG"
# no research or trading on half-refreshed data
curl -s -X POST localhost:8080/api/auto/disable > /dev/null 2>&1
$IMPORT --fill-from "$FILL_FROM" >> "$LOG" 2>&1
rc=$?
if [ "$rc" -ne 0 ]; then
  echo "== REFRESH STOPPED (exit $rc) $(ts). Autopilot left OFF; everything fetched is saved. Re-run: sh deploy/refresh_run.sh --bg" >> "$LOG"
  notify "ATLAS: data refresh stopped" "warning" "The Alpha Vantage refresh stopped early (exit $rc). Autopilot is OFF. See the end of ~/optionsdesk/data/refresh.log."
  exit "$rc"
fi

echo "== sweep pass $(ts): one more try at any day still missing" >> "$LOG"
$IMPORT --fill-from "$FILL_FROM" >> "$LOG" 2>&1 \
  || echo "== sweep pass ended with exit $? (the main import is in; continuing)" >> "$LOG"

echo "== import OK $(ts); resetting paper state for a clean research start" >> "$LOG"
docker compose down >> "$LOG" 2>&1
if docker run --rm -v optionsdesk_paperstate:/s -v /root:/b alpine \
     tar czf /b/atlas-state-pre-refresh.tgz -C /s . >> "$LOG" 2>&1; then
  docker run --rm -v optionsdesk_paperstate:/s alpine \
    rm -f /s/autopilot.json /s/paper.json /s/ledger.db >> "$LOG" 2>&1
  echo "== state backed up to /root/atlas-state-pre-refresh.tgz and cleared" >> "$LOG"
else
  echo "== state backup FAILED, so the state was NOT cleared" >> "$LOG"
fi
docker compose up -d >> "$LOG" 2>&1
sleep 30
curl -s -X POST localhost:8080/api/auto/enable | head -c 200 >> "$LOG"
echo "" >> "$LOG"
( crontab -l 2>/dev/null | grep -v 'optdesk.data.refresh_av'; echo "$NIGHTLY" ) | crontab -
echo "== nightly top-up installed: $NIGHTLY" >> "$LOG"
echo "== RESET_DONE $(ts): research restarted on fresh data" >> "$LOG"
notify "ATLAS: fresh data loaded" "white_check_mark" "Alpha Vantage refresh finished. Paper book reset and research restarted on current markets; data now tops up nightly. You'll get a ping when the first strategy promotes."
