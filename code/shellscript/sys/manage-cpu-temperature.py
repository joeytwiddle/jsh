#!/usr/bin/env python3
"""
manage-cpu-temperature - keep the CPU cool and the fan quiet.

A Python rewrite of manage_cpu_temperature.sh, adding criteria that can
drop the maximum clock rate when the machine is barely used:

  * temperature hysteresis (boost / calm / cool, as in the shell script)
  * shift rules: sustained low overall CPU usage lowers the cap
  * idle gate: optionally require the user to be idle, too (X11 for now)
  * burst rules: a sudden need for power exits usage-based limiting

Every matching criterion proposes a frequency cap, and the LOWEST
proposal wins ("whichever is lower trumps the other").  A cap of
"boost" means: leave the CPU at full speed.

Milestone 1 (this file): Linux + X11 only.
Milestone 2 (later): idle detection on Wayland, via D-Bus.

Read-only helpers (no root needed):
  manage-cpu-temperature.py --print-cores
  manage-cpu-temperature.py --stats            (defaults to 5m,6h,3d)
"""

from __future__ import annotations

import argparse
import json
import os
import pwd
import re
import shlex
import shutil
import signal
import statistics
import subprocess
import sys
import time
import tomllib
from collections import deque
from datetime import datetime, timezone
from pathlib import Path

PROG = "manage-cpu-temperature"

DEFAULT_CONFIG_PATH = "~/.config/manage-cpu-temperature/config.toml"
DEFAULT_LOG_PATH = "~/.local/state/manage-cpu-temperature/log.jsonl"

MAX_HISTORY_SAMPLES = 1800  # 30 min at 1s sampling; plenty for all rules


# --------------------------------------------------------------------------
# Default config, written on first run.
# --------------------------------------------------------------------------

DEFAULT_CONFIG = """\
# Configuration for {PROG}.
#
# Every second the program evaluates every criterion below; each matching
# criterion proposes a clock cap, and the LOWEST one wins ("whichever is
# lower trumps").  A cap of the machine maximum is shown as "boost".
#
# Toggling criteria: comment out a block, or set enabled = false inside it.
# Changes are picked up live while running with -w, or via `kill -HUP <pid>`.
#
# Units: temperatures °C, usage percent, times seconds, frequencies MHz.

# Seconds between samples.  1s gives fast burst detection at a small cost
# from our own process.
sampling_seconds = 1.0

# On AC power: true reproduces the old shell script's behaviour (never
# manage anything while charging); false (default) keeps all criteria
# active on AC too - useful for testing, and keeps the fan quiet while
# plugged in.
# You can also gate INDIVIDUAL rules: every [[temperature.step]],
# [[shift_rule]] and [[burst_rule]] accepts its own ignore_on_ac = true,
# meaning that rule sleeps while on AC while the rest stay active.
ignore_on_ac = false

# --- Logging (for later analysis) -------------------------------------------
# One JSON line per sample plus event lines.  Roughly 15-20 MB/day at 1s.
# Default: ~/.local/state/manage-cpu-temperature/log.jsonl
logging = true
# log_path = "~/logs/manage-cpu-temperature.jsonl"

# --- Temperature criteria (the behaviour of the shell script) ---------------
# Sensor is auto-detected: the kernel coretemp driver if present, else the
# `sensors` command.  If neither works these criteria are skipped with a
# warning, and usage criteria still apply.

[temperature]
sensor = "auto"          # "auto", "coretemp", "sensors" or "none"
# ignore_on_ac = false   # true: the whole temperature machine sleeps on AC

# Sensor smoothing: the machine reacts to the MEDIAN of the last N samples'
# hottest-core temperature, not to each instant.  1 = raw sensor.
smoothing_samples = 3

# Recovery confirmation: once limiting, the temperature must stay below
# exit_temp CONTINUOUSLY for this many seconds before we boost again.
# Entering a deeper limit is always immediate.  On machines whose sensors
# react instantly to the cap change (like this one) this holds the cycle
# from flapping; 0 = boost as soon as exit_temp is touched.
min_dwell_seconds = 10

# Hysteresis steps, hottest first: rising past enter_temp climbs by one
# step per sample; falling below exit_temp (and staying there for
# min_dwell_seconds) drops by one step.
# Each step may also carry its own ignore_on_ac = true.
[[temperature.step]]
name = "calm"
enter_temp = 50          # hot: limit to 900MHz
exit_temp = 46
cap_mhz = 900

[[temperature.step]]
name = "cool"
enter_temp = 54          # hotter: limit to 400MHz
exit_temp = 48
# ignore_on_ac = true    # e.g. never deep-cool while the charger is plugged in
cap_mhz = 400

# --- Shift rules: drop the cap when the machine is under-used ---------------
# Clips in when the average usage of ALL CORES COMBINED stays below
# avg_usage_below percent for `seconds` full seconds.  If idling is
# enabled in [idle] the user must be idle too.  A burst resets the window,
# so the usage must be low again for another full `seconds` to re-clip.
[[shift_rule]]
enabled = true
name = "cpu-idle"
avg_usage_below = 10.0   # percent
seconds = 120
# While limiting, the cap HOLDS until usage stays above
# exit_average_above for exit_seconds (sustained work, not a 1s blip),
# or a burst rule fires.
# Note usage% is measured against the CURRENT cap, so exit numbers run a
# lot higher than the entry numbers: 30% at 900MHz is like 90% at max.
exit_average_above = 30.0
exit_seconds = 3
cap_mhz = 400

[[shift_rule]]
enabled = true
name = "cpu-light"
avg_usage_below = 20.0
seconds = 120
exit_average_above = 40.0   # sticky beats twitchy
exit_seconds = 3
cap_mhz = 900

# Identical-shaped rules can be added freely, e.g. a 2GHz mid tier:
# [[shift_rule]]
# avg_usage_below = 30.0
# seconds = 60
# cap_mhz = 2000

# --- Burst rules: full speed the moment real work appears -------------------
# Burst rules only exit usage-based limiting; the temperature machine
# still applies if the chip is hot.
# The threshold KEY picks the test, and carries the threshold as its
# value - exactly one per rule:
# cpu_average_above = X:  average combined CPU usage over `seconds` > X
#   (all cores combined; add per_core = true to divide X by the core
#   count)
# busiest_core_always_above = X:  EVERY sample in the window has its
#   busiest core at/above X (sustained pegging, whichever core; one
#   quiet sample kills it)
# busiest_core_average_above = X:  the MEAN busiest core over `seconds`
#   is at/above X (tolerates brief dips)
# Keep these thresholds well above ambient background load: they fire
# constantly otherwise, yanking you back to full speed all day.  Tune
# against the JSONL log (count "burst" events).
[[burst_rule]]
enabled = true
name = "cpu-heavy"
cpu_average_above = 40.0    # was 25 - fired on every browser blip
seconds = 2

[[burst_rule]]
enabled = true
name = "pegged-core"
busiest_core_always_above = 90.0
seconds = 2

# A more tolerant busiest-core rule: dips allowed, mean must hold:
# [[burst_rule]]
# busiest_core_average_above = 60.0
# seconds = 10

# The "smeared pegged core" heuristic: one core's worth of work spread
# evenly across the machine (the scheduler dodges between cores).  On an
# 8-core machine this fires at 95/8 = 11.9% aggregate - barely above the
# 10% shift rule above, so it can cause drop/boost oscillation.  Off by
# default; enable and watch the logs to decide.
# [[burst_rule]]
# cpu_average_above = 95.0
# per_core = true         # meaning: threshold = 95 / number-of-cores
# seconds = 2

# --- Activities: temporarily lift the low restrictions ----------------------
# An activity is active while one of its processes is running AND using at
# least min_cpu_percent of one core - a player left open but paused sits
# at ~0% and does not count.  While an activity is active, shift rules and
# temperature steps are SUPPRESSED, unless they list the activity in their
# cannot_be_suppressed_by.  Burst rules always apply.
[[activity_rule]]
enabled = true
name = "video-watching"
processes = ["mplayer", "mpv", "smplayer"]   # matched inside /proc/<pid>/comm
min_cpu_percent = 5.0    # percent of one core (of full speed)

# Exempting a rule: e.g. keep the calm temperature step limiting during a
# film, or keep a shift rule working - on the rule or step, write:
#   cannot_be_suppressed_by = ["video-watching"]

# --- Idle gate (optional AND-condition for shift rules) ---------------------
# If enabled, shift rules additionally require the user to have been idle
# for at least this many seconds, and touching the mouse/keyboard exits
# usage-limiting as if a burst had fired.  Requires `xprintidle` (X11; a
# Wayland source comes later).  Default off: user activity is irrelevant.
[idle]
enabled = false
seconds = 60
# command = "xprintidle"     # override only for exotic setups

# --- Applying the cap -------------------------------------------------------
[apply]
enabled = true
# If you disable this the program only *decides* and never touches the
# hardware - handy for observing the log without clipping your machine
# (it also then needs no root privileges).
# {cap} is replaced with e.g. "900MHz" or "4.70GHz".
command = "cpupower frequency-set -u {cap}"
"""


