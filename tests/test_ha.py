"""Home Assistant REST publisher against a mock Home Assistant."""

import asyncio
import io
import json
import logging
import time

from aiohttp import web
from aiohttp.test_utils import TestServer

from marinewx.config import load_config
from marinewx.ha.rest import RestPublisher
from marinewx.logutil import OneLineRedactingFormatter

TOKEN = "ha-long-lived-token-abcdefghijklmnopqrstuvwxyz0123456789"


class MockHA:
    """Just enough of Home Assistant's REST API."""

    def __init__(self, admin=True, has_image_helper=True):
        self.states = {}
        self.events = []
        self.entries = []
        self.flows = {}
        self.aborted = []
        self.flow_bodies = []
        self.fail = 0  # answer 500 to the next N requests
        self.admin = admin
        self.has_image_helper = has_image_helper
        self.requests = 0
        self.app = self.make_app()

    def make_app(self):
        """A fresh aiohttp app over the same state (an app object serves only once)."""
        app = web.Application(middlewares=[self.mw])
        r = app.router
        r.add_get("/api/", self.api)
        r.add_post("/api/states/{eid}", self.state)
        r.add_post("/api/events/{etype}", self.event)
        r.add_get("/api/config/config_entries/entry", self.list_entries)
        r.add_post("/api/config/config_entries/flow", self.flow_start)
        r.add_post("/api/config/config_entries/flow/{fid}", self.flow_step)
        r.add_delete("/api/config/config_entries/flow/{fid}", self.flow_abort)
        return app

    @web.middleware
    async def mw(self, request, handler):
        self.requests += 1
        if request.headers.get("Authorization") != f"Bearer {TOKEN}":
            return web.json_response({"message": "401: Unauthorized"}, status=401)
        if self.fail > 0:
            self.fail -= 1
            return web.Response(status=500, text="boom")
        if "/config/" in request.path and not self.admin:
            return web.json_response({"message": "Unauthorized"}, status=403)
        return await handler(request)

    async def api(self, request):
        return web.json_response({"message": "API running."})

    async def state(self, request):
        body = await request.json()
        if len(str(body["state"])) > 255:
            return web.json_response({"message": "Invalid state"}, status=400)
        assert len(json.dumps(body.get("attributes", {})).encode()) < 16384
        self.states[request.match_info["eid"]] = body
        return web.json_response({"entity_id": request.match_info["eid"], **body}, status=201)

    async def event(self, request):
        self.events.append((request.match_info["etype"], await request.json()))
        return web.json_response({"message": "Event fired."})

    async def list_entries(self, request):
        dom = request.query.get("domain")
        return web.json_response([e for e in self.entries if not dom or e["domain"] == dom])

    async def flow_start(self, request):
        body = await request.json()
        assert body["handler"] == "template"
        fid = f"f{len(self.flows) + 1}"
        self.flows[fid] = "user"
        opts = ["binary_sensor", "button", "sensor", "switch"] + (["image"] if self.has_image_helper else [])
        return web.json_response({"flow_id": fid, "type": "menu", "step_id": "user", "menu_options": opts})

    async def flow_step(self, request):
        fid = request.match_info["fid"]
        body = await request.json()
        self.flow_bodies.append(body)
        if self.flows.get(fid) == "user":
            assert body == {"next_step_id": "image"}
            self.flows[fid] = "image"
            return web.json_response({"flow_id": fid, "type": "form", "step_id": "image", "data_schema": []})
        if self.flows.get(fid) == "image":
            self.entries.append({"domain": "template", "title": body["name"], "entry_id": "e1"})
            del self.flows[fid]
            return web.json_response({"flow_id": fid, "type": "create_entry", "title": body["name"]})
        return web.json_response({"message": "unknown flow"}, status=404)

    async def flow_abort(self, request):
        self.aborted.append(request.match_info["fid"])
        self.flows.pop(request.match_info["fid"], None)
        return web.json_response({})


def cfg(tmp_path, url, **env):
    e = {"DATA_DIR": str(tmp_path), "HA_URL": url, "HA_TOKEN": TOKEN,
         "PUBLIC_BASE_URL": "http://192.168.1.20:8080"}
    e.update({k: str(v) for k, v in env.items()})
    c = load_config(env=e, data_dir=str(tmp_path))
    assert not c.errors, c.errors
    return c


async def until(pred, timeout=5.0):
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout:
        if pred():
            return True
        await asyncio.sleep(0.02)
    return False


def run(coro):
    return asyncio.run(coro)


