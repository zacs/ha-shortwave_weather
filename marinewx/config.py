"""Settings: env var > /data/settings.json (UI) > default.

Every setting has a default, so nothing is required for first boot. An invalid
value never crashes the app: it is logged, replaced by the default and listed
in `Config.errors` (shown on /status).

Secrets (HA_TOKEN, WEB_PASSWORD) are write-only: `public_dict()` reports only
whether they are set, and their values are registered for log redaction.
"""

from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import dataclass, field
from typing import Any, Callable
from urllib.parse import urlparse

from . import logutil
from .storage.files import atomic_write_json

log = logging.getLogger("config")


# --------------------------------------------------------------------- parsers

def p_bool(v: Any) -> bool:
    if isinstance(v, bool):
        return v
    s = str(v).strip().lower()
    if s in ("1", "true", "yes", "on", "y"):
        return True
    if s in ("0", "false", "no", "off", "n", ""):
        return False
    raise ValueError(f"not a boolean: {v!r}")


def p_int(lo: int | None = None, hi: int | None = None) -> Callable[[Any], int]:
    def f(v: Any) -> int:
        if isinstance(v, bool):
            raise ValueError("not an integer")
        x = int(float(str(v).strip())) if not isinstance(v, int) else v
        if isinstance(v, str) and float(v) != int(float(v)):
            raise ValueError(f"not an integer: {v!r}")
        if lo is not None and x < lo:
            raise ValueError(f"must be ≥ {lo}")
        if hi is not None and x > hi:
            raise ValueError(f"must be ≤ {hi}")
        return x
    return f


def p_float(lo: float | None = None, hi: float | None = None) -> Callable[[Any], float]:
    def f(v: Any) -> float:
        if isinstance(v, bool):
            raise ValueError("not a number")
        x = float(str(v).strip()) if not isinstance(v, (int, float)) else float(v)
        if x != x:
            raise ValueError("not a number")
        if lo is not None and x < lo:
            raise ValueError(f"must be ≥ {lo}")
        if hi is not None and x > hi:
            raise ValueError(f"must be ≤ {hi}")
        return x
    return f


def p_choice(*choices: str) -> Callable[[Any], str]:
    def f(v: Any) -> str:
        s = str(v).strip().lower()
        if s not in choices:
            raise ValueError(f"must be one of {', '.join(choices)}")
        return s
    return f


def p_str(maxlen: int = 500) -> Callable[[Any], str]:
    def f(v: Any) -> str:
        s = "" if v is None else str(v).strip()
        if len(s) > maxlen:
            raise ValueError(f"longer than {maxlen} characters")
        return s
    return f


def p_freq_list(lo_khz: float, hi_khz: float, allow_empty: bool = True) -> Callable[[Any], list[float]]:
    """'8682, 8459' -> [8682.0, 8459.0] (kHz)."""
    def f(v: Any) -> list[float]:
        if isinstance(v, (list, tuple)):
            items = [str(x) for x in v]
        else:
            items = [x for x in re.split(r"[,\s;]+", str(v).strip()) if x]
        out: list[float] = []
        for it in items:
            x = float(it)
            if not lo_khz <= x <= hi_khz:
                raise ValueError(f"{it} kHz is outside {lo_khz}–{hi_khz} kHz")
            if x not in out:
                out.append(x)
        if not out and not allow_empty:
            raise ValueError("at least one frequency is required")
        return out
    return f


_HHMM = re.compile(r"^([01]\d|2[0-3])([0-5]\d)$")


def _hhmm(s: str) -> int:
    m = _HHMM.match(s.strip())
    if not m:
        if s.strip() == "2400":
            return 1440
        raise ValueError(f"bad time {s!r} (use HHMM UTC)")
    return int(m.group(1)) * 60 + int(m.group(2))


def p_wefax_schedule(v: Any) -> list[dict]:
    """'0000-0600=4346;0600-1800=8682,8459' -> [{start,end,freqs_khz}] (minutes)."""
    s = str(v or "").strip()
    out: list[dict] = []
    if not s:
        return out
    for part in re.split(r"[;\n]+", s):
        part = part.strip()
        if not part:
            continue
        if "=" not in part or "-" not in part.split("=")[0]:
            raise ValueError(f"bad window {part!r} (use HHMM-HHMM=kHz[,kHz])")
        win, freqs = part.split("=", 1)
        a, b = win.split("-", 1)
        fl = p_freq_list(1000, 31000, allow_empty=False)(freqs)
        out.append({"start": _hhmm(a), "end": _hhmm(b), "freqs_khz": fl})
    return out