# --------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------

def log_time(stamp: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(stamp))


def fmt_freq_mhz(mhz: int) -> str:
    """4700 -> '4.70GHz', 900 -> '900MHz'."""
    if mhz >= 1000:
        return f"{mhz / 1000:.2f}GHz"
    return f"{mhz}MHz"


def median(vals: list) -> float:
    return statistics.median(vals)


class ProcessActivitySampler:
    """Detects configured activities by watching for their processes.

    A process matches when its name (from /proc/<pid>/comm) contains one
    of the activity's patterns.  An activity is ACTIVE while its matched
    processes together use at least min_cpu_percent of one CPU core
    (per-process busy-tick deltas) - so a player left open but paused,
    burning ~0% CPU, does not count as watching a video.
    """

    def __init__(self):
        self.prev_ticks: dict[int, tuple[int, int]] = {}  # pid -> (total, starttime)
        self.clk = os.sysconf("SC_CLK_TCK") or 100

    @staticmethod
    def _scan_running(patterns: set[str]) -> dict[int, str]:
        """pid -> which pattern matched, for processes running right now."""
        out: dict[int, str] = {}
        for d in Path("/proc").glob("[0-9]*"):
            try:
                comm = (d / "comm").read_text().strip().lower()
            except OSError:
                continue   # process vanished, or not ours to read
            for pat in patterns:
                if pat in comm:
                    out[int(d.name)] = pat
                    break
        return out

    @staticmethod
    def _pid_ticks(pid: int) -> tuple[int, int] | None:
        """(utime + stime, starttime) for a pid, or None."""
        try:
            with open(f"/proc/{pid}/stat", "rb") as f:
                line = f.read().decode()
            rest = line[line.rfind(")") + 1:].split()
            return int(rest[11]) + int(rest[12]), int(rest[19])
        except (OSError, IndexError, ValueError):
            return None

    def sample(self, activity_rules: list[dict], interval: float) -> list[str]:
        """Names of activities that are active right now."""
        if not activity_rules:
            self.prev_ticks = {}
            return []
        patterns = {p for a in activity_rules for p in a["processes"]}
        matched = self._scan_running(patterns)

        cur_ticks: dict[int, tuple[int, int]] = {}
        busy_by_pid: dict[int, float] = {}
        for pid in matched:
            ticks = self._pid_ticks(pid)
            if ticks is None:
                continue
            cur_ticks[pid] = ticks
            prev = self.prev_ticks.get(pid)
            if prev and prev[1] == ticks[1] and interval > 0:
                dt = (ticks[0] - prev[0]) / self.clk   # seconds of CPU time
                busy_by_pid[pid] = dt / interval * 100.0

        self.prev_ticks = cur_ticks

        active = []
        for a in activity_rules:
            pats = set(a["processes"])
            total = sum(pct for pid, pct in busy_by_pid.items()
                        if matched[pid] in pats)
            if total >= a["min_cpu_percent"]:
                active.append(a["name"])
        return active


def state_name(cap: int | None, src: str | None) -> str:
    """Name of the current limiting state: 'boost', or the owner of the
    cap plus its tier: 'temp-calm'/'temp-cool' (temperature steps are
    named), 'usage-400'/'usage-900', 'ac'."""
    if cap is None:
        return "ac" if src == "on_ac" else "boost"
    fam, _, val = (src or "").partition(":")
    if fam == "temp" and val:
        return f"temp-{val}"
    if fam == "usage":
        return f"usage-{cap}"
    return f"cap-{cap}"


def home_of_current_user() -> str:
    """Home directory of the user we are running for.

    Under sudo we want the INVOKING user's home (for ~-paths in the config,
    e.g. log_path), not root's.
    """
    su = os.environ.get("SUDO_USER")
    if su:
        try:
            return pwd.getpwnam(su).pw_dir
        except KeyError:
            pass
    return os.path.expanduser("~")


def account_home() -> str:
    """The shell account's home directory (from /etc/passwd), NOT whatever
    $HOME the launching environment claims.  The default config/log paths
    resolve against this, so launching from a directory-redirected HOME
    does not split the config across two homes."""
    su = os.environ.get("SUDO_USER")
    if su:
        try:
            return pwd.getpwnam(su).pw_dir
        except KeyError:
            pass
    try:
        return pwd.getpwuid(os.getuid()).pw_dir
    except KeyError:
        return os.path.expanduser("~")


def default_config_path() -> Path:
    return Path(account_home()) / ".config" / "manage-cpu-temperature" / "config.toml"


def default_log_path() -> Path:
    return Path(account_home()) / ".local" / "state" / "manage-cpu-temperature" / "log.jsonl"


def expand_path(p: str) -> Path:
    """Expand ~ against the invoking user's home, sudo-aware.

    We must expand ~ ourselves: under sudo HOME is root's, so items like
    log_path = "~/logs/..." would otherwise land in /root.
    """
    if p.startswith("~"):
        p = home_of_current_user() + p[1:]
    return Path(os.path.expanduser(p)).resolve()


# --------------------------------------------------------------------------
# Config
# --------------------------------------------------------------------------

class ConfigError(Exception):
    pass


