#!/bin/bash
# Installs the parts of the kit that run as root, and restarts apcupsd.
#   sudo bash install-root.sh PREFIX BINARY
# PREFIX is Homebrew's prefix; BINARY is the patched apcupsd to install.
#
# Everything apcupsd runs or loads as root goes where only root can change it:
#   /usr/local/sbin/apcupsd-modbusfix, apcupsd-modbusfix-start, ups-fv-unlock
#   /usr/local/libexec/ups-dash/   the USB libraries, copied from Homebrew
#   /usr/local/etc/ups-dash/       apcupsd.conf and apccontrol, copied from PREFIX
# Only apcupsd-control.conf stays in PREFIX (linked), because the settings page
# writes it; apcupsd takes nothing but checked settings from it.
# If the UPS is not being read again within 90 s, everything is put back.
#
# UPS_STAGE=DIR installs into DIR instead and touches no service (for tests).
set -euo pipefail
PREFIX="$1"; BINARY="$2"; R="${UPS_STAGE:-}"
HERE="$(cd "$(dirname "$0")" && pwd)"
[ -n "$R" ] || [ "$(id -u)" = 0 ] || { echo "run with sudo" >&2; exit 1; }
SBIN=/usr/local/sbin; LIB=/usr/local/libexec/ups-dash; CONF=/usr/local/etc/ups-dash
PLIST=/Library/LaunchDaemons/org.apcupsd.apcupsd.plist
OWN=(-o root -g wheel); [ -z "$R" ] || OWN=()
put() { install ${OWN[@]+"${OWN[@]}"} -m "$1" "$2" "$R$3"; }
st() { "$PREFIX/sbin/apcaccess" -h 127.0.0.1:3551 2>/dev/null || true; }

if [ -z "$R" ] && st | grep -q '^STATUS.*ONBATT'; then
  echo "The UPS is on battery; not touching apcupsd now." >&2; exit 1
fi
W="$(mktemp -d)"; trap 'rm -rf "$W"' EXIT