IMAGE = {"id": "20261208T034012Z_8682k", "started_at": 1796701212.0, "freq_hz": 8682e3, "product": "SURFACE ANALYSIS",
         "station": "NMC", "quality": 88.0, "partial": False, "end_reason": "stop", "height": 1200, "snr_db": 18.0}


def message(new=True, text="FORECAST\nSW WIND 20 KT", **kw):
    m = {"id": 7, "b1": "W", "b2": "E", "serial": "12", "text": text, "errors": 0, "error_rate": 0.0,
         "complete": 1, "copies": 1, "first_heard": 1796701212.0, "last_heard": 1796701212.0,
         "freq_hz": 518e3, "new": new}
    m.update(kw)
    return m


# ------------------------------------------------------------------ tests
def test_connection_test(tmp_path):
    async def go():
        ha = MockHA()
        async with TestServer(ha.app) as srv:
            url = str(srv.make_url("")).rstrip("/")
            p = RestPublisher(cfg(tmp_path, url))
            ok, msg = await p.test()
            bad = RestPublisher(cfg(tmp_path, url, HA_TOKEN="wrong-token-123"))
            ok2, msg2 = await bad.test()
            await p.stop()
            await bad.stop()
        down = RestPublisher(cfg(tmp_path, "http://homeassistant.local:1"))
        ok3, msg3 = await down.test()
        await down.stop()
        return (ok, msg), (ok2, msg2), (ok3, msg3)

    (ok, msg), (ok2, msg2), (ok3, msg3) = run(go())
    assert ok and "API running" in msg
    assert not ok2 and "401" in msg2
    assert not ok3 and ".local" in msg3 and TOKEN not in msg3


def test_states_events_limits_and_filters(tmp_path):
    async def go():
        ha = MockHA()
        async with TestServer(ha.app) as srv:
            p = RestPublisher(cfg(tmp_path, str(srv.make_url("")).rstrip("/"), HA_NAVTEX_TYPES="B,D,E",
                                  WEFAX_MIN_QUALITY=40))
            await p.start()
            p.on_status({"state": "streaming", "service": "wefax", "freqs_khz": [8682.0], "reason": "fixed",
                         "next_switch": {"at": 1796702400.0, "target": "NAVTEX 518 kHz"}, "fax_snr_db": 17.26,
                         "busy": None})
            p.on_image(IMAGE)
            p.on_image(dict(IMAGE, id="low", quality=10))                   # below WEFAX_MIN_QUALITY
            p.on_image(dict(IMAGE, id="part", partial=True))                # partials off by default
            p.on_navtex(message(text="X" * 30000))                          # huge text
            p.on_navtex(message(b2="A", serial="05"))                       # type filtered out
            p.on_navtex(message(serial="13", error_rate=0.5))               # too many errors
            p.on_navtex(message(serial="14", new=False))                    # a repeat: state, no event
            await until(lambda: len(ha.events) >= 2 and "sensor.marine_navtex_w_forecast" in ha.states
                        and ha.states["sensor.marine_navtex_w_forecast"]["state"].startswith("WE14"))
            await p.stop()
            return ha, p

    ha, p = run(go())
    st = ha.states
    assert st["sensor.marine_status"]["state"] == "listening WEFAX"
    assert st["sensor.marine_fax_snr"]["state"] == "17.3"
    assert st["sensor.marine_fax_snr"]["attributes"]["unit_of_measurement"] == "dB"
    img = st["sensor.marine_fax_last_image"]
    assert img["attributes"]["image_url"] == "http://192.168.1.20:8080/images/20261208T034012Z_8682k.png"
    assert img["state"] == "2026-12-08T03:40:12Z" and img["attributes"]["product"] == "SURFACE ANALYSIS"
    last = st["sensor.marine_navtex_last_message"]
    assert len(last["state"]) <= 255 and last["state"].startswith("WE14")
    kinds = [k for k, _ in ha.events]
    assert kinds == ["marine_fax_image", "marine_navtex_message"]
    ev = ha.events[1][1]
    assert ev["message_id"] == "WE12" and ev["subject"] == "Meteorological forecast" and len(ev["text"]) < 9000
    assert not any("low" in json.dumps(v) or "part" == v.get("attributes", {}).get("image_id")
                   for v in st.values())
    assert "sensor.marine_navtex_w_nav_warning" not in st
    s = p.status()
    assert s["state"] == "connected" and s["events_dropped"] == 0 and TOKEN not in json.dumps(s)