class Config:
    """Loads, validates and exposes config values. Reload-safe."""

    def __init__(self, path: Path, noisy: bool = True):
        self.path = path
        self.raw: dict = {}
        self.mtime: float = 0.0
        self.warnings: list[str] = []
        self._load(initial=True, noisy=noisy)

    # -- keys we know about, for validation warnings --------------------
    KNOWN_TOP = {"sampling_seconds", "ignore_on_ac", "logging", "log_path",
                 "temperature", "shift_rule", "burst_rule", "activity_rule",
                 "idle", "apply"}
    KNOWN = {
        "temperature": {"sensor", "smoothing_samples", "min_dwell_seconds",
                        "ignore_on_ac"},
        "temperature.step": {"enabled", "enter_temp", "exit_temp", "cap_mhz",
                             "ignore_on_ac", "name",
                             "cannot_be_suppressed_by"},
        "shift_rule": {"enabled", "avg_usage_below", "seconds", "cap_mhz",
                       "exit_average_above", "exit_seconds", "name",
                       "ignore_on_ac", "cannot_be_suppressed_by"},
        "activity_rule": {"enabled", "name", "processes", "min_cpu_percent"},
        "burst_rule": {"enabled", "name", "ignore_on_ac", "seconds",
                       "per_core", "cpu_average_above",
                       "busiest_core_always_above",
                       "busiest_core_average_above"},
        "idle": {"enabled", "seconds", "command"},
        "apply": {"enabled", "command"},
    }

    def _load(self, initial: bool, noisy: bool = True):
        try:
            text = self.path.read_text()
        except FileNotFoundError:
            raise ConfigError(f"config file not found: {self.path}")
        except OSError as e:
            raise ConfigError(f"cannot read {self.path}: {e}")
        try:
            data = tomllib.loads(text)
        except tomllib.TOMLDecodeError as e:
            raise ConfigError(f"bad config in {self.path}: {e}")

        self.mtime = self.path.stat().st_mtime
        self.warnings = []
        for k in data:
            if k not in self.KNOWN_TOP:
                self.warnings.append(f"unknown top-level key {k!r}")
        self.raw = data or {}

        # Scalars --------------------------------------------------------
        self.sampling = float(self.raw.get("sampling_seconds", 1.0))
        if not (0.1 <= self.sampling <= 60):
            self.warnings.append("sampling_seconds out of sane range; using 1")
            self.sampling = 1.0
        self.ignore_on_ac = bool(self.raw.get("ignore_on_ac", False))
        self.logging = bool(self.raw.get("logging", False))
        self.log_path = expand_path(str(self.raw.get("log_path"))) if "log_path" in self.raw else default_log_path()

        # Temperature ------------------------------------------------------
        temp = self.raw.get("temperature", {})
        for k in temp:
            if k not in self.KNOWN["temperature"] and k != "step":
                self.warnings.append(f"[temperature]: unknown key {k!r}")
        self.sensor_mode = str(temp.get("sensor", "auto")).lower()
        if self.sensor_mode not in ("auto", "coretemp", "sensors", "none"):
            self.warnings.append(f"[temperature] sensor mode {self.sensor_mode!r} unknown; using auto")
            self.sensor_mode = "auto"
        self.temp_ignore_on_ac = bool(temp.get("ignore_on_ac", False))
        self.temp_smooth = max(1, int(temp.get("smoothing_samples", 3)))
        self.temp_min_dwell = max(0.0, float(temp.get("min_dwell_seconds", 0.0)))

        # Activity rules ---------------------------------------------------
        # While an activity is active (e.g. a video playing), criteria are
        # suppressed unless they list the activity in their
        # cannot_be_suppressed_by.
        self.activity_rules = []
        for rule in self.raw.get("activity_rule", []):
            for k in rule:
                if k not in self.KNOWN["activity_rule"]:
                    self.warnings.append("[[activity_rule]]: unknown key " + repr(k))
            name = str(rule.get("name", "activity"))
            procs = [str(p).lower() for p in rule.get("processes", [])]
            if not procs:
                self.warnings.append(
                    f"[[activity_rule]] {name!r} has no 'processes' to "
                    f"match; rule ignored")
                continue
            if not rule.get("enabled", True):
                continue
            self.activity_rules.append({
                "name": name,
                "processes": procs,
                "min_cpu_percent": max(0.0, float(rule.get("min_cpu_percent", 5.0))),
            })
        self.activity_names = {a["name"] for a in self.activity_rules}

        temp_steps = []
        for step in temp.get("step", []):
            missing = {"enter_temp", "exit_temp", "cap_mhz"} - set(step)
            for k in step:
                if k not in self.KNOWN["temperature.step"]:
                    self.warnings.append("[[temperature.step]]: unknown key " + repr(k))
            if missing:
                self.warnings.append(f"[[temperature.step]] missing {sorted(missing)}; step ignored")
                continue
            if step.get("enabled", True):
                temp_steps.append({
                    "name": (str(step["name"]) if "name" in step else None),
                    "enter": float(step["enter_temp"]),
                    "exit": float(step["exit_temp"]),
                    "cap": int(step["cap_mhz"]),
                    "ignore_on_ac": bool(step.get("ignore_on_ac", False)),
                    "protected_from": {
                        str(a).lower() for a in step.get("cannot_be_suppressed_by", [])},
                })
        # Escalation order: coolest enter first.
        temp_steps.sort(key=lambda s: (s["enter"], s["cap"]))
        for s in temp_steps:
            if s["exit"] > s["enter"]:
                self.warnings.append(
                    f"[[temperature.step]] enter {s['enter']:g} < exit "
                    f"{s['exit']:g}: this state can never engage in a "
                    f"meaningful way (did you mean swap them?)")
            unknown = s["protected_from"] - self.activity_names
            if unknown:
                self.warnings.append(
                    f"[[temperature.step]] {s.get('name') or '?'}: "
                    f"cannot_be_suppressed_by names unknown activities "
                    f"{sorted(unknown)} (defined: {sorted(self.activity_names)})")
        self.temp_steps = temp_steps
        self.temp_steps_key = tuple(sorted((s["enter"], s["exit"], s["cap"]) for s in temp_steps))

        # Shift rules ------------------------------------------------------
        shift_rules = []
        SHIFT_RENAMED = {"over_seconds": "exit_seconds",
                         "exit_average": "exit_average_above"}
        for rule in self.raw.get("shift_rule", []):
            # Migrate renamed keys before validation, so an old-key config
            # keeps its exit guard instead of silently losing it.
            for old_k, new_k in SHIFT_RENAMED.items():
                if old_k in rule:
                    self.warnings.append(
                        f"[[shift_rule]]: {old_k!r} was renamed to "
                        f"{new_k!r} - using it")
                    val = rule.pop(old_k)
                    rule = {**rule, new_k: val}
            for k in rule:
                if k not in self.KNOWN["shift_rule"]:
                    self.warnings.append("[[shift_rule]]: unknown key " + repr(k))
            missing = {"avg_usage_below", "seconds", "cap_mhz"} - set(rule)
            if missing:
                self.warnings.append(f"[[shift_rule]] missing {sorted(missing)}; rule ignored")
                continue
            if rule.get("enabled", True):
                ea = rule.get("exit_average_above")
                if ea is not None and float(ea) <= float(rule["avg_usage_below"]):
                    self.warnings.append(
                        f"[[shift_rule]] exit_average_above {float(ea):g} <= "
                        f"avg_usage_below {float(rule['avg_usage_below']):g}: "
                        f"the exit guard can never hold the cap")
                shift_rules.append({
                    "name": str(rule.get("name", f"{rule['cap_mhz']}MHz")),
                    "ignore_on_ac": bool(rule.get("ignore_on_ac", False)),
                    "protected_from": {
                        str(a).lower() for a in rule.get("cannot_be_suppressed_by", [])},
                    "avg_below": float(rule["avg_usage_below"]),
                    "seconds": float(rule["seconds"]),
                    "cap": int(rule["cap_mhz"]),
                    "exit_average_above": (float(ea) if ea is not None else None),
                    "exit_seconds": float(rule.get("exit_seconds", 3.0)),
                })
        self.shift_rules = shift_rules
        for r in shift_rules:
            unknown = r["protected_from"] - self.activity_names
            if unknown:
                self.warnings.append(
                    f"[[shift_rule]] {r['name']}: cannot_be_suppressed_by "
                    f"names unknown activities {sorted(unknown)} "
                    f"(defined: {sorted(self.activity_names)})")

        # Burst rules ------------------------------------------------------
        # The threshold key IS the type: exactly one of cpu_average_above /
        # busiest_core_always_above / busiest_core_average_above per rule,
        # carrying the threshold as its value.  per_core = true divides the
        # cpu_average_above threshold by the core count (smeared rule).
        burst_rules = []
        THRESHOLD_KEYS = ("cpu_average_above", "busiest_core_always_above",
                          "busiest_core_average_above")
        LEGACY_TYPES = {
            "aggregate_above": ("cpu_average_above", None),
            "busiest_core_above": ("busiest_core_always_above",
                                   "busiest_core_average_above"),
        }
        for rule in self.raw.get("burst_rule", []):
            for k in rule:
                if k not in self.KNOWN["burst_rule"]:
                    if k == "type":
                        continue   # handled below with a rename hint
                    self.warnings.append("[[burst_rule]]: unknown key " + repr(k))
            if "type" in rule:
                old = str(rule["type"]).lower()
                if old in LEGACY_TYPES:
                    main, alt = LEGACY_TYPES[old]
                    hint = f"{main!r}" + (f" or {alt!r}" if alt else "")
                    self.warnings.append(
                        f"[[burst_rule]]: 'type = {old!r}' was replaced by "
                        f"threshold keys - write {hint} = <percent>; "
                        f"rule ignored")
                else:
                    self.warnings.append(
                        f"[[burst_rule]]: unknown type {old!r}; rule ignored")
                continue
            present = [k for k in THRESHOLD_KEYS if k in rule]
            if len(present) > 1:
                self.warnings.append(
                    "[[burst_rule]]: threshold keys are mutually exclusive "
                    f"- found {present}; rule ignored")
                continue
            if not present:
                self.warnings.append(
                    "[[burst_rule]]: needs one threshold key: "
                    f"{', '.join(THRESHOLD_KEYS)}; rule ignored")
                continue
            rtype = present[0]
            thr = float(rule[rtype])
            per_core = bool(rule.get("per_core", False))
            if thr <= 0:
                self.warnings.append(
                    "[[burst_rule]] threshold must be above 0 - a zero "
                    "threshold would fire every sample; rule ignored")
                continue
            if rule.get("enabled", True):
                burst_rules.append({
                    "name": str(rule.get("name", rtype)),
                    "type": rtype,
                    "ignore_on_ac": bool(rule.get("ignore_on_ac", False)),
                    "value": thr,
                    "per_core": per_core,
                    "seconds": float(rule.get("seconds", 2)),
                })
        self.burst_rules = burst_rules

        # Idle gate --------------------------------------------------------
        idle = self.raw.get("idle", {})
        for k in idle:
            if k not in self.KNOWN["idle"]:
                self.warnings.append("[idle]: unknown key " + repr(k))
        self.idle_enabled = bool(idle.get("enabled", False))
        self.idle_seconds = float(idle.get("seconds", 60))
        self.idle_command = idle.get("command", "xprintidle")

        # Applying ---------------------------------------------------------
        app = self.raw.get("apply", {})
        for k in app:
            if k not in self.KNOWN["apply"]:
                self.warnings.append("[apply]: unknown key " + repr(k))
        self.apply_enabled = bool(app.get("enabled", True))
        self.apply_command = str(app.get("command", "cpupower frequency-set -u {cap}"))

        if noisy and self.warnings:
            for w in self.warnings:
                print(f"config warning: {w}", file=sys.stderr)
            self.warnings = []  # mention each warning once per load

    def reload(self) -> bool:
        """Returns True if the file changed and was re-loaded."""
        try:
            mt = self.path.stat().st_mtime
        except OSError:
            return False
        if mt <= self.mtime:
            return False
        try:
            self._load(initial=False)
            print(f"{log_time(time.time())} config reloaded from {self.path}", flush=True)
        except ConfigError as e:
            print(f"{log_time(time.time())} config reload FAILED, keeping old config: {e}",
                  file=sys.stderr, flush=True)
            return False
        return True


def ensure_default_config(path: Path) -> None:
    """Write the default config if it does not exist yet."""
    if path.exists():
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(DEFAULT_CONFIG.replace("{PROG}", PROG))
    print(f"{PROG}: wrote default config to {path} - edit it to taste; "
          f"defaults are safe to run with.", flush=True)


# --------------------------------------------------------------------------
# Hardware samplers
# --------------------------------------------------------------------------

