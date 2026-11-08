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

POSTs need the page's form token (and a same-origin Origin header when the
browser sends one), so another website cannot trigger anything.
"""
import html
import json
import os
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


def poll_loop(stop):
    prev_t, prev_w = None, None
    last_save = time.time()
    last_reason = "starting"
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
    return "\n".join(lines) + "\n"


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
    "outlet-test": (f"outlet-test {OFF_DELAY}", "Test the turn-off path", "Power", False,
                    "Test the UPS turn-off path?",
                    f"Checks the “Restart” and “Turn off” buttons without shutting anything down: "
                    f"the UPS is sent a real turn-off command with a {OFF_DELAY} s delay, apcupsd "
                    f"checks its countdown started, then cancels it at once and checks it stopped. "
                    f"Nothing loses power. It also sets the UPS turn-off delay to {OFF_DELAY} s."),
}
SAVE_WORK = {"restart", "poweroff"}


def control(cmd):
    """Send one command to apcupsd's control socket. Returns (ok, message)."""
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(30)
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
    body += f'<div class="row"><a href="{html.escape(dashboard_url(handler))}">Back to the dashboard</a></div></div>'
    for group, buttons in groups.items():
        body += f'<div class="card"><h2>{html.escape(group)}</h2><div class="buttons">{"".join(buttons)}</div></div>'
    return page("UPS controls", body)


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