def test_never_blocks_bounded_queue_and_recovers(tmp_path):
    async def go():
        ha = MockHA()
        srv = TestServer(ha.app)
        await srv.start_server()
        url = str(srv.make_url("")).rstrip("/")
        port = srv.port  # close() forgets it
        await srv.close()  # Home Assistant is down
        p = RestPublisher(cfg(tmp_path, url))
        await p.start()
        t0 = time.monotonic()
        for k in range(300):
            p.on_image(dict(IMAGE, id=f"20261208T0000{k:02d}Z_8682k"[:22]))
            p.on_navtex(message(serial=f"{k % 100:02d}"))
        took = time.monotonic() - t0
        await asyncio.sleep(0.3)
        down_state = p.status()
        # HA comes back on the same port
        srv2 = TestServer(ha.make_app(), port=port)
        await srv2.start_server()
        p.set_config(p.cfg)  # same settings: no reset; the backoff wait just ends at its time
        p.backoff = 1.0
        ok = await until(lambda: len(ha.events) >= 200 and "sensor.marine_navtex_last_message" in ha.states, 8)
        # HA restarts and forgets REST states; a failed request makes the publisher resend all of them
        ha.states.clear()
        ha.fail = 1
        p.on_status({"state": "streaming", "service": "navtex", "freqs_khz": [518.0]})
        ok2 = await until(lambda: "sensor.marine_fax_last_image" in ha.states, 8)
        await p.stop()
        await srv2.close()
        return took, down_state, ok, ok2, p, ha

    took, down_state, ok, ok2, p, ha = run(go())
    assert took < 0.5  # 600 calls with HA down returned at once
    assert down_state["state"] == "error" and down_state["events_dropped"] == 400, down_state
    assert ok and ok2, (ok, ok2, len(ha.events), sorted(ha.states), p.status()["last_error"])
    assert len(ha.events) == 200  # the bounded queue kept the newest 200


def test_create_image_entity_idempotent_and_failures(tmp_path):
    async def go():
        ha = MockHA()
        async with TestServer(ha.app) as srv:
            url = str(srv.make_url("")).rstrip("/")
            p = RestPublisher(cfg(tmp_path, url))
            r1 = await p.create_image_entity()
            r2 = await p.create_image_entity()  # already there: no second flow
            flows_after = len(ha.flow_bodies)
            await p.stop()
            ha_old = MockHA(has_image_helper=False)
        async with TestServer(ha_old.app) as srv:
            p2 = RestPublisher(cfg(tmp_path / "b", str(srv.make_url("")).rstrip("/")))
            r3 = await p2.create_image_entity()
            await p2.stop()
        ha_user = MockHA(admin=False)
        async with TestServer(ha_user.app) as srv:
            p3 = RestPublisher(cfg(tmp_path / "c", str(srv.make_url("")).rstrip("/")))
            r4 = await p3.create_image_entity()
            await p3.stop()
        return ha, r1, r2, flows_after, ha_old, r3, r4, p3

    ha, r1, r2, flows_after, ha_old, r3, r4, p3 = run(go())
    assert r1[0] and "Created" in r1[1]
    body = ha.flow_bodies[-1]
    assert body["name"] == "marine fax" and body["verify_ssl"] is True
    assert "state_attr('sensor.marine_fax_last_image', 'image_url')" in body["url"]
    assert "http://192.168.1.20:8080/latest.png" in body["url"]
    assert r2[0] and "already exists" in r2[1] and flows_after == 2
    assert not r3[0] and "by hand" in r3[1] and ha_old.aborted == ["f1"]
    assert not r4[0] and "administrator" in r4[1]
    assert p3.status()["image_entity"].startswith("failed")


def test_auto_create_on_connect_and_restore_after_restart(tmp_path):
    async def go():
        ha = MockHA()
        async with TestServer(ha.app) as srv:
            url = str(srv.make_url("")).rstrip("/")
            p = RestPublisher(cfg(tmp_path, url, HA_CREATE_IMAGE_ENTITY="true"))
            await p.start()
            p.on_image(IMAGE)
            p.on_navtex(message())
            await until(lambda: ha.entries and "sensor.marine_navtex_last_message" in ha.states)
            await p.stop()
            # the app restarts while HA restarted too: the last image and message come back
            ha.states.clear()
            p2 = RestPublisher(cfg(tmp_path, url, HA_CREATE_IMAGE_ENTITY="true"))
            await p2.start()
            ok = await until(lambda: "sensor.marine_fax_last_image" in ha.states
                             and "sensor.marine_navtex_w_forecast" in ha.states)
            await p2.stop()
            return ha, ok, p2

    ha, ok, p2 = run(go())
    assert len(ha.entries) == 1 and ok
    assert len([b for b in ha.flow_bodies if "name" in b]) == 1  # not created twice
    assert p2.status()["image_entity"].startswith("created")