def p_letters(v: Any) -> list[str]:
    s = str(v or "").upper()
    letters = [x for x in re.split(r"[,\s;]+", s) if x]
    out: list[str] = []
    for item in letters:
        for ch in item:
            if not ("A" <= ch <= "Z"):
                raise ValueError(f"{ch!r} is not a letter A–Z")
            if ch not in out:
                out.append(ch)
    return out


def p_navtex_slots(v: Any) -> dict[str, dict]:
    """'W=0340,0740,1140/12;Q=0240' -> {'W': {'starts':[220,460,700], 'duration':12}}.

    A '/N' suffix on any time sets the slot length in minutes for that station
    (default 10).
    """
    s = str(v or "").strip()
    out: dict[str, dict] = {}
    if not s:
        return out
    for part in re.split(r"[;\n]+", s):
        part = part.strip()
        if not part:
            continue
        if "=" not in part:
            raise ValueError(f"bad station entry {part!r} (use L=HHMM,HHMM)")
        letter, times = part.split("=", 1)
        letter = letter.strip().upper()
        if len(letter) != 1 or not ("A" <= letter <= "X"):
            raise ValueError(f"bad transmitter letter {letter!r} (A–X)")
        starts: list[int] = []
        dur = 10
        for t in re.split(r"[,\s]+", times.strip()):
            if not t:
                continue
            if "/" in t:
                t, d = t.split("/", 1)
                dur = p_int(1, 60)(d)
            starts.append(_hhmm(t))
        if not starts:
            raise ValueError(f"no times for station {letter}")
        out[letter] = {"starts": sorted(set(starts)), "duration": dur}
    return out


def p_url(v: Any) -> str:
    s = str(v or "").strip().rstrip("/")
    if not s:
        return ""
    u = urlparse(s)
    if u.scheme not in ("http", "https") or not u.netloc:
        raise ValueError("must be an http:// or https:// URL")
    return s


def p_sdr_source(v: Any) -> str:
    s = str(v or "").strip()
    if s in ("airspyhf", "synthetic") or s.startswith("synthetic:"):
        return s
    if s.startswith("file:") and len(s) > 5:
        return s
    raise ValueError("must be airspyhf, synthetic or file:/path")


def p_serial(v: Any) -> str:
    s = str(v or "").strip().lower()
    if not s:
        return ""
    if s.startswith("0x"):
        s = s[2:]
    if not re.fullmatch(r"[0-9a-f]{1,16}", s):
        raise ValueError("must be a hex serial like 0x3B52AB5DADBB5E57")
    return "0x" + s.upper().rjust(16, "0")


def p_ioc(v: Any) -> str:
    s = str(v).strip().lower()
    if s in ("auto", "576", "288"):
        return s
    raise ValueError("must be auto, 576 or 288")


def p_lpm(v: Any) -> int:
    x = p_int()(v)
    if x not in (60, 90, 100, 120, 240):
        raise ValueError("must be 60, 90, 100, 120 or 240")
    return x


# -------------------------------------------------------------------- registry

@dataclass(frozen=True)
class Setting:
    name: str
    section: str
    default: Any
    parse: Callable[[Any], Any]
    help: str
    secret: bool = False
    widget: str = "text"  # text | bool | select | number | password | textarea
    choices: tuple = ()


SECTIONS = ["General", "Radio", "WEFAX", "NAVTEX", "Storage", "Home Assistant"]