class UsageSampler:
    """Per-core + aggregate CPU usage percentages decoded from /proc/stat."""

    def __init__(self):
        # name -> (idle_ticks, total_ticks)
        self.prev: dict[str, tuple[int, int]] = {}
        self.ncpu = os.cpu_count() or 1

    def sample(self) -> dict[str, float]:
        """Returns {'agg':X, 'core':[per-core %...]}; missing keys on the
        very first call (a delta needs two samples)."""
        rows: dict[str, tuple[int, int]] = {}
        try:
            with open("/proc/stat", "rb") as f:
                for line_b in f:
                    line = line_b.decode()
                    if not line.startswith("cpu"):
                        continue
                    parts = line.split()
                    name, fields = parts[0], [int(x) for x in parts[1:10]]
                    idle_frac = fields[3] + fields[4]          # idle + iowait
                    total = sum(fields[:8])                    # exclude *guest* double-count
                    rows[name] = (idle_frac, total)
        except OSError as e:
            print(f"{PROG}: cannot read /proc/stat: {e}", file=sys.stderr)
            return {}

        out: dict[str, float] = {}
        for name, (idle_frac, total) in rows.items():
            prev = self.prev.get(name)
            self.prev[name] = (idle_frac, total)
            if prev is None:
                continue
            didle, dtotal = idle_frac - prev[0], total - prev[1]
            if dtotal > 0:
                out[name] = (dtotal - didle) / dtotal * 100.0

        result: dict[str, float] = {}
        if "cpu" in out:
            result["agg"] = out["cpu"]
        cores = [out[f"cpu{i}"] for i in range(self.ncpu) if f"cpu{i}" in out]
        if len(cores) == self.ncpu:
            result["cores"] = cores
            result["busiest"] = max(cores)
        return result


class Temps:
    """Core temperature readings, °C.  Prefers coretemp sysfs, falls back
    to the `sensors` command.  Re-probes sysfs on failure, so a driver
    that comes back is picked up again."""

    def __init__(self, mode: str):
        self.mode = mode
        self.hwdir: Path | None = None
        self.warned = False
        self.sensors_re = re.compile(r"^(Core\s*\d+):\s*\+?(\d+)")

    def set_mode(self, mode: str):
        self.mode = mode

    def _find_coretemp(self) -> Path | None:
        for cand in Path("/sys/class/hwmon").glob("hwmon*"):
            try:
                if (cand / "name").read_text().strip() == "coretemp":
                    return cand
            except OSError:
                continue
        return None

    def _from_sensors(self) -> list[int] | None:
        try:
            out = subprocess.run(["sensors"], capture_output=True, text=True,
                                 timeout=5).stdout
        except (OSError, subprocess.SubprocessError):
            out = ""
        vals = [int(m.group(2)) for m in self.sensors_re.finditer(out)]
        return vals or None

    def read(self) -> list[int] | None:
        """List of per-core temperature ints, or None when unavailable."""
        if self.mode == "none":
            return None
        if self.mode in ("auto", "coretemp"):
            try:
                vals = self._read_sysfs()
                if vals:
                    return vals
            except OSError:
                self.hwdir = None
        return self._from_sensors()

    def _read_sysfs(self) -> list[int]:
        d = self.hwdir
        if d is None:
            d = self.hwdir = self._find_coretemp()
        if d is None:
            return []
        core_vals: list[int] = []
        all_vals: list[int] = []
        for p in sorted(d.glob("temp*_input")):
            try:
                celsius = int(p.read_text().strip()) // 1000
            except (OSError, ValueError):
                continue
            all_vals.append(celsius)
            label_file = p.with_name(p.name.replace("_input", "_label"))
            try:
                label = label_file.read_text().strip()
            except OSError:
                label = ""
            if label.lower().startswith("core"):
                core_vals.append(celsius)
        # Prefer the per-core readings; only fall back to everything
        # (which may include a Package sensor) when labels are absent.
        return core_vals or all_vals


class IdleReader:
    """Milliseconds since the user's last input via xprintidle (X11)."""

    def __init__(self, command: str | None):
        self.command = command
        self.binary = shutil.which(command) if command else None
        self.warned = False

    def set_command(self, cmd: str):
        if cmd != self.command:
            self.command = cmd
            self.binary = shutil.which(cmd) if cmd else None
            self.warned = False

    def read_ms(self) -> int | None:
        """Idle ms, or None if unavailable (negative never happens)."""
        if self.command is None:
            return None
        if self.binary is None:
            if not self.warned:
                print(f"{PROG}: idle command {self.command!r} is not installed "
                      f"- user-idle readings unavailable", file=sys.stderr, flush=True)
                self.warned = True
            return None
        try:
            out = subprocess.run([self.binary], capture_output=True, text=True,
                                 timeout=3).stdout.strip()
            return int(out)
        except (OSError, subprocess.SubprocessError, ValueError):
            # e.g. DISPLAY unset, X gone, Wayland session
            if not self.warned:
                print(f"{PROG}: failed to run {self.command!r} - is this an X11 "
                      f"session? (milestone 2 adds Wayland support)",
                      file=sys.stderr, flush=True)
                self.warned = True
            return None


class FanReader:
    """Fan RPM via hwmon fan*_input.  Returns None where not exposed
    (true on this ASUS machine, sadly)."""

    def __init__(self):
        self.files: list[tuple[str, Path]] | None = None

    def _probe(self):
        self.files = []
        for d in Path("/sys/class/hwmon").glob("hwmon*"):
            try:
                chip = (d / "name").read_text().strip()
            except OSError:
                continue
            for p in d.glob("fan*_input"):
                label = p.name.removesuffix("_input")
                self.files.append((f"{chip}.{label}" if len(self.files) > 0 else chip, p))

    def read(self) -> dict[str, int] | None:
        if self.files is None:
            self._probe()
        if not self.files:
            return None
        out: dict[str, int] = {}
        for name, p in self.files:
            try:
                out[name] = int(p.read_text().strip())
            except (OSError, ValueError):
                continue
        return out or None


def on_ac_power() -> bool | None:
    """(True when mains power is connected, False on battery, None unknown.

    Charging is NOT the test: with a battery charge limit (e.g. holding a
    laptop at 60%) the battery reports 'Not charging' while plugged in.
    So: any non-battery power supply that is ONLINE counts as mains;
    a battery reporting Charging/Full is a fallback for kernels that do
    not expose `online`."""
    mains = False
    seen_battery = False
    try:
        entries = sorted(Path("/sys/class/power_supply").glob("*"))
    except OSError:
        return None
    for d in entries:
        try:
            typ = (d / "type").read_text().strip().lower() if (d / "type").exists() else ""
        except OSError:
            continue
        if typ == "battery":
            try:
                status = (d / "status").read_text().strip().upper()
            except OSError:
                continue
            if status.startswith(("CHARGING", "FULL")):
                mains = True
            elif status == "DISCHARGING":
                seen_battery = True
            continue
        online = d / "online"
        try:
            if online.exists() and int(online.read_text().strip()) == 1:
                mains = True
        except (OSError, ValueError):
            continue
    if mains:
        return True
    return False if seen_battery else None


def read_max_freq() -> int:
    """Machine max frequency in MHz from sysfs (fallback 2400)."""
    for f in ("/sys/devices/system/cpu/cpu0/cpufreq/cpuinfo_max_freq",
              "/sys/devices/system/cpu/cpu0/cpufreq/scaling_max_freq"):
        try:
            return int(Path(f).read_text().strip()) // 1000
        except (OSError, ValueError):
            continue
    return 2400


def read_min_freq() -> int:
    for f in ("/sys/devices/system/cpu/cpu0/cpufreq/cpuinfo_min_freq",
              "/sys/devices/system/cpu/cpu0/cpufreq/scaling_min_freq"):
        try:
            return int(Path(f).read_text().strip()) // 1000
        except (OSError, ValueError):
            continue
    return 400


def read_governors() -> tuple[str | None, str | None]:
    cur = avail = None
    try:
        cur = (Path("/sys/devices/system/cpu/cpu0/cpufreq/scaling_governor")
               .read_text().strip())
    except OSError:
        pass
    try:
        avail = (Path("/sys/devices/system/cpu/cpu0/cpufreq/"
                      "scaling_available_governors").read_text().strip())
    except OSError:
        pass
    return cur, avail


