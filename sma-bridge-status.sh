#!/bin/bash
# Quick health check: sudo sma-bridge-status
echo "=== sma-bridge status ($(date '+%F %T')) ==="
python3 /opt/sma-bridge/sma_bridge.py status
echo
for s in yasdi2mqtt sma-ha-bridge sma-oled; do
  printf '%-15s %s\n' "$s" "$(systemctl is-active "$s" 2>/dev/null)"
done
for s in yasdi2mqtt sma-ha-bridge; do
  echo
  echo "--- last messages of $s ---"
  journalctl -u "$s" -n 12 --no-pager -o cat 2>/dev/null \
    | sed -E 's/\x1b\[[0-9;]*m//g; s/(PASSWORD = ).*/\1(hidden)/'
done
