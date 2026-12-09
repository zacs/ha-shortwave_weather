"""Home Assistant publisher over the REST API.

Callers never wait on Home Assistant. Every on_* method only records the
latest wanted state of an entity (coalesced) or appends an event to a
bounded deque (oldest dropped and counted). One task does all the network
work, with backoff from 1 s to 5 min. HA forgets REST-set states when it
restarts, so all states are re-sent every HA_REPUBLISH_S and right after
the connection comes back.

Entities (prefix = HA_ENTITY_PREFIX, default "marine"):
  sensor.<p>_status, sensor.<p>_fax_snr, sensor.<p>_fax_last_image (attribute
  image_url), sensor.<p>_navtex_last_message, sensor.<p>_navtex_<b1>_<type>.
Events: <p>_fax_image and <p>_navtex_message (new messages only).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from collections import deque

from ..clock import iso
from ..logutil import redact
from ..navtex import stations as navtex_stations
from ..navtex.subjects import describe as subject_name
from ..navtex.subjects import slug as subject_slug
from ..storage.files import atomic_write_json
from .publisher import Publisher

log = logging.getLogger("ha")

STATE_MAX = 255
TEXT_MAX = 8000
ATTRS_MAX = 15000  # HA's recorder skips attributes over 16 KiB
EVENTS_MAX = 200
BACKOFF_MAX_S = 300.0
TIMEOUT_S = 10.0


class HAError(Exception):
    def __init__(self, msg: str, status: int | None = None) -> None:
        super().__init__(msg)
        self.status = status


def cut(s, n: int = STATE_MAX) -> str:
    s = "" if s is None else str(s)
    return s if len(s) <= n else s[: n - 1] + "…"


def fit_attributes(attrs: dict, text_key: str | None = None, link: str | None = None) -> dict:
    """Keep attributes under the recorder limit: shorten the long text first."""
    a = dict(attrs)
    if text_key and isinstance(a.get(text_key), str) and len(a[text_key]) > TEXT_MAX:
        a[text_key] = a[text_key][:TEXT_MAX] + "\n… (truncated" + (f"; full text: {link}" if link else "") + ")"
        a["text_truncated"] = True
    while len(json.dumps(a, default=str).encode("utf-8")) > ATTRS_MAX:
        if text_key and isinstance(a.get(text_key), str) and len(a[text_key]) > 200:
            a[text_key] = a[text_key][: len(a[text_key]) // 2] + "\n… (truncated)"
            a["text_truncated"] = True
            continue
        big = max(a, key=lambda k: len(json.dumps(a[k], default=str)))
        a[big] = "(too long)"
    return a


NO_BASE_NOTE = "Open this app's web UI once from a browser on your network (or set PUBLIC_BASE_URL) so Home Assistant can fetch the image."


class RestPublisher(Publisher):
    def __init__(self, cfg, app=None, session_factory=None) -> None:
        self.cfg = cfg
        self.app = app
        self.data_dir = getattr(cfg, "data_dir", None) or (app.data_dir if app else ".")
        self._session_factory = session_factory
        self.session = None
        self.task: asyncio.Task | None = None
        self.wake: asyncio.Event | None = None
        self.reconfig: asyncio.Event | None = None
        # logical key -> {"entity": suffix, "state": str, "attributes": dict}
        self.states: dict[str, dict] = {}
        self.dirty: set[str] = set()
        self.events: deque = deque()
        self.events_dropped = 0
        self.connected = False
        self.state = "off"
        self.last_ok: float | None = None
        self.last_error: str | None = None
        self.backoff = 1.0
        self.sent_states = 0
        self.sent_events = 0
        self.failed_entities: dict[str, str] = {}
        self._last_full = 0.0
        self._auto_entity_tried = False
        self.persist = self._load_persist()
        self.image_entity: dict = {"state": "created" if self.persist.get("image_entity_created") else "unknown",
                                   "message": self.persist.get("image_entity_message")}
        self._restore()

    # ------------------------------------------------------------ helpers
    @property
    def enabled(self) -> bool:
        return bool(self.cfg.HA_URL) and bool(self.cfg.HA_TOKEN)

    @property
    def prefix(self) -> str:
        return self.cfg.HA_ENTITY_PREFIX

    def _url(self, path: str) -> str:
        return self.cfg.HA_URL.rstrip("/") + path

    def _headers(self) -> dict:
        return {"Authorization": f"Bearer {self.cfg.HA_TOKEN}", "Content-Type": "application/json"}

    def _base(self) -> str:
        """This app's address for HA: PUBLIC_BASE_URL, else the one the app learned from a browser."""
        if self.app is not None and hasattr(self.app, "base_url"):
            return self.app.base_url()
        return (self.cfg.PUBLIC_BASE_URL or "").rstrip("/")

    def base_changed(self) -> None:
        """Fill in (or correct) the last image's links once the address is known."""
        st = self.states.get("fax_last_image")
        if not st or not st["attributes"].get("image_id"):
            return
        base, a = self._base(), dict(st["attributes"])
        i = a["image_id"]
        a["image_url"] = f"{base}/images/{i}.png" if base else None
        a["page_url"] = f"{base}/image/{i}" if base else None
        a.pop("note", None)
        if not base:
            a["note"] = NO_BASE_NOTE
        self._set("fax_last_image", st["entity"], st["state"], a, persist=True)

    def _persist_path(self) -> str:
        return os.path.join(self.data_dir, "state", "ha.json")

    def _load_persist(self) -> dict:
        try:
            with open(self._persist_path(), "r", encoding="utf-8") as f:
                d = json.load(f)
            return d if isinstance(d, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save_persist(self) -> None:
        try:
            self.persist["states"] = {k: v for k, v in self.states.items() if k not in ("status", "fax_snr")}
            atomic_write_json(self._persist_path(), self.persist, fsync=False)
        except OSError as e:
            log.warning("cannot save HA state: %s", e)

    def _restore(self) -> None:
        """After a restart, publish the last image and messages again (HA may have restarted too)."""
        for k, v in (self.persist.get("states") or {}).items():
            if isinstance(v, dict) and "entity" in v and "state" in v:
                self.states[k] = v
                self.dirty.add(k)

    def _set(self, key: str, entity: str, state, attributes: dict, persist: bool = False) -> None:
        new = {"entity": entity, "state": cut(state), "attributes": attributes}
        if self.states.get(key) == new:
            return
        self.states[key] = new
        self.dirty.add(key)
        if persist:
            self._save_persist()
        self._poke()

    def _event(self, kind: str, data: dict) -> None:
        if len(self.events) >= EVENTS_MAX:
            self.events.popleft()
            self.events_dropped += 1
        self.events.append((kind, data))
        self._poke()

    def _poke(self) -> None:
        if self.wake is not None:
            self.wake.set()

    # ------------------------------------------------------------ inputs (never block)
    def set_config(self, cfg) -> None:
        old = self.cfg
        self.cfg = cfg
        if old.PUBLIC_BASE_URL != cfg.PUBLIC_BASE_URL:
            self.base_changed()
        if (old.HA_URL, old.HA_TOKEN, old.HA_ENTITY_PREFIX, old.HA_VERIFY_SSL) != \
                (cfg.HA_URL, cfg.HA_TOKEN, cfg.HA_ENTITY_PREFIX, cfg.HA_VERIFY_SSL):
            self.connected = False
            self.backoff = 1.0
            self.dirty = set(self.states)
            self._auto_entity_tried = False
            if old.HA_VERIFY_SSL != cfg.HA_VERIFY_SSL and self.session is not None:
                asyncio.ensure_future(self._reset_session())
            if self.reconfig is not None:
                self.reconfig.set()  # cut a long backoff short
        self._poke()

    def on_status(self, s: dict) -> None:
        state = s.get("state") or "unknown"
        if s.get("busy"):
            state = "receiving " + ("fax" if s["busy"].get("service") == "wefax" else "NAVTEX")
        elif state == "streaming" and s.get("service"):
            state = "listening " + ("WEFAX" if s["service"] == "wefax" else "NAVTEX")
        nxt = s.get("next_switch") or {}
        self._set("status", "status", state, {
            "friendly_name": "Marine receiver status", "icon": "mdi:radio-tower",
            "service": s.get("service"), "frequencies_khz": s.get("freqs_khz"), "reason": s.get("reason"),
            "next_switch": iso(nxt["at"]) if nxt.get("at") else None, "next_target": nxt.get("target"),
            "radio_state": s.get("state")})
        snr = s.get("fax_snr_db")
        self._set("fax_snr", "fax_snr", "unknown" if snr is None else round(float(snr), 1), {
            "friendly_name": "Marine fax SNR", "unit_of_measurement": "dB", "state_class": "measurement",
            "icon": "mdi:signal"})

    def on_image(self, meta: dict) -> None:
        if (meta.get("quality") or 0) < self.cfg.WEFAX_MIN_QUALITY:
            return
        if meta.get("partial") and not self.cfg.HA_IMAGE_INCLUDE_PARTIAL:
            return
        base = self._base()
        image_url = f"{base}/images/{meta['id']}.png" if base else None
        page_url = f"{base}/image/{meta['id']}" if base else None
        started = meta.get("started_at")
        attrs = {"friendly_name": "Marine fax last image", "device_class": "timestamp", "icon": "mdi:fax",
                 "image_url": image_url, "page_url": page_url, "image_id": meta["id"],
                 "product": meta.get("product"), "station": meta.get("station"),
                 "frequency_khz": round((meta.get("freq_hz") or 0) / 1000, 1), "quality": meta.get("quality"),
                 "snr_db": meta.get("snr_db"), "partial": bool(meta.get("partial")),
                 "end_reason": meta.get("end_reason"), "lines": meta.get("height")}
        if not base:
            attrs["note"] = NO_BASE_NOTE
        self._set("fax_last_image", "fax_last_image", iso(started) if started else "unknown", attrs, persist=True)
        self._event("fax_image", {k: attrs[k] for k in ("image_id", "image_url", "page_url", "product", "station",
                                                       "frequency_khz", "quality", "partial")}
                    | {"started_at": iso(started) if started else None})

    def on_navtex(self, m: dict) -> None:
        b1, b2 = str(m.get("b1", "?")), str(m.get("b2", "?"))
        types, stations = self.cfg.HA_NAVTEX_TYPES, self.cfg.HA_NAVTEX_STATIONS
        if types and b2 not in types:
            return
        if stations and b1 not in stations:
            return
        if (m.get("error_rate") or 0) > self.cfg.NAVTEX_MAX_ERROR_RATE:
            return
        msg_id = f"{b1}{b2}{m.get('serial', '??')}"
        text = m.get("text") or ""
        first = next((ln.strip() for ln in text.splitlines() if ln.strip()), "")
        base = self._base()
        url = f"{base}/navtex/{m['id']}" if base and m.get("id") is not None else None
        info = navtex_stations.station_info(b1) or {}
        attrs = {"message_id": msg_id, "station": b1, "station_name": info.get("name"), "type": b2,
                 "subject": subject_name(b2), "serial": m.get("serial"), "text": text,
                 "first_heard": iso(m["first_heard"]) if m.get("first_heard") else None,
                 "last_heard": iso(m["last_heard"]) if m.get("last_heard") else None,
                 "copies": m.get("copies"), "errors": m.get("errors"), "error_rate": m.get("error_rate"),
                 "complete": bool(m.get("complete")), "frequency_khz": round((m.get("freq_hz") or 0) / 1000, 1),
                 "url": url}
        state = cut(f"{msg_id}: {first}")
        last = fit_attributes(dict(attrs, friendly_name="NAVTEX last message", icon="mdi:message-alert"),
                              "text", url)
        self._set("navtex_last", "navtex_last_message", state, last, persist=True)
        key = f"navtex_{b1.lower()}_{subject_slug(b2)}"
        per = fit_attributes(dict(attrs, friendly_name=f"NAVTEX {b1} {subject_name(b2)}", icon="mdi:message-text"),
                             "text", url)
        self._set(key, key, state, per, persist=True)
        if m.get("new"):
            ev = {k: attrs[k] for k in ("message_id", "station", "station_name", "type", "subject", "serial",
                                        "first_heard", "errors", "error_rate", "complete", "frequency_khz", "url")}
            ev["text"] = text if len(text) <= TEXT_MAX else text[:TEXT_MAX] + "\n… (truncated)"
            self._event("navtex_message", ev)

    # ------------------------------------------------------------ status
    def status(self) -> dict:
        if not self.enabled:
            return {"enabled": False, "state": "off (set HA_URL and HA_TOKEN)"}
        s = {"enabled": True, "state": self.state, "url": self.cfg.HA_URL,
             "last_ok": iso(self.last_ok) if self.last_ok else None, "last_error": self.last_error,
             "entities": sorted(f"sensor.{self.prefix}_{v['entity']}" for v in self.states.values()),
             "pending_states": len(self.dirty), "events_queued": len(self.events),
             "events_dropped": self.events_dropped, "states_sent": self.sent_states, "events_sent": self.sent_events,
             "image_entity": self.image_entity["state"] + (f": {self.image_entity['message']}"
                                                          if self.image_entity.get("message") else "")}
        if not self._base():
            s["warning"] = ("This app's address isn't known yet, so Home Assistant cannot fetch fax images."
                            " Open the web UI once from a browser on your network, or set PUBLIC_BASE_URL.")
        if self.failed_entities:
            s["rejected_entities"] = dict(self.failed_entities)
        return s

    # ------------------------------------------------------------ network
    async def _session(self):
        if self.session is None or self.session.closed:
            if self._session_factory:
                self.session = self._session_factory()
            else:
                import aiohttp
                conn = aiohttp.TCPConnector(ssl=None if self.cfg.HA_VERIFY_SSL else False, limit=4)
                self.session = aiohttp.ClientSession(connector=conn,
                                                     timeout=aiohttp.ClientTimeout(total=TIMEOUT_S))
        return self.session

    async def _reset_session(self) -> None:
        s, self.session = self.session, None
        if s is not None and not s.closed:
            await s.close()

    async def _request(self, method: str, path: str, body=None) -> tuple[int, object]:
        import aiohttp
        sess = await self._session()
        try:
            async with sess.request(method, self._url(path), headers=self._headers(),
                                    data=None if body is None else json.dumps(body, default=str)) as r:
                text = await r.text()
                try:
                    data = json.loads(text) if text else None
                except ValueError:
                    data = text
                return r.status, data
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as e:
            raise HAError(redact(f"{type(e).__name__}: {e}") or type(e).__name__) from None

    def _check_status(self, status: int, what: str) -> None:
        if status == 401:
            raise HAError("Home Assistant rejected the token (401)", status)
        if status == 403:
            raise HAError(f"{what}: forbidden (403); this needs an administrator's token", status)
        if status >= 500:
            raise HAError(f"{what}: Home Assistant error {status}", status)

    async def test(self) -> tuple[bool, str]:
        if not self.enabled:
            return False, "Home Assistant is not configured: set HA_URL and HA_TOKEN."
        try:
            status, data = await self._request("GET", "/api/")
        except HAError as e:
            return False, f"Cannot reach {self.cfg.HA_URL}: {e}" + (
                " (.local names often don't resolve inside Docker; use an IP address)"
                if ".local" in self.cfg.HA_URL else "")
        if status == 200 and isinstance(data, dict) and "message" in data:
            return True, f"Connected to Home Assistant: {data['message']}"
        if status == 401:
            return False, "Home Assistant rejected the token (401). Create a long-lived access token in your HA profile."
        return False, f"Unexpected answer from {self.cfg.HA_URL}/api/: HTTP {status}"

    async def _post_state(self, key: str) -> None:
        v = self.states.get(key)
        if v is None:
            return
        eid = f"sensor.{self.prefix}_{v['entity']}"
        status, data = await self._request("POST", f"/api/states/{eid}",
                                           {"state": v["state"], "attributes": v["attributes"]})
        self._check_status(status, eid)
        if status >= 400:  # this entity is unacceptable: don't retry it forever
            self.failed_entities[eid] = f"HTTP {status}: {str(data)[:200]}"
            log.warning("Home Assistant rejected %s: HTTP %d", eid, status)
        else:
            self.failed_entities.pop(eid, None)
            self.sent_states += 1

    async def _post_event(self, kind: str, data: dict) -> None:
        etype = f"{self.prefix}_{kind}"
        status, resp = await self._request("POST", f"/api/events/{etype}", data)
        self._check_status(status, etype)
        if status >= 400:
            log.warning("Home Assistant rejected event %s: HTTP %d", etype, status)
        else:
            self.sent_events += 1

    async def start(self) -> None:
        self.wake = asyncio.Event()
        self.reconfig = asyncio.Event()
        self.task = asyncio.ensure_future(self._run())

    async def stop(self) -> None:
        if self.task:
            if self.enabled and self.connected and (self.dirty or self.events):
                try:  # one quick last flush
                    await asyncio.wait_for(self._flush(), timeout=2.0)
                except Exception:
                    pass
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
        await self._reset_session()

    async def _flush(self) -> None:
        for key in list(self.dirty):
            self.dirty.discard(key)
            try:
                await self._post_state(key)
            except HAError:
                self.dirty.add(key)
                raise
        while self.events:
            kind, data = self.events[0]
            await self._post_event(kind, data)
            self.events.popleft()

    async def _run(self) -> None:
        while True:
            try:
                await self._cycle()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("HA publisher error")
                await asyncio.sleep(5)

    async def _cycle(self) -> None:
        if not self.enabled:
            self.state = "off"
            self.connected = False
            self.wake.clear()
            try:
                await asyncio.wait_for(self.wake.wait(), timeout=30)
            except asyncio.TimeoutError:
                pass
            return
        try:
            if not self.connected:
                self.state = "connecting"
                status, data = await self._request("GET", "/api/")
                self._check_status(status, "/api/")
                if status != 200:
                    raise HAError(f"/api/ answered HTTP {status}", status)
                self.connected = True
                self.state = "connected"
                self.backoff = 1.0
                self.last_error = None
                self.dirty = set(self.states)  # HA may have restarted: send everything again
                self._last_full = time.monotonic()
                log.info("connected to Home Assistant at %s", self.cfg.HA_URL)
                if self.cfg.HA_CREATE_IMAGE_ENTITY and not self._auto_entity_tried \
                        and self.image_entity["state"] != "created":
                    self._auto_entity_tried = True
                    ok, msg = await self.create_image_entity()
                    (log.info if ok else log.warning)("image entity: %s", msg)
            if time.monotonic() - self._last_full >= self.cfg.HA_REPUBLISH_S:
                self._last_full = time.monotonic()
                self.dirty |= set(self.states)
            self.wake.clear()
            await self._flush()
            self.last_ok = time.time()
        except HAError as e:
            self.connected = False
            self.state = "error"
            self.last_error = str(e)
            log.warning("Home Assistant unavailable: %s; retrying in %.0fs", e, self.backoff)
            self.reconfig.clear()
            try:
                await asyncio.wait_for(self.reconfig.wait(), timeout=self.backoff)
            except asyncio.TimeoutError:
                self.backoff = min(BACKOFF_MAX_S, self.backoff * 2)
            return
        wait = max(1.0, self.cfg.HA_REPUBLISH_S - (time.monotonic() - self._last_full))
        try:
            await asyncio.wait_for(self.wake.wait(), timeout=wait)
        except asyncio.TimeoutError:
            pass

    # ------------------------------------------------------------ template image helper
    def image_entity_name(self) -> str:
        return f"{self.prefix} fax"

    def image_url_template(self) -> str:
        fallback = (self._base() or "http://<this-host>:<port>") + "/latest.png"
        return "{{ state_attr('sensor.%s_fax_last_image', 'image_url') or '%s' }}" % (self.prefix, fallback)

    def _entity_result(self, state: str, msg: str) -> tuple[bool, str]:
        self.image_entity = {"state": state, "message": msg}
        if state == "created":
            self.persist["image_entity_created"] = True
        self.persist["image_entity_message"] = msg
        self._save_persist()
        return state == "created", msg

    async def create_image_entity(self) -> tuple[bool, str]:
        """Create a Template image helper through the config-flow REST API.

        Idempotent: an existing template entry with the same title is reused.
        Needs an administrator's token. On failure the flow is aborted and the
        settings page shows the manual steps."""
        if not self.enabled:
            return False, "Home Assistant is not configured: set HA_URL and HA_TOKEN."
        name = self.image_entity_name()
        manual = " See 'Create the image entity by hand' below."
        flow_id = None
        try:
            status, entries = await self._request("GET", "/api/config/config_entries/entry?domain=template")
            self._check_status(status, "listing template helpers")
            if status == 200 and isinstance(entries, list):
                for e in entries:
                    if isinstance(e, dict) and e.get("domain", "template") == "template" and e.get("title") == name:
                        return self._entity_result("created", f"'{name}' already exists in Home Assistant.")
            status, flow = await self._request("POST", "/api/config/config_entries/flow",
                                               {"handler": "template", "show_advanced_options": False})
            self._check_status(status, "starting the template flow")
            if status != 200 or not isinstance(flow, dict) or "flow_id" not in flow:
                return self._entity_result("failed", f"Home Assistant did not start the template flow "
                                                     f"(HTTP {status})." + manual)
            flow_id = flow["flow_id"]
            if flow.get("type") == "menu":
                if "image" not in (flow.get("menu_options") or []):
                    return self._entity_result("failed", "This Home Assistant has no Template image helper "
                                                         "(needs 2023.9 or newer)." + manual)
                status, flow = await self._request("POST", f"/api/config/config_entries/flow/{flow_id}",
                                                   {"next_step_id": "image"})
                self._check_status(status, "choosing the image helper")
            if status != 200 or not isinstance(flow, dict) or flow.get("step_id") != "image":
                return self._entity_result("failed", f"Unexpected answer from the template flow (HTTP {status})."
                                           + manual)
            body = {"name": name, "url": self.image_url_template(), "verify_ssl": bool(self.cfg.HA_VERIFY_SSL)}
            status, res = await self._request("POST", f"/api/config/config_entries/flow/{flow_id}", body)
            self._check_status(status, "creating the image helper")
            if status == 200 and isinstance(res, dict) and res.get("type") == "create_entry":
                flow_id = None
                return self._entity_result("created", f"Created the image entity '{name}' in Home Assistant.")
            errs = res.get("errors") if isinstance(res, dict) else None
            return self._entity_result("failed", f"Home Assistant refused the helper (HTTP {status}"
                                       + (f", {errs}" if errs else "") + ")." + manual)
        except HAError as e:
            return self._entity_result("failed", f"Could not create the image entity: {e}." + manual)
        finally:
            if flow_id is not None:
                try:
                    await self._request("DELETE", f"/api/config/config_entries/flow/{flow_id}")
                except HAError:
                    pass
