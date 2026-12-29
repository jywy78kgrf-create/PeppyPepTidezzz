#!/usr/bin/env bash
# ATLAS desk watcher — pings ntfy on first promotion, breaker trip, or desk-down.
# Polls localhost; state-change only (never spams). Run from cron every 15 min:
#   */15 * * * * /root/optionsdesk/deploy/watch.sh
# The ntfy topic is effectively a password (anyone who knows it can read or post
# your alerts), so it lives in /root/optionsdesk/.env as NTFY_TOPIC=..., never in git.
set -u
NTFY_TOPIC="${NTFY_TOPIC:-$(sed -n 's/^NTFY_TOPIC=//p' /root/optionsdesk/.env 2>/dev/null | tail -1 | tr -d "\"'")}"
TOPIC="https://ntfy.sh/${NTFY_TOPIC}"
STATE="/root/optionsdesk/.watch_state"
API="http://localhost:8080/api/auto/status"

notify() {
  [ -n "$NTFY_TOPIC" ] || return 0   # no topic configured: stay quiet
  curl -s -H "Title: $1" -H "Priority: ${3:-default}" -H "Tags: ${4:-bell}" -d "$2" "$TOPIC" >/dev/null 2>&1
}

resp="$(curl -s --max-time 10 "$API" || true)"
[ -z "$resp" ] && { sleep 5; resp="$(curl -s --max-time 10 "$API" || true)"; }

if [ -z "$resp" ]; then
  cur_up=0; cur_promoted=0; cur_breaker=0
else
  cur_up=1
  if echo "$resp" | grep -q '"promoted":\[\]'; then cur_promoted=0; else cur_promoted=1; fi
  if echo "$resp" | grep -q '"tripped":true'; then cur_breaker=1; else cur_breaker=0; fi
fi

last_up=1; last_promoted=0; last_breaker=0
[ -f "$STATE" ] && . "$STATE"

if [ "$cur_up" = 0 ] && [ "$last_up" != 0 ]; then
  notify "ATLAS desk DOWN" "No response from the desk API (localhost:8080). It may have stalled or crashed — SSH in and check docker compose ps." high rotating_light
elif [ "$cur_up" = 1 ] && [ "$last_up" = 0 ]; then
  notify "ATLAS desk back up" "The desk API is responding again." default white_check_mark
fi
if [ "$cur_up" = 1 ]; then
  if [ "$cur_promoted" = 1 ] && [ "$last_promoted" != 1 ]; then
    notify "ATLAS: first strategy promoted" "Research validated a config and the desk is trading again. Pull /api/auto/status to see which." high tada
  fi
  if [ "$cur_breaker" = 1 ] && [ "$last_breaker" != 1 ]; then
    notify "ATLAS breaker TRIPPED" "The daily-loss breaker tripped and autopilot paused trading. SSH in and review." high warning
  fi
fi

if [ "$cur_up" = 1 ]; then
  printf 'last_up=%s\nlast_promoted=%s\nlast_breaker=%s\n' "$cur_up" "$cur_promoted" "$cur_breaker" > "$STATE"
else
  printf 'last_up=%s\nlast_promoted=%s\nlast_breaker=%s\n' "$cur_up" "$last_promoted" "$last_breaker" > "$STATE"
fi
