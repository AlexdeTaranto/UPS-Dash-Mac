#!@PREFIX@/bin/python3
"""
ups-panel: energy counter and control panel for the apcupsd-managed UPS.

Energy: every 5 s it reads apcupsd over its NIS port with apcaccess
(read-only), takes real power = LOADPCT x NOMPOWER / 100, and adds power x
elapsed time to a running total. Readings flagged COMMLOST or older than
MAX_AGE are not counted, nor are gaps longer than MAX_GAP (Mac asleep, service
stopped), so the total errs low rather than guessing.

Controls: commands go to apcupsd's control socket (CONTROLSOCKET in
apcupsd-control.conf, patched apcupsd only). apcupsd runs them on its own UPS thread,
so it keeps monitoring and protecting the Mac throughout.

HTTP on 127.0.0.1:9274:
  GET  /metrics            Prometheus metrics (job "ups_energy")
  GET  /reset, POST /reset energy counter reset (confirm page)
  GET  /control            control panel
  GET  /control/<action>   confirm page for one action
  POST /control/<action>   run it
  GET  /shutdown           who shuts the Mac down on battery, and at what limits
  POST /shutdown           save them (apcupsd-control.conf and macOS's UPS limits)

POSTs need the page's form token (and a same-origin Origin header when the
browser sends one), so another website cannot trigger anything.
"""
import html
import json
import os
import re
import secrets
import signal
import socket
import subprocess
import sys
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs

APCACCESS = ["@PREFIX@/sbin/apcaccess", "-u", "-h", "127.0.0.1:3551"]
CONTROL_SOCKET = "/var/run/apcupsd.ctl"
CONTROL_CONF = "@PREFIX@/etc/apcupsd/apcupsd-control.conf"
SETTINGS_SECS = 30  # how often the shutdown settings are re-read for /metrics
LISTEN = ("127.0.0.1", 9274)
STATE_FILE = "@PREFIX@/var/ups-energy/state.json"
GRAFANA_PORT = 3000
DASHBOARD_PATH = "/d/ups-power"
POLL_SECS = 5
MAX_AGE = 150   # seconds; same limit as ups-macos-bridge
MAX_GAP = 60    # seconds between samples beyond which the interval is skipped
SAVE_SECS = 60
OFF_DELAY = 120  # seconds the UPS waits before cutting power (Mac shutdown time)
F_COMMLOST = 0x100
FORM_TOKEN = secrets.token_urlsafe(24)

lock = threading.Lock()
state = {"total_wh": 0.0, "baseline_wh": 0.0, "reset_at": None, "started_at": None}
live = {"watts": None, "ok": False, "last_sample": None, "reason": "starting"}


def log(msg):
    print(f"{datetime.now():%Y-%m-%d %H:%M:%S} {msg}", file=sys.stderr, flush=True)


# ---------------------------------------------------------------- energy

def load_state():
    try:
        with open(STATE_FILE) as f:
            saved = json.load(f)
        for k in state:
            if k in saved:
                state[k] = saved[k]
        log(f"loaded state: total {state['total_wh']:.1f} Wh, "
            f"since reset {state['total_wh'] - state['baseline_wh']:.1f} Wh")
    except FileNotFoundError:
        now = time.time()
        state["reset_at"] = state["started_at"] = now
        log("no saved state, starting from zero")
        save_state()


def save_state():
    os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, STATE_FILE)


def apcaccess_fields():
    try:
        out = subprocess.run(APCACCESS, capture_output=True, text=True, timeout=5).stdout
    except (subprocess.TimeoutExpired, OSError):
        return {}
    fields = {}
    for line in out.splitlines():
        if len(line) > 11 and line[9] == ":":
            fields[line[:9].strip()] = line[11:].strip()
    return fields


def read_ups():
    """Return (watts, None) or (None, reason)."""
    fields = apcaccess_fields()
    if not fields:
        return None, "apcaccess failed"
    try:
        flags = int(fields["STATFLAG"], 16)
        load = float(fields["LOADPCT"].split()[0])
        nom = float(fields["NOMPOWER"].split()[0])
        date = datetime.strptime(fields["DATE"], "%Y-%m-%d %H:%M:%S %z").timestamp()
    except (KeyError, ValueError, IndexError):
        return None, "apcupsd reply missing STATFLAG/LOADPCT/NOMPOWER/DATE"
    if flags & F_COMMLOST:
        return None, "apcupsd reports COMMLOST"
    if time.time() - date > MAX_AGE:
        return None, "UPS data too old"
    return load * nom / 100.0, None


