#!/bin/sh
# Telegraf [[inputs.exec]] helper: emits the apcaccess fields that inputs.apcupsd
# does not export, in InfluxDB line protocol. Read-only: talks to apcupsd's NIS
# port (127.0.0.1:3551) exactly like apcaccess does; never touches the UPS USB device.
#
#   apcaccess        numeric fields (Prometheus: apcaccess_<field>)
#   apcaccess_info   text fields as tags, value 1 (Prometheus: apcaccess_info_present)

set -u
out=$(@PREFIX@/sbin/apcaccess -u -h 127.0.0.1:3551 2>/dev/null) || exit 1
[ -n "$out" ] || exit 1

# apcaccess prints "%-9s: %s" - key in columns 1-9, value from column 12.
get() {
  printf '%s\n' "$out" | awk -v k="$1" '{
    key = substr($0, 1, 9); sub(/ +$/, "", key)
    if (key == k) { v = substr($0, 12); sub(/ +$/, "", v); print v; exit }
  }'
}
num() {
  v=$(get "$1"); v=${v%% *}
  case "$v" in ''|*[!0-9.-]*) return ;; esac
  printf '%s' "$v"
}
epoch() {
  v=$(get "$1")
  case "$v" in
    [0-9][0-9][0-9][0-9]-*) date -j -f '%Y-%m-%d %H:%M:%S %z' "$v" +%s 2>/dev/null ;;
  esac
}
esc() { printf '%s' "$1" | sed -e 's/\\/\\\\/g' -e 's/,/\\,/g' -e 's/=/\\=/g' -e 's/ /\\ /g'; }

now=$(date +%s)
fields=""
add() { [ -n "$2" ] && fields="${fields:+$fields,}$1=$2"; }

d=$(epoch DATE);      [ -n "$d" ] && add last_update_age_seconds "$((now - d))"
s=$(epoch STARTTIME); [ -n "$s" ] && add daemon_uptime_seconds "$((now - s))"
x=$(epoch XONBATT);   [ -n "$x" ] && add last_on_battery_time_ms "$((x * 1000))"
x=$(epoch XOFFBATT);  [ -n "$x" ] && add last_off_battery_time_ms "$((x * 1000))"

add output_current_amps          "$(num OUTCURNT)"
add load_apparent_percent        "$(num LOADAPNT)"
add nominal_apparent_power_va    "$(num NOMAPNT)"
add nominal_output_voltage       "$(num NOMOUTV)"
add shutdown_at_battery_percent  "$(num MBATTCHG)"
add shutdown_at_runtime_minutes  "$(num MINTIMEL)"
add shutdown_after_on_battery_seconds "$(num MAXTIME)"
add wake_delay_seconds           "$(num DWAKE)"
add shutdown_delay_seconds       "$(num DSHUTD)"
# Only some UPS models/drivers report these; added when present.
add transfer_high_voltage        "$(num HITRANS)"
add transfer_low_voltage         "$(num LOTRANS)"
add return_charge_percent        "$(num RETPCT)"
add max_input_voltage            "$(num MAXLINEV)"
add min_input_voltage            "$(num MINLINEV)"
add ambient_temp                 "$(num AMBTEMP)"
add humidity_percent             "$(num HUMIDITY)"
add external_batteries           "$(num EXTBATTS)"
add bad_batteries                "$(num BADBATTS)"

la=$(num LOADAPNT); na=$(num NOMAPNT)
[ -n "$la" ] && [ -n "$na" ] && add apparent_power_va "$(awk -v a="$la" -v b="$na" 'BEGIN{printf "%.1f", a*b/100}')"

f=$(get STATFLAG)
case "$f" in
  0x*) f=$((f))
       add calibration "$((f & 0x01 ? 1 : 0))"
       add smart_trim  "$((f & 0x02 ? 1 : 0))"
       add smart_boost "$((f & 0x04 ? 1 : 0))"
       # power_source: 0 mains, 1 on battery for a test (self-test, calibration
       # or a command such as the control panel's), 2 on battery: power cut.
       if [ $((f & 0x10)) -eq 0 ]; then
         ps=0
       else
         case "$(get LASTXFER)" in
           *"self test"*|*"Forced by software"*) ps=1 ;;
           *) ps=2 ;;
         esac
         [ "$(get SELFTEST)" = IP ] && ps=1
         [ $((f & 0x01)) -ne 0 ] && ps=1
       fi
       add power_source "$ps" ;;
esac

base="ups_name=$(esc "$(get UPSNAME)"),serial=$(esc "$(get SERIALNO)")"
[ -n "$fields" ] && printf 'apcaccess,%s %s\n' "$base" "$fields"

tags="$base"
for pair in model:MODEL firmware:FIRMWARE driver:DRIVER mode:UPSMODE cable:CABLE \
            status:STATUS self_test:SELFTEST battery_date:BATTDATE manufacture_date:MANDATE \
            last_transfer:LASTXFER statflag:STATFLAG apcupsd_version:VERSION; do
  v=$(get "${pair#*:}")
  [ -n "$v" ] && tags="$tags,${pair%%:*}=$(esc "$v")"
done
printf 'apcaccess_info,%s present=1\n' "$tags"