SETTINGS: list[Setting] = [
    # General
    Setting("MODE", "General", "both", p_choice("wefax", "navtex", "both"),
            "Which services to run at all.", widget="select", choices=("both", "wefax", "navtex")),
    Setting("PRIORITY", "General", "navtex", p_choice("wefax", "navtex"),
            "Which service wins when the schedule rules don't settle it.", widget="select",
            choices=("navtex", "wefax")),
    Setting("TZ", "General", "UTC", p_str(64), "Display time zone only; everything is stored in UTC."),
    Setting("LOG_LEVEL", "General", "info", p_choice("debug", "info", "warning", "error"),
            "Log level.", widget="select", choices=("debug", "info", "warning", "error")),
    Setting("WEB_USERNAME", "General", "", p_str(100), "Basic-auth user name (empty = no auth)."),
    Setting("WEB_PASSWORD", "General", "", p_str(200), "Basic-auth password.", secret=True, widget="password"),
    Setting("WEB_PUBLIC_IMAGES", "General", True, p_bool,
            "Serve /latest.png and /images/*.png without auth (Home Assistant fetches them).", widget="bool"),
    # Radio
    Setting("SDR_SOURCE", "Radio", "airspyhf", p_sdr_source,
            "airspyhf, synthetic, or file:/data/rec.cf32 | .wav (IQ, or USB audio with ?dial_khz=…); see README"),
    Setting("SDR_SERIAL", "Radio", "", p_serial, "Device serial (0x…) from airspyhf_info; empty = first found."),
    Setting("TUNE_OFFSET_HZ", "Radio", 10000, p_int(-100000, 100000),
            "Tune this far from the channel centre to keep channels off the DC spike.", widget="number"),
    Setting("CLOCK_PPM", "Radio", 0.0, p_float(-200, 200),
            "Known SDR clock error (ppm); corrects WEFAX slant.", widget="number"),
    Setting("LNA", "Radio", True, p_bool, "HF LNA (preamp) on.", widget="bool"),
    Setting("AGC", "Radio", True, p_bool, "HF AGC on.", widget="bool"),
    Setting("AGC_THRESHOLD", "Radio", "low", p_choice("low", "high"), "HF AGC threshold (AGC on only).",
            widget="select", choices=("low", "high")),
    Setting("ATTENUATION", "Radio", 0, p_int(0, 8), "Attenuator steps of 6 dB, 0–8 (AGC off only).",
            widget="number"),
    Setting("USABLE_BW_FRACTION", "Radio", 0.80, p_float(0.3, 1.0),
            "Fraction of the sample rate treated as usable bandwidth.", widget="number"),
    Setting("CAPTURE_STALL_TIMEOUT_S", "Radio", 10, p_int(2, 300),
            "Restart capture if no samples arrive for this long.", widget="number"),
    Setting("USB_RESET_AFTER_FAILS", "Radio", 3, p_int(1, 100),
            "Reset the USB device after this many failed opens in a row.", widget="number"),
    Setting("USB_RELEASE_DELAY_S", "Radio", 2.0, p_float(0, 30),
            "Pause after stopping capture so the USB device is released.", widget="number"),
    # WEFAX
    Setting("WEFAX_FREQS_KHZ", "WEFAX", [8682.0], p_freq_list(1000, 31000),
            "Assigned (carrier) frequencies in kHz, as in NOAA schedules. The USB dial is 1.9 kHz lower."),
    Setting("WEFAX_SCHEDULE", "WEFAX", [], p_wefax_schedule,
            "Optional UTC windows: 0000-0600=4346;0600-1800=8682,8459", widget="textarea"),
    Setting("WEFAX_STATION", "WEFAX", "NMC", p_str(16),
            "Call sign for product labels when a frequency is shared (e.g. NMC)."),
    Setting("LPM", "WEFAX", 120, p_lpm, "Lines per minute.", widget="select", choices=("120", "60", "90", "100", "240")),
    Setting("IOC", "WEFAX", "auto", p_ioc, "Index of cooperation (auto from start tone).", widget="select",
            choices=("auto", "576", "288")),
    Setting("MIN_SNR_DB", "WEFAX", 6.0, p_float(-10, 60), "Squelch for start tone and signal loss.",
            widget="number"),
    Setting("SIGNAL_LOSS_TIMEOUT_S", "WEFAX", 60, p_int(5, 1800),
            "Close an image as partial after this long below the squelch.", widget="number"),
    Setting("MAX_IMAGE_MINUTES", "WEFAX", 25, p_int(1, 120), "Cap on one image's length.", widget="number"),
    Setting("WEFAX_FLUSH_LINES", "WEFAX", 40, p_int(5, 1000), "Write the partial image every N lines.",
            widget="number"),
    Setting("WEFAX_SLANT_REFINE", "WEFAX", True, p_bool, "Refine slant after reception.", widget="bool"),
    Setting("WEFAX_MIN_QUALITY", "WEFAX", 40, p_int(0, 100),
            "Images below this quality (0–100) don't update Home Assistant.", widget="number"),
    Setting("WEFAX_SCHEDULE_AUTO_UPDATE", "WEFAX", False, p_bool,
            "Fetch schedule updates from NOAA daily (bundled tables are used offline).", widget="bool"),
    # NAVTEX
    Setting("NAVTEX_FREQS_KHZ", "NAVTEX", [518.0], p_freq_list(9, 1800),
            "NAVTEX frequencies in kHz (518 international, 490 national)."),
    Setting("NAVTEX_STATIONS", "NAVTEX", ["W"], p_letters,
            "Transmitter letters whose slots the scheduler follows (W = USCG Astoria)."),
    Setting("NAVTEX_SLOTS", "NAVTEX", {}, p_navtex_slots,
            "Per-station slot overrides: W=0340,0740,1140,1540,1940,2340;Q=0240/12", widget="textarea"),
    Setting("NAVTEX_MARGIN_MIN", "NAVTEX", 2, p_int(0, 30), "Minutes added before and after each slot.",
            widget="number"),
    Setting("NAVTEX_DEDUP_HOURS", "NAVTEX", 72, p_int(1, 24 * 30), "Window for treating repeats as one message.",
            widget="number"),
    Setting("NAVTEX_MAX_ERROR_RATE", "NAVTEX", 0.25, p_float(0, 1),
            "Copies above this error rate are kept but not published to Home Assistant.", widget="number"),
    Setting("NAVTEX_HOLD_MAX_MIN", "NAVTEX", 10, p_int(1, 60),
            "Longest the scheduler waits for an open NAVTEX message before switching.", widget="number"),
    # Storage
    Setting("RETENTION_DAYS", "Storage", 30, p_int(1, 3650), "Delete data older than this.", widget="number"),
    Setting("RETENTION_MAX_GB", "Storage", 5.0, p_float(0.05, 10000), "Maximum total image storage.",
            widget="number"),
    Setting("MIN_FREE_DISK_MB", "Storage", 500, p_int(0, 10_000_000),
            "Below this free space, nothing is saved (decoding continues).", widget="number"),
    # Home Assistant
    Setting("HA_URL", "Home Assistant", "", p_url, "e.g. http://192.168.1.10:8123 (empty = off)."),
    Setting("HA_TOKEN", "Home Assistant", "", p_str(4096), "Long-lived access token.", secret=True,
            widget="password"),
    Setting("HA_ENTITY_PREFIX", "Home Assistant", "marine", p_str(40), "Entity and event prefix."),
    Setting("HA_REPUBLISH_S", "Home Assistant", 60, p_int(10, 3600), "Republish all states this often.",
            widget="number"),
    Setting("HA_CREATE_IMAGE_ENTITY", "Home Assistant", False, p_bool,
            "Create the template image helper on the first successful connection.", widget="bool"),
    Setting("HA_IMAGE_INCLUDE_PARTIAL", "Home Assistant", False, p_bool,
            "Let partial faxes update the image entity.", widget="bool"),
    Setting("HA_NAVTEX_TYPES", "Home Assistant", [], p_letters, "Only publish these message types (empty = all)."),
    Setting("HA_NAVTEX_STATIONS", "Home Assistant", [], p_letters,
            "Only publish these transmitter letters (empty = all)."),
    Setting("HA_VERIFY_SSL", "Home Assistant", True, p_bool, "Verify HA's TLS certificate.", widget="bool"),
    Setting("PUBLIC_BASE_URL", "Home Assistant", "", p_url,
            "Optional. This app's address on your network as Home Assistant sees it, for image links."
            " Empty: learned from the first browser visit."),
]

