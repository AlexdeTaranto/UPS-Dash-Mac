# UPS-Dash-Mac

Sets up an APC Smart-UPS on a Mac (USB cable, Modbus):

- **Shutdown protection.** apcupsd 3.14.14, patched, shuts the Mac down cleanly on a power cut. It does this when the battery reaches 20 % or 10 minutes of runtime are left. You can change the limits, or leave the shutdown to macOS.
- **Menu bar UPS icon.** A small bridge shows apcupsd's readings to macOS. It hides the icon if the readings stop.
- **Graphs.** Telegraf, Prometheus and Grafana record the readings every 5 seconds and keep 5 years of history. There are two dashboards: "UPS" and "UPS - all metrics".
- **Energy counter and control panel.** This is a local web page at http://127.0.0.1:9274/control. It shows kWh used, with a reset. It also has buttons for self-test, calibration, the alarm, and switching the UPS output off or restarting it after the Mac shuts down.

Everything listens on 127.0.0.1 only. Nothing is reachable from the network.

![The UPS dashboard in Grafana over 24 hours, with one power cut](docs/dashboard.png)

| Shutdown settings | Control panel |
|---|---|
| ![Choosing whether macOS or apcupsd shuts the Mac down, and at what limits](docs/shutdown-settings.png) | ![UPS status and buttons for tests, calibration, alarms and power](docs/controls.png) |

<details>
<summary><b>All metrics dashboard</b> (click to show every panel)</summary>

![Every panel of the all metrics dashboard over 24 hours](docs/all-metrics.png)

</details>

## Why apcupsd is patched

Stock apcupsd 3.14.14 has a bug in its Modbus-over-USB driver. Readings can freeze for minutes while the status still says ONLINE, so a power cut can go unnoticed. The patch fixes that. It also adds a local control socket so the control panel can send commands while apcupsd keeps watching the UPS. The source is `apcupsd/apcupsd-patched.patch`. It's the diff of branch `feature/control-socket` in the apcupsd git import, against release 3.14.14.

## Requirements

