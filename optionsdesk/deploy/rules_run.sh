#!/bin/sh
# ATLAS live-rules sleeve: build what the historical safety screen needs, then
# run it. It never enables a rule and never touches the paper book or the
# autopilot — rules trade only after you list the ones that passed in
# AUTO_RULES in .env and restart the backend.
#
#   cd /root/optionsdesk && sh deploy/rules_run.sh --bg   # start in the background
#   tail -5 /root/optionsdesk/data/rules-run.log          # progress
#
# Steps (each resumable; a re-run skips work already done):
#   1. backfill SPY/IWM option chains + prices from 2010 and QQQ from April
#      2011 (its first months under that name), so the screen covers the 2010
#      flash crash, the 2011 downgrade, 2015-16, Feb 2018 and 2020 (only
#      tickers already in the chain store). Alpha Vantage's IVs before ~2010
#      are placeholders; the IV-history build drops any day whose IVs don't
#      match its option prices.
#   2. build/extend the 30-day IV history from every stored chain
#   3. run the safety screen and ping ntfy with each rule's verdict
# Skip the backfill on a re-run:  SKIP_BACKFILL=1 sh deploy/rules_run.sh --bg
# Other ranges: BACKFILL="SPY:2015-01-02 IWM,QQQ:2016-01-04" sh deploy/rules_run.sh --bg
# ntfy topic: NTFY_TOPIC in /root/optionsdesk/.env (kept out of git).
set -u
SELF="$(cd "$(dirname "$0")" && pwd)/$(basename "$0")"
DIR=/root/optionsdesk
LOG="$DIR/data/rules-run.log"
NTFY_TOPIC="${NTFY_TOPIC:-$(sed -n 's/^NTFY_TOPIC=//p' "$DIR/.env" 2>/dev/null | tail -1 | tr -d "\"'")}"
TOPIC="https://ntfy.sh/${NTFY_TOPIC}"
RUN="docker compose exec -T backend python -m"
BACKFILL="${BACKFILL:-SPY,IWM:2010-01-04 QQQ:2011-04-01}"   # tickers:first-day ...
cd "$DIR" || exit 1

if [ "${1:-}" = "--bg" ]; then
  nohup sh "$SELF" < /dev/null > /dev/null 2>&1 &
  echo "rules run started in the background (pid $!). Progress: tail -5 $LOG"
  exit 0
fi

ts() { date -u '+%F %T UTC'; }
notify() { [ -n "$NTFY_TOPIC" ] || return 0; curl -s -H "Title: $1" -H "Tags: $2" -d "$3" "$TOPIC" > /dev/null 2>&1; }
stop() {
  echo "== RULES RUN STOPPED at $1 (exit $2) $(ts). Re-run: sh deploy/rules_run.sh --bg" >> "$LOG"
  notify "ATLAS: rules run stopped" "warning" "Stopped at $1 (exit $2). Nothing trades. See the end of ~/optionsdesk/data/rules-run.log."
  exit "$2"
}

echo "== rules run start $(ts)" > "$LOG"
if [ "${SKIP_BACKFILL:-0}" != "1" ]; then
  for item in $BACKFILL; do
    tks="${item%%:*}"
    start="${item#*:}"
    echo "== backfill $tks from $start $(ts)" >> "$LOG"
    $RUN optdesk.data.refresh_av --tickers "$tks" --start "$start" \
      --existing-only >> "$LOG" 2>&1 || stop "backfill $tks" $?
  done
fi
echo "== IV history $(ts)" >> "$LOG"
$RUN optdesk.rules.ivhist >> "$LOG" 2>&1 || stop "IV history" $?
echo "== safety screen $(ts)" >> "$LOG"
$RUN optdesk.rules.screen >> "$LOG" 2>&1 || stop "safety screen" $?
echo "== SCREEN_DONE $(ts)" >> "$LOG"
# "R1@v1 PASS: 64 trades (9.1/yr), win 69%, ..." - verdict first, checks dropped
VERDICTS=$(grep -E '^R[0-9]+@v[0-9]+|^PASSED' "$LOG" \
  | sed -E -e 's/^(R[0-9]+@v[0-9]+) [^:]*: (.*) \| .* -> (PASS|FAIL)$/\1 \3: \2/' \
           -e 's/^(R[0-9]+@v[0-9]+): (.*) -> FAIL$/\1 FAIL: \2/' | cut -c1-140)
notify "ATLAS: rules safety screen done" "clipboard" "$VERDICTS
Nothing trades until you add the passing rules to AUTO_RULES."
