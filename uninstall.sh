#!/bin/bash
# Remove mac-ups-kit and put back what it replaced (the *.pre-kit copies).
#   ./uninstall.sh           keep the graph history and the kWh total
#   ./uninstall.sh --purge   delete those too
# Homebrew packages stay installed; the command to remove them is printed.
set -uo pipefail
PURGE=0; [ "${1:-}" = --purge ] && PURGE=1
PREFIX="$(brew --prefix)"; ETC="$PREFIX/etc"

# Put FILE.pre-kit back if there is one, else delete FILE.
restore() {
  local f="$1" sudo="${2:-}"
  if [ -e "$f.pre-kit" ]; then $sudo mv -f "$f.pre-kit" "$f"; echo "restored $f"
  elif [ -e "$f" ]; then $sudo rm -f "$f"; echo "removed  $f"; fi
}

echo "==> Stopping the panel and the UPS icon bridge"
for label in local.ups-panel local.ups-macos-bridge; do
  launchctl bootout "gui/$(id -u)/$label" 2>/dev/null
  restore "$HOME/Library/LaunchAgents/$label.plist"
done
rm -rf "$ETC/ups-panel" "$ETC/ups-macos-bridge"

echo "==> Removing the patched apcupsd daemon (needs your password)"
sudo launchctl bootout system/org.apcupsd.apcupsd 2>/dev/null
restore /Library/LaunchDaemons/org.apcupsd.apcupsd.plist sudo
restore /usr/local/sbin/apcupsd-modbusfix-start sudo
restore /usr/local/sbin/apcupsd-modbusfix sudo
# Also deletes a stored FileVault key
sudo rm -rf /usr/local/etc/ups-dash /usr/local/libexec/ups-dash /usr/local/sbin/ups-fv-unlock /var/db/ups-dash
[ -e /Library/LaunchDaemons/org.apcupsd.apcupsd.plist ] && sudo launchctl bootstrap system /Library/LaunchDaemons/org.apcupsd.apcupsd.plist 2>/dev/null

echo "==> Restoring configuration"
for f in apcupsd/apcupsd.conf apcupsd/apcupsd-control.conf telegraf.conf telegraf-apcaccess.sh \
         prometheus.yml prometheus.args grafana/grafana.ini \
         grafana/provisioning/datasources/prometheus.yaml grafana/provisioning/dashboards/ups.yaml \
         grafana/dashboards/ups.json grafana/dashboards/ups-all.json; do
  restore "$ETC/$f"
done
brew unpin apcupsd 2>/dev/null
for svc in telegraf prometheus grafana; do brew services stop "$svc" >/dev/null 2>&1; done

if [ "$PURGE" = 1 ]; then
  rm -rf "$PREFIX/var/ups-energy" "$PREFIX/var/prometheus"
  rm -f "$HOME/.grafana-ups-admin-password"
  echo "Deleted the kWh total and the Prometheus history."
fi

cat <<MSG

Done. apcupsd is no longer watching the UPS, so nothing shuts this Mac down
on a power cut until something else does. Unplug and replug the UPS USB cable
so macOS's built-in UPS support can take it over.
To remove the packages too:  brew uninstall apcupsd telegraf prometheus grafana
"Restart after power failure" is still on (pmset autorestart 1).
MSG