BY_NAME: dict[str, Setting] = {s.name: s for s in SETTINGS}

_ENTITY_PREFIX_RE = re.compile(r"^[a-z][a-z0-9_]{0,39}$")


def _post_validate(name: str, value: Any) -> Any:
    if name == "HA_ENTITY_PREFIX" and not _ENTITY_PREFIX_RE.match(value):
        raise ValueError("use lowercase letters, digits and _ (starting with a letter)")
    if name == "WEFAX_STATION":
        return value.upper()
    return value


def validate(name: str, raw: Any) -> Any:
    s = BY_NAME[name]
    return _post_validate(name, s.parse(raw))


@dataclass
class Config:
    values: dict[str, Any]
    sources: dict[str, str]  # name -> env | ui | default
    errors: dict[str, str] = field(default_factory=dict)
    data_dir: str = "/data"

    def __getattr__(self, name: str) -> Any:
        try:
            return self.__dict__["values"][name]
        except KeyError:
            raise AttributeError(name) from None

    def get(self, name: str, default: Any = None) -> Any:
        return self.values.get(name, default)

    def is_env(self, name: str) -> bool:
        return self.sources.get(name) == "env"

    def public_dict(self) -> dict[str, Any]:
        """Values safe to show: secrets only as set/not set."""
        out = {}
        for s in SETTINGS:
            v = self.values[s.name]
            out[s.name] = ("set" if v else "not set") if s.secret else v
        return out

    @property
    def ha_enabled(self) -> bool:
        return bool(self.values.get("HA_URL")) and bool(self.values.get("HA_TOKEN"))

    def snapshot(self) -> dict[str, Any]:
        """Picklable copy of the values for child processes."""
        return dict(self.values)


def settings_path(data_dir: str) -> str:
    return os.path.join(data_dir, "settings.json")


