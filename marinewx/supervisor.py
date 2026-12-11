"""The main process: scheduler, storage, post-processing, web, HA, heartbeat.

It starts the radio worker as a supervised child process, feeds it targets
from the scheduler and turns its events into stored images and NAVTEX
messages. It never blocks on the radio: everything from the worker arrives as
events, and commands go out on a bounded queue.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import os
import signal
import sys
import time
from collections import defaultdict, deque
from urllib.parse import urlsplit

import numpy as np

from . import __version__
from . import timeline as timeline_mod
from .clock import Clock, iso
from .config import load_config, p_url, save_ui_settings
from .ha.publisher import NullPublisher, Publisher
from .listening import KEEP_DAYS as LISTENING_KEEP_DAYS
from .listening import ListeningLog
from .logutil import set_level, setup_logging
from .navtex.store import NavtexStore
from .plan import Target
from .radio import worker_main
from .scheduler import Busy, Decision, Scheduler
from .storage import images
from .storage.db import Database
from .storage.files import DiskGuard, atomic_write_json, cleanup_temp_files
from .wefax import schedule as wefax_schedule
from .workers import SupervisedProcess

log = logging.getLogger("supervisor")

PP_TIMEOUT_S = 120.0
HEARTBEAT_STALE_S = 30.0
STATUS_FRESH_S = 10.0
WATERFALL_ROWS = 300
WATERFALL_KEEP_S = 3600.0  # drop an idle channel's waterfall after this
TIMELINE_HOURS = 6.0  # default look-ahead of the schedule timeline
TIMELINE_BACK_HOURS = 3.0  # default look-back (past rows with their results)
RETENTION_EVERY_S = 3600.0
SCHEDULE_UPDATE_EVERY_S = 24 * 3600.0
PKG_PARENT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class RecentLog(logging.Handler):
    """The last WARNING+ lines (already redacted by the formatter) for /status."""

    def __init__(self, maxlen: int = 50) -> None:
        super().__init__(logging.WARNING)
        from .logutil import OneLineRedactingFormatter
        self.setFormatter(OneLineRedactingFormatter())
        self.items: deque = deque(maxlen=maxlen)

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self.add({"time": record.created, "level": record.levelname, "logger": record.name,
                      "message": self.format(record)})
        except Exception:
            pass

    def add(self, item: dict) -> None:
        self.items.append({k: item.get(k) for k in ("time", "level", "logger", "message")})


def make_publisher(app: "App") -> Publisher:
    try:
        from .ha.rest import RestPublisher
    except ImportError:
        return NullPublisher()
    return RestPublisher(app.cfg, app)


class App:
    def __init__(self, env: dict, data_dir: str, clock: Clock | None = None, publisher: Publisher | None = None,
                 radio_target=worker_main, hang_s: float = 60.0) -> None:
        self.env = dict(env)
        self.data_dir = data_dir
        self.clock = clock or Clock()
        self.cfg = load_config(env=self.env, data_dir=data_dir)
        wefax_schedule.set_cache_dir(data_dir)
        self.db = Database(os.path.join(data_dir, "db", "marine.sqlite"), rebuild=self._rebuild)
        self.navtex = NavtexStore(self.db, data_dir, self.cfg.NAVTEX_DEDUP_HOURS)
        self.scheduler = Scheduler(self.cfg, self.clock)
        self.listening = ListeningLog(self.db)
        self._listening_warned = -1e9
        self.disk = DiskGuard(data_dir, self.cfg.MIN_FREE_DISK_MB)
        self.learned_origin = self._load_origin()
        self.publisher = publisher if publisher is not None else make_publisher(self)
        self.recent = RecentLog()
        self.radio = SupervisedProcess("radio", radio_target, lambda c, e: (c, e, self.env, self.data_dir),
                                       self._on_event, clock=self.clock, on_start=self._radio_started,
                                       hang_s=hang_s)
        self.loop: asyncio.AbstractEventLoop | None = None
        self.radio_status: dict = {}
        self.radio_status_mono: float | None = None
        self.waterfall: dict[str, deque] = {}
        self.live: dict[str, dict] = {}
        self.current: Target | None = None
        self.decision: Decision | None = None
        self.next_switch: dict | None = None
        self._next_switch_at = 0.0
        self._timeline_cache: tuple | None = None
        self._last_ha_status = -1e9
        self.switches: deque = deque(maxlen=50)
        self.pp_q: asyncio.Queue | None = None
        self.pp_running: str | None = None
        self.pending_images: dict[str, dict] = {}  # received, not yet indexed (post-processing)
        self.counters: dict[str, int] = defaultdict(int)
        self.heartbeat = self.clock.monotonic()
        self.started_at = self.clock.time()
        self.started_mono = self.clock.monotonic()
        self.tasks: list[asyncio.Task] = []
        self.stopping = False
        self.last_retention: dict | None = None
        self.last_schedule_update: dict | None = None
        self._unindexed: list[dict] = []
        self._unthumbed: list[dict] = []

    # ------------------------------------------------------------ this app's address
    # Home Assistant fetches fax images by URL, so it needs this app's address
    # on the LAN with the host port. Inside the container that is invisible
    # (container IP, port 8080), but the browser that opens the web UI knows
    # it. The first non-loopback address seen is kept; PUBLIC_BASE_URL wins.
    def _origin_path(self) -> str:
        return os.path.join(self.data_dir, "state", "web_origin.json")

    def _load_origin(self) -> str:
        try:
            with open(self._origin_path(), encoding="utf-8") as f:
                return p_url(json.load(f).get("origin", ""))
        except FileNotFoundError:
            return ""
        except Exception as e:
            log.warning("ignoring %s: %s", self._origin_path(), e)
            return ""

    def base_url(self) -> str:
        """Address for links Home Assistant follows: PUBLIC_BASE_URL, else the learned one."""
        return (self.cfg.PUBLIC_BASE_URL or self.learned_origin or "").rstrip("/")

    def learn_origin(self, origin: str) -> None:
        if self.learned_origin:
            return
        try:
            origin = p_url(origin)
            host = urlsplit(origin).hostname or ""
            if host == "localhost" or host.endswith(".localhost"):
                return
            try:
                ip = ipaddress.ip_address(host)
                if ip.is_loopback or ip.is_unspecified:
                    return
            except ValueError:
                pass  # a host name
        except Exception:
            return
        self.learned_origin = origin
        try:
            atomic_write_json(self._origin_path(), {"origin": origin, "learned_at": iso(self.clock.time())})
        except Exception as e:
            log.warning("could not save this app's address: %s", e)
        if not self.cfg.PUBLIC_BASE_URL:
            log.info("this app's address is %s (from the browser; used for Home Assistant image links,"
                     " PUBLIC_BASE_URL overrides it)", origin)
        try:
            self.publisher.base_changed()
        except Exception:
            log.exception("publisher base_changed failed")

    # ------------------------------------------------------------ storage
    def _rebuild(self, db: Database) -> None:
        images.rebuild(db, self.data_dir)
        n = self.navtex.rebuild()
        log.info("re-indexed %d NAVTEX records", n)

    def _open_storage(self) -> None:
        os.makedirs(self.data_dir, exist_ok=True)
        self.db.open()
        removed = cleanup_temp_files(self.data_dir)
        if removed:
            log.info("removed %d stale temp files", removed)
        self._unindexed = images.unindexed(self.db, self.data_dir)
        # indexed without post-processing (e.g. at shutdown): thumbnail only, the PNG may already be cached
        since = self.clock.time() - 3 * 86400
        self._unthumbed = self.db.query("SELECT * FROM images WHERE thumb IS NULL AND started_at > ?", (since,))

    # ------------------------------------------------------------ lifecycle
    async def start(self) -> None:
        self.loop = asyncio.get_running_loop()
        self.radio.call_soon = self.loop.call_soon_threadsafe
        logging.getLogger().addHandler(self.recent)
        await self.loop.run_in_executor(None, self._open_storage)
        self.pp_q = asyncio.Queue(maxsize=100)
        for meta in self._unindexed:
            log.info("image %s was saved but not indexed: post-processing it now", meta["id"])
            self._queue_image(meta)
        for row in self._unthumbed:
            side = images.safe_path(self.data_dir, row.get("sidecar"))
            meta = images.load_sidecar(side) if side else None
            if meta is not None:
                self._queue_image(meta, refine=False)
        self._unindexed = self._unthumbed = []
        self.radio.start()
        try:
            await self.publisher.start()
        except Exception:
            log.exception("publisher failed to start")
        self.tasks = [asyncio.ensure_future(c) for c in (self._main_loop(), self._pp_loop(), self._housekeeping())]

    async def stop(self) -> None:
        self.stopping = True
        for t in self.tasks:
            t.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        log.info("stopping the radio worker")
        await self.loop.run_in_executor(None, self.radio.stop, 20.0)
        await asyncio.sleep(0.2)  # let the last events (partial images) be delivered
        while self.pp_q is not None and not self.pp_q.empty():
            self._index_and_publish(self.pp_q.get_nowait()[0])  # no post-processing at shutdown
        try:
            await asyncio.wait_for(self.publisher.stop(), timeout=3.0)
        except Exception:
            pass
        try:
            self.listening.close(self.clock.time())
        except Exception:
            pass
        self.db.close()
        logging.getLogger().removeHandler(self.recent)
        log.info("stopped")

    # ------------------------------------------------------------ main loop
    async def _main_loop(self) -> None:
        while not self.stopping:
            t0 = time.monotonic()
            try:
                self.tick()
            except Exception:
                log.exception("main loop error")
            self.heartbeat = self.clock.monotonic()
            await asyncio.sleep(max(0.05, 1.0 - (time.monotonic() - t0)))

    def tick(self) -> None:
        self.radio.check()
        d = self.scheduler.decide(self.current, self._busy())
        if self.current is None or d.target.key != self.current.key:
            self._switch(d)
        self.decision = d
        self._log_listening()
        now = self.clock.monotonic()
        if now >= self._next_switch_at:
            self.next_switch = self.scheduler.next_switch(self.current)
            self._next_switch_at = now + 30.0
        if now - self._last_ha_status >= 10.0:
            self._last_ha_status = now
            try:
                self.publisher.on_status(self.ha_summary())
            except Exception:
                log.exception("publisher status failed")

    def _log_listening(self) -> None:
        """Record what the radio is on and whether samples are flowing (listening.py)."""
        cur = self.current
        rs = self.radio_status if self.radio_fresh() else {}
        receiving = bool(cur is not None and rs.get("state") == "streaming"
                         and rs.get("target") == [cur.service, list(cur.freqs_hz)])
        if rs:
            detail = str(rs.get("detail") or rs.get("state") or "")
        else:
            detail = {"disabled": "radio worker paused after repeated crashes",
                      "backoff": "radio worker restarting"}.get(self.radio.state, "no status from the radio worker")
        d = self.decision
        try:
            self.listening.update(self.clock.time(), cur, receiving, d.rule if d else None,
                                  d.reason if d else None, detail)
        except Exception as e:
            if self.clock.monotonic() - self._listening_warned > 600:
                self._listening_warned = self.clock.monotonic()
                log.warning("cannot record what the radio is on: %s", e)

    def _busy(self) -> Busy | None:
        if self.radio_status_mono is None or self.clock.monotonic() - self.radio_status_mono > STATUS_FRESH_S:
            return None
        b = self.radio_status.get("busy")
        if not b or self.current is None or b.get("service") != self.current.service:
            return None
        return Busy(b["service"], float(b["since_mono"]))

    def _switch(self, d: Decision) -> None:
        old = self.current.describe() if self.current else "nothing"
        log.info("switch: %s -> %s (%s)", old, d.target.describe(), d.reason)
        self.switches.appendleft({"at": self.clock.time(), "from": old, "to": d.target.describe(),
                                  "reason": d.reason, "rule": d.rule})
        self.current = d.target
        self._send_target()
        self._next_switch_at = 0.0
        self.counters["switches"] += 1

    def _send_target(self) -> None:
        if self.current is not None:
            self.radio.send({"type": "target", "service": self.current.service,
                             "freqs_hz": list(self.current.freqs_hz)})

    def _radio_started(self) -> None:
        self.radio_status = {}
        self.radio_status_mono = None
        self._send_target()

    # ------------------------------------------------------------ events from the radio worker
    def _on_event(self, ev: dict) -> None:
        t = ev.get("type")
        if t == "status":
            self.radio_status = ev
            self.radio_status_mono = self.clock.monotonic()
        elif t == "waterfall":
            dq = self.waterfall.get(ev["channel"])
            if dq is None:
                dq = self.waterfall[ev["channel"]] = deque(maxlen=WATERFALL_ROWS)
            # arrival time (a file source's sample time may be days old); float32 rows: ~0.5 KB each
            dq.append((self.clock.time(), np.asarray(ev["row"], dtype=np.float32)))
        elif t == "image":
            self.live.pop(ev["meta"].get("channel"), None)
            self.counters["images_received"] += 1
            self._queue_image(ev["meta"])
        elif t == "navtex":
            self._on_navtex(ev["record"])
        elif t in ("wefax_start", "wefax_progress"):
            self.live[ev["meta"]["channel"]] = dict(ev["meta"], updated_at=self.clock.time())
        elif t == "plan_failed":
            tgt = Target(ev["target"][0], tuple(ev["target"][1]))
            self.scheduler.mark_failed(tgt, 600)
            self.counters["plans_failed"] += 1
            log.warning("plan failed for %s; trying the other service for 10 min", tgt.describe())
        elif t == "image_skipped":
            self.counters["images_skipped"] += 1
            self.live.pop(ev["meta"].get("channel"), None)
        elif t == "log":
            self.recent.add(dict(ev, logger="radio/" + str(ev.get("logger"))))
        elif t == "error":
            self.recent.add({"time": self.clock.time(), "level": "ERROR", "logger": ev.get("where"),
                             "message": ev.get("message")})

    def _on_navtex(self, rec: dict) -> None:
        if not self.disk.ok():
            self.counters["navtex_skipped"] += 1
            log.error("disk below MIN_FREE_DISK_MB: NAVTEX copy not saved")
            return
        try:
            res = self.navtex.add(rec)
        except Exception:
            log.exception("cannot store NAVTEX copy")
            return
        if res.get("kind") == "fragment":
            self.counters["navtex_fragments"] += 1
            return
        if res.get("duplicate_record"):
            return
        self.counters["navtex_copies"] += 1
        if res.get("new"):
            self.counters["navtex_messages"] += 1
        msg = dict(res.get("message") or {})
        msg["new"] = bool(res.get("new"))
        msg["copy_error_rate"] = rec.get("error_rate")
        log.info("NAVTEX %s%s%s %s (%d errors, %s)", msg.get("b1"), msg.get("b2"), msg.get("serial"),
                 "new" if res.get("new") else "repeat", rec.get("errors", 0), rec.get("end_reason"))
        try:
            self.publisher.on_navtex(msg)
        except Exception:
            log.exception("publisher failed for NAVTEX")

    # ------------------------------------------------------------ images
    def _queue_image(self, meta: dict, refine: bool = True) -> None:
        if meta.get("id"):
            self.pending_images[meta["id"]] = {k: meta.get(k) for k in ("id", "started_at", "station", "freq_hz")}
        try:
            self.pp_q.put_nowait((meta, refine))
        except (asyncio.QueueFull, AttributeError):
            self.counters["pp_skipped"] += 1
            self._index_and_publish(meta)

    def _index_and_publish(self, meta: dict) -> None:
        self.pending_images.pop(meta.get("id"), None)
        try:
            images.index_meta(self.db, meta)
        except Exception:
            log.exception("cannot index image %s", meta.get("id"))
            return
        self.counters["images_saved"] += 1
        try:
            self.publisher.on_image(meta)
        except Exception:
            log.exception("publisher failed for image")

    async def _pp_loop(self) -> None:
        while True:
            meta, refine = await self.pp_q.get()
            try:
                await self.postprocess(meta, refine)
            except asyncio.CancelledError:
                self._index_and_publish(meta)
                raise
            except Exception:
                log.exception("post-processing loop error")
                self._index_and_publish(meta)

    async def postprocess(self, meta: dict, refine: bool = True) -> None:
        """Run `python -m marinewx.postprocess` with a hard timeout, then index."""
        args = [sys.executable, "-m", "marinewx.postprocess", self.data_dir, meta["sidecar"]]
        if refine and self.cfg.WEFAX_SLANT_REFINE:
            args.append("--refine")
        self.pp_running = meta["id"]
        try:
            proc = await asyncio.create_subprocess_exec(*args, stdin=asyncio.subprocess.DEVNULL,
                                                        stdout=asyncio.subprocess.PIPE,
                                                        stderr=asyncio.subprocess.PIPE, cwd=PKG_PARENT)
            try:
                out, err = await asyncio.wait_for(proc.communicate(), timeout=PP_TIMEOUT_S)
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()
                self.counters["pp_timeouts"] += 1
                log.error("post-processing of %s timed out after %.0fs; keeping the raw image", meta["id"],
                          PP_TIMEOUT_S)
            else:
                if proc.returncode == 0:
                    self.counters["pp_ok"] += 1
                else:
                    self.counters["pp_failed"] += 1
                    log.warning("post-processing of %s failed (exit %s): %s", meta["id"], proc.returncode,
                                err.decode("utf-8", "replace").strip()[-300:])
        except OSError as e:
            self.counters["pp_failed"] += 1
            log.error("cannot run post-processing: %s", e)
        finally:
            self.pp_running = None
        side = images.safe_path(self.data_dir, meta.get("sidecar"))
        fresh = images.load_sidecar(side) if side else None
        self._index_and_publish(fresh or meta)

    # ------------------------------------------------------------ housekeeping
    async def _housekeeping(self) -> None:
        next_retention = self.clock.monotonic() + 60.0
        next_update = self.clock.monotonic() + 300.0
        while not self.stopping:
            await asyncio.sleep(30)
            now = self.clock.monotonic()
            try:
                self._prune_live()
                if now >= next_retention:
                    next_retention = now + RETENTION_EVERY_S
                    await self.loop.run_in_executor(None, self.run_retention)
                if self.cfg.WEFAX_SCHEDULE_AUTO_UPDATE and now >= next_update:
                    next_update = now + SCHEDULE_UPDATE_EVERY_S
                    await self.loop.run_in_executor(None, self.update_schedules)
            except Exception:
                log.exception("housekeeping error")

    def run_retention(self) -> dict:
        c = self.cfg
        res = images.retention(self.db, self.navtex, self.data_dir, c.RETENTION_DAYS, c.RETENTION_MAX_GB)
        removed = 0
        thumbs = os.path.join(self.data_dir, "wefax", "thumbs")
        try:
            known = {r["id"] for r in self.db.query("SELECT id FROM images")}
            for fn in os.listdir(thumbs):
                if fn.endswith(".jpg") and fn[:-4] not in known:
                    os.unlink(os.path.join(thumbs, fn))
                    removed += 1
        except OSError:
            pass
        res["orphan_thumbs_removed"] = removed
        try:
            self.listening.prune(self.clock.time() - LISTENING_KEEP_DAYS * 86400)
        except Exception as e:
            log.warning("cannot prune the listening log: %s", e)
        res["at"] = self.clock.time()
        self.last_retention = res
        return res

    def update_schedules(self) -> dict:
        from .wefax import update
        res = update.refresh(self.data_dir)
        self.last_schedule_update = res
        return res

    def _prune_live(self) -> None:
        """Drop live-image entries (and files) no channel has touched for 10 min,
        and waterfalls of channels idle for an hour: every new frequency (an
        override, a schedule change) would otherwise keep its rows for good."""
        now = self.clock.time()
        for ch, dq in list(self.waterfall.items()):
            if not dq or now - dq[-1][0] > WATERFALL_KEEP_S:
                self.waterfall.pop(ch, None)
        for ch, meta in list(self.live.items()):
            if now - meta.get("updated_at", now) > 600:
                self.live.pop(ch, None)
                try:
                    os.unlink(os.path.join(self.data_dir, "wefax", "live", ch + ".png"))
                except OSError:
                    pass

    # ------------------------------------------------------------ settings and controls
    def reload_config(self) -> None:
        cfg = load_config(env=self.env, data_dir=self.data_dir)
        self.cfg = cfg
        self.scheduler.set_config(cfg)
        self.disk.min_free_mb = cfg.MIN_FREE_DISK_MB
        self.navtex.dedup_hours = cfg.NAVTEX_DEDUP_HOURS
        set_level(cfg.LOG_LEVEL)
        self.radio.send({"type": "config", "env": self.env})
        try:
            self.publisher.set_config(cfg)
        except Exception:
            log.exception("publisher config failed")
        self._next_switch_at = 0.0

    def save_settings(self, updates: dict, clear: set) -> dict:
        errs = save_ui_settings(self.cfg, updates, clear)
        self.reload_config()
        log.info("settings saved (%d fields%s)", len(updates), f", {len(errs)} rejected" if errs else "")
        return errs

    def set_override(self, service: str, freqs_khz: list[float] | None, minutes: float,
                     force: bool = False) -> None:
        self.scheduler.set_override(service, freqs_khz, minutes, force)
        log.info("manual override: %s %s for %s min%s", service, freqs_khz or "default frequencies", minutes,
                 " (forced)" if force else "")
        self._next_switch_at = 0.0

    def clear_override(self) -> None:
        self.scheduler.clear_override()
        self._next_switch_at = 0.0

    def enable_radio(self) -> None:
        log.warning("radio worker re-enabled from the status page")
        self.radio.enable()

    # ------------------------------------------------------------ status
    def health(self) -> dict:
        age = self.clock.monotonic() - self.heartbeat
        return {"ok": age < HEARTBEAT_STALE_S, "heartbeat_age_s": round(age, 1), "worker": self.radio.state}

    def radio_fresh(self) -> bool:
        return self.radio_status_mono is not None and \
            self.clock.monotonic() - self.radio_status_mono <= STATUS_FRESH_S

    def summary(self) -> dict:
        rs = self.radio_status if self.radio_fresh() else {}
        d = self.decision
        ov = self.scheduler.override
        try:
            n_images = self.db.count_images()
        except Exception:
            n_images = None
        state = rs.get("state") or {"running": "starting", "backoff": "worker restarting",
                                    "disabled": "worker disabled", "stopped": "stopped"}.get(self.radio.state,
                                                                                             self.radio.state)
        return {
            "time": self.clock.time(),
            "time_iso": iso(self.clock.time()),
            "version": __version__,
            "uptime_s": round(self.clock.monotonic() - self.started_mono),
            "health": self.health(),
            "radio": {
                "state": state, "detail": rs.get("detail", ""), "plan": rs.get("plan"),
                "channels": rs.get("channels", []), "device": rs.get("device"), "source": rs.get("source"),
                "busy": rs.get("busy"), "fails": rs.get("fails"), "total_failures": rs.get("total_failures"),
                "usb_resets": rs.get("usb_resets"), "capture_restarts": rs.get("restarts"),
                "events_dropped": rs.get("events_dropped"), "band": rs.get("band"),
                "sdr_source": self.cfg.SDR_SOURCE,
            },
            "worker": self.radio.status(),
            "schedule": {
                "current": self.current.describe() if self.current else None,
                "service": self.current.service if self.current else None,
                "freqs_khz": [f / 1000 for f in self.current.freqs_hz] if self.current else [],
                "reason": d.reason if d else None, "rule": d.rule if d else None,
                "next_switch": dict(self.next_switch, at_iso=iso(self.next_switch["at"])) if self.next_switch
                else None,
                "override": None if not ov else {"target": ov["target"].describe(), "until": ov["until"],
                                                 "until_iso": iso(ov["until"]), "force": ov["force"]},
                "switches": [dict(s, at_iso=iso(s["at"])) for s in list(self.switches)[:20]],
                "navtex_slots": self.scheduler.navtex_slots(),
                "fax_station": self.cfg.WEFAX_STATION,
                "timeline_hours": TIMELINE_HOURS,
                "timeline_back_hours": TIMELINE_BACK_HOURS,
                "timeline": self.timeline(TIMELINE_HOURS, TIMELINE_BACK_HOURS),
            },
            "live": list(self.live.values()),
            "storage": {"disk": self.disk.usage(), "images": n_images, "db_recoveries": self.db.recoveries,
                        "db_last_recovery": self.db.last_recovery, "retention": self.last_retention},
            "postprocess": {"queued": self.pp_q.qsize() if self.pp_q else 0, "running": self.pp_running},
            "counters": dict(self.counters),
            "ha": self.publisher.status(),
            "config_errors": dict(self.cfg.errors),
            "recent_errors": list(self.recent.items)[-20:][::-1],
            "schedule_update": self.last_schedule_update,
        }

    def timeline(self, hours: float = TIMELINE_HOURS, back_hours: float = TIMELINE_BACK_HOURS) -> list[dict]:
        """The last `back_hours` with results and the next `hours` (see timeline.py).

        Rebuilt at most once a minute, or when the plan, override, settings or
        what has been received change."""
        now = self.clock.time()
        ov = self.scheduler.override
        d = self.decision
        c = self.counters
        lr = self.listening.row
        key = (int(now // 60), hours, back_hours, self.current.key if self.current else None, id(self.cfg),
               (ov["target"].key, ov["until"], ov["force"]) if ov else None, d.rule if d else None,
               c.get("images_saved"), c.get("navtex_copies"), c.get("navtex_fragments"), len(self.live),
               len(self.pending_images),
               (lr["id"], lr["receiving"]) if lr else None)
        if self._timeline_cache and self._timeline_cache[0] == key:
            return self._timeline_cache[1]
        try:
            past = self._past(now - back_hours * 3600 - 3600, now)
        except Exception as e:  # the future part still works
            log.warning("timeline: past results unavailable: %s", e)
            past = None
        try:
            rows = timeline_mod.build(self.scheduler, self.current, d, now, hours,
                                      back_hours=back_hours, past=past)
        except Exception as e:  # a bad schedule file or database trouble must not break /status
            log.warning("timeline unavailable: %s", e)
            rows = []
        for r in rows:
            r["at_iso"] = iso(r["at"])
        self._timeline_cache = (key, rows)
        return rows

    def _past(self, t0: float, t1: float) -> dict:
        """What happened in [t0, t1], for the timeline's past rows."""
        q = self.db.query
        return {
            "log": self.listening.rows(t0, t1, t1),
            "images": q("SELECT id, started_at, ended_at, freq_hz, station, product, quality, partial, end_reason "
                        "FROM images WHERE started_at >= ? AND started_at <= ? ORDER BY started_at",
                        (t0, t1)),
            "copies": q("SELECT c.heard_at, c.freq_hz, c.message_id, c.complete, m.b1, m.b2, m.serial, "
                        "m.first_heard FROM navtex_copies c JOIN navtex_messages m ON m.id = c.message_id "
                        "WHERE c.heard_at >= ? AND c.heard_at <= ? ORDER BY c.heard_at", (t0, t1)),
            "fragments": q("SELECT heard_at, freq_hz FROM navtex_fragments WHERE heard_at >= ? AND heard_at <= ?",
                           (t0, t1)),
            "live": list(self.live.values()),
            "pending": list(self.pending_images.values()),
        }

    def ha_summary(self) -> dict:
        rs = self.radio_status if self.radio_fresh() else {}
        snrs = [c.get("snr_db") for c in rs.get("channels", []) if c.get("service") == "wefax"
                and c.get("snr_db") is not None]
        return {"state": rs.get("state") or self.radio.state,
                "service": self.current.service if self.current else None,
                "freqs_khz": [f / 1000 for f in self.current.freqs_hz] if self.current else [],
                "reason": self.decision.reason if self.decision else None,
                "next_switch": self.next_switch, "fax_snr_db": max(snrs) if snrs else None,
                "busy": rs.get("busy")}