# ---------------------------------------------------------------- shutdown settings
# Limits are ints, or None for off. Durations are in minutes, as on the page.

settings_cache = {"text": ""}
save_lock = threading.Lock()


def apcupsd_settings():
    """apcupsd's settings in use; "switchable" is False with an apcupsd build
    that has no shutdown-settings command."""
    ok, msg = control("shutdown-settings", timeout=5)
    if ok:
        v = dict(kv.split("=", 1) for kv in msg.split())
        def lim(k):
            n = int(v[k])
            return n if n > 0 else None
        secs = lim("timeout")
        return {"switchable": True, "enabled": v["shutdown"] == "on", "battery": lim("battery"),
                "minutes": lim("minutes"), "after": secs and max(1, round(secs / 60)),
                "outlets_off": v["outletsoff"] == "on" if "outletsoff" in v else None,
                "fv_unlock": v["fvunlock"] == "on" if "fvunlock" in v else None,
                "fv_key": v.get("fvkey") == "yes"}
    f = apcaccess_fields()
    def num(k):
        try:
            n = int(float(f[k].split()[0]))
        except (KeyError, ValueError, IndexError):
            return None
        return n if n > 0 else None
    secs = num("MAXTIME")
    return {"switchable": False, "enabled": True, "battery": num("MBATTCHG"),
            "minutes": num("MINTIMEL"), "after": secs and max(1, round(secs / 60)), "outlets_off": None,
            "fv_unlock": None, "fv_key": False, "error": msg}


def pmset(*args):
    try:
        return subprocess.run(["/usr/bin/pmset", "-g", *args], capture_output=True,
                              text=True, timeout=5).stdout
    except (subprocess.TimeoutExpired, OSError):
        return ""


def macos_settings():
    """macOS's UPS limits, and whether macOS can see the UPS at all."""
    vals = {}
    for m in re.finditer(r"^\s*(halt\w+)\s+(on|off)\s+(-?\d+)", pmset("ups"), re.M):
        n = int(m[3])
        vals[m[1]] = n if m[2] == "on" and n > 0 else None
    return {"known": len(vals) == 3, "battery": vals.get("haltlevel"),
            "after": vals.get("haltafter"), "minutes": vals.get("haltremain"),
            "visible": bool(re.search(r"^\s*-.*present: true", pmset("ps"), re.M))}


def refresh_settings_metrics():
    apc, mac = apcupsd_settings(), macos_settings()
    use = apc if apc["enabled"] else mac
    out = []
    for name, helptext, v in (
        ("ups_shutdown_by_apcupsd", "1 if apcupsd shuts the Mac down on battery, 0 if it is left to macOS.",
         int(apc["enabled"])),
        ("ups_outlets_off_after_shutdown", "1 if the UPS turns its outlets off after a power-cut shutdown, "
         "until mains returns, so the Mac starts again.", int(bool(apc["outlets_off"]))),
        ("ups_macos_sees_ups", "1 if macOS currently sees the UPS (needed for macOS to shut down).",
         int(mac["visible"])),
        ("ups_shutdown_battery_percent", "Battery limit in use, percent; -1 = off.", use["battery"]),
        ("ups_shutdown_runtime_minutes", "Runtime-left limit in use, minutes; -1 = off.", use["minutes"]),
        ("ups_shutdown_after_minutes", "Time-on-battery limit in use, minutes; -1 = off.", use["after"]),
    ):
        out += [f"# HELP {name} {helptext}", f"# TYPE {name} gauge", f"{name} {-1 if v is None else v}"]
    with lock:
        settings_cache["text"] = "\n".join(out) + "\n"


def write_control_conf(new):
    """Replace the shutdown keys in apcupsd-control.conf, keep everything else.
    Returns the previous content."""
    with open(CONTROL_CONF) as f:
        old = f.read()
    keep = [l for l in old.splitlines()
            if not l.split() or l.split()[0].upper() not in new]
    replace_file(CONTROL_CONF, "\n".join(keep + [f"{k} {v}" for k, v in new.items()]) + "\n")
    return old


def replace_file(path, text):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)


# form field: (label, min, max, unit)
LIMITS = {
    "battery": ("Battery charge falls to", 5, 95, "%"),
    "minutes": ("Runtime left falls to", 1, 240, "min"),
    "after": ("Time on battery reaches", 1, 240, "min"),
}


