"""A supervised child process: restart with backoff, crash-loop disable,
hang detection from its heartbeat events.

Each start gets fresh command and event queues, so a process killed mid-write
can never leave a half-written message in a queue the next one uses. A pump
thread moves events into the asyncio loop.
"""

from __future__ import annotations

import logging
import multiprocessing as mp
import queue
import threading
from collections import deque
from typing import Any, Callable

from .clock import Clock

log = logging.getLogger("workers")

BACKOFF_MAX_S = 60.0
CRASH_LIMIT = 5
CRASH_WINDOW_S = 600.0
COOLDOWN_S = 1800.0
STABLE_S = 300.0


class SupervisedProcess:
    def __init__(self, name: str, target: Callable, make_args: Callable[[Any, Any], tuple], on_event: Callable,
                 clock: Clock | None = None, on_start: Callable | None = None, hang_s: float = 60.0,
                 evt_queue_max: int = 2000, call_soon: Callable | None = None) -> None:
        self.name = name
        self.target = target
        self.make_args = make_args
        self.on_event = on_event
        self.on_start = on_start
        self.clock = clock or Clock()
        self.hang_s = hang_s
        self.evt_queue_max = evt_queue_max
        self.call_soon = call_soon  # e.g. loop.call_soon_threadsafe; None = call directly from the pump
        self.ctx = mp.get_context("spawn")
        self.proc = None
        self.cmd_q = None
        self.evt_q = None
        self._pump: threading.Thread | None = None
        self._pump_stop: threading.Event | None = None
        self.state = "stopped"  # stopped | running | backoff | disabled
        self.crashes: deque = deque()
        self.consecutive = 0
        self.restarts = 0
        self.next_start = 0.0
        self.disabled_until: float | None = None
        self.started_mono = 0.0
        self.last_seen = 0.0
        self.last_crash: str | None = None
        self.commands_dropped = 0
        self.events = 0

    # ------------------------------------------------------------ lifecycle
    def start(self) -> None:
        self.cmd_q = self.ctx.Queue(maxsize=100)
        self.evt_q = self.ctx.Queue(maxsize=self.evt_queue_max)
        self.proc = self.ctx.Process(target=self.target, args=self.make_args(self.cmd_q, self.evt_q),
                                     name=self.name, daemon=True)
        self.proc.start()
        now = self.clock.monotonic()
        self.started_mono = now
        self.last_seen = now
        self.state = "running"
        self.restarts += 1
        self._pump_stop = threading.Event()
        self._pump = threading.Thread(target=self._pump_events, args=(self.evt_q, self._pump_stop),
                                      name=f"{self.name}-events", daemon=True)
        self._pump.start()
        log.info("%s worker started (pid %d)", self.name, self.proc.pid)
        if self.on_start:
            try:
                self.on_start()
            except Exception:
                log.exception("%s on_start failed", self.name)

    def _pump_events(self, q, stop: threading.Event) -> None:
        """Deliver events until told to stop AND the queue is empty, so the last
        events of a worker that is shutting down (e.g. a partial image) arrive."""
        while True:
            try:
                ev = q.get(timeout=0.2 if stop.is_set() else 0.5)
            except queue.Empty:
                if stop.is_set():
                    break
                continue
            except (EOFError, OSError, ValueError):
                break
            except Exception:  # a broken pickle from a killed writer
                log.warning("%s: unreadable event dropped", self.name)
                continue
            self.last_seen = self.clock.monotonic()
            self.events += 1
            try:
                if self.call_soon:
                    self.call_soon(self.on_event, ev)
                else:
                    self.on_event(ev)
            except RuntimeError:  # event loop closed
                break
            except Exception:
                log.exception("%s: event handler failed", self.name)

    def send(self, cmd: dict) -> bool:
        if self.state != "running" or self.cmd_q is None:
            return False
        try:
            self.cmd_q.put_nowait(cmd)
            return True
        except queue.Full:
            self.commands_dropped += 1
            log.warning("%s command queue full; dropped %s", self.name, cmd.get("type"))
            return False

    @property
    def alive(self) -> bool:
        return self.proc is not None and self.proc.is_alive()

    def _reap(self, kill_after_s: float = 5.0) -> None:
        p = self.proc
        if p is not None:
            if p.is_alive():
                p.terminate()
                p.join(kill_after_s)
                if p.is_alive():
                    p.kill()
                    p.join(5)
            try:
                p.close()
            except Exception:
                pass
        if self._pump_stop is not None:
            self._pump_stop.set()
        if self._pump is not None and self._pump is not threading.current_thread():
            self._pump.join(timeout=5)
        for q in (self.cmd_q, self.evt_q):
            if q is not None:
                try:
                    q.close()
                    q.cancel_join_thread()
                except Exception:
                    pass
        self.proc = None

    def _crashed(self, why: str) -> None:
        now = self.clock.monotonic()
        self.last_crash = why
        self.crashes.append(now)
        while self.crashes and now - self.crashes[0] > CRASH_WINDOW_S:
            self.crashes.popleft()
        self._reap()
        if len(self.crashes) >= CRASH_LIMIT:
            self.state = "disabled"
            self.disabled_until = now + COOLDOWN_S
            log.error("%s worker crashed %d times in %d min: disabled for %d min (%s)", self.name,
                      len(self.crashes), CRASH_WINDOW_S // 60, COOLDOWN_S // 60, why)
            return
        self.consecutive += 1
        delay = min(BACKOFF_MAX_S, 2.0 ** (self.consecutive - 1))
        self.state = "backoff"
        self.next_start = now + delay
        log.error("%s worker died (%s); restarting in %.0fs", self.name, why, delay)

    def check(self) -> None:
        """Call about once a second."""
        now = self.clock.monotonic()
        if self.state == "running":
            if self.proc is None or not self.proc.is_alive():
                code = None if self.proc is None else self.proc.exitcode
                self._crashed(f"exit code {code}")
            elif now - self.last_seen > self.hang_s:
                self._crashed(f"no heartbeat for {now - self.last_seen:.0f}s")
            elif self.consecutive and now - self.started_mono > STABLE_S:
                self.consecutive = 0
        elif self.state == "backoff" and now >= self.next_start:
            self.start()
        elif self.state == "disabled" and self.disabled_until is not None and now >= self.disabled_until:
            log.warning("%s worker: cool-down over, trying again", self.name)
            self.enable()

    def enable(self) -> None:
        """Manual or post-cool-down re-enable."""
        if self.state == "running":
            return
        self.crashes.clear()
        self.consecutive = 0
        self.disabled_until = None
        self.start()

    def stop(self, timeout_s: float = 15.0) -> None:
        """Ask the worker to shut down cleanly, then terminate/kill."""
        if self.proc is not None and self.proc.is_alive():
            try:
                self.cmd_q.put({"type": "shutdown"}, timeout=1)
            except Exception:
                pass
            self.proc.join(timeout_s)
        self._reap(kill_after_s=3.0)
        self.state = "stopped"

    def status(self) -> dict:
        now = self.clock.monotonic()
        return {"name": self.name, "state": self.state, "pid": None if self.proc is None else self.proc.pid,
                "restarts": max(0, self.restarts - 1), "crashes_10min": len(self.crashes),
                "last_crash": self.last_crash, "uptime_s": round(now - self.started_mono) if self.state == "running"
                else None, "heartbeat_age_s": round(now - self.last_seen, 1) if self.state == "running" else None,
                "disabled_for_s": round(self.disabled_until - now) if self.state == "disabled"
                and self.disabled_until else None, "commands_dropped": self.commands_dropped}