def _read_ui_file(path: str, errors: dict[str, str]) -> dict[str, Any]:
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            raise ValueError("not a JSON object")
        return data
    except FileNotFoundError:
        return {}
    except Exception as e:  # corrupt file must not crash the app
        errors["settings.json"] = f"unreadable, ignored: {e}"
        log.warning("settings.json unreadable, using env/defaults: %s", e)
        return {}


def load_config(env: dict[str, str] | None = None, data_dir: str | None = None) -> Config:
    env = dict(os.environ if env is None else env)
    data_dir = data_dir or env.get("DATA_DIR", "/data")
    errors: dict[str, str] = {}
    ui = _read_ui_file(settings_path(data_dir), errors)
    values: dict[str, Any] = {}
    sources: dict[str, str] = {}

    # HA_TOKEN may come from a Docker secret file.
    token_file = env.get("HA_TOKEN_FILE", "").strip()
    if token_file and not env.get("HA_TOKEN"):
        try:
            with open(token_file, "r", encoding="utf-8") as f:
                env["HA_TOKEN"] = f.read().strip()
        except Exception as e:
            errors["HA_TOKEN_FILE"] = f"cannot read {token_file}: {e.__class__.__name__}"
            log.warning("HA_TOKEN_FILE %s unreadable: %s", token_file, e.__class__.__name__)

    for s in SETTINGS:
        raw_env = env.get(s.name)
        if raw_env is not None and raw_env != "":
            try:
                values[s.name] = validate(s.name, raw_env)
                sources[s.name] = "env"
                continue
            except Exception as e:
                errors[s.name] = f"invalid env value ({e}); using default"
                log.warning("invalid %s from env: %s; using default", s.name, e)
                values[s.name] = s.default
                sources[s.name] = "default"
                continue
        if s.name in ui:
            try:
                values[s.name] = validate(s.name, ui[s.name])
                sources[s.name] = "ui"
                continue
            except Exception as e:
                errors[s.name] = f"invalid saved value ({e}); using default"
                log.warning("invalid saved %s: %s; using default", s.name, e)
        values[s.name] = s.default
        sources[s.name] = "default"

    for s in SETTINGS:
        if s.secret:
            logutil.register_secret(values[s.name])
    return Config(values=values, sources=sources, errors=errors, data_dir=data_dir)


def save_ui_settings(cfg: Config, updates: dict[str, Any], clear_secrets: set[str] = frozenset()) -> dict[str, str]:
    """Validate and persist UI edits. Returns {name: error} for rejected fields.

    Env-set fields are read-only. For secrets an empty value keeps the stored
    one; listing the name in `clear_secrets` removes it.
    """
    path = settings_path(cfg.data_dir)
    errs: dict[str, str] = {}
    current = _read_ui_file(path, {})
    for name, raw in updates.items():
        s = BY_NAME.get(name)
        if s is None:
            continue
        if cfg.is_env(name):
            errs[name] = "set in compose (read-only here)"
            continue
        if s.secret and (raw is None or str(raw) == ""):
            continue
        try:
            val = validate(name, raw)
        except Exception as e:
            errs[name] = str(e)
            continue
        current[name] = _serialisable(name, val, raw)
    for name in clear_secrets:
        if name in BY_NAME and BY_NAME[name].secret and not cfg.is_env(name):
            current.pop(name, None)
    os.makedirs(cfg.data_dir, exist_ok=True)
    atomic_write_json(path, current)
    return errs


def _serialisable(name: str, val: Any, raw: Any) -> Any:
    """Store the user's text for structured settings so it round-trips."""
    if name in ("WEFAX_SCHEDULE", "NAVTEX_SLOTS"):
        return str(raw)
    return val


def format_value(name: str, value: Any) -> str:
    """Render a value back into the text form the parser accepts."""
    if name == "WEFAX_SCHEDULE":
        return ";".join(
            f"{w['start'] // 60:02d}{w['start'] % 60:02d}-{w['end'] // 60:02d}{w['end'] % 60:02d}="
            + ",".join(_khz(x) for x in w["freqs_khz"]) for w in value)
    if name == "NAVTEX_SLOTS":
        parts = []
        for letter, v in sorted(value.items()):
            times = ",".join(f"{t // 60:02d}{t % 60:02d}" for t in v["starts"])
            if v.get("duration", 10) != 10:
                times += f"/{v['duration']}"
            parts.append(f"{letter}={times}")
        return ";".join(parts)
    if isinstance(value, list):
        return ", ".join(_khz(x) if isinstance(x, float) else str(x) for x in value)
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def _khz(x: float) -> str:
    return str(int(x)) if float(x).is_integer() else f"{x:g}"