def parse_limits(form, who, label):
    out = {}
    for key, (text, lo, hi, unit) in LIMITS.items():
        raw = form.get(f"{who}_{key}", "").strip()
        if not raw:
            out[key] = None
        elif raw.isascii() and raw.isdigit() and lo <= int(raw) <= hi:
            out[key] = int(raw)
        else:
            raise ValueError(f"{label}: “{text}” must be {lo}–{hi} {unit}, or empty for off.")
    return out


def save_shutdown(form):
    """Apply the form. Returns (ok, message)."""
    owner = form.get("owner")
    if owner not in ("apcupsd", "macos"):
        return False, "Choose who shuts the Mac down."
    try:
        apc_new = parse_limits(form, "apc", "apcupsd")
        mac_new = parse_limits(form, "mac", "macOS")
    except ValueError as e:
        return False, f"{e} Nothing was changed."
    if not any((apc_new if owner == "apcupsd" else mac_new).values()):
        return False, ("The one in charge needs at least one limit, or nothing would shut the Mac "
                       "down before the battery runs out. Nothing was changed.")
    apc, mac = apcupsd_settings(), macos_settings()
    if not apc["switchable"]:
        return False, f"The running apcupsd can't change these settings ({apc['error']}). Nothing was changed."
    if owner == "macos" and not mac["visible"]:
        return False, ("macOS can't see the UPS right now, so it could not shut the Mac down. "
                       "Check that the UPS icon bridge is running. Nothing was changed.")
    outlets_off = form.get("outlets_off") == "1"
    if outlets_off and apc["outlets_off"] is None:
        return False, "The running apcupsd can't turn the outlets off after a shutdown. Nothing was changed."
    fv_unlock = form.get("fv_unlock") == "1"
    if fv_unlock:
        if apc["fv_unlock"] is None:
            return False, "The running apcupsd can't skip the FileVault password. Nothing was changed."
        if not apc["fv_key"]:
            return False, ("No FileVault key is stored yet. Run “sudo /usr/local/sbin/ups-fv-unlock setup” in Terminal "
                           "first. Nothing was changed.")
        if owner != "apcupsd":
            return False, ("Skipping the FileVault password works only when apcupsd shuts the Mac down. "
                           "Choose apcupsd, or untick it. Nothing was changed.")
    if not mac["known"] or any(mac[k] != mac_new[k] for k in LIMITS):
        ok, msg = control("macos-limits " + " ".join(
            str(mac_new[k] or "off") for k in ("battery", "after", "minutes")))
        now = macos_settings()
        if not ok or any(now[k] != mac_new[k] for k in LIMITS):
            return False, f"macOS did not take the new limits ({msg}). Who shuts down was not changed."
    try:
        old = write_control_conf({
            **({} if apc["outlets_off"] is None else {"OUTLETSOFF": "on" if outlets_off else "off"}),
            **({} if apc["fv_unlock"] is None else {"FVUNLOCK": "on" if fv_unlock else "off"}),
            "SHUTDOWN": "on" if owner == "apcupsd" else "off",
            "BATTERYLEVEL": apc_new["battery"] or "off",
            "MINUTES": apc_new["minutes"] or "off",
            "TIMEOUT": apc_new["after"] * 60 if apc_new["after"] else "off"})
    except OSError as e:
        return False, f"Could not write apcupsd-control.conf ({e}). apcupsd's settings were not changed."
    ok, msg = control("reload-settings")
    now = apcupsd_settings()
    if not ok or now["enabled"] != (owner == "apcupsd") or bool(now["outlets_off"]) != outlets_off \
            or bool(now["fv_unlock"]) != fv_unlock or any(now[k] != apc_new[k] for k in LIMITS):
        replace_file(CONTROL_CONF, old)
        control("reload-settings")
        return False, f"apcupsd did not take the new settings ({msg}). Its previous ones were put back."
    return True, (f"{'apcupsd' if owner == 'apcupsd' else 'macOS'} now shuts the Mac down on battery. "
                  + ("The UPS then turns its outlets off until mains returns, so the Mac starts again. "
                     if outlets_off else "The Mac stays off afterwards until you press its power button, "
                     "unless the UPS battery runs out. ")
                  + ("That start skips the FileVault password. " if fv_unlock else "") +
                  "The settings are in use already and stay after a restart.")