def read_current_freqs() -> list[int] | None:
    vals = []
    cpu_root = Path("/sys/devices/system/cpu")
    for d in sorted(cpu_root.glob("cpu[0-9]*")):
        p = d / "cpufreq" / "scaling_cur_freq"
        try:
            vals.append(int(p.read_text().strip()) // 1000)
        except (OSError, ValueError):
            continue
    return vals or None


# --------------------------------------------------------------------------
# Decision machinery
# --------------------------------------------------------------------------

class TempMachine:
    """The boost/calm/cool hysteresis machine from the shell script.

    Steps are ordered coolest-enter first.  Rising past a hotter step's
    enter_temp climbs one level per sample; dropping below the current
    step's exit_temp descends one level.  State None == boost.
    Each step may carry a `name` ('calm', 'cool', ...); if absent,
    'calm'/'cool' are applied by position.
    """

    DEFAULT_STEP_NAMES = ("calm", "cool")

    def __init__(self, steps: list[dict]):
        self.steps = steps
        self.state_idx: int | None = None
        self.steps_key = tuple(sorted((s["enter"], s["exit"], s["cap"],
                                       s.get("name") or "")
                                      for s in steps))
        self.recovery_since: float | None = None
        self.names = {None: "boost"}
        for i, s in enumerate(steps):
            default = (self.DEFAULT_STEP_NAMES[i] if i < len(self.DEFAULT_STEP_NAMES)
                       else f"calm{i}")
            self.names[i] = s.get("name") or default

    def name(self) -> str:
        return self.names[self.state_idx]

    def update(self, temp: int | None, now: float = 0.0,
               min_dwell: float = 0.0) -> int | None:
        """Returns the cap this machine proposes (None = full speed).

        Asymmetry: entering (or deepening) a limitation is IMMEDIATE, but
        stepping back down requires the temperature to have stayed below
        exit_temp for min_dwell seconds continuously - be more sure
        before boosting again.
        """
        steps = self.steps
        was = self.state_idx
        if temp is None or not steps:
            return None
        # Escalate while toasty - never wait.
        while (self.state_idx is None and temp > steps[0]["enter"]) or \
              (self.state_idx is not None
               and self.state_idx + 1 < len(steps)
               and temp > steps[self.state_idx + 1]["enter"]):
            self.state_idx = 0 if self.state_idx is None else self.state_idx + 1
        # Recovery: one level down, only once the sensor has continuously
        # been below this step's exit threshold for min_dwell.
        if self.state_idx is not None and temp < steps[self.state_idx]["exit"]:
            if self.recovery_since is None:
                self.recovery_since = now
            elif now - self.recovery_since >= min_dwell:
                self.state_idx = (None if self.state_idx == 0
                                  else self.state_idx - 1)
        else:
            self.recovery_since = None   # any hot reading resets recovery
        if self.state_idx != was:
            self.recovery_since = None
        return None if self.state_idx is None else steps[self.state_idx]["cap"]


def eval_shift_rules(rules: list[dict], history: deque, now: float,
                     reset_t: float, idle_needed: bool,
                     idle_ms: int | None, idle_req_ms: float,
                     sampling: float,
                     skip_idx: set[int] = frozenset()) -> list[dict]:
    """Rules whose 120s-ish window has been quiet (and idle, if gated).
    skip_idx: rule indices currently inactive (e.g. ignore_on_ac)."""
    matches = []
    for i, rule in enumerate(rules):
        if i in skip_idx:
            continue
        win = [s for s in history
               if now - rule["seconds"] <= s["t"] <= now and s["t"] > reset_t
               and s.get("agg") is not None]
        if not win:
            continue
        # Require a full window of samples, not just one instant.
        span = win[-1]["t"] - win[0]["t"] + sampling
        if span + 0.05 < rule["seconds"]:
            continue
        avg = sum(s["agg"] for s in win) / len(win)
        if avg >= rule["avg_below"]:
            continue
        if idle_needed and (idle_ms is None or idle_ms < idle_req_ms):
            continue
        matches.append(rule)
    return matches


def eval_burst_rules(rules: list[dict], history: deque, now: float,
                     ncpu: int) -> list[dict]:
    """Rules that detect current demand for power."""
    matches = []
    for rule in rules:
        win = [s for s in history if s["t"] is not None
               and now - rule["seconds"] <= s["t"] <= now]
        if not win:
            continue
        if rule["type"] == "cpu_average_above":
            vals = [s["agg"] for s in win if s.get("agg") is not None]
            if not vals:
                continue
            thr = rule["value"] / ncpu if rule["per_core"] else rule["value"]
            avg = sum(vals) / len(vals)
            if avg > thr:
                matches.append({**rule, "match_text": (
                    f"{rule['seconds']:.0f}s avg {avg:.1f}% > "
                    f"{thr:g}%")})
        else:  # busiest_core_always_above / busiest_core_average_above
            busy = [s.get("busiest") for s in win
                    if s.get("busiest") is not None]
            if len(busy) < 2:
                continue
            if rule["type"] == "busiest_core_average_above":
                # the MEAN busiest core over the window: sustained busy
                # pressure that tolerates brief dips.
                avg = sum(busy) / len(busy)
                if avg >= rule["value"]:
                    matches.append({**rule, "match_text": (
                        f"{rule['seconds']:.0f}s busiest-core avg "
                        f"{avg:.1f}% >= {rule['value']:g}%")})
            else:  # busiest_core_always_above
                # EVERY sample in the window has its busiest core at/above
                # the value: work pegging cores for the whole `seconds`,
                # whichever core the scheduler parked it on.  One quiet
                # sample kills it.
                if all(v >= rule["value"] for v in busy):
                    matches.append({**rule, "match_text": (
                        f"{rule['seconds']:.0f}s busiest-core >= {rule['value']:g}% "
                        f"for {len(busy)} samples (min {min(busy):.1f}%)")})
    return matches


# --------------------------------------------------------------------------
# The daemon
# --------------------------------------------------------------------------

class Manager:
    def __init__(self, args):
        self.verbose = args.verbose
        self.watch = args.watch
        self.stop = False
        self.hup = False

        self.cfg_path = expand_path(args.config) if args.config else default_config_path()
        ensure_default_config(self.cfg_path)
        self.cfg = Config(self.cfg_path, noisy=True)

        self.max_freq = read_max_freq()
        self._applied_marker = object()
        self.applied = self._applied_marker   # sentinel: first apply always runs

        self.usage = UsageSampler()
        self.temps = Temps(self.cfg.sensor_mode)
        self.temp_machine = TempMachine(self.cfg.temp_steps)
        self.idle = IdleReader(self.cfg.idle_command if self.cfg.idle_enabled
                               else None)
        # Idle is always sampled & logged for future analysis, even when the
        # gate criterion is disabled (plain xprintidle runner):
        self.idle_logger = IdleReader("xprintidle")
        self.fan = FanReader()
        self.activity_sampler = ProcessActivitySampler()

        self.history = deque(maxlen=MAX_HISTORY_SAMPLES)
        self.reset_t = 0.0   # samples older than this cannot arm shift rules
        self.idle_active_prev = False
        self.prev_usage_limiting = False
        self.armed: set[int] = set()   # armed shift-rule indices
        self.prev_state_name = "boost"
        self.last_reasons: list[str] = []

        self._logf = None
        self._log_path_open = None

        signal.signal(signal.SIGINT, self._sig)
        signal.signal(signal.SIGTERM, self._sig)
        try:
            signal.signal(signal.SIGHUP, self._hup)
        except (AttributeError, OSError):
            pass

    # ------------------------------------------------------------------
    def _sig(self, signum, _frame):
        self.stop = True

    def _hup(self, _signum, _frame):
        self.hup = True

    def vprint(self, msg: str):
        if self.verbose >= 1:
            print(f"{log_time(time.time())} {msg}", flush=True)

    def vvprint(self, msg: str):
        if self.verbose >= 2:
            print(f"{log_time(time.time())} {msg}", flush=True)

    # ------------------------------------------------------------------
    def jsonlog(self, record: dict):
        if not self.cfg.log_path:
            return
        if self.cfg.logging:
            if self._log_path_open != self.cfg.log_path:
                if self._logf:
                    self._logf.close()
                try:
                    self.cfg.log_path.parent.mkdir(parents=True, exist_ok=True)
                    self._logf = open(self.cfg.log_path, "a")
                    self._log_path_open = self.cfg.log_path
                except OSError as e:
                    print(f"{PROG}: cannot open log {self.cfg.log_path}: {e}",
                          file=sys.stderr, flush=True)
                    self.cfg.log_path = None
                    return
            self._logf.write(json.dumps(record, separators=(",", ":")) + "\n")
            self._logf.flush()

    # ------------------------------------------------------------------
    def maybe_reload(self):
        reloaded = False
        if self.hup:
            self.hup = False
            reloaded = self.cfg.reload()
        elif self.watch:
            reloaded = self.cfg.reload()
        if not reloaded:
            return
        self.temps.set_mode(self.cfg.sensor_mode)
        # Armed states rebuild with the new rule objects; the temperature
        # machine is (re)built by decide() whenever its active step
        # composition changes (AC state and/or newly loaded config).
        self.armed.clear()   # rule objects were rebuilt
        self.idle.set_command(self.cfg.idle_command if self.cfg.idle_enabled else None)
        self.idle_logger.set_command("xprintidle")

    # ------------------------------------------------------------------
    def apply_cap(self, cap: int | None, src: str | None,
                  extra: dict | None = None):
        """Apply the cap (MHz or None = full speed) if it changed."""
        if cap == self.applied:
            return
        prev = self.applied
        formatted = fmt_freq_mhz(cap if cap is not None else self.max_freq)
        if self.cfg.apply_enabled:
            cmd = self.cfg.apply_command.replace("{cap}", formatted)
            try:
                parts = shlex.split(cmd)
                res = subprocess.run(parts, capture_output=True, text=True)
                if res.returncode != 0:
                    print(f"{PROG}: apply command failed rc={res.returncode}: "
                          f"{cmd}\n{res.stderr.strip()}", file=sys.stderr, flush=True)
            except OSError as e:
                print(f"{PROG}: cannot run apply command: {e}", file=sys.stderr)
        self.applied = cap
        if prev in (None, self._applied_marker) and cap is None:
            return  # nothing to record: startup with an uncapped decision
        freqs = read_current_freqs()
        fmin = min(freqs) if freqs else None
        prev_txt = "boost" if prev is None or prev is self._applied_marker else fmt_freq_mhz(prev)
        new_txt = "boost" if cap is None else fmt_freq_mhz(cap)
        msg = f"Cap: {prev_txt} -> {new_txt}"
        if extra and extra.get("prev_state") and extra.get("state"):
            msg += f" [{extra['prev_state']} -> {extra['state']}]"
        reasons = (extra or {}).get("reasons") or []
        if reasons:
            msg += ": " + "; ".join(reasons)
        else:
            msg += f" ({src or 'startup'})"
        if fmin is not None:
            msg += f" [current min freq {fmt_freq_mhz(fmin)}]"
        print(f"{log_time(time.time())} {msg}", flush=True)
        ev = {"typ": "cap", "t": round(time.time(), 3),
              "from": None if prev in (None, self._applied_marker) else prev,
              "to": cap, "src": src or "startup"}
        if extra:
            ev.update(extra)
        self.jsonlog(ev)

    def over_exit(self, rule: dict, now: float) -> float | None:
        """Recent average over the rule's exit window when it is above the
        rule's exit_average_above (sustained work, not a blip); None otherwise."""
        vals = [s["agg"] for s in self.history
                if s.get("agg") is not None
                and now - rule["exit_seconds"] <= s["t"] <= now]
        if len(vals) < 2:
            return None
        avg = sum(vals) / len(vals)
        return avg if avg >= rule["exit_average_above"] else None

    # ------------------------------------------------------------------
    def decide(self, now: float, tmax: int | None, idle_ms: int | None,
               ac: bool | None, activities: list[str]):
        """The heart: propose caps from every criterion, pick the lowest,
        and assemble an English reason for everything that mattered."""
        temp_state = self.temp_machine.name()
        lift_texts: list[str] = []     # what ended (or cleared) a limit
        hold_texts: list[str] = []     # what is still keeping a limit
        arm_texts: list[str] = []      # what just armed
        fresh: set[int] = set()        # rules armed in this very call
        if self.cfg.ignore_on_ac and ac:
            # Old shell-script behaviour: on AC power, manage nothing.
            # The temp machine is left untouched (it resumes when off AC).
            self.last_reasons = ["on AC power: managing disabled (config)"]
            return None, "on_ac", temp_state, None

        # Per-criterion/per-rule gating.
        # 1) AC: anything flagged ignore_on_ac sleeps while ON AC (ac is
        #    None when there is no battery info - that counts as active).
        # 2) Activities: while an activity is active (e.g. a video
        #    playing), rules and temp steps are suppressed UNLESS they list
        #    that activity in their cannot_be_suppressed_by.
        # The temperature machine is rebuilt whenever its active step
        # composition changes (plug, activity start/stop, config reload) -
        # it re-reaches the right depth within a sample or two.
        skip_reasons: dict[int, str] = {}
        for i, r in enumerate(self.cfg.shift_rules):
            reasons = []
            if ac and r["ignore_on_ac"]:
                reasons.append("on AC power")
            hit = [a for a in activities
                   if a not in r["protected_from"]]
            if hit:
                reasons.append(f"{', '.join(hit)} active")
            if reasons:
                skip_reasons[i] = "; ".join(reasons)
        skip_rules = set(skip_reasons)
        active_temp_steps = [
            s for s in self.cfg.temp_steps
            if not (ac and (s["ignore_on_ac"] or self.cfg.temp_ignore_on_ac))
            and not [a for a in activities
                     if a not in s["protected_from"]]]
        temp_key = tuple((s["enter"], s["exit"], s["cap"], s.get("name") or "")
                         for s in active_temp_steps)
        if temp_key != self.temp_machine.steps_key:
            self.temp_machine = TempMachine(active_temp_steps)
            why = f" (activities: {', '.join(activities)})" if activities else ""
            self.vprint(f"active temperature steps changed (AC state/activities"
                        f"{why}/config); temp state reset")

        # Sensor smoothing: median of the last N samples' hottest core,
        # so one blip - hot or cool - cannot flap the state machine.
        # (History already includes the current sample.)
        smooth_temp = tmax
        if self.cfg.temp_smooth > 1 and tmax is not None:
            vals = [s["tmax"] for s in self.history
                    if s.get("tmax") is not None][-(self.cfg.temp_smooth):]
            if vals:
                smooth_temp = int(median(vals))

        prev_idx = self.temp_machine.state_idx
        prev_temp_state = self.temp_machine.name()
        temp_cap = self.temp_machine.update(smooth_temp, now,
                                            self.cfg.temp_min_dwell)
        temp_state = self.temp_machine.name()

        # English reason for any temperature state change.
        temp_reason = ""
        if self.temp_machine.state_idx != prev_idx:
            # NOTE: index into the machine's OWN step list - which can be a
            # reduced composition when steps are ignore_on_ac on AC.
            steps = self.temp_machine.steps
            new_idx = self.temp_machine.state_idx
            if new_idx is None:
                temp_reason = (f"recovered: cores under "
                               f"{steps[prev_idx]['exit']:g}°C for "
                               f"{self.cfg.temp_min_dwell:g}s")
            else:
                verb = ("cooling further" if prev_idx is not None
                        else "calming")
                temp_reason = (f"{verb}: cores {smooth_temp:g}°C > "
                               f"{steps[new_idx]['enter']:g}°C")

        ncpu = self.usage.ncpu

        # -- burst rules -------------------------------------------------
        burst_rules_active = [b for b in self.cfg.burst_rules
                              if not (ac and b["ignore_on_ac"])]
        bursts = eval_burst_rules(burst_rules_active, self.history, now, ncpu)
        if bursts:
            self.reset_t = now
            names = [f"{b['name']}: {b['match_text']}" for b in bursts]
            self.vprint(f"burst! ({', '.join(names)}): usage-limiting cleared")
            self.jsonlog({"typ": "burst", "t": round(now, 3), "rules": names})
            lift_texts.append(
                f"burst ({', '.join(names)}): all usage caps lifted")

        # -- idle gate: wake on user activity -----------------------------
        idle_req_ms = self.cfg.idle_seconds * 1000
        idle_now = (self.cfg.idle_enabled and idle_ms is not None
                    and idle_ms >= idle_req_ms)
        if self.cfg.idle_enabled and self.idle_active_prev and not idle_now:
            self.reset_t = now
            self.armed.clear()
            self.vprint("wake! user stopped being idle: usage-limiting cleared")
            self.jsonlog({"typ": "wake", "t": round(now, 3)})
            lift_texts.append("user stopped being idle: caps lifted")
        self.idle_active_prev = idle_now

        # -- shift rules ---------------------------------------------------
        # Each rule holds a small state: once it arms, it keeps proposing
        # its cap until a burst, a user wake, or SUSTAINED usage above its
        # exit_average_above un-arms it.  A single busy blip can neither start
        # nor end a limitation, which is what killed the flip-flopping.
        usage_cap: int | None = None
        if bursts:
            self.armed.clear()   # a burst lifts usage-based limiting
        else:
            entry = eval_shift_rules(
                self.cfg.shift_rules, self.history, now, self.reset_t,
                self.cfg.idle_enabled, idle_ms, idle_req_ms, self.cfg.sampling,
                skip_idx=skip_rules)
            entry_idx = {i for i, rr in enumerate(self.cfg.shift_rules)
                         if any(m is rr for m in entry)}
            for i, r in enumerate(self.cfg.shift_rules):
                if i in skip_rules:
                    # ignore_on_ac or an active activity this rule does not
                    # exempt itself from: it sleeps now, and if it was
                    # holding a cap from before, lift it with an
                    # explanation.
                    if i in self.armed:
                        self.armed.discard(i)
                        lift_texts.append(
                            f"{r['name']} disabled ({skip_reasons[i]})")
                        self.jsonlog({"typ": "shift", "t": round(now, 3),
                                      "event": "disarmed", "rule": i,
                                      "cap": r["cap"]})
                    continue
                if i in self.armed and r["exit_average_above"] is None:
                    # No exit guard configured: legacy semantics - the cap
                    # holds only while the full quiet window still matches.
                    if i in entry_idx:
                        usage_cap = (r["cap"] if usage_cap is None
                                     else min(usage_cap, r["cap"]))
                    else:
                        self.armed.discard(i)
                elif i in self.armed:
                    avg = self.over_exit(r, now)
                    if avg is not None:
                        self.armed.discard(i)
                        self.reset_t = now   # re-entry needs a full window
                        self.vprint(f"usage cap lifted: avg over last "
                                    f"{r['exit_seconds']:g}s >= "
                                    f"{r['exit_average_above']:g}%")
                        self.jsonlog({"typ": "shift", "t": round(now, 3),
                                      "event": "disarmed", "rule": i,
                                      "cap": r["cap"]})
                        lift_texts.append(
                            f"{r['name']} lifted: {r['exit_seconds']:g}s avg "
                            f"{avg:.1f}% >= exit "
                            f"{r['exit_average_above']:g}%")
                if i in self.armed and r["exit_average_above"] is not None:
                    usage_cap = (r["cap"] if usage_cap is None
                                 else min(usage_cap, r["cap"]))
                elif i not in self.armed and i in entry_idx:
                    self.armed.add(i)
                    fresh.add(i)
                    self.jsonlog({"typ": "shift", "t": round(now, 3),
                                  "event": "armed", "rule": i,
                                  "cap": r["cap"]})
                    usage_cap = (r["cap"] if usage_cap is None
                                 else min(usage_cap, r["cap"]))
                    win = [s["agg"] for s in self.history
                           if s.get("agg") is not None
                           and now - r["seconds"] <= s["t"] <= now]
                    if win:
                        arm_texts.append(
                            f"{r['name']} armed: {r['seconds']:.0f}s avg "
                            f"{sum(win)/len(win):.1f}% < "
                            f"{r['avg_below']:g}%")

            # Why the still-armed rules are holding their caps right now.
            for i in self.armed:
                if i in fresh:
                    continue   # the "armed:" line already covers these
                r = self.cfg.shift_rules[i]
                win = [s["agg"] for s in self.history
                       if s.get("agg") is not None
                       and now - r["seconds"] <= s["t"] <= now]
                if not win:
                    continue
                avg = sum(win) / len(win)
                if r["exit_average_above"] is not None:
                    hold_texts.append(
                        f"{r['name']} holds: {r['seconds']:.0f}s avg "
                        f"{avg:.1f}% < {r['avg_below']:g}% (exit needs "
                        f"{r['exit_seconds']:g}s avg >= "
                        f"{r['exit_average_above']:g}%)")
                else:
                    hold_texts.append(
                        f"{r['name']} holds: {r['seconds']:.0f}s avg "
                        f"{avg:.1f}% < {r['avg_below']:g}%")

        # -- combine: whichever is lower trumps ----------------------------
        proposals: list[tuple[str | None, int | None]] = []
        if temp_cap is not None:
            proposals.append((f"temp:{temp_state}", temp_cap))
        if usage_cap is not None:
            proposals.append(("usage", usage_cap))
        self.last_reasons = [t for t in (temp_reason, *lift_texts,
                                         *arm_texts) if t] + hold_texts
        if not proposals:
            # Landing in boost: say WHY we left whatever limited us last.
            reason = "boost"
            if prev_temp_state != "boost" and temp_state == "boost":
                reason = f"temp-recovered ({smooth_temp:g}C)"
            elif self.prev_usage_limiting and not lift_texts:
                reason = "usage-cleared"
            self.prev_usage_limiting = False
            return None, reason, temp_state, smooth_temp
        src, cap = min(proposals, key=lambda p: p[1] if p[1] is not None else 1 << 30)
        self.prev_usage_limiting = (src == "usage")
        return cap, src, temp_state, smooth_temp

    # ------------------------------------------------------------------
    def run(self):
        cfg = self.cfg
        print(f"{PROG}: pid {os.getpid()}, config {self.cfg_path}, "
              f"sampling every {cfg.sampling:g}s, "
              f"max freq {fmt_freq_mhz(self.max_freq)}", flush=True)
        if cfg.logging:
            print(f"{PROG}: logging to {cfg.log_path}", flush=True)
        if self.watch:
            print(f"{PROG}: watching {self.cfg_path} for changes (-w)", flush=True)
        status_note = "ctrl-c to stop"
        print(f"{PROG}: {status_note}", flush=True)

        # Prime the usage sampler so the second sample has deltas.
        self.usage.sample()

        tick = 0
        while not self.stop:
            started = time.time()
            self.maybe_reload()

            use = self.usage.sample()
            idle_ms = self.idle_logger.read_ms()
            ac = on_ac_power()
            fan = self.fan.read()
            temp_vals = self.temps.read()
            activities = self.activity_sampler.sample(
                self.cfg.activity_rules, self.cfg.sampling)

            rec_t = time.time()
            sample = {
                "t": round(rec_t, 3),
                "agg": round(use["agg"], 1) if "agg" in use else None,
                "cores": [round(c, 1) for c in use["cores"]] if "cores" in use else None,
                "busiest": round(use["busiest"], 1) if "busiest" in use else None,
                "temp": temp_vals,
                "tmax": max(temp_vals) if temp_vals else None,
                "idle": idle_ms,
                "ac": ac,
                "fan": fan,
                "activities": activities,
            }
            self.history.append(sample)

            cap, src, temp_state, smooth_temp = self.decide(
                rec_t, sample["tmax"], idle_ms, ac, activities)
            src_logged = src if src else "boost"
            new_state = state_name(cap, src_logged)
            sample["cap"] = cap
            sample["src"] = src_logged
            sample["state"] = new_state
            sample["st"] = temp_state
            self.jsonlog({"typ": "sample", **sample})

            self.apply_cap(cap, src or None,
                           {"temp": smooth_temp, "st": temp_state,
                            "state": new_state,
                            "prev_state": self.prev_state_name,
                            "reasons": self.last_reasons})
            self.prev_state_name = new_state

            tick += 1
            if self.verbose >= 2 or (self.verbose >= 1 and tick % 15 == 0):
                self.vprint(self.statusline(sample))
            # Sleep out the rest of the interval.
            nap = self.cfg.sampling - (time.time() - started)
            if nap > 0:
                time.sleep(nap)

        # exiting: restore full speed so the machine isn't left clipped
        if self.applied is not self._applied_marker:
            self.vprint("exiting: restoring full speed")
            self.apply_cap(None, "on_exit")
        self.jsonlog({"typ": "exit", "t": round(time.time(), 3)})
        if self._logf:
            self._logf.close()

    def statusline(self, sample: dict) -> str:
        pay = []
        for k in ("cap", "src", "st"):
            v = sample.get(k)
            pay.append(f"{k}={v if v is None else v!r}")
        agg = sample.get("agg")
        pay.append(f"agg={agg if agg is None else f'{agg:.1f}%'}")
        if sample.get("activities"):
            pay.append(f"activities={sample['activities']!r}")
        if sample.get("temp") is not None:
            pay.append(f"tmax={sample.get('tmax')}C")
        if sample.get("idle") is not None:
            pay.append(f"idle={sample['idle']/1000.0:.0f}s")
        if sample.get("ac") is not None:
            pay.append(f"ac={sample['ac']}")
        return "sample " + " ".join(pay)


# --------------------------------------------------------------------------
# --print-cores
# --------------------------------------------------------------------------

def print_cores(cfg_path: Path):
    cores = os.cpu_count() or 1
    maxf, minf = read_max_freq(), read_min_freq()
    cur, avail = read_governors()
    diffs = read_current_freqs()

    print(f"Cores: {cores}")
    print(f"Governor: {cur or 'unknown'}"
          f"   (available: {avail or 'unknown'})")
    print(f"Frequency range: {fmt_freq_mhz(minf)} - {fmt_freq_mhz(maxf)}")
    if diffs and len(diffs) == cores:
        print("Per-core current frequency (MHz): "
              + " ".join(str(f) for f in diffs))

    # temperatures
    temps = Temps("auto").read()
    if temps:
        print(f"Temperature per core (°C): " + " ".join(str(t) for t in temps)
              + f"   (max {max(temps)}°C)")
    else:
        print("Temperature: no coretemp sensor found "
              "(check `sensors` works)")

    # idle, if available on X11
    idle = IdleReader("xprintidle").read_ms()
    if idle is not None:
        print(f"User idle: {idle/1000.0:.0f}s")

    ac = on_ac_power()
    if ac is not None:
        print(f"On AC power: {'yes' if ac else 'no'}")
    else:
        print("On AC power: unknown (no battery)")

    # ~1s usage snapshot
    try:
        us = UsageSampler()
        us.sample()
        print("Sampling usage for 1s ...")
        time.sleep(1.0)
        use = us.sample()
        if "agg" in use:
            print(f"Usage snapshot (1s avg): aggregate {use['agg']:.1f}%, "
                  f"busiest core {use.get('busiest', 0):.1f}%, "
                  f"per-core " + " ".join(
                      f"{c:.0f}" for c in use.get("cores", [])))
    except Exception as e:  # never let the snapshot break the whole report
        print(f"Usage snapshot: unavailable ({e})")

    # what our rules would actually use
    if cfg_path.exists():
        try:
            cfg = Config(cfg_path)
            print(f"Configured criteria (from {cfg_path}):")
            for s in cfg.temp_steps:
                print(f"  temp {s.get('name', '?')}: > {s['enter']:.0f}°C "
                      f"(back below {s['exit']:.0f}°C)"
                      f" -> cap {fmt_freq_mhz(s['cap'])}")
            for r in cfg.shift_rules:
                print(f"  shift {r['name']}: avg usage < {r['avg_below']:g}% "
                      f"for {r['seconds']:.0f}s"
                      f" -> cap {fmt_freq_mhz(r['cap'])}")
            for b in cfg.burst_rules:
                thr = f"{b['value']:g}%" + (" per core (divided by ncores)"
                                            if b["per_core"] else "")
                print(f"  burst {b['name']}: {b['type']} > {thr} over "
                      f"{b['seconds']:.0f}s -> boost")
            if cfg.idle_enabled:
                print(f"  idle gate: need user idle {cfg.idle_seconds:g}s")
            else:
                print("  idle gate: disabled (user activity irrelevant)")
            print(f"  temp sensor smoothing: median over {cfg.temp_smooth} "
                  f"sample(s), min dwell {cfg.temp_min_dwell:g}s")
            print("  applying: " + (cfg.apply_command if cfg.apply_enabled
                                      else "DISABLED (decide-only mode)"))
        except ConfigError as e:
            print(f"Configured criteria: {e}")
    else:
        print(f"No config at {cfg_path} (run the daemon once to create it)")


# --------------------------------------------------------------------------
# --stats
# --------------------------------------------------------------------------

RANGE_RE = re.compile(r"^(\d+)([smhdw])$")
RANGES = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}


