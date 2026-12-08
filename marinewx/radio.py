"""Radio worker: owns the IQ source, the channelizer and every decoder.

Runs as a child process of the supervisor. Commands come in on one queue
(targets, config, shutdown); events go out on another (status, waterfall,
images, NAVTEX copies). The worker never exits because of the radio: a
missing device is polled for, failures back off exponentially up to 60 s,
and repeated failed opens trigger a USB reset.
"""

from __future__ import annotations

import io
import logging
import os
import queue
import signal
import time
from collections import deque

import numpy as np

from .clock import Clock, iso, minute_of_day
from .dsp.channelizer import Channel, SpectrumMeter
from .navtex.receiver import NavtexReceiver
from .plan import HALF_BW_HZ, Plan, Target, pack
from .sdr.sources import NoDevice, SourceError, make_source
from .storage.files import DiskGuard, atomic_write_bytes, atomic_write_json
from .wefax import schedule as wefax_schedule
from .wefax.decoder import WefaxDecoder, WefaxParams

log = logging.getLogger("radio")

MIN_OUT = {"wefax": 4000.0, "navtex": 1000.0}
STABLE_S = 120.0
CRASH_LIMIT = 5
CRASH_WINDOW_S = 600.0
BACKOFF_MAX_S = 60.0


def image_id(started_at: float, freq_hz: float) -> str:
    khz = f"{freq_hz / 1000:.1f}".rstrip("0").rstrip(".").replace(".", "p")
    return iso(started_at).replace("-", "").replace(":", "") + f"_{khz}k"


def png_bytes(pixels: np.ndarray) -> bytes:
    from PIL import Image
    buf = io.BytesIO()
    Image.fromarray(np.ascontiguousarray(pixels, dtype=np.uint8), "L").save(buf, "PNG")
    return buf.getvalue()


class ImageSink:
    """Writes WEFAX images (live progress and finished) and emits events."""

    def __init__(self, data_dir: str, emit, disk: DiskGuard, cfg, wefax_table=None) -> None:
        self.data_dir = data_dir
        self.emit = emit
        self.disk = disk
        self.cfg = cfg
        self.table = wefax_table

    def _live_path(self, channel: str) -> str:
        return os.path.join(self.data_dir, "wefax", "live", channel + ".png")

    def on_start(self, meta: dict) -> None:
        self.emit({"type": "wefax_start", "meta": meta}, important=False)

    def on_progress(self, meta: dict, pixels: np.ndarray) -> None:
        if not self.disk.ok():
            return
        try:
            atomic_write_bytes(self._live_path(meta["channel"]), png_bytes(pixels), fsync=False)
        except OSError as e:
            log.warning("cannot write live image: %s", e)
        self.emit({"type": "wefax_progress", "meta": meta}, important=False)

    def on_image(self, meta: dict, pixels: np.ndarray) -> None:
        meta = dict(meta)
        started = meta.get("started_at") or time.time()
        freq = meta.get("freq_hz") or 0.0
        meta["id"] = image_id(started, freq)
        if str(self.cfg.SDR_SOURCE).startswith("synthetic"):
            product, st = "Synthetic test chart", None
        else:
            table = self.table if self.table is not None else wefax_schedule.load_table()
            product, st = wefax_schedule.label_for(table, self.cfg.WEFAX_STATION, freq / 1000,
                                                   int(minute_of_day(started)))
        meta["product"] = product
        meta["station"] = st["id"] if st else None
        meta["station_name"] = st["name"] if st else None
        meta["started_at_iso"] = iso(started)
        try:
            os.unlink(self._live_path(meta.get("channel", "")))
        except OSError:
            pass
        if not self.disk.ok():
            self.disk.note_skipped()
            log.error("disk below MIN_FREE_DISK_MB: image %s not saved", meta["id"])
            self.emit({"type": "image_skipped", "meta": meta, "reason": "low_disk"}, important=True)
            return
        d = time.gmtime(started)
        rel = os.path.join("wefax", f"{d.tm_year:04d}", f"{d.tm_mon:02d}", f"{d.tm_mday:02d}")
        meta["png"] = os.path.join(rel, meta["id"] + ".png")
        meta["sidecar"] = os.path.join(rel, meta["id"] + ".json")
        meta["width"] = int(pixels.shape[1])
        meta["height"] = int(pixels.shape[0])
        try:
            atomic_write_bytes(os.path.join(self.data_dir, meta["png"]), png_bytes(pixels))
            atomic_write_json(os.path.join(self.data_dir, meta["sidecar"]), meta)
        except OSError as e:
            log.error("cannot save image %s: %s", meta["id"], e)
            self.emit({"type": "image_skipped", "meta": meta, "reason": str(e)}, important=True)
            return
        self.emit({"type": "image", "meta": meta}, important=True)