def test_disabled_publisher_and_token_never_logged(tmp_path):
    buf = io.StringIO()
    h = logging.StreamHandler(buf)
    h.setFormatter(OneLineRedactingFormatter())
    logging.getLogger().addHandler(h)
    old = logging.getLogger().level
    logging.getLogger().setLevel(logging.INFO)
    try:
        async def go():
            off = RestPublisher(load_config(env={"DATA_DIR": str(tmp_path)}, data_dir=str(tmp_path)))
            await off.start()
            off.on_image(IMAGE)
            st_off = off.status()
            r = await off.test()
            await off.stop()
            p = RestPublisher(cfg(tmp_path, "http://127.0.0.1:1"))
            await p.start()
            p.on_image(IMAGE)
            await asyncio.sleep(0.5)
            st = p.status()
            await p.stop()
            return st_off, r, st

        st_off, r, st = run(go())
    finally:
        logging.getLogger().removeHandler(h)
        logging.getLogger().setLevel(old)
    assert st_off == {"enabled": False, "state": "off (set HA_URL and HA_TOKEN)"} and not r[0]
    assert st["state"] == "error"
    out = buf.getvalue()
    assert "Home Assistant unavailable" in out and TOKEN not in out and TOKEN not in json.dumps(st)


def test_supervisor_publishes_to_home_assistant(tmp_path):
    """The real supervisor and radio worker (synthetic signals) feed the mock HA."""
    from marinewx import supervisor as S

    async def go():
        ha = MockHA()
        async with TestServer(ha.app) as srv:
            url = str(srv.make_url("")).rstrip("/")
            env = {"DATA_DIR": str(tmp_path), "MIN_FREE_DISK_MB": "0", "SDR_SOURCE": "synthetic:speed=max",
                   "MODE": "wefax", "LOG_LEVEL": "warning", "HA_URL": url, "HA_TOKEN": TOKEN,
                   "PUBLIC_BASE_URL": "http://192.168.1.20:8080", "HA_CREATE_IMAGE_ENTITY": "true"}
            app = S.App(env, str(tmp_path))
            await app.start()
            try:
                got_img = await until(lambda: any(k == "marine_fax_image" for k, _ in ha.events), 60)
                app.set_override("navtex", [518], 10)
                got_msg = await until(lambda: any(k == "marine_navtex_message" for k, _ in ha.events), 60)
                got_status = await until(lambda: "sensor.marine_status" in ha.states, 15)
                summary = app.ha_summary()
            finally:
                await app.stop()
        return ha, got_img, got_msg, got_status, summary

    ha, got_img, got_msg, got_status, summary = run(go())
    assert got_img and got_msg and got_status, (got_img, got_msg, got_status, summary)
    img = ha.states["sensor.marine_fax_last_image"]
    assert img["attributes"]["image_url"].startswith("http://192.168.1.20:8080/images/")
    assert "sensor.marine_navtex_last_message" in ha.states
    assert len(ha.entries) == 1  # the image entity was created once
    assert TOKEN not in json.dumps(summary)


def test_settings_buttons_through_the_web_ui(tmp_path):
    """The Test and Create buttons on /settings drive the real publisher; no page or API shows the token."""
    from urllib.parse import unquote_plus

    from aiohttp.test_utils import TestClient

    from marinewx import supervisor as S
    from marinewx.web.app import create_app

    async def go():
        ha = MockHA()
        async with TestServer(ha.app) as srv:
            url = str(srv.make_url("")).rstrip("/")
            app = S.App({"DATA_DIR": str(tmp_path), "MIN_FREE_DISK_MB": "0", "SDR_SOURCE": "synthetic",
                         "HA_URL": url, "HA_TOKEN": TOKEN, "PUBLIC_BASE_URL": "http://192.168.1.20:8080"},
                        str(tmp_path))
            app._open_storage()
            async with TestClient(TestServer(create_app(app))) as c:
                r1 = await c.post("/settings/ha-test", allow_redirects=False)
                r2 = await c.post("/settings/ha-image-entity", allow_redirects=False)
                pages = [await (await c.get(p)).text() for p in ("/settings", "/status", "/api/status")]
            await app.publisher.stop()
        return ha, unquote_plus(r1.headers["Location"]), unquote_plus(r2.headers["Location"]), pages

    ha, loc1, loc2, pages = run(go())
    assert "Connected to Home Assistant" in loc1, loc1
    assert len(ha.entries) == 1 and ha.entries[0]["title"] == "marine fax", (loc2, ha.entries)
    for page in pages:
        assert TOKEN not in page