def poll_loop(stop):
    prev_t, prev_w = None, None
    last_save = time.time()
    last_reason = "starting"
    last_settings = 0
    while not stop.is_set():
        watts, reason = read_ups()
        now = time.time()
        with lock:
            if watts is not None and prev_w is not None and 0 < now - prev_t <= MAX_GAP:
                # trapezoid rule between the two readings
                state["total_wh"] += (prev_w + watts) / 2 * (now - prev_t) / 3600.0
            live.update(watts=watts, ok=watts is not None, reason=reason)
            if watts is not None:
                live["last_sample"] = now
            if now - last_save >= SAVE_SECS:
                save_state()
                last_save = now
        if reason != last_reason:
            log(f"not counting: {reason}" if reason else "counting")
            last_reason = reason
        prev_t, prev_w = (now, watts) if watts is not None else (None, None)
        if now - last_settings >= SETTINGS_SECS:
            last_settings = now
            try:
                refresh_settings_metrics()
            except Exception as e:  # must never stop the energy counter
                log(f"shutdown settings not read: {e!r}")
        stop.wait(POLL_SECS)


def metrics_text():
    with lock:
        since = state["total_wh"] - state["baseline_wh"]
        lines = [
            "# HELP ups_energy_wh_total Energy drawn by the UPS load since tracking began (never reset), watt-hours.",
            "# TYPE ups_energy_wh_total counter",
            f"ups_energy_wh_total {state['total_wh']:.4f}",
            "# HELP ups_energy_since_reset_wh Energy drawn by the UPS load since the last reset, watt-hours.",
            "# TYPE ups_energy_since_reset_wh gauge",
            f"ups_energy_since_reset_wh {since:.4f}",
            "# HELP ups_energy_reset_timestamp_seconds When the since-reset counter was last reset.",
            "# TYPE ups_energy_reset_timestamp_seconds gauge",
            f"ups_energy_reset_timestamp_seconds {state['reset_at']:.0f}",
            "# HELP ups_energy_tracking_start_timestamp_seconds When energy tracking began.",
            "# TYPE ups_energy_tracking_start_timestamp_seconds gauge",
            f"ups_energy_tracking_start_timestamp_seconds {state['started_at']:.0f}",
            "# HELP ups_energy_counting 1 if the latest UPS reading is valid and being counted.",
            "# TYPE ups_energy_counting gauge",
            f"ups_energy_counting {1 if live['ok'] else 0}",
        ]
        return "\n".join(lines) + "\n" + settings_cache["text"]


# ---------------------------------------------------------------- controls

# key: (socket command, button label, group, danger, confirm title, explanation)
ACTIONS = {
    "selftest": ("selftest", "Battery self-test", "Tests", False,
                 "Run a battery self-test?",
                 "The UPS switches to battery for a few seconds to check it, then back to mains. "
                 "Everything stays powered. The result shows under “Last self-test” once it finishes."),
    "beeper-test": ("beeper-test", "Display and beeper test", "Tests", False,
                    "Test the display and beeper?",
                    "The UPS lights its display and sounds its beeper briefly."),
    "calibrate-start": ("calibrate-start", "Start calibration", "Runtime calibration", True,
                        "Start a runtime calibration?",
                        "The UPS runs everything from battery until the battery is low, so it can "
                        "re-learn how long the battery lasts. At your load this takes a long time, and "
                        "the battery then needs several hours to recharge. If mains fails during or "
                        "soon after it, you get much less runtime. apcupsd keeps monitoring and does not "
                        "shut the Mac down because of a calibration. Worth doing about once a year or "
                        "after a battery replacement."),
    "calibrate-stop": ("calibrate-stop", "Stop calibration", "Runtime calibration", False,
                       "Stop the runtime calibration?",
                       "The UPS stops the calibration and goes back to mains power."),
    "mute": ("mute", "Mute alarms", "Alarms", False, "Mute the UPS alarms?",
             "Silences any alarm that is sounding now. New alarms still sound."),
    "unmute": ("unmute", "Unmute alarms", "Alarms", False, "Unmute the UPS alarms?",
               "Cancels an earlier mute."),
    "restart": (f"restart {OFF_DELAY}", "Restart everything", "Power", True,
                "Shut down the Mac and power-cycle the UPS?",
                f"This Mac shuts down now, the same way as during a power cut: apps are closed "
                f"without asking to save. {OFF_DELAY} seconds later the UPS turns its outlets off "
                f"(monitors and switch too), waits its reboot delay, then turns them back on. "
                f"The Mac starts again by itself (“Start up automatically after a power failure” is on)."),
    "poweroff": (f"poweroff {OFF_DELAY}", "Turn everything off", "Power", True,
                 "Shut down the Mac and turn the UPS outlets off?",
                 f"This Mac shuts down now, the same way as during a power cut: apps are closed "
                 f"without asking to save. {OFF_DELAY} seconds later the UPS turns its outlets off "
                 f"(monitors and switch too), and they stay off until you press the power button "
                 f"on the UPS."),
    "cancel-shutdown": ("cancel-shutdown", "Cancel UPS turn-off", "Power", False,
                        "Cancel a pending UPS turn-off?",
                        "Stops a UPS turn-off countdown that is running. It does not stop a Mac "
                        "shutdown that has already started."),
    "return-test": (f"return-test {OFF_DELAY}", "Test the restart after a power cut", "Power", False,
                    "Test the restart after a power cut?",
                    f"Checks the “turn the outlets off, back on with mains” command used after a power-cut "
                    f"shutdown: the UPS starts its {OFF_DELAY} s countdown, then apcupsd cancels it at once "
                    f"and checks it stopped. Nothing loses power. Only unplugging the UPS shows that the "
                    f"outlets really come back on."),
    "outlet-test": (f"outlet-test {OFF_DELAY}", "Test the turn-off path", "Power", False,
                    "Test the UPS turn-off path?",
                    f"Checks the “Restart” and “Turn off” buttons without shutting anything down: "
                    f"the UPS is sent a real turn-off command with a {OFF_DELAY} s delay, apcupsd "
                    f"checks its countdown started, then cancels it at once and checks it stopped. "
                    f"Nothing loses power. It also sets the UPS turn-off delay to {OFF_DELAY} s."),
}
SAVE_WORK = {"restart", "poweroff"}


