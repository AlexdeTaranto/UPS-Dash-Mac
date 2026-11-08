"""Apply 'KEY value' lines from a settings file to an apcupsd.conf.

Each setting replaces the first active line for that key, or else goes just
after the first commented-out example ('#KEY ...'); keys found in neither
are appended.
Usage: python3 -I apply-settings.py SETTINGS CONF
"""
import re
import sys

settings_path, conf_path = sys.argv[1:3]
settings = []
for line in open(settings_path):
    line = line.strip()
    if line and not line.startswith("#"):
        key, _, value = line.partition(" ")
        settings.append((key, value.strip()))

lines = open(conf_path).read().split("\n")
for key, value in settings:
    new = f"{key} {value}".rstrip()
    active = [i for i, l in enumerate(lines) if re.match(rf"{key}(\s|$)", l)]
    example = [i for i, l in enumerate(lines) if re.match(rf"#{key}(\s|$)", l)]
    if active:
        lines[active[0]] = new
    elif example:
        lines.insert(example[0] + 1, new)
    else:
        lines.append(new)
open(conf_path, "w").write("\n".join(lines))
