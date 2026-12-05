#!/usr/bin/env bash
# Removes DLMM Advisor completely. Touches nothing that belongs to zenobot_alerts.
set -euo pipefail
[ "$(id -u)" = 0 ] || { echo "Run with sudo"; exit 1; }
systemctl disable --now dlmm-advisor 2>/dev/null || true
rm -f /etc/systemd/system/dlmm-advisor.service /usr/local/bin/dlmm-advisor
systemctl daemon-reload
rm -rf /opt/dlmm-advisor /etc/dlmm-advisor
read -r -p "Also delete learned data in /var/lib/dlmm-advisor? [y/N] " a < /dev/tty || a=""
[[ "$a" =~ ^[Yy] ]] && rm -rf /var/lib/dlmm-advisor
id dlmmadv >/dev/null 2>&1 && userdel dlmmadv || true
echo "DLMM Advisor removed."
