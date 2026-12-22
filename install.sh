#!/bin/bash
# Installs sma-bridge on Raspberry Pi OS.
#   sudo bash install.sh          inverters to Home Assistant
#   sudo bash install.sh --oled   the same, plus the OLED screen
# You can run it again at any time, for example after an update.
set -euo pipefail

# Fixed versions of the two projects that talk to the inverters
YASDI_REPO=https://github.com/pkwagner/yasdi.git
YASDI_COMMIT=f5dd3fd39e0a980b95dcd1ecccaa2aab243296cf
Y2M_REPO=https://github.com/pkwagner/yasdi2mqtt.git
Y2M_COMMIT=bfdfd87691d61e92643c5853d7ea887f42b87dab

HERE=$(cd "$(dirname "$0")" && pwd)
OPT=/opt/sma-bridge
ETC=/etc/sma-bridge
SRC=$OPT/src
OLED=0
[ "${1:-}" = "--oled" ] && OLED=1

step() { echo "--- $(date '+%F %T') $*"; }
trap 'echo "!!! Installation failed at line $LINENO. Fix the problem above and run it again."' ERR

[ "$(id -u)" = 0 ] || { echo "Run this with sudo."; exit 1; }

# Settings that are already installed win, so running this again never undoes your changes
if [ -f "$ETC/sma-bridge.conf" ]; then
  CONF_NEW=$ETC/sma-bridge.conf
elif [ -f "$HERE/sma-bridge.conf" ]; then
  CONF_NEW=$HERE/sma-bridge.conf
else
  echo "First copy sma-bridge.conf.example to sma-bridge.conf and fill it in."
  exit 1
fi
if grep -Ev '^[[:space:]]*#' "$CONF_NEW" | grep -q 'FILL_IN'; then
  echo "There is still a FILL_IN value in $CONF_NEW. Fill it in first."
  exit 1
fi

step "installing packages"
export DEBIAN_FRONTEND=noninteractive
PKGS=(git build-essential cmake libcjson-dev libpaho-mqtt-dev libssl-dev
      python3 python3-paho-mqtt libnss-mdns ca-certificates)
[ "$OLED" = 1 ] && PKGS+=(i2c-tools python3-smbus2 python3-pil fonts-dejavu-core)
apt-get -o DPkg::Lock::Timeout=1800 update
apt-get -o DPkg::Lock::Timeout=1800 install -y --no-install-recommends "${PKGS[@]}"

step "copying files"
install -d "$OPT" /var/lib/sma-bridge/devices
install -d -m 0700 "$ETC"
if [ "$CONF_NEW" != "$ETC/sma-bridge.conf" ]; then
  install -m 0600 "$CONF_NEW" "$ETC/sma-bridge.conf"
fi
install -m 0755 "$HERE/sma_bridge.py" "$HERE/sma_oled.py" "$OPT/"
install -m 0755 "$HERE/sma-bridge-status.sh" /usr/local/bin/sma-bridge-status

fetch() { # url commit folder
  rm -rf "$3"
  git clone -q "$1" "$3"
  git -C "$3" checkout -q "$2"
}
step "downloading YASDI and yasdi2mqtt"
install -d "$SRC"
fetch "$YASDI_REPO" "$YASDI_COMMIT" "$SRC/yasdi"
fetch "$Y2M_REPO" "$Y2M_COMMIT" "$SRC/yasdi2mqtt"

step "building YASDI (slow on an old Pi)"
BUILD=$SRC/yasdi/projects/generic-cmake/build
cmake -S "$SRC/yasdi/projects/generic-cmake" -B "$BUILD" -DYASDI_DEBUG_OUTPUT=0
cmake --build "$BUILD"
cmake --install "$BUILD"
ldconfig

step "building yasdi2mqtt"
make -C "$SRC/yasdi2mqtt" YASDI_PATH="$SRC/yasdi"
systemctl stop yasdi2mqtt.service 2>/dev/null || true
install -m 0755 "$SRC/yasdi2mqtt/yasdi2mqtt" /usr/local/bin/yasdi2mqtt

step "installing services"
install -m 0644 "$HERE/systemd/yasdi2mqtt.service" "$HERE/systemd/sma-ha-bridge.service" /etc/systemd/system/
systemctl daemon-reload
systemctl enable yasdi2mqtt.service sma-ha-bridge.service
systemctl restart yasdi2mqtt.service sma-ha-bridge.service

REBOOT=0
if [ "$OLED" = 1 ]; then
  step "installing the OLED screen"
  CFG=/boot/firmware/config.txt
  [ -f "$CFG" ] || CFG=/boot/config.txt
  if ! grep -Eq '^[[:space:]]*dtparam=i2c_arm=on' "$CFG"; then
    printf '\n[all]\ndtparam=i2c_arm=on\n' >> "$CFG"
    REBOOT=1
  fi
  echo i2c-dev > /etc/modules-load.d/i2c-dev.conf
  modprobe i2c-dev 2>/dev/null || true
  ln -sf "$OPT/sma_oled.py" /usr/local/bin/sma-oled
  install -m 0644 "$HERE/systemd/sma-oled.service" /etc/systemd/system/
  systemctl daemon-reload
  systemctl enable sma-oled.service
  [ "$REBOOT" = 1 ] || systemctl restart sma-oled.service
fi

step "DONE"
echo "Check it with: sudo sma-bridge-status"
if [ "$REBOOT" = 1 ]; then
  echo "I2C was switched on for the screen. Reboot now: sudo reboot"
  echo "After that: sudo sma-oled scan   and   sudo sma-oled test"
fi