class ChannelRunner:
    """One channel: mixer/decimator, decoder and meter, isolated from the others."""

    def __init__(self, plan: Plan, freq_hz: float, cfg, emit, sink: ImageSink, clock: Clock) -> None:
        self.plan = plan
        self.freq_hz = freq_hz
        self.service = plan.service
        self.cfg = cfg
        self.emit = emit
        self.sink = sink
        self.clock = clock
        self.id = f"{self.service}-{freq_hz / 1000:g}".replace(".", "p")
        self.crashes: deque = deque()
        self.disabled_until: float | None = None
        self.last_error: str | None = None
        self.busy_since: float | None = None
        self._build()

    def _build(self) -> None:
        c = self.cfg
        self.channel = Channel(self.plan.sample_rate, self.freq_hz - self.plan.center_hz, MIN_OUT[self.service])
        fs = self.channel.fs_out
        if self.service == "wefax":
            params = WefaxParams(lpm=c.LPM, ioc=c.IOC, min_snr_db=c.MIN_SNR_DB,
                                 signal_loss_timeout_s=c.SIGNAL_LOSS_TIMEOUT_S, max_image_minutes=c.MAX_IMAGE_MINUTES,
                                 clock_ppm=c.CLOCK_PPM, flush_lines=c.WEFAX_FLUSH_LINES)
            self.decoder = WefaxDecoder(fs, params, self.sink, freq_hz=self.freq_hz, channel_id=self.id)
            self.meter = self.decoder.meter
        else:
            self.meter = SpectrumMeter(fs, (0.0, 150.0), (0.3 * fs, 0.38 * fs))
            self.decoder = NavtexReceiver(fs, self._on_navtex, freq_hz=self.freq_hz,
                                          snr_fn=lambda: self.meter.snr_db)
        self._meter_updates = self.meter.updates

    def _on_navtex(self, copy) -> None:
        rec = copy.to_record()
        self.emit({"type": "navtex", "record": rec}, important=True)

    @property
    def disabled(self) -> bool:
        return self.disabled_until is not None and self.clock.monotonic() < self.disabled_until

    @property
    def busy(self) -> bool:
        try:
            return bool(self.decoder.busy)
        except Exception:
            return False

    def process(self, x: np.ndarray, t_end: float) -> None:
        if self.disabled:
            return
        if self.disabled_until is not None:
            log.warning("%s: re-enabling after cool-down", self.id)
            self.disabled_until = None
            self._build()
        try:
            y = self.channel.process(x)
            if self.service == "navtex":
                self.meter.process(y)
            self.decoder.feed(y, t_end)
            if self.meter.updates != self._meter_updates and self.meter.last_row is not None:
                self._meter_updates = self.meter.updates
                self.emit({"type": "waterfall", "channel": self.id, "t": t_end,
                           "snr_db": self.meter.snr_db, "level_db": self.meter.level_db,
                           "row": [round(float(v), 1) for v in self.meter.last_row]}, important=False)
            b = self.busy
            if b and self.busy_since is None:
                self.busy_since = self.clock.monotonic()
            elif not b:
                self.busy_since = None
        except Exception as e:  # one channel must not take the others down
            self._crashed(e)

    def _crashed(self, e: Exception) -> None:
        now = self.clock.monotonic()
        self.last_error = f"{type(e).__name__}: {e}"
        log.exception("%s: decoder error; restarting the channel", self.id)
        self.crashes.append(now)
        while self.crashes and now - self.crashes[0] > CRASH_WINDOW_S:
            self.crashes.popleft()
        if len(self.crashes) >= CRASH_LIMIT:
            self.disabled_until = now + 1800
            log.error("%s: %d crashes in %d min: disabled for 30 min", self.id, len(self.crashes),
                      CRASH_WINDOW_S // 60)
            self.emit({"type": "error", "where": self.id, "message": "channel disabled after repeated crashes: "
                       + self.last_error}, important=True)
        try:
            self._build()
        except Exception:
            log.exception("%s: cannot rebuild channel", self.id)
            self.disabled_until = now + 1800

    def close(self, reason: str) -> None:
        try:
            self.decoder.close(reason)
        except Exception:
            log.exception("%s: error while closing", self.id)
        self.busy_since = None

    def status(self) -> dict:
        try:
            ds = self.decoder.status()
        except Exception as e:
            ds = {"error": str(e)}
        return {"id": self.id, "service": self.service, "freq_hz": self.freq_hz,
                "offset_hz": round(self.freq_hz - self.plan.center_hz), "fs": self.channel.fs_out,
                "snr_db": None if self.meter.snr_db is None else round(self.meter.snr_db, 1),
                "level_db": None if self.meter.level_db is None else round(self.meter.level_db, 1),
                "busy": self.busy, "disabled": self.disabled, "last_error": self.last_error,
                "crashes_10min": len(self.crashes), "decoder": ds}


class RadioWorker:
    def __init__(self, cfg, data_dir: str, emit, clock: Clock | None = None) -> None:
        self.cfg = cfg
        self.data_dir = data_dir
        self.clock = clock or Clock()
        self._emit = emit
        self.source = make_source(cfg, self.clock)
        self.disk = DiskGuard(data_dir, cfg.MIN_FREE_DISK_MB)
        self.sink = ImageSink(data_dir, self.emit, self.disk, cfg)
        self.target: Target | None = None
        self.plan: Plan | None = None
        self.channels: list[ChannelRunner] = []
        self.running = False
        self.state = "idle"
        self.state_detail = ""
        self.device: dict | None = None
        self.fails = 0
        self.total_failures = 0
        self.usb_resets = 0
        self.next_attempt = 0.0
        self.stream_since: float | None = None
        self.started_mono = 0.0
        self.last_status = -1e9
        self.shutdown = False
        self.events_dropped = 0
        self.restarts = 0

    # ------------------------------------------------------------ events
    def emit(self, ev: dict, important: bool = False) -> None:
        try:
            self._emit(ev, important)
        except Exception:
            self.events_dropped += 1

    # ------------------------------------------------------------ commands
    def set_target(self, target: Target) -> None:
        if self.target is not None and target.key == self.target.key:
            return
        self.target = target
        if self.running:
            new = self._pack(target)
            if new is not None and self.plan is not None and new == self.plan:
                return
            self._stop_capture("retune")
            self.next_attempt = 0.0

    def set_config(self, cfg) -> None:
        radio_keys = ("SDR_SOURCE", "SDR_SERIAL", "TUNE_OFFSET_HZ", "CLOCK_PPM", "LNA", "AGC", "AGC_THRESHOLD",
                      "ATTENUATION", "USABLE_BW_FRACTION", "LPM", "IOC", "MIN_SNR_DB", "SIGNAL_LOSS_TIMEOUT_S",
                      "MAX_IMAGE_MINUTES", "WEFAX_FLUSH_LINES")
        changed = [k for k in radio_keys if cfg.get(k) != self.cfg.get(k)]
        self.cfg = cfg
        self.sink.cfg = cfg
        self.disk.min_free_mb = cfg.MIN_FREE_DISK_MB
        if changed:
            log.info("radio settings changed (%s): restarting capture", ", ".join(changed))
            if self.running:
                self._stop_capture("settings_changed")
            if "SDR_SOURCE" in changed:
                self.source = make_source(cfg, self.clock)
                self.device = None
            else:
                self.source.cfg = cfg
            self.next_attempt = 0.0

    # ------------------------------------------------------------ capture
    def _pack(self, target: Target) -> Plan | None:
        fixed = getattr(self.source, "fixed_tuning", None)
        if fixed:
            center, rate = fixed
            half = HALF_BW_HZ[target.service]
            inside = [f for f in target.freqs_hz
                      if abs(f - center) + half <= self.cfg.USABLE_BW_FRACTION * rate / 2]
            if not inside:
                return None
            return Plan(target.service, center, rate, tuple(inside),
                        tuple(f for f in target.freqs_hz if f not in inside))
        rates = self.source.rates()
        if not rates:
            return None
        return pack(target.service, target.freqs_hz, rates, self.cfg.USABLE_BW_FRACTION, self.cfg.TUNE_OFFSET_HZ)

    def _backoff(self) -> float:
        return min(BACKOFF_MAX_S, 2.0 ** max(0, self.fails - 1))

    def _start_capture(self) -> None:
        now = self.clock.monotonic()
        if self.device is None:
            try:
                self.device = self.source.probe()
            except NoDevice as e:
                self._set_state("no_device", str(e))
                self.next_attempt = now + 2.0  # poll for hot-plug
                return
            except SourceError as e:
                self._failed(f"probe: {e}")
                return
        try:
            plan = self._pack(self.target)
        except ValueError as e:
            plan = None
            log.error("cannot plan %s: %s", self.target.describe(), e)
        if plan is None:
            self._set_state("plan_failed", f"no plan for {self.target.describe()}")
            self.emit({"type": "plan_failed", "target": [self.target.service, list(self.target.freqs_hz)]},
                      important=True)
            self.next_attempt = now + 10.0
            return
        if plan.dropped_hz:
            log.warning("not in plan (outside the usable bandwidth): %s",
                        ", ".join(f"{f / 1000:g} kHz" for f in plan.dropped_hz))
        try:
            self.channels = [ChannelRunner(plan, f, self.cfg, self.emit, self.sink, self.clock)
                             for f in plan.channels_hz]
            self.source.start(plan)
        except SourceError as e:
            self.channels = []
            self._failed(f"start: {e}")
            return
        self.plan = plan
        self.running = True
        self.restarts += 1
        self.stream_since = None
        self.started_mono = now
        self._set_state("starting", f"{plan.service} at {plan.center_hz / 1e3:.3f} kHz, "
                                    f"{plan.sample_rate / 1e3:g} kS/s")
        log.info("plan: %s centre %.3f kHz rate %g kS/s channels %s", plan.service, plan.center_hz / 1e3,
                 plan.sample_rate / 1e3, ", ".join(f"{f / 1e3:g}" for f in plan.channels_hz))

    def _stop_capture(self, reason: str) -> None:
        for ch in self.channels:
            ch.close(reason)
        try:
            self.source.stop()
        except Exception:
            log.exception("error stopping the source")
        self.channels = []
        self.running = False
        self.plan = None
        self.stream_since = None
        delay = self.cfg.USB_RELEASE_DELAY_S if getattr(self.source, "kind", "") == "airspyhf" else 0.0
        if delay and not self.shutdown:
            time.sleep(delay)  # let the device be released before the next open

    def _failed(self, why: str) -> None:
        self.fails += 1
        self.total_failures += 1
        delay = self._backoff()
        self.next_attempt = self.clock.monotonic() + delay
        self._set_state("backoff", f"{why}; retry in {delay:.0f}s (failure {self.fails})")
        log.warning("capture failed: %s; retry in %.0fs", why, delay)
        if self.fails >= self.cfg.USB_RESET_AFTER_FAILS and self.fails % self.cfg.USB_RESET_AFTER_FAILS == 0:
            reset = getattr(self.source, "usb_reset", None)
            if reset and reset():
                self.usb_resets += 1
                self.device = None  # re-probe after the reset
        if self.fails >= 2:
            self.device = None  # maybe unplugged: check presence again

    def _set_state(self, state: str, detail: str = "") -> None:
        if state != self.state or detail != self.state_detail:
            if state != self.state:
                log.info("radio state: %s (%s)", state, detail)
            self.state = state
            self.state_detail = detail

    def _watchdog(self) -> None:
        now = self.clock.monotonic()
        last = self.source.last_data_mono
        if self.source.exited:
            rc = getattr(getattr(self.source, "cap", None), "returncode", None)
            self._stop_capture("capture_lost")
            self._failed(f"capture exited (code {rc})")
            return
        ref = last if last is not None else self.started_mono
        if now - ref > self.cfg.CAPTURE_STALL_TIMEOUT_S + (2.0 if last is None else 0.0):
            self._stop_capture("capture_lost")
            self._failed(f"no samples for {now - ref:.0f}s")
            return
        if last is not None:
            if self.stream_since is None:
                self.stream_since = now
                self._set_state("streaming", self.state_detail.split(";")[0])
            elif self.fails and now - self.stream_since > STABLE_S:
                self.fails = 0

    # ------------------------------------------------------------ main
    def step(self, timeout: float = 0.25) -> None:
        """One iteration: start capture if due, process one chunk, watchdog, status."""
        now = self.clock.monotonic()
        if self.target is not None and not self.running and now >= self.next_attempt:
            self._start_capture()
        if self.running:
            x, t_end = self.source.read(timeout)
            if x is not None and len(x):
                for ch in self.channels:
                    ch.process(x, t_end)
            if self.running:
                self._watchdog()
        else:
            time.sleep(min(timeout, max(0.0, self.next_attempt - now)) if self.target else timeout)
        if now - self.last_status >= 1.0:
            self.last_status = now
            self.emit(self.status_event(), important=False)

    def busy(self) -> dict | None:
        for ch in self.channels:
            if ch.busy and ch.busy_since is not None:
                return {"service": ch.service, "since_mono": ch.busy_since, "channel": ch.id}
        return None

    def status_event(self) -> dict:
        src = {}
        try:
            src = self.source.status()
        except Exception as e:
            src = {"error": str(e)}
        return {"type": "status", "state": self.state, "detail": self.state_detail,
                "target": None if self.target is None else [self.target.service, list(self.target.freqs_hz)],
                "plan": self.plan.to_dict() if self.plan else None,
                "channels": [c.status() for c in self.channels], "busy": self.busy(), "source": src,
                "device": self.device, "fails": self.fails, "total_failures": self.total_failures,
                "usb_resets": self.usb_resets, "restarts": self.restarts, "events_dropped": self.events_dropped,
                "disk": self.disk.usage(), "mono": self.clock.monotonic(), "time": self.clock.time()}

    def close(self) -> None:
        self.shutdown = True
        if self.running:
            self._stop_capture("shutdown")


# ------------------------------------------------------------------ process entry
def worker_main(cmd_q, evt_q, env: dict, data_dir: str) -> None:
    """Entry point of the radio worker process."""
    from .config import load_config
    from .logutil import setup_logging
    cfg = load_config(env=env, data_dir=data_dir)
    setup_logging(cfg.LOG_LEVEL)
    stop = {"flag": False}

    def on_term(signum, frame):
        stop["flag"] = True

    signal.signal(signal.SIGTERM, on_term)
    signal.signal(signal.SIGINT, signal.SIG_IGN)

    def emit(ev: dict, important: bool) -> None:
        try:
            if important:
                evt_q.put(ev, timeout=5.0)
            else:
                evt_q.put_nowait(ev)
        except queue.Full:
            raise

    w = RadioWorker(cfg, data_dir, emit)
    log.info("radio worker started (source %s)", cfg.SDR_SOURCE)
    try:
        while not stop["flag"]:
            while True:
                try:
                    cmd = cmd_q.get_nowait()
                except queue.Empty:
                    break
                except (EOFError, OSError):
                    stop["flag"] = True
                    break
                kind = cmd.get("type")
                if kind == "target":
                    w.set_target(Target(cmd["service"], tuple(cmd["freqs_hz"])))
                elif kind == "config":
                    w.set_config(load_config(env=cmd["env"], data_dir=data_dir))
                elif kind == "shutdown":
                    stop["flag"] = True
            if os.getppid() == 1 and env.get("MARINEWX_EXIT_WITH_PARENT", "1") == "1":
                log.error("supervisor gone; radio worker exiting")
                break
            w.step()
    finally:
        w.close()
        log.info("radio worker stopped")