def parse_ranges(spec: str) -> list[tuple[str, int]]:
    out = []
    for part in spec.replace(" ", "").split(","):
        m = RANGE_RE.match(part)
        if not m:
            raise SystemExit(f"{PROG}: bad --stats range {part!r} "
                             f"(want e.g. 5m, 6h, 3d)")
        secs = int(m.group(1)) * RANGES[m.group(2)]
        if secs <= 0:
            raise SystemExit(f"{PROG}: --stats range {part!r} is empty")
        out.append((part, secs))
    return out


BUCKETS = [0, 5, 10, 20, 40, 70, 101]


def run_stats(cfg_path: Path, spec: str):
    # Which log to read: from config if it exists, else the default.
    log_path = default_log_path()
    if cfg_path.exists():
        try:
            cfg = Config(cfg_path)
            log_path = cfg.log_path or log_path
        except ConfigError:
            pass
    if not log_path.exists():
        print(f"{PROG}: no log file at {log_path}")
        print("Run the daemon with logging = true (config default) first.")
        return

    ranges = parse_ranges(spec)
    longest = max(s for _, s in ranges)
    cutoff = time.time() - longest

    samples: list[dict] = []
    event_list: list[tuple[float, str]] = []
    first_t = last_t = None
    bad = 0
    with open(log_path, "rb") as f:
        for line_b in f:
            try:
                rec = json.loads(line_b)
            except json.JSONDecodeError:
                bad += 1
                continue
            t = rec.get("t")
            if t is None:
                continue
            if last_t is None or t > last_t:
                last_t = t
            if first_t is None or t < first_t:
                first_t = t
            if t < cutoff:
                continue
            typ = rec.get("typ")
            if typ in ("burst", "wake", "cap"):
                event_list.append((t, typ))
            elif typ == "sample":
                samples.append({k: rec.get(k) for k in
                                ("t", "agg", "busiest", "tmax", "cap", "src",
                                 "idle")})

    if not samples:
        print(f"{PROG}: log {log_path} has no usable samples")
        if bad:
            print(f"({bad} unparseable lines skipped)")
        return

    covered = last_t - first_t
    total_lines = len(samples) + len(event_list)
    print(f"Log: {log_path}")
    print(f"Coverage: {log_time(first_t)} -> {log_time(last_t)} ({covered/3600:.1f}h), "
          f"{total_lines} lines"
          + (f", {bad} skipped" if bad else ""))
    print()

    for label, secs in ranges:
        lo = time.time() - secs
        win = [s for s in samples if s["t"] >= lo]
        print(f"=== last {label} ({len(win)} samples) ===")
        if not win:
            print("  no data (has the log been running that long?)")
            print()
            continue
        aggs = [s["agg"] for s in win if s["agg"] is not None]
        busy = [s["busiest"] for s in win if s["busiest"] is not None]
        tmax = [s["tmax"] for s in win if s["tmax"] is not None]
        if aggs:
            aggs_sorted = sorted(aggs)
            p95 = aggs_sorted[max(0, int(0.95 * len(aggs_sorted)) - 1)]
            print(f"  aggregate usage: avg {sum(aggs)/len(aggs):.1f}%  "
                  f"p95 {p95:.1f}%  max {max(aggs):.1f}%")
        if busy:
            print(f"  busiest core:    avg {sum(busy)/len(busy):.1f}%  "
                  f"max {max(busy):.1f}%")
        if tmax:
            print(f"  temp max:        avg {sum(tmax)/len(tmax):.1f}°C  "
                  f"max {max(tmax)}°C")
        # time spent at each cap
        caps: dict[str, int] = {}
        srcs: dict[str, int] = {}
        for s in win:
            c = "boost" if s.get("cap") is None else fmt_freq_mhz(s["cap"])
            caps[c] = caps.get(c, 0) + 1
            srcs[str(s.get("src"))] = srcs.get(str(s.get("src")), 0) + 1
        n = len(win)
        if caps:
            print("  caps applied:    " + "  ".join(
                f"{k} {v/n*100:.0f}%" for k, v in sorted(caps.items())))
        if srcs:
            print("  chosen by:       " + "  ".join(
                f"{k} {v/n*100:.0f}%" for k, v in sorted(srcs.items())))
        idle_vals = [s["idle"] for s in win if s.get("idle") is not None]
        if idle_vals:
            idle60 = sum(1 for v in idle_vals if v >= 60000) / len(idle_vals)
            print(f"  user idle:       avg {sum(idle_vals)/len(idle_vals)/1000:.0f}s"
                  f"  ({idle60*100:.0f}% of samples >= 60s)")
        # a small usage histogram
        hist = [0] * (len(BUCKETS) - 1)
        for a in aggs:
            for i in range(len(hist)):
                if a < BUCKETS[i + 1]:
                    hist[i] += 1
                    break
        print("  usage histogram: " + "  ".join(
            f"{BUCKETS[i]}-{BUCKETS[i+1]-1}%:{hist[i]/n*100:.0f}%"
            for i in range(len(hist))))
        # events in this window
        n_ev = {"burst": 0, "wake": 0, "cap": 0}
        for et, etyp in event_list:
            if et >= lo:
                n_ev[etyp] += 1
        print("  events:          "
              f"bursts {n_ev['burst']}  wakes {n_ev['wake']}  "
              f"cap-changes {n_ev['cap']}")