- macOS with [Homebrew](https://brew.sh). Tested on macOS 15, Apple Silicon.
- Xcode command-line tools: `xcode-select --install`.
- An APC Smart-UPS with Modbus. Tested on an SMT1500I with firmware UPS 09.3. **Turn Modbus on first**, from the UPS front panel: Advanced menu > Configuration > Modbus > Enable. Without it, apcupsd gets only basic USB data, and the control panel can't work.
- **No NUT.** Only one program can own the UPS's USB connection. The installer stops if it finds NUT.

## Install

```sh
git clone https://github.com/AlexdeTaranto/UPS-Dash-Mac.git
cd UPS-Dash-Mac
./install.sh
```

The installer:

1. Installs `apcupsd`, `telegraf`, `prometheus`, `grafana` and `python` with Homebrew, and pins `apcupsd`.
2. Downloads the apcupsd 3.14.14 source, checks its checksum, then patches and builds it.
3. Writes the config files under `$(brew --prefix)/etc`. It keeps any file it replaces as `<file>.pre-kit`.
4. Asks for your password once. It needs it to install the daemon (under `/usr/local`, where only root can change it, and `/Library/LaunchDaemons/org.apcupsd.apcupsd.plist`) and to turn on `pmset autorestart`, so the Mac starts again when mains power returns.
5. Starts everything, gives Grafana's `admin` account a random password (saved in `~/.grafana-ups-admin-password`), and runs `./check.sh`.

Running it again is safe: it reapplies the kit, which is how you update.

**If you installed before 28 December 2026, update.** Earlier versions ran a script and loaded USB libraries as root from Homebrew's folders, which your own account can change, so any program running as you could have gained root. apcupsd now runs only root-owned files.

| Address | What |
|---|---|
| http://127.0.0.1:3000 | Grafana dashboards (no login needed to view) |
| http://127.0.0.1:9274/control | Control panel, kWh counter |
| 127.0.0.1:3551 | apcupsd status (`apcaccess`) |
| 127.0.0.1:9090 | Prometheus |
| 127.0.0.1:9273 | Telegraf metrics |
| /var/run/apcupsd.ctl | apcupsd control socket (group `admin`) |

## Check

```sh
./check.sh
```

The check is read-only. It checks four things:

- **apcupsd:** it's running the patched build on the Modbus driver, and its readings are fresh.
- **Network:** the status port is closed to the network.
- **Controls and conflicts:** the control socket answers, and NUT is absent.
- **Graphs:** the icon bridge, Telegraf, Prometheus and Grafana are all up.

## Change settings

- **Who shuts the Mac down, and when:** use http://127.0.0.1:9274/shutdown, linked from the dashboards. Choose apcupsd or macOS and set the limits for each. The choices are saved in `apcupsd-control.conf`, override `settings.conf`, and survive a reinstall. macOS can only do it while you are logged in, because the icon bridge that shows it the UPS runs in your login session.
- **Start again after a power cut:** a Mac only starts by itself after losing power, but the UPS normally keeps its outlets on. An option on the same page has the UPS turn all its outlets off 2 minutes after a power-cut shutdown, and back on when mains returns. It is off by default. Tested on an SMT1500I by unplugging it, with apcupsd doing the shutdown. With macOS doing the shutdown, this option has only been tested with a simulated UPS.
- **Skip the FileVault password after a power cut (optional):** with FileVault on, the Mac starts but waits for the disk password before macOS runs. To let it start as far as the login window, store a key with `sudo /usr/local/sbin/ups-fv-unlock setup`, check it with `sudo /usr/local/sbin/ups-fv-unlock arm`, then tick the option on the same page. It works only when apcupsd shuts the Mac down. **The whole sequence has not yet been tested with a real power cut**, only with a simulated UPS.
  - The key is your FileVault recovery key, or a user's password. It's kept on the encrypted disk in a file only root can read, and left out of Time Machine. Anything running as root can read it.
  - From the power-cut shutdown until the next start, anyone who has the Mac can start it as far as the login window without the FileVault password.
  - `sudo /usr/local/sbin/ups-fv-unlock remove` deletes the key. macOS's one-time unlock is only documented for restarts. It worked after a shutdown and power loss on an M4 Max with macOS 15.7.
- **Default thresholds and polling:** edit `apcupsd/settings.conf`, then run `./install.sh --skip-build`. The installer applies these lines on top of Homebrew's default `apcupsd.conf`, then copies the result to `/usr/local/etc/ups-dash`, which is the one apcupsd reads.
- **Preview without changing anything:** `./install.sh --stage /tmp/kit-preview` writes every config file into that folder instead.

## Move history to a new Mac (optional)

The kit doesn't copy data. To keep the kWh total, copy `$(brew --prefix)/var/ups-energy/state.json` before installing. To keep the graph history, stop Prometheus on both Macs (`brew services stop prometheus`), copy `$(brew --prefix)/var/prometheus`, then start Prometheus again.

## Uninstall

```sh
./uninstall.sh            # keeps graph history and the kWh total
./uninstall.sh --purge    # deletes them too
```

This puts back the `.pre-kit` files and removes the daemon, the bridge and the panel. Homebrew packages stay installed. Afterwards nothing shuts the Mac down on a power cut. Unplug and replug the UPS USB cable so macOS's built-in UPS support takes over.

## Layout

```
install.sh, check.sh, uninstall.sh
apcupsd/    patch, build script, settings, control-socket config, start script
bridge/     ups-macos-bridge.c (menu bar UPS icon)
panel/      ups-panel.py (kWh counter + control panel)
launchd/    daemon and agent plists
telegraf/   telegraf.conf, telegraf-apcaccess.sh
prometheus/ prometheus.yml, prometheus.args (5-year retention)
grafana/    grafana.ini, provisioning, dashboards
lib/        apply-settings.py
docs/       screenshots
```

Files use `@PREFIX@` (Homebrew prefix) and `@HOME@` as placeholders. The installer fills them in.

## Licence

GNU General Public License, version 2 only. See [LICENSE](LICENSE). The kit patches [apcupsd](http://www.apcupsd.org/), which uses the same licence.