# ------------------------------------------------------------------ entry point
async def serve(env: dict, data_dir: str, host: str, port: int, stop: asyncio.Event | None = None) -> None:
    from aiohttp import web

    from .web.app import create_app
    app = App(env, data_dir)
    await app.start()
    runner = web.AppRunner(create_app(app), access_log=None, handle_signals=False)
    await runner.setup()
    site = web.TCPSite(runner, host=host, port=port, reuse_address=True)
    await site.start()
    log.info("web UI on http://%s:%d/ (data in %s)", host, port, data_dir)
    stop = stop or asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, stop.set)
        except (NotImplementedError, RuntimeError):
            pass
    await stop.wait()
    log.info("shutdown requested")
    await app.stop()
    await runner.cleanup()


def main() -> int:
    env = dict(os.environ)
    data_dir = env.get("DATA_DIR", "/data")
    cfg = load_config(env=env, data_dir=data_dir)
    setup_logging(cfg.LOG_LEVEL)
    for k, v in cfg.errors.items():
        log.warning("setting %s: %s", k, v)
    host = env.get("WEB_HOST", "0.0.0.0")
    try:
        port = int(env.get("WEB_PORT", "8080"))
    except ValueError:
        port = 8080
    log.info("Shortwave Weather %s starting", __version__)
    asyncio.run(serve(env, data_dir, host, port))
    return 0