# --------------------------------------------------------------------------
# Entry point
# --------------------------------------------------------------------------

def build_argparser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog=PROG,
        description="Keep the CPU cool and the fan quiet. See module "
                    "docstring for the strategy.")
    ap.add_argument("-c", "--config", metavar="FILE",
                    help=f"config file (default {DEFAULT_CONFIG_PATH})")
    ap.add_argument("-w", "--watch", action="store_true",
                    help="reload config whenever its file changes "
                         "(SIGHUP also works)")
    ap.add_argument("-v", "--verbose", action="count", default=0,
                    help="-v: transitions & status; -vv: every sample")
    ap.add_argument("--print-cores", action="store_true",
                    help="show this machine's cores, frequencies, "
                         "temperatures, usage snapshot and configured "
                         "criteria, then exit (no root needed)")
    ap.add_argument("--stats", nargs="?", const="5m,6h,3d", metavar="RANGES",
                    help="summarise the JSONL log; RANGES e.g. '5m,6h,3d' "
                         "(default); no root needed")
    return ap


def reexec_as_root(args, cfg_path: Path) -> None:
    """The daemon needs root (cpupower). Re-exec via sudo, preserving the
    invoking user's config path and display for xprintidle."""
    cmd = ["sudo", "--", "env", f"PATH={os.environ.get('PATH', '/usr/bin:/bin')}"]
    for var in ("DISPLAY", "XAUTHORITY"):
        if var in os.environ:
            cmd.append(f"{var}={os.environ[var]}")
    cmd += [sys.executable, str(Path(__file__).resolve()), "-c", str(cfg_path)]
    if args.watch:
        cmd.append("-w")
    cmd += ["-v"] * max(0, args.verbose)
    os.execvp("sudo", cmd)


def main() -> int:
    args = build_argparser().parse_args()
    # An explicit -c path is honoured as given; otherwise the default
    # resolves against the account's real home, not $HOME.
    cfg_path = expand_path(args.config) if args.config else default_config_path()

    if args.print_cores:
        print_cores(cfg_path)
        return 0
    if args.stats is not None:
        run_stats(cfg_path, args.stats)
        return 0

    # Daemon route: make sure a config exists early, as the user (not root)
    # so the file stays owned by them.
    ensure_default_config(cfg_path)
    try:
        probe = Config(cfg_path)
    except ConfigError as e:
        print(f"{PROG}: {e}", file=sys.stderr)
        return 1

    if os.geteuid() != 0 and probe.apply_enabled:
        # cpupower needs root; hop there.  (Decide-only mode - apply.enabled
        # = false - deliberately needs no root.)
        reexec_as_root(args, cfg_path)

    Manager(args).run()
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
