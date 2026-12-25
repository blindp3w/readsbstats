#!/bin/bash
# Called by notify-telegram@.service with the failed unit name as $1
set -uo pipefail

# Audit-12 #166 — fail loudly and quickly if Telegram envs are missing,
# instead of letting `set -u` blow up on the `${RSBS_TELEGRAM_TOKEN}`
# interpolation deeper in the script (which produces a confusing journal
# line and no actionable error). Use the `:?` parameter expansion so the
# operator sees exactly which env var is missing.
: "${RSBS_TELEGRAM_TOKEN:?RSBS_TELEGRAM_TOKEN not set — failure notification suppressed}"
: "${RSBS_TELEGRAM_CHAT_ID:?RSBS_TELEGRAM_CHAT_ID not set — failure notification suppressed}"

UNIT="${1:?unit name required}"

# parse_mode=HTML: Telegram rejects the whole message with 400 on any unescaped
# `<`, `>` or `&`, and you get no failure alert exactly when you need one.
# Escape `&` first, otherwise it eats the `&amp;` we produce.
html_escape() {
  sed -e 's/&/\&amp;/g' -e 's/</\&lt;/g' -e 's/>/\&gt;/g'
}

# systemctl status exits 3 for failed units; `|| true` keeps the script going.
# Telegram caps a message at 4096 characters (counted after entity parsing),
# and an over-long one is rejected outright (A2612-24). Escaped bytes are never
# fewer than visible characters, so 3500 bytes leaves room for the header.
# Order matters: `head -c` may split a UTF-8 character, which iconv -c drops
# (sed on macOS refuses a split sequence), then sed drops a split entity.
STATUS=$(systemctl status "$UNIT" --no-pager -l 2>&1 \
    | head -30 \
    | html_escape \
    | head -c 3500 \
    | iconv -f UTF-8 -t UTF-8 -c 2>/dev/null \
    | sed -e 's/&[a-z]*$//') || true
UNIT_H=$(printf '%s' "$UNIT" | html_escape)
HOST_H=$(hostname | html_escape)
TEXT="❌ <b>${UNIT_H}</b> failed on <b>${HOST_H}</b>

<pre>${STATUS}</pre>"

# Keep the bot token out of curl's argv (and so out of /proc/<pid>/cmdline):
# the URL line goes into a 0600 temp file read with --config.
CFG=$(mktemp)
chmod 600 "$CFG"
trap 'rm -f "$CFG"' EXIT
printf 'url = "https://api.telegram.org/bot%s/sendMessage"\n' "$RSBS_TELEGRAM_TOKEN" > "$CFG"

# This may be the only alert: a unit that stays stopped fails once, perhaps
# before the router is up again after a power cut. So send again for about
# 20 min (within the unit's TimeoutStartSec), unless Telegram rejects the
# message itself. Failures go to the journal with Telegram's reason (its error
# body, or curl's message; neither contains the token). The script exits 0
# either way, so this unit does not turn failed too.
for DELAY in 10 30 60 120 300 600 ""; do
  if RESP=$(curl -sS -m 20 --connect-timeout 10 --fail-with-body -X POST --config "$CFG" \
      -w '\nhttp_status=%{http_code}\n' \
      -d "chat_id=${RSBS_TELEGRAM_CHAT_ID}" \
      --data-urlencode "text=${TEXT}" \
      -d "parse_mode=HTML" 2>&1); then
    exit 0
  fi
  echo "notify-telegram-failure: Telegram sendMessage failed for ${UNIT}: ${RESP:0:500}" >&2
  if [[ "$RESP" =~ http_status=4 && ! "$RESP" =~ http_status=(408|429) ]]; then
    exit 0
  fi
  [[ -n "$DELAY" ]] && sleep "$DELAY"
done
echo "notify-telegram-failure: giving up on the alert for ${UNIT}" >&2
exit 0