# ---- prepare everything before changing anything
cp "$BINARY" "$W/apcupsd"
COMPAT="$(otool -L "$W/apcupsd" | awk '/libusb-0\.1/ {print $1}')"
if [ -n "$COMPAT" ]; then
  # Homebrew's libraries can be changed without root, so root must not load them
  [ -e "$COMPAT" ] || COMPAT="$PREFIX/opt/libusb-compat/lib/libusb-0.1.4.dylib"
  cat "$COMPAT" > "$W/libusb-0.1.4.dylib"
  USB1="$(otool -L "$W/libusb-0.1.4.dylib" | awk '/libusb-1\.0/ {print $1}')"
  SRC1="$USB1"; case "$SRC1" in /*) ;; *) SRC1="$PREFIX/opt/libusb/lib/libusb-1.0.0.dylib" ;; esac
  cat "$SRC1" > "$W/libusb-1.0.0.dylib"
  {
    install_name_tool -id "$LIB/libusb-1.0.0.dylib" "$W/libusb-1.0.0.dylib"
    install_name_tool -id "$LIB/libusb-0.1.4.dylib" -change "$USB1" "$LIB/libusb-1.0.0.dylib" "$W/libusb-0.1.4.dylib"
    install_name_tool -change "$(otool -L "$W/apcupsd" | awk '/libusb-0\.1/ {print $1}')" "$LIB/libusb-0.1.4.dylib" "$W/apcupsd"
  } 2>/dev/null
  codesign -f -s - "$W/libusb-1.0.0.dylib" "$W/libusb-0.1.4.dylib" "$W/apcupsd" 2>/dev/null
fi
for f in "$W"/*; do
  if otool -L "$f" | tail -n +2 | awk '{print $1}' | grep -vE "^(/usr/lib/|/System/|$LIB/)"; then
    echo "$f would still load the library above; nothing was changed" >&2; exit 1
  fi
done
sed -E -e "s#^(SCRIPTDIR|PWRFAILDIR)[[:space:]].*#\1 $CONF#" "$PREFIX/etc/apcupsd/apcupsd.conf" > "$W/apcupsd.conf"
grep -q "^SCRIPTDIR $CONF\$" "$W/apcupsd.conf" && grep -q "^PWRFAILDIR $CONF\$" "$W/apcupsd.conf" ||
  { echo "SCRIPTDIR/PWRFAILDIR missing from apcupsd.conf; nothing was changed" >&2; exit 1; }
sed -E -e "s#$PREFIX/etc/apcupsd#$CONF#g" -e "s#^APCUPSD=.*#APCUPSD=$SBIN/apcupsd-modbusfix#" \
  "$PREFIX/etc/apcupsd/apccontrol" > "$W/apccontrol"
cat > "$W/start" <<X
#!/bin/sh
# Starts the patched apcupsd: clear the power-failure flags left by a UPS
# shutdown, then run the daemon.
rm -f $CONF/powerfail $PREFIX/etc/apcupsd/powerfail
rm -f /etc/nologin

exec $SBIN/apcupsd-modbusfix "\$@"
X
cat > "$W/plist" <<X
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
	<key>Label</key><string>org.apcupsd.apcupsd</string>
	<key>ProgramArguments</key>
	<array>
		<string>$SBIN/apcupsd-modbusfix-start</string>
		<string>-f</string>
		<string>$CONF/apcupsd.conf</string>
		<string>-b</string>
	</array>
	<key>UserName</key><string>root</string>
	<key>GroupName</key><string>wheel</string>
	<key>RunAtLoad</key><true/>
	<key>KeepAlive</key><true/>
</dict>
</plist>
X
plutil -lint -s "$W/plist"

# ---- keep what is there now, for the way back
OLD="$W/old"; mkdir -p "$OLD"
FILES=("$SBIN/apcupsd-modbusfix" "$SBIN/apcupsd-modbusfix-start" "$PLIST")
for f in "${FILES[@]}"; do
  if [ -e "$R$f" ]; then
    cp -p "$R$f" "$OLD/$(basename "$f")"
    [ -e "$R$f.pre-kit" ] || cp -p "$R$f" "$R$f.pre-kit"
  fi
done

# ---- install
mkdir -p "$R$SBIN" "$R$(dirname "$PLIST")"
for d in /usr/local/etc /usr/local/libexec "$LIB" "$CONF"; do
  [ -d "$R$d" ] || install -d ${OWN[@]+"${OWN[@]}"} -m 755 "$R$d"
done
if [ -z "$R" ]; then chown root:wheel "$LIB" "$CONF"; chmod 755 "$LIB" "$CONF"; fi
for l in libusb-1.0.0.dylib libusb-0.1.4.dylib; do [ ! -e "$W/$l" ] || put 644 "$W/$l" "$LIB/$l"; done
put 755 "$W/apcupsd" "$SBIN/apcupsd-modbusfix"
put 755 "$W/start" "$SBIN/apcupsd-modbusfix-start"
put 755 "$HERE/ups-fv-unlock" "$SBIN/ups-fv-unlock"
put 644 "$W/apcupsd.conf" "$CONF/apcupsd.conf"
put 755 "$W/apccontrol" "$CONF/apccontrol"
# Not copied: apcupsd's changeme, onbattery etc. They only mail root, and run
# Homebrew's apcaccess as root.
ln -sfh "$PREFIX/etc/apcupsd/apcupsd-control.conf" "$R$CONF/apcupsd-control.conf"
put 644 "$W/plist" "$PLIST"
[ -z "$R" ] || { echo "Staged into $R"; exit 0; }

# ---- restart and check
reload() {
  launchctl bootout system/org.apcupsd.apcupsd 2>/dev/null || true
  for _ in 1 2 3 4 5 6 7 8 9 10; do
    launchctl bootstrap system "$PLIST" 2>/dev/null && return 0; sleep 1
  done
  return 1
}
healthy() {
  local s; s="$(st)"
  grep -q '^STATUS *: ONLINE' <<<"$s" && grep -q '^LINEV' <<<"$s" &&
    printf 'shutdown-settings\n' | nc -U -w 5 /var/run/apcupsd.ctl 2>/dev/null | grep -q '^OK shutdown=.*fvunlock='
}
if reload; then
  for _ in $(seq 30); do
    sleep 3
    if healthy; then echo "OK: apcupsd is running from root-only files and reading the UPS"; exit 0; fi
  done
fi
if [ ! -e "$OLD/apcupsd-modbusfix" ] || [ ! -e "$OLD/$(basename "$PLIST")" ]; then
  echo "apcupsd is not reading the UPS yet. Is Modbus enabled on the UPS? Run check.sh." >&2; exit 1
fi
echo "The new apcupsd is not healthy; putting the previous one back." >&2
for f in "${FILES[@]}"; do [ ! -e "$OLD/$(basename "$f")" ] || install -o root -g wheel -m "$(stat -f %Lp "$OLD/$(basename "$f")")" "$OLD/$(basename "$f")" "$f"; done
reload || true; sleep 15; st | grep -E '^(STATUS|DATE)' || echo "apcupsd is NOT running: the Mac has no UPS protection" >&2
exit 1
