#!/bin/bash
# mac-ups-kit health check. Read-only. Exit status 1 if anything failed.
PREFIX="$(brew --prefix 2>/dev/null || echo /opt/homebrew)"
APCACCESS="$PREFIX/sbin/apcaccess"
fails=0
ok()   { printf '  ok    %s\n' "$*"; }
bad()  { printf '  FAIL  %s\n' "$*"; fails=$((fails+1)); }
check() { local what="$1"; shift; if "$@" >/dev/null 2>&1; then ok "$what"; else bad "$what"; fi; }

echo "apcupsd"
check "daemon running (patched build)" pgrep -f /usr/local/sbin/apcupsd-modbusfix
out="$("$APCACCESS" -h 127.0.0.1:3551 2>/dev/null)"
get() { printf '%s\n' "$out" | awk -F': ' -v k="$1" '{sub(/ +$/,"",$1)} $1==k {sub(/ +$/,"",$2); print $2}'; }
if [ -z "$out" ]; then bad "status readable on 127.0.0.1:3551"; else
  ok "status readable on 127.0.0.1:3551"
  case "$(get DRIVER)" in *MODBUS*) ok "driver: $(get DRIVER)";; *) bad "driver is '$(get DRIVER)', expected MODBUS";; esac
  st="$(get STATUS)"
  case "$st" in *COMMLOST*|"") bad "UPS status: '${st:-none}' (USB cable? Modbus enabled on the UPS?)";; *) ok "UPS status: $st";; esac
  [ -n "$(get LINEV)" ] && ok "Modbus data present (LINEV $(get LINEV))" || bad "no LINEV: Modbus not enabled on the UPS front panel?"
  age=$(( $(date +%s) - $(date -j -f '%Y-%m-%d %H:%M:%S %z' "$(get DATE)" +%s 2>/dev/null || echo 0) ))
  [ "$age" -lt 60 ] && ok "last reading ${age}s ago" || bad "last reading ${age}s ago (stale)"
fi
lan=$(ipconfig getifaddr en0 2>/dev/null || ipconfig getifaddr en1 2>/dev/null)
if [ -n "$lan" ]; then
  if nc -z -G 2 "$lan" 3551 >/dev/null 2>&1; then bad "status port reachable from the LAN ($lan:3551)"; else ok "status port closed to the LAN"; fi
fi
if [ -S /var/run/apcupsd.ctl ]; then
  r="$(printf 'status\n' | nc -U -w 25 /var/run/apcupsd.ctl 2>/dev/null)"
  case "$r" in OK*) ok "control socket answers";; *) bad "control socket: '${r:-no reply}' (are you in group admin?)";; esac
else bad "control socket /var/run/apcupsd.ctl missing"; fi
if pgrep -x upsd >/dev/null || brew list --formula nut >/dev/null 2>&1; then bad "NUT present: it competes for the UPS"; else ok "no NUT"; fi

echo "macOS"
check "UPS icon bridge running" pgrep -f ups-macos-bridge/ups-macos-bridge
[ "$(pmset -g | awk '/autorestart/ {print $2}')" = 1 ] && ok "restart after power loss on" || bad "pmset autorestart is off"

echo "graphs and panel"
check "Telegraf metrics (127.0.0.1:9273)" curl -fs http://127.0.0.1:9273/metrics
check "energy counter / control panel (127.0.0.1:9274)" curl -fs http://127.0.0.1:9274/metrics
up=$(curl -fs 'http://127.0.0.1:9090/api/v1/query?query=sum(up)' 2>/dev/null | grep -o '"[0-9]*"\]' | tr -dc 0-9)
[ "$up" = 2 ] && ok "Prometheus scraping both targets" || bad "Prometheus targets up: ${up:-none} of 2"
check "Grafana (127.0.0.1:3000)" curl -fs http://127.0.0.1:3000/api/health

echo
[ "$fails" = 0 ] && echo "All checks passed." || echo "$fails check(s) failed."
[ "$fails" = 0 ]