def control(cmd, timeout=30):
    """Send one command to apcupsd's control socket. Returns (ok, message)."""
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(timeout)
            s.connect(CONTROL_SOCKET)
            s.sendall(cmd.encode() + b"\n")
            data = b""
            while not data.endswith(b"\n"):
                chunk = s.recv(512)
                if not chunk:
                    break
                data += chunk
    except FileNotFoundError:
        return False, "apcupsd's control socket is missing (is the patched apcupsd running?)"
    except PermissionError:
        return False, "no permission to use apcupsd's control socket"
    except OSError as e:
        return False, f"could not talk to apcupsd: {e}"
    line = data.decode(errors="replace").strip()
    if line.startswith("OK "):
        return True, line[3:]
    if line.startswith("ERR "):
        return False, line[4:]
    return False, f"unexpected reply from apcupsd: {line!r}"


def status_rows():
    f = apcaccess_fields()
    rows = []
    if not f:
        return [("apcupsd", "not answering")]
    try:
        flags = int(f.get("STATFLAG", "0"), 16)
    except ValueError:
        flags = 0
    rows.append(("Status", f.get("STATUS", "?") + (" (calibrating)" if flags & 0x01 else "")))
    def num(k):
        try:
            return f"{float(f[k].split()[0]):.0f}"
        except (KeyError, ValueError, IndexError):
            return "?"
    rows.append(("Battery", f"{num('BCHARGE')}% charged · {num('TIMELEFT')} min runtime"))
    st = {"OK": "passed", "NO": "none since apcupsd started", "BT": "failed (battery capacity)",
          "NG": "failed (overload)", "IP": "in progress", "??": "unknown"}
    rows.append(("Last self-test", st.get(f.get("SELFTEST", "??"), f.get("SELFTEST", "?"))))
    if f.get("LASTXFER"):
        rows.append(("Last transfer", f["LASTXFER"]))
    ok, msg = control("status")
    rows.append(("UPS outlets", msg if ok else f"unavailable: {msg}"))
    return rows


# ---------------------------------------------------------------- pages

PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title}</title>
<style>
 :root {{ color-scheme: light dark; --bg:#f7f7f8; --fg:#1d1d1f; --muted:#6e6e73; --card:#fff;
          --line:#e3e3e8; --accent:#3987e5; --danger:#d03b3b; --ok:#2e8b57; }}
 @media (prefers-color-scheme: dark) {{ :root {{ --bg:#111217; --fg:#e6e6e9; --muted:#9a9aa1;
          --card:#1b1c22; --line:#2c2d35; --ok:#4cb782; }} }}
 * {{ box-sizing:border-box; }}
 body {{ margin:0; background:var(--bg); color:var(--fg); font:16px/1.5 -apple-system, system-ui, sans-serif;
        padding:24px 16px; }}
 main {{ max-width:640px; margin:0 auto; }}
 .card {{ background:var(--card); border-radius:12px; padding:24px 28px; margin-bottom:16px;
          box-shadow:0 1px 3px rgba(0,0,0,.12); }}
 h1 {{ font-size:22px; margin:0 0 16px; }}
 h2 {{ font-size:15px; margin:0 0 12px; color:var(--muted); font-weight:600; text-transform:uppercase; letter-spacing:.04em; }}
 .big {{ font-size:36px; font-weight:600; margin:4px 0; }}
 .muted {{ color:var(--muted); font-size:14px; }}
 .row {{ display:flex; flex-wrap:wrap; gap:10px; margin-top:20px; align-items:center; }}
 .buttons {{ display:flex; flex-wrap:wrap; gap:10px; }}
 button, .btn {{ display:inline-block; background:var(--accent); color:#fff; border:0; border-radius:8px;
          padding:9px 16px; font-size:15px; cursor:pointer; text-decoration:none; font-family:inherit; }}
 .danger {{ background:var(--danger); }}
 .ghost {{ background:transparent; color:var(--fg); border:1px solid var(--line); }}
 a {{ color:var(--muted); }}
 table {{ width:100%; border-collapse:collapse; font-size:14px; }}
 td {{ padding:6px 0; border-top:1px solid var(--line); vertical-align:top; }}
 td:first-child {{ color:var(--muted); width:9em; padding-right:12px; }}
 .result-ok {{ color:var(--ok); font-weight:600; }}
 .result-err {{ color:var(--danger); font-weight:600; }}
 input[type=number] {{ width:5.5em; padding:6px 8px; font:inherit; color:var(--fg); background:var(--bg);
          border:1px solid var(--line); border-radius:6px; }}
 .limits td:first-child {{ width:auto; vertical-align:middle; }} .limits td:last-child {{ text-align:right; }}
 label {{ display:flex; gap:8px; align-items:flex-start; margin-top:16px; font-size:15px; }}
</style></head><body><main>
{body}
</main></body></html>"""


def page(title, body):
    return PAGE.format(title=html.escape(title), body=body)


def dashboard_url(handler):
    host = (handler.headers.get("Host") or "127.0.0.1").rsplit(":", 1)[0]
    if host not in ("127.0.0.1", "localhost", "[::1]"):
        host = "127.0.0.1"
    return f"http://{host}:{GRAFANA_PORT}{DASHBOARD_PATH}"


def token_field():
    return f'<input type="hidden" name="token" value="{FORM_TOKEN}">'


def control_panel(handler):
    groups = {}
    for key, (_, label, group, danger, _, _) in ACTIONS.items():
        groups.setdefault(group, []).append(
            f'<a class="btn{" danger" if danger else ""}" href="/control/{key}">{html.escape(label)}</a>')
    status = "".join(f"<tr><td>{html.escape(k)}</td><td>{html.escape(v)}</td></tr>"
                     for k, v in status_rows())
    body = '<div class="card"><h1>UPS controls</h1><table>' + status + "</table>"
    body += (f'<div class="row"><a class="btn" href="/shutdown">Shutdown settings</a>'
             f'<a href="{html.escape(dashboard_url(handler))}">Back to the dashboard</a></div></div>')
    for group, buttons in groups.items():
        body += f'<div class="card"><h2>{html.escape(group)}</h2><div class="buttons">{"".join(buttons)}</div></div>'
    return page("UPS controls", body)


def limit_card(who, title, note, vals):
    rows = "".join(
        f'<tr><td>{html.escape(text)}</td><td><input type="number" name="{who}_{key}" min="{lo}" max="{hi}" '
        f'step="1" placeholder="off" aria-label="{html.escape(title + ": " + text)}" '
        f'value="{"" if vals[key] is None else vals[key]}"> {unit}</td></tr>'
        for key, (text, lo, hi, unit) in LIMITS.items())
    return (f'<div class="card"><h2>{html.escape(title)}</h2><p class="muted">{note}</p>'
            f'<table class="limits">{rows}</table></div>')


def fv_option(apc):
    if apc["fv_unlock"] is None:
        why = "Not available: the running apcupsd doesn't support it yet."
    elif not apc["fv_key"]:
        why = "Not set up. To store a key, run in Terminal: sudo /usr/local/sbin/ups-fv-unlock setup"
    else:
        why = ""
    # A ticked box must stay usable, so it can be unticked after the key is removed
    off = apc["fv_unlock"] is None or (why and not apc["fv_unlock"])
    return (f'<label><input type="checkbox" name="fv_unlock" value="1"{" checked" if apc["fv_unlock"] else ""}'
            f'{" disabled" if off else ""}><span>Skip the FileVault password for that start<br>'
            + (f'<span class="result-err">{html.escape(why)}</span><br>' if why else "")
            + '<span class="muted">macOS then starts as far as the login window, once, and apcupsd protects the '
              "Mac again. Works only when apcupsd shuts the Mac down. Until that start, anyone who has the Mac "
              "can get to the login window without the FileVault password.</span></span></label>")


def shutdown_page(handler):
    apc, mac = apcupsd_settings(), macos_settings()
    warn = ""
    if not apc["switchable"]:
        warn += (f'<p class="result-err">These settings can\'t be changed yet: the running apcupsd '
                 f'doesn\'t support it ({html.escape(apc["error"])}).</p>')
    if not mac["visible"]:
        warn += ('<p class="result-err">macOS can\'t see the UPS right now'
                 + ("" if apc["enabled"] else ", so nothing would shut this Mac down in a power cut")
                 + '.</p>')
    def radio(value, on, text, note):
        return (f'<label><input type="radio" name="owner" value="{value}"{" checked" if on else ""}>'
                f'<span>{text}<br><span class="muted">{note}</span></span></label>')
    body = (
        f'<form method="post" action="/shutdown">{token_field()}'
        f'<div class="card"><h1>Shutdown on battery</h1>{warn}'
        "<p>Who shuts this Mac down in a power cut?</p>"
        + radio("macos", not apc["enabled"], "macOS",
                "apcupsd keeps watching the UPS but never shuts the Mac down. Works only while you are "
                "logged in, because that is when macOS can see the UPS.")
        + radio("apcupsd", apc["enabled"], "apcupsd",
                "Also works at the login window. macOS&rsquo;s limits stay active, and whichever limit is "
                "reached first wins.")
        + "</div>"
        + '<div class="card"><h2>Start again when power returns</h2>'
        + ('<p class="result-err">Not available: the running apcupsd doesn\'t support it yet.</p>'
           if apc["outlets_off"] is None else "")
        + f'<label><input type="checkbox" name="outlets_off" value="1"'
          f'{" checked" if apc["outlets_off"] else ""}{" disabled" if apc["outlets_off"] is None else ""}>'
          f'<span>After a power-cut shutdown, turn the UPS outlets off until mains returns<br>'
          f'<span class="muted">The outlets go off about {OFF_DELAY // 60} minutes after the Mac shuts down, and back '
          "on with mains power, which starts the Mac. Everything on the UPS loses power, monitors and network "
          "switch too, even if mains returns within those minutes. Applies only when a limit below shuts the Mac "
          "down, not when you shut it down yourself.</span></span></label>"
        + fv_option(apc) + "</div>"
        + limit_card("mac", "macOS limits", "The same settings as System Settings &rsaquo; Energy &rsaquo; "
                     "UPS Options. Empty = off.", mac)
        + limit_card("apc", "apcupsd limits", "Used only while apcupsd is chosen above. It then also shuts "
                     "down when the UPS itself signals a low battery. Empty = off.", apc)
        + f'<div class="card"><div class="buttons"><button type="submit"{"" if apc["switchable"] else " disabled"}>'
        f'Save</button><a class="btn ghost" href="{html.escape(dashboard_url(handler))}">Back to the dashboard</a>'
        "</div></div></form>")
    return page("Shutdown on battery", body)


def confirm_page(handler, key):
    _, label, _, danger, title, text = ACTIONS[key]
    extra = ""
    if key in SAVE_WORK:
        extra = ('<label><input type="checkbox" name="saved" value="1" required> '
                 "I have saved my work</label>")
    body = (f'<div class="card"><h1>{html.escape(title)}</h1><p>{html.escape(text)}</p>'
            f'<form method="post" action="/control/{key}">{token_field()}{extra}'
            f'<div class="row"><button type="submit" class="{"danger" if danger else ""}">'
            f'{html.escape(label)}</button>'
            f'<a class="btn ghost" href="/control">Cancel</a></div></form></div>')
    return page(title, body)


def result_page(handler, key, ok, msg):
    label = ACTIONS[key][1]
    cls = "result-ok" if ok else "result-err"
    body = (f'<div class="card"><h1>{html.escape(label)}</h1>'
            f'<p class="{cls}">{"Done" if ok else "Failed"}</p><p>{html.escape(msg)}</p>'
            f'<div class="row"><a class="btn ghost" href="/control">Back to UPS controls</a>'
            f'<a href="{html.escape(dashboard_url(handler))}">Dashboard</a></div></div>')
    return page(label, body)


class Handler(BaseHTTPRequestHandler):
    server_version = "ups-panel"

    def log_message(self, fmt, *args):
        pass  # keep the log for state changes only

    def send(self, code, body, ctype="text/html; charset=utf-8", extra=None):
        data = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Frame-Options", "DENY")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def form(self):
        try:
            n = min(int(self.headers.get("Content-Length") or 0), 4096)
        except ValueError:
            n = 0
        return {k: v[0] for k, v in parse_qs(self.rfile.read(n).decode(errors="replace")).items()}

    def trusted_post(self, form):
        """Same-origin form with our token: refuse anything else."""
        origin = self.headers.get("Origin")
        allowed = {f"http://{h}:{LISTEN[1]}" for h in ("127.0.0.1", "localhost", "[::1]")}
        if origin is not None and origin not in allowed:
            return False
        return secrets.compare_digest(form.get("token", ""), FORM_TOKEN)

    def do_GET(self):
        path = self.path.split("?")[0].rstrip("/") or "/"
        if path == "/metrics":
            self.send(200, metrics_text(), "text/plain; version=0.0.4; charset=utf-8")
        elif path == "/reset":
            with lock:
                kwh = (state["total_wh"] - state["baseline_wh"]) / 1000
                since = datetime.fromtimestamp(state["reset_at"])
            body = (
                '<div class="card"><h1>Reset the UPS energy counter?</h1>'
                f'<div class="muted">Energy used since {since:%-d %b %Y, %H:%M}</div>'
                f'<div class="big">{kwh:.3f} kWh</div>'
                f'<form method="post" action="/reset">{token_field()}<div class="row">'
                '<button type="submit" class="danger">Reset to zero</button>'
                f'<a class="btn ghost" href="{html.escape(dashboard_url(self))}">Cancel</a>'
                "</div></form></div>"
            )
            self.send(200, page("Reset UPS energy", body))
        elif path in ("/", "/control"):
            self.send(200, control_panel(self))
        elif path == "/shutdown":
            self.send(200, shutdown_page(self))
        elif path.startswith("/control/") and path[9:] in ACTIONS:
            self.send(200, confirm_page(self, path[9:]))
        else:
            self.send(404, "not found\n", "text/plain")

    def do_POST(self):
        path = self.path.split("?")[0].rstrip("/")
        form = self.form()
        if path == "/reset":
            if not self.trusted_post(form):
                return self.send(403, "forbidden\n", "text/plain")
            with lock:
                was = state["total_wh"] - state["baseline_wh"]
                state["baseline_wh"] = state["total_wh"]
                state["reset_at"] = time.time()
                save_state()
            log(f"energy reset (was {was / 1000:.3f} kWh)")
            return self.send(303, "", extra={"Location": dashboard_url(self)})
        if path == "/shutdown":
            if not self.trusted_post(form):
                return self.send(403, "forbidden (reload the page and try again)\n", "text/plain")
            with save_lock:
                ok, msg = save_shutdown(form)
                refresh_settings_metrics()
            log(f"shutdown settings: {'OK' if ok else 'FAILED'}: {msg}")
            body = (f'<div class="card"><h1>Shutdown on battery</h1>'
                    f'<p class="{"result-ok" if ok else "result-err"}">{"Saved" if ok else "Not saved"}</p>'
                    f'<p>{html.escape(msg)}</p><div class="row"><a class="btn ghost" href="/shutdown">'
                    f'Shutdown settings</a><a href="{html.escape(dashboard_url(self))}">Dashboard</a></div></div>')
            return self.send(200, page("Shutdown on battery", body))
        if path.startswith("/control/") and path[9:] in ACTIONS:
            key = path[9:]
            if not self.trusted_post(form):
                return self.send(403, "forbidden (reload the control page and try again)\n", "text/plain")
            if key in SAVE_WORK and form.get("saved") != "1":
                return self.send(400, "confirm that your work is saved\n", "text/plain")
            ok, msg = control(ACTIONS[key][0])
            log(f"control {key}: {'OK' if ok else 'FAILED'}: {msg}")
            return self.send(200, result_page(self, key, ok, msg))
        self.send(404, "not found\n", "text/plain")


def main():
    load_state()
    stop = threading.Event()
    t = threading.Thread(target=poll_loop, args=(stop,), daemon=True)
    t.start()
    srv = ThreadingHTTPServer(LISTEN, Handler)

    def shutdown(*_):
        stop.set()
        threading.Thread(target=srv.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)
    log(f"listening on http://{LISTEN[0]}:{LISTEN[1]}")
    srv.serve_forever()
    with lock:
        save_state()
    log("stopped")


if __name__ == "__main__":
    main()
