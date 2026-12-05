#!/usr/bin/env bash
# Installs DLMM Advisor on the same server as zenobot_alerts WITHOUT touching it:
#   - its own Telegram bot (create it with @BotFather), its own user, folders and service
#   - no Docker, no Caddy, no firewall (ufw) changes, no open ports
#   - nothing under /opt/zenobot_alerts is modified (its .env is only READ to make sure the
#     advisor's token is a DIFFERENT bot, and to suggest your chat id)
# Run from the unpacked folder:  sudo bash deploy/install.sh
set -euo pipefail

APP=/opt/dlmm-advisor
ETC=/etc/dlmm-advisor
DATA=/var/lib/dlmm-advisor
SVC_USER=dlmmadv
ZENO_ENV=/opt/zenobot_alerts/.env
SRC="$(cd "$(dirname "$0")/.." && pwd)"

[ "$(id -u)" = 0 ] || { echo "Run with sudo"; exit 1; }

python3 - <<'PY' || { echo "Python 3.10+ required"; exit 1; }
import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)
PY
# python3-venv is a host package only (zenobot runs in Docker with its own Python)
python3 -c "import venv, ensurepip" 2>/dev/null || { apt-get update -qq && apt-get install -y -qq python3-venv; }

# 1. dedicated unprivileged user, no shell, no home, not in the docker group
id "$SVC_USER" >/dev/null 2>&1 || useradd --system --no-create-home --home-dir "$DATA" --shell /usr/sbin/nologin "$SVC_USER"

# 2. code: owned by root, read-only for the service (it cannot modify itself)
install -d -o root -g root -m 755 "$APP"
rm -rf "$APP/dlmm_advisor"
cp -r "$SRC/dlmm_advisor" "$APP/"
cp "$SRC/requirements.txt" "$APP/"
install -o root -g root -m 755 "$SRC/deploy/check-token.sh" "$APP/check-token.sh"
find "$APP/dlmm_advisor" -type d -exec chmod 755 {} + ; find "$APP/dlmm_advisor" -type f -exec chmod 644 {} +
[ -d "$APP/venv" ] || python3 -m venv "$APP/venv"
"$APP/venv/bin/pip" install -q --upgrade pip
"$APP/venv/bin/pip" install -q -r "$APP/requirements.txt"

# 3. data dir: only the service user
install -d -o "$SVC_USER" -g "$SVC_USER" -m 700 "$DATA"

# 4. config (readable by service group) + secrets (root only; systemd injects them)
install -d -o root -g "$SVC_USER" -m 750 "$ETC"
[ -f "$ETC/config.toml" ] || install -o root -g "$SVC_USER" -m 640 "$SRC/deploy/config.example.toml" "$ETC/config.toml"
if [ ! -f "$ETC/env" ]; then
  install -o root -g root -m 600 "$SRC/deploy/env.example" "$ETC/env"
  ZTOKEN="$(grep -E '^TELEGRAM_BOT_TOKEN=' "$ZENO_ENV" 2>/dev/null | head -1 | cut -d= -f2- || true)"
  ZCHAT="$(grep -E '^CHAT_ID=' "$ZENO_ENV" 2>/dev/null | head -1 | cut -d= -f2- || true)"
  echo "The advisor needs its OWN Telegram bot: in Telegram open @BotFather, send /newbot"
  echo "(e.g. name: DLMM Advisor, username: something_dlmm_bot), then press Start in the new bot."
  TOKEN=""
  while true; do
    read -r -s -p "New bot token (hidden, Enter to skip for now): " TOKEN < /dev/tty || TOKEN=""; echo
    [ -z "$TOKEN" ] && break
    if [[ ! "$TOKEN" =~ ^[0-9]+:[A-Za-z0-9_-]{30,}$ ]]; then echo "  That doesn't look like a bot token."; continue; fi
    if [ -n "$ZTOKEN" ] && [ "${TOKEN%%:*}" = "${ZTOKEN%%:*}" ]; then echo "  That is zenobot's bot. Create a NEW one."; continue; fi
    break
  done
  if [ -n "$TOKEN" ]; then
    read -r -p "Your Telegram chat id [${ZCHAT}]: " CHAT < /dev/tty || CHAT=""
    CHAT="${CHAT:-$ZCHAT}"
    sed -i "s|^TELEGRAM_BOT_TOKEN=.*|TELEGRAM_BOT_TOKEN=${TOKEN}|; s|^TELEGRAM_CHAT_ID=.*|TELEGRAM_CHAT_ID=${CHAT}|" "$ETC/env"
  else
    sed -i 's|^enabled = true|enabled = false|' "$ETC/config.toml"
    echo "  Telegram disabled for now: add the token to $ETC/env and set enabled = true in config.toml."
  fi
  read -r -p "Your PUBLIC Solana wallet address (Enter to fill it in later): " W < /dev/tty || W=""
  [ -n "$W" ] && sed -i "s|^DLMM_WALLET=.*|DLMM_WALLET=${W}|" "$ETC/env"
fi
chmod 600 "$ETC/env"; chown root:root "$ETC/env"

# 5. CLI wrapper: loads secrets as root, then drops to the service user (low priority)
cat > /usr/local/bin/dlmm-advisor <<'SH'
#!/usr/bin/env bash
[ "$(id -u)" = 0 ] || exec sudo "$0" "$@"
/opt/dlmm-advisor/check-token.sh || exit 1
set -a; . /etc/dlmm-advisor/env; set +a
export DLMM_CONFIG=/etc/dlmm-advisor/config.toml PYTHONPATH=/opt/dlmm-advisor
cd /var/lib/dlmm-advisor
exec nice -n 10 setpriv --reuid=dlmmadv --regid=dlmmadv --init-groups /opt/dlmm-advisor/venv/bin/python -m dlmm_advisor "$@"
SH
chmod 755 /usr/local/bin/dlmm-advisor

# 6. service
install -m 644 "$SRC/deploy/dlmm-advisor.service" /etc/systemd/system/dlmm-advisor.service
systemctl daemon-reload
if systemctl is-active --quiet dlmm-advisor; then systemctl restart dlmm-advisor; echo "Service restarted with the new version."; fi

cat <<EOF

Installed. zenobot_alerts was not touched.
Next:
  1. sudo nano $ETC/env            # check DLMM_WALLET (PUBLIC address) and the advisor bot's token
  2. dlmm-advisor doctor           # checks APIs, data formats and coexistence
     dlmm-advisor test-telegram    # you should get a message from the NEW bot
  3. dlmm-advisor learn            # learns from your closed positions (a few minutes)
  4. dlmm-advisor report           # analyses open positions now
  5. sudo systemctl enable --now dlmm-advisor
     journalctl -u dlmm-advisor -f
Remove everything later with:  sudo bash deploy/uninstall.sh
EOF
