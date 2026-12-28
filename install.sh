#!/bin/bash
# mac-ups-kit installer: APC Smart-UPS (USB, Modbus) monitoring and shutdown
# for macOS. See README.md. Safe to run again; it reapplies everything.
#
#   ./install.sh                  install / update on this Mac
#   ./install.sh --stage DIR      only render the config files into DIR (no
#                                 Homebrew, no sudo, no services), to preview
#   ./install.sh --skip-build     reuse /usr/local/sbin/apcupsd-modbusfix
#                                 instead of rebuilding it
set -euo pipefail

KIT="$(cd "$(dirname "$0")" && pwd)"
STAGE=""
SKIP_BUILD=0
while [ $# -gt 0 ]; do
  case "$1" in
    --stage) STAGE="$2"; shift 2 ;;
    --skip-build) SKIP_BUILD=1; shift ;;
    -h|--help) sed -n '2,10p' "$0"; exit 0 ;;
    *) echo "unknown option: $1" >&2; exit 2 ;;
  esac
done

APCUPSD_VERSION=3.14.14

say()  { printf '\n==> %s\n' "$*"; }
warn() { printf '!!  %s\n' "$*" >&2; }
die()  { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

# ---- where things go -------------------------------------------------------
if [ -n "$STAGE" ]; then
  PREFIX=/opt/homebrew
  mkdir -p "$STAGE"; ROOT="$(cd "$STAGE" && pwd)"
else
  [ "$(uname -s)" = Darwin ] || die "macOS only"
  [ "$(id -u)" != 0 ] || die "run as your normal user, not with sudo; it asks for sudo when needed"
  command -v brew >/dev/null || die "Homebrew is required: https://brew.sh"
  PREFIX="$(brew --prefix)"
  ROOT=""
fi
ETC="$PREFIX/etc"

# Copy SRC to DST with @PREFIX@/@HOME@ filled in. An existing file that differs
# is kept once as DST.pre-kit so uninstall.sh can put it back.
render() {
  local src="$1" dst="$ROOT$2" mode="${3:-644}" tmp
  mkdir -p "$(dirname "$dst")"
  tmp="$(mktemp)"
  sed -e "s#@PREFIX@#$PREFIX#g" -e "s#@HOME@#$HOME#g" "$KIT/$src" > "$tmp"
  if [ -e "$dst" ] && ! cmp -s "$tmp" "$dst" && [ ! -e "$dst.pre-kit" ]; then
    cp -p "$dst" "$dst.pre-kit"
  fi
  install -m "$mode" "$tmp" "$dst"
  rm -f "$tmp"
}

render_user_files() {
  say "Writing configuration under $ROOT$ETC"
  # apcupsd: Homebrew's default config with our settings on top
  local conf="$ROOT$ETC/apcupsd/apcupsd.conf"
  if [ -n "$STAGE" ]; then
    mkdir -p "$(dirname "$conf")"
    cp "$PREFIX/Cellar/apcupsd/$APCUPSD_VERSION/.bottle/etc/apcupsd/apcupsd.conf" "$conf"
  else
    [ -e "$conf.pre-kit" ] || cp -p "$conf" "$conf.pre-kit"
  fi
  "$PYTHON" -I "$KIT/lib/apply-settings.py" "$KIT/apcupsd/settings.conf" "$conf"
  # Keep the choices made on the panel's shutdown settings page
  local ctl="$ROOT$ETC/apcupsd/apcupsd-control.conf" saved=""
  if [ -e "$ctl" ]; then saved="$(grep -E '^(SHUTDOWN|BATTERYLEVEL|MINUTES|TIMEOUT|OUTLETSOFF) ' "$ctl" || true)"; fi
  render apcupsd/apcupsd-control.conf "$ETC/apcupsd/apcupsd-control.conf"
  if [ -n "$saved" ]; then printf '%s\n' "$saved" >> "$ctl"; fi

  render telegraf/telegraf.conf          "$ETC/telegraf.conf"
  render telegraf/telegraf-apcaccess.sh  "$ETC/telegraf-apcaccess.sh" 755
  render prometheus/prometheus.yml       "$ETC/prometheus.yml"
  render prometheus/prometheus.args      "$ETC/prometheus.args"
  render grafana/grafana.ini             "$ETC/grafana/grafana.ini"
  render grafana/provisioning/datasources/prometheus.yaml "$ETC/grafana/provisioning/datasources/prometheus.yaml"
  render grafana/provisioning/dashboards/ups.yaml         "$ETC/grafana/provisioning/dashboards/ups.yaml"
  render grafana/dashboards/ups.json     "$ETC/grafana/dashboards/ups.json"
  render grafana/dashboards/ups-all.json "$ETC/grafana/dashboards/ups-all.json"

  render panel/ups-panel.py              "$ETC/ups-panel/ups-panel.py" 755
  render bridge/ups-macos-bridge.c       "$ETC/ups-macos-bridge/ups-macos-bridge.c"
  render launchd/local.ups-panel.plist         "$HOME/Library/LaunchAgents/local.ups-panel.plist"
  render launchd/local.ups-macos-bridge.plist  "$HOME/Library/LaunchAgents/local.ups-macos-bridge.plist"
  mkdir -p "$ROOT$PREFIX/var/ups-energy"
}

if [ -n "$STAGE" ]; then
  PYTHON=python3
  render_user_files
  render apcupsd/apcupsd-modbusfix-start  /usr/local/sbin/apcupsd-modbusfix-start 755
  render launchd/org.apcupsd.apcupsd.plist /Library/LaunchDaemons/org.apcupsd.apcupsd.plist
  say "Staged into $ROOT"
  exit 0
fi

# ---- preflight -------------------------------------------------------------
say "Checking this Mac"
xcode-select -p >/dev/null 2>&1 || die "Xcode command-line tools are needed to build apcupsd: run  xcode-select --install"
# Only one program may own the UPS's USB connection. NUT took it over once
# and left the Mac without shutdown protection, so refuse to run next to it.
if brew list --formula nut >/dev/null 2>&1 || pgrep -x upsd >/dev/null || pgrep -f usbhid-ups >/dev/null; then
  die "NUT is installed or running. Remove it first (brew services stop nut; brew uninstall nut): it competes with apcupsd for the UPS."
fi
if ioreg -p IOUSB -w0 -l 2>/dev/null | grep -qi 'American Power Conversion'; then
  echo "APC UPS found on USB."
else
  warn "No APC UPS found on USB. Installing anyway; plug it in before checking."
fi

say "Installing Homebrew packages"
brew install apcupsd telegraf prometheus grafana python
brew pin apcupsd   # the patched daemon is built against this exact version
PYTHON="$PREFIX/bin/python3"

# ---- patched apcupsd ---------------------------------------------------------
BUILD=""
if [ "$SKIP_BUILD" = 1 ]; then
  [ -x /usr/local/sbin/apcupsd-modbusfix ] || die "--skip-build: /usr/local/sbin/apcupsd-modbusfix not found"
else
  say "Building apcupsd $APCUPSD_VERSION with the kit's patch"
  BUILD="$(mktemp -d)"
  "$KIT/apcupsd/build.sh" "$PREFIX" "$BUILD" || die "apcupsd build failed (logs in $BUILD)"
  SRC="$BUILD/apcupsd-$APCUPSD_VERSION"
fi

# ---- user-level files and the UPS icon bridge --------------------------------
render_user_files
say "Building the UPS icon bridge"
clang -O2 -Wall -o "$ETC/ups-macos-bridge/ups-macos-bridge" "$ETC/ups-macos-bridge/ups-macos-bridge.c" \
  -framework IOKit -framework CoreFoundation

# ---- root parts (one sudo prompt) -------------------------------------------
say "Installing the apcupsd daemon (needs your password)"
sudo -v
TMPD="$(mktemp -d)"
sed -e "s#@PREFIX@#$PREFIX#g" "$KIT/apcupsd/apcupsd-modbusfix-start" > "$TMPD/start"
sed -e "s#@PREFIX@#$PREFIX#g" "$KIT/launchd/org.apcupsd.apcupsd.plist" > "$TMPD/plist"
DAEMON=/Library/LaunchDaemons/org.apcupsd.apcupsd.plist
sudo launchctl bootout system/org.apcupsd.apcupsd 2>/dev/null || true
for f in /usr/local/sbin/apcupsd-modbusfix /usr/local/sbin/apcupsd-modbusfix-start "$DAEMON"; do
  if [ -e "$f" ] && [ ! -e "$f.pre-kit" ]; then sudo cp -p "$f" "$f.pre-kit"; fi
done
sudo mkdir -p /usr/local/sbin
if [ -n "$BUILD" ]; then
  sudo install -o root -g wheel -m 755 "$SRC/src/apcupsd" /usr/local/sbin/apcupsd-modbusfix
  rm -rf "$BUILD"
fi
sudo install -o root -g wheel -m 755 "$TMPD/start" /usr/local/sbin/apcupsd-modbusfix-start
sudo install -o root -g wheel -m 644 "$TMPD/plist" "$DAEMON"
rm -rf "$TMPD"
sudo launchctl bootstrap system "$DAEMON"
# Start the Mac again by itself when mains power comes back after a shutdown.
sudo pmset -a autorestart 1

# ---- services -----------------------------------------------------------------
say "Starting services"
for svc in telegraf prometheus grafana; do brew services restart "$svc" >/dev/null; done
for label in local.ups-panel local.ups-macos-bridge; do
  launchctl bootout "gui/$(id -u)/$label" 2>/dev/null || true
  launchctl bootstrap "gui/$(id -u)" "$HOME/Library/LaunchAgents/$label.plist"
done

# Grafana's admin account starts as admin/admin; give it a random password.
PWFILE="$HOME/.grafana-ups-admin-password"
if [ ! -e "$PWFILE" ]; then
  for _ in $(seq 30); do curl -fs http://127.0.0.1:3000/api/health >/dev/null && break; sleep 1; done
  PW="$(openssl rand -base64 18 | tr -d '/+=')"
  if curl -fs -u admin:admin -X PUT -H 'Content-Type: application/json' \
       -d "{\"oldPassword\":\"admin\",\"newPassword\":\"$PW\",\"confirmNew\":\"$PW\"}" \
       http://127.0.0.1:3000/api/user/password >/dev/null; then
    (umask 077; printf '%s\n' "$PW" > "$PWFILE")
    echo "Grafana admin password saved in $PWFILE"
  else
    warn "Grafana admin password not changed (not admin/admin?). Dashboards need no login."
  fi
fi

say "Checking"
sleep 15
"$KIT/check.sh" || true
cat <<EOF

Done.
  Dashboards:    http://127.0.0.1:3000
  Control panel: http://127.0.0.1:9274/control
If the check shows no UPS data: on the UPS front panel, enable Modbus
(Advanced menu > Configuration > Modbus), then run ./check.sh again.
EOF
