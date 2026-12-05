#!/usr/bin/env bash
# Guard: the advisor must use its OWN Telegram bot, never zenobot's.
# Two programs reading updates with one token would break zenobot's commands.
# Runs as root before every start (systemd ExecStartPre=+) and before every CLI command.
ADV=/etc/dlmm-advisor/env
ZEN=/opt/zenobot_alerts/.env
get() { grep -E "^$2=" "$1" 2>/dev/null | head -1 | cut -d= -f2- | tr -d "\"' \r"; }
a="$(get "$ADV" TELEGRAM_BOT_TOKEN)"
z="$(get "$ZEN" TELEGRAM_BOT_TOKEN)"
[ -z "$a" ] && exit 0
if [ -n "$z" ] && [ "${a%%:*}" = "${z%%:*}" ]; then
  echo "dlmm-advisor: TELEGRAM_BOT_TOKEN in $ADV belongs to zenobot's bot." >&2
  echo "Create a separate bot with @BotFather and put its token there. Not starting." >&2
  exit 1
fi
exit 0
