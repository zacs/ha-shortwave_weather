"""Supervisor, web UI/API, post-processing, retention and worker supervision."""

import asyncio
import base64
import json
import os
import time

import numpy as np
import pytest
from aiohttp.test_utils import TestClient, TestServer

from marinewx import supervisor as S
from marinewx.clock import FakeClock
from marinewx.navtex.assembler import NavtexCopy
from marinewx.radio import ImageSink
from marinewx.storage import images
from marinewx.storage.files import DiskGuard
from marinewx.web import render
from marinewx.web.app import create_app
from marinewx.wefax import schedule as wefax_schedule
from marinewx.workers import SupervisedProcess
from tests import helpers_workers as HW

TOKEN = "eyJhbGciOiJIUzI1NiJ9.supersecret-test-token-1234567890"
DAY = 86400.0


class Rec:
    def __init__(self):
        self.events = []

    def __call__(self, ev, important=False):
        self.events.append(ev)


def make_app(tmp_path, **env):
    e = {"DATA_DIR": str(tmp_path), "MIN_FREE_DISK_MB": "0", "SDR_SOURCE": "synthetic"}
    e.update({k: str(v) for k, v in env.items()})
    app = S.App(e, str(tmp_path))
    app._open_storage()
    return app


def add_image(app, started, partial=False, quality=90.0, freq=8682e3, h=60):
    rec = Rec()
    sink = ImageSink(app.data_dir, rec, DiskGuard(app.data_dir, 0), app.cfg)
    px = ((np.arange(h * 400) * 7) % 256).reshape(h, 400).astype(np.uint8)
    sink.on_image({"started_at": started, "ended_at": started + 60, "freq_hz": freq, "channel": "wefax-8682",
                   "partial": partial, "quality": quality, "end_reason": "stop" if not partial else "signal_lost",
                   "lpm": 120, "ioc": 576, "snr_db": 20.0}, px)
    meta = rec.events[-1]["meta"]
    images.index_meta(app.db, meta)
    return meta


def add_navtex(app, b1="W", b2="E", serial="12", text="GALE WARNING\nSW WIND 35 KT", at=None, errors=0):
    at = time.time() - 600 if at is None else at
    c = NavtexCopy(kind="message", started_at=at, ended_at=at + 60, codes=[], b1=b1, b2=b2, serial=serial,
                   text=text, errors=errors, length=len(text), error_rate=errors / len(text), complete=True,
                   end_reason="nnnn", freq_hz=518e3, snr_db=15.0)
    return app.navtex.add(c.to_record())


def http(app, coro_fn):
    async def run():
        async with TestClient(TestServer(create_app(app))) as client:
            return await coro_fn(client)
    return asyncio.run(run())


# ------------------------------------------------------------------ pages and API
def test_pages_api_and_images(tmp_path):
    app = make_app(tmp_path, HA_TOKEN=TOKEN, NAVTEX_STATIONS="W")
    now = time.time()
    m1 = add_image(app, now - 7200)
    m2 = add_image(app, now - 3600, partial=True)
    add_navtex(app)
    add_navtex(app, b2="A", serial="05", text="NAVAREA XII 1234/26\nBUOY OFF STATION")
    app.waterfall["wefax-8682"] = __import__("collections").deque([(now, [-90.0 + i % 7 for i in range(96)])] * 5)

    async def go(c):
        out = {}
        for path in ("/", "/navtex", "/navtex?fragments=1&station=W&type=E", "/status", "/settings",
                     f"/image/{m1['id']}", "/navtex/1", "/api/status", "/api/images", "/api/navtex",
                     "/api/navtex/1", "/healthz", "/status/waterfall/wefax-8682.png", "/?page=2"):
            r = await c.get(path)
            out[path] = (r.status, await r.read(), r.headers)
        for path in ("/image/nope", "/image/20260101T000000Z_1k", "/navtex/999", "/navtex/x",
                     "/images/../../etc/passwd.png", "/live/wefax-8682.png", "/status/waterfall/x.png"):
            r = await c.get(path)
            out[path] = (r.status, b"", r.headers)
        r = await c.get(f"/images/{m1['id']}.png")
        out["png"] = (r.status, await r.read(), r.headers)
        r = await c.get(f"/thumbs/{m1['id']}.jpg")  # no thumbnail yet: falls back to the PNG
        out["thumb"] = (r.status, await r.read(), r.headers)
        r = await c.get("/latest.png")
        out["latest"] = (r.status, await r.read(), r.headers)
        r = await c.get("/latest.png", headers={"If-None-Match": r.headers["ETag"]})
        out["latest304"] = (r.status, b"", r.headers)
        r = await c.get("/latest.png", headers={"If-Modified-Since": out["latest"][2]["Last-Modified"]})
        out["latest_ims"] = (r.status, b"", r.headers)
        return out

    out = http(app, go)
    for path in ("/", "/navtex", "/status", "/settings", f"/image/{m1['id']}", "/navtex/1", "/api/status",
                 "/healthz", "/status/waterfall/wefax-8682.png"):
        assert out[path][0] == 200, path
    for path in ("/image/nope", "/image/20260101T000000Z_1k", "/navtex/999", "/navtex/x", "/live/wefax-8682.png",
                 "/status/waterfall/x.png"):
        assert out[path][0] == 404, path
    assert out["/images/../../etc/passwd.png"][0] == 404
    # one schedule timeline: now, predicted switches, NMC products and W's slots
    page = out["/status"][1].decode()
    assert '<table class="list timeline">' in page and "<b>On now</b>" in page and "<b>6 h</b>" in page
    assert '<span class="svc svc-wefax">WEFAX</span>' in page and '<span class="svc svc-navtex">NAVTEX</span>' in page
    sched = json.loads(out["/api/status"][1])["schedule"]
    tl = sched["timeline"]
    assert sched["timeline_hours"] == 6 and sched["timeline_back_hours"] == 3
    assert [r["kind"] for r in tl].count("now") == 1 and tl[0]["at_iso"].endswith("Z")
    assert {r["kind"] for r in tl} >= {"now", "switch", "broadcast"}
    assert {r["service"] for r in tl if r["kind"] == "broadcast"} == {"wefax", "navtex"}
    # HTML security headers; no secret anywhere
    h = out["/"][2]
    assert "default-src 'self'" in h["Content-Security-Policy"] and h["X-Content-Type-Options"] == "nosniff"
    for path, (st, body, _) in out.items():
        assert TOKEN.encode() not in body, path
    assert b"set in compose" in out["/settings"][1]
    # images: immutable PNG, thumbnail falls back, latest.png validators
    assert out["png"][0] == 200 and out["png"][1][:8] == b"\x89PNG\r\n\x1a\n"
    assert "immutable" in out["png"][2]["Cache-Control"]
    assert out["thumb"][0] == 200 and out["thumb"][2]["Content-Type"] == "image/png"
    assert out["latest"][0] == 200 and m1["id"] in out["latest"][2]["ETag"]  # m2 is partial: not "latest"
    assert out["latest304"][0] == 304 and out["latest_ims"][0] == 304
    api = json.loads(out["/api/images"][1])
    assert api["total"] == 2 and api["images"][0]["id"] == m2["id"] and api["images"][0]["url"].endswith(".png")
    nav = json.loads(out["/api/navtex"][1])
    assert {(m["b2"], m["serial"]) for m in nav["messages"]} == {("E", "12"), ("A", "05")}
    assert nav["stations_heard"][0]["letter"] == "W"
    assert b"GALE WARNING" in out["/navtex/1"][1] and b"Astoria" in out["/navtex"][1]
    st = json.loads(out["/api/status"][1])
    assert st["health"]["ok"] and st["schedule"]["navtex_slots"]["W"]["verified"]
    assert out["/status/waterfall/wefax-8682.png"][1][:4] == b"\x89PNG"


def test_latest_placeholder_and_stale_health(tmp_path):
    app = make_app(tmp_path)

    async def go(c):
        r1 = await c.get("/latest.png")
        b1 = await r1.read()
        app.heartbeat = app.clock.monotonic() - 120
        r2 = await c.get("/healthz")
        return r1, b1, r2, await r2.json()

    r1, b1, r2, j = http(app, go)
    assert r1.status == 200 and b1[:4] == b"\x89PNG" and r1.headers["ETag"] == '"placeholder"'
    assert r2.status == 503 and j["status"] == "stale"


def test_basic_auth_and_public_images(tmp_path):
    app = make_app(tmp_path, WEB_USERNAME="admin", WEB_PASSWORD="hunter22")
    m = add_image(app, time.time() - 100)
    good = {"Authorization": "Basic " + base64.b64encode(b"admin:hunter22").decode()}
    bad = {"Authorization": "Basic " + base64.b64encode(b"admin:wrong").decode()}

    async def go(c):
        res = {}
        for name, path, hdr in (("page", "/", {}), ("page_bad", "/", bad), ("page_ok", "/", good),
                                ("api", "/api/status", {}), ("health", "/healthz", {}),
                                ("latest", "/latest.png", {}), ("image", f"/images/{m['id']}.png", {}),
                                ("garbage", "/", {"Authorization": "Basic %%%"})):
            r = await c.get(path, headers=hdr)
            res[name] = r.status
        return res

    res = http(app, go)
    assert res == {"page": 401, "page_bad": 401, "page_ok": 200, "api": 401, "health": 200, "latest": 200,
                   "image": 200, "garbage": 401}
    app2 = make_app(tmp_path / "b", WEB_USERNAME="admin", WEB_PASSWORD="hunter22", WEB_PUBLIC_IMAGES="false")
    assert http(app2, lambda c: c.get("/latest.png")).status == 401


def test_settings_save_env_readonly_secret_and_csrf(tmp_path):
    app = make_app(tmp_path, MODE="both")

    async def go(c):
        res = {}
        r = await c.post("/settings", data={"NAVTEX_MARGIN_MIN": "5", "MODE": "wefax", "HA_TOKEN": TOKEN,
                                            "LNA": "true", "present_LNA": "1", "present_AGC": "1"},
                         allow_redirects=False)
        res["save"] = (r.status, r.headers.get("Location"))
        res["page"] = await (await c.get("/settings")).text()
        r = await c.post("/settings", data={"NAVTEX_MARGIN_MIN": "500"})
        res["invalid"] = (r.status, await r.text())
        r = await c.post("/settings", data={"NAVTEX_MARGIN_MIN": "3"}, headers={"Origin": "http://evil.example"})
        res["csrf"] = r.status
        r = await c.post("/settings", data={"clear_HA_TOKEN": "1"}, allow_redirects=False)
        res["clear"] = r.status
        return res

    res = http(app, go)
    assert res["save"][0] == 303 and res["save"][1].startswith("/settings?msg=")
    assert app.cfg.NAVTEX_MARGIN_MIN == 5 and app.cfg.MODE == "both" and app.cfg.LNA is True
    assert app.cfg.AGC is False  # an unticked checkbox means off
    assert app.cfg.WEB_PUBLIC_IMAGES is True  # not in the form: unchanged
    assert "set ✓" in res["page"] and TOKEN not in res["page"]
    assert res["invalid"][0] == 200 and "not saved" in res["invalid"][1] and app.cfg.NAVTEX_MARGIN_MIN == 5
    assert res["csrf"] == 403 and app.cfg.NAVTEX_MARGIN_MIN == 5
    assert res["clear"] == 303 and app.cfg.HA_TOKEN == "" and app.cfg.LNA is True
    with open(tmp_path / "settings.json") as f:
        saved = json.load(f)
    assert "MODE" not in saved and "HA_TOKEN" not in saved


def test_override_controls(tmp_path):
    app = make_app(tmp_path)

    async def go(c):
        r1 = await c.post("/status/override", data={"service": "navtex", "freqs_khz": "490", "minutes": "15",
                                                     "force": "1"}, allow_redirects=False)
        ov = dict(app.scheduler.override)
        r2 = await c.post("/status/override", data={"service": "wefax", "freqs_khz": "50"}, allow_redirects=False)
        r3 = await c.post("/status/override/clear", allow_redirects=False)
        return r1.status, ov, r2.headers["Location"], r3.status

    s1, ov, loc2, s3 = http(app, go)
    assert s1 == 303 and ov["target"].freqs_hz == (490e3,) and ov["force"]
    assert "Override%20not%20set" in loc2
    assert s3 == 303 and app.scheduler.override is None


# ------------------------------------------------------------------ storage around the app
def test_unindexed_images_are_found_and_db_rebuilt(tmp_path):
    app = make_app(tmp_path)
    m = add_image(app, time.time() - 50)
    add_navtex(app)
    app.db.execute("DELETE FROM images")
    app.db.close()
    app2 = make_app(tmp_path)
    assert [x["id"] for x in app2._unindexed] == [m["id"]]
    app2.db.close()
    with open(tmp_path / "db" / "marine.sqlite", "wb") as f:
        f.write(b"this is not a database" * 100)
    for suffix in ("-wal", "-shm"):
        try:
            os.unlink(str(tmp_path / "db" / "marine.sqlite") + suffix)
        except FileNotFoundError:
            pass
    app3 = make_app(tmp_path)
    assert app3.db.recoveries == 1 and app3.db.count_images() == 1
    assert len(app3.db.list_messages()) == 1


def test_retention_by_age_and_size(tmp_path):
    app = make_app(tmp_path)
    now = time.time()
    old = add_image(app, now - 40 * DAY)
    mids = [add_image(app, now - k * 3600, h=200) for k in (5, 4, 3, 2, 1)]
    add_navtex(app, at=now - 40 * DAY, serial="01")
    add_navtex(app, at=now - 3600, serial="02")
    one = os.path.getsize(tmp_path / mids[0]["png"]) + os.path.getsize(tmp_path / mids[0]["sidecar"])
    res = images.retention(app.db, app.navtex, app.data_dir, 30, (2.5 * one) / 1024 ** 3, now)
    assert res["deleted_age"] == 1 and not os.path.exists(tmp_path / old["png"])
    left = [r["id"] for r in app.db.list_images(10)]
    assert left == [mids[4]["id"], mids[3]["id"]] and res["deleted_size"] == 3
    assert [m["serial"] for m in app.db.list_messages()] == ["02"]
    # never deletes the newest image, even when it alone is over the limit
    res = images.retention(app.db, app.navtex, app.data_dir, 30, 1e-9, now)
    assert [r["id"] for r in app.db.list_images(10)] == [mids[4]["id"]]


def test_schedule_refresh_uses_cache_and_survives_failure(tmp_path):
    from marinewx.wefax import update
    src = os.path.join(os.path.dirname(__file__), "..", "tools", "station_sources")

    def fetch(url):
        name = url.rsplit("/", 1)[1]
        if name == "hfak.txt":
            raise OSError("network down")
        with open(os.path.join(src, name), encoding="utf-8", errors="replace") as f:
            return f.read().replace("SURFACE ANALYSIS", "SURFACE ANALYSIS (REFRESHED)")

    res = update.refresh(str(tmp_path), fetch=fetch, now=1.8e9)
    assert "NMC" in res["updated"] and "hfak.txt" in res["errors"]
    wefax_schedule.set_cache_dir(str(tmp_path))
    try:
        st = wefax_schedule.find_station(wefax_schedule.load_table(), "NMC")
        assert any("REFRESHED" in e["product"] for e in st["schedule"])
        assert wefax_schedule.find_station(wefax_schedule.load_table(), "NOJ")  # kept from the bundle
    finally:
        wefax_schedule.set_cache_dir(None)
    res = update.refresh(str(tmp_path / "x"), fetch=lambda u: "<html>nothing here</html>")
    assert not res["updated"] and not os.path.exists(tmp_path / "x" / "cache")


# ------------------------------------------------------------------ post-processing
@pytest.mark.parametrize("mode", ["ok", "hang", "crash"])
def test_postprocess_runs_isolated_with_timeout(tmp_path, monkeypatch, mode):
    app = make_app(tmp_path)
    m = add_image(app, time.time() - 30)
    app.db.delete_image(m["id"])
    if mode != "ok":
        monkeypatch.setenv("MARINEWX_TEST_POSTPROCESS", mode)
    monkeypatch.setattr(S, "PP_TIMEOUT_S", 3.0)
    t0 = time.monotonic()
    asyncio.run(app.postprocess(m))
    assert time.monotonic() - t0 < 20
    row = app.db.get_image(m["id"])
    assert row is not None  # indexed whatever happened
    if mode == "ok":
        assert app.counters["pp_ok"] == 1 and row["thumb"] and os.path.exists(tmp_path / row["thumb"])
        assert row["postprocessed"] and "slant_confidence" in row
    elif mode == "hang":
        assert app.counters["pp_timeouts"] == 1 and not row["thumb"]
    else:
        assert app.counters["pp_failed"] == 1 and not row["thumb"]


# ------------------------------------------------------------------ worker supervision
def _wait(pred, timeout=10.0):
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout:
        if pred():
            return True
        time.sleep(0.05)
    return False


def test_supervised_process_backoff_and_crash_loop_disable():
    clock = FakeClock()
    events = []
    sp = SupervisedProcess("t", HW.crash_worker, lambda c, e: (c, e), events.append, clock=clock)
    sp.start()
    delays = []
    for k in range(5):
        assert _wait(lambda: not sp.proc.is_alive())
        sp.check()
        if k < 4:
            assert sp.state == "backoff"
            delays.append(sp.next_start - clock.monotonic())
            clock.advance(delays[-1])
            sp.check()
            assert sp.state == "running"
    assert delays == [1, 2, 4, 8]
    assert sp.state == "disabled" and "exit code 3" in sp.last_crash
    clock.advance(1799)
    sp.check()
    assert sp.state == "disabled"
    clock.advance(2)
    sp.check()
    assert sp.state == "running" and not sp.crashes
    sp.stop(1)
    assert sp.state == "stopped" and sp.proc is None


def test_supervised_process_hang_is_killed():
    clock = FakeClock()
    events = []
    sp = SupervisedProcess("t", HW.hang_worker, lambda c, e: (c, e), events.append, clock=clock, hang_s=60)
    sp.start()
    assert _wait(lambda: events)
    pid = sp.proc.pid
    clock.advance(61)
    sp.check()
    assert sp.state == "backoff" and "no heartbeat" in sp.last_crash
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)  # killed and reaped


def test_supervised_process_commands_events_and_clean_stop():
    events = []
    sp = SupervisedProcess("t", HW.good_worker, lambda c, e: (c, e), events.append)
    sp.start()
    assert sp.send({"type": "ping", "x": 1})
    assert _wait(lambda: any(e["type"] == "echo" for e in events))
    sp.stop(5)
    assert any(e["type"] == "bye" for e in events)  # delivered although the worker exited
    assert sp.state == "stopped" and not sp.send({"type": "ping"})


def test_status_timeline_past_results_link_to_the_data(tmp_path):
    """The supervisor records what the radio is on; the Status timeline then
    shows how each past broadcast went, linked to the fax and the messages."""
    import datetime as dt

    def T(hh, mm, ss=0):
        return dt.datetime(2026, 12, 9, hh, mm, ss, tzinfo=dt.timezone.utc).timestamp()

    clock = FakeClock(dt.datetime(2026, 12, 9, 14, 30, tzinfo=dt.timezone.utc))
    app = S.App({"DATA_DIR": str(tmp_path), "MIN_FREE_DISK_MB": "0", "SDR_SOURCE": "synthetic",
                 "NAVTEX_STATIONS": "W"}, str(tmp_path), clock=clock)
    app._open_storage()
    while clock.time() < T(15, 50):  # the radio streams whatever it is told to
        app.tick()
        cur = app.current
        app._on_event({"type": "status", "state": "streaming", "detail": "",
                       "target": [cur.service, list(cur.freqs_hz)]})
        clock.advance(10)
    log = app.listening.rows(0, clock.time(), clock.time())
    assert [(r["service"], r["freqs"], r["receiving"]) for r in log] == [
        ("wefax", "8682", True), ("navtex", "518", True)]
    assert log[1]["start"] == T(15, 38) and log[1]["rule"] == "navtex_slot"
    img = add_image(app, T(14, 35, 20))
    add_navtex(app, at=T(15, 41))

    async def go(c):
        r = await c.get("/status?back=3&hours=3")
        return await r.text(), json.loads(await (await c.get("/api/status")).text())

    page, api = http(app, go)
    assert f'<a href="/image/{img["id"]}">image</a>' in page and "✓ received · quality 90" in page
    assert '<a href="/navtex/1">WE12</a>' in page and "✓ 1 message, 1 new" in page
    assert "✗ nothing received" in page  # 14:45: on 8682, receiving, nothing decoded
    assert "– not listening: radio on NAVTEX 518 kHz" in page  # 15:44
    assert page.count("<b>3 h</b>") == 2 and 'href="?back=1&amp;hours=3#schedule"' in page and 'id="now"' in page
    tl = api["schedule"]["timeline"]
    past = [r for r in tl if r.get("past")]
    assert past and all(r["at"] <= api["time"] for r in past)
    assert any(r["kind"] == "switch" and r["service"] == "navtex" for r in past)
    app.listening.close(clock.time())
    app.db.close()


# ------------------------------------------------------------------ render helpers
def test_render_helpers():
    png = render.waterfall_png([[float(i % 10) for i in range(96)] for _ in range(20)])
    assert png[:4] == b"\x89PNG"
    from PIL import Image
    import io
    with Image.open(io.BytesIO(png)) as im:
        assert im.size == (384, 20)
    b = render.band_polyline({"center_hz": 8672e3, "rate": 192e3, "db": [-90.0] * 256}, channels=[8682e3])
    assert b["usable"][0] < b["center_x"] < b["usable"][1] and b["channels"][0]["x"] > b["center_x"]
    assert render.band_polyline(None) is None


@pytest.mark.parametrize("k", [141, 211, 25])
def test_band_plot_puts_a_carrier_at_its_frequency(k):
    """A carrier peaks on the plot where the axis says its frequency is. The
    carriers sit on the centres of plot bins (750 Hz wide at 192 kS/s, each
    the mean of 4 FFT bins), so the peak must land within a tenth of a bin."""
    from types import SimpleNamespace
    from marinewx.radio import BandSpectrum
    fs, center = 192e3, 508e3
    offset_hz = (4 * k + 1.5 - 512) * fs / 1024  # k=141: 10.03 kHz, 211: 62.53, 25: -76.97
    n = np.arange(16 * 1024)
    x = (np.exp(2j * np.pi * offset_hz * n / fs) + 1e-3 * np.random.default_rng(1).standard_normal(len(n))
         ).astype(np.complex64)
    bs = BandSpectrum()
    bs.maybe_update(x, SimpleNamespace(center_hz=center, sample_rate=fs), now=10.0)
    b = render.band_polyline(bs.result, channels=[center + offset_hz])
    pts = [tuple(map(float, p.split(","))) for p in b["points"].split()]
    peak_x = min(pts, key=lambda p: p[1])[0]  # smallest y = highest level
    px_per_hz = (b["w"] - 1) / fs
    assert abs(peak_x - b["channels"][0]["x"]) <= 0.1 * 750 * px_per_hz


# ------------------------------------------------------------------ the whole thing
def test_supervisor_end_to_end_synthetic(tmp_path):
    """Real radio worker process, synthetic signals at full speed: an image and
    a NAVTEX message arrive, are stored and indexed; shutdown leaves nothing."""
    env = {"DATA_DIR": str(tmp_path), "MIN_FREE_DISK_MB": "0", "SDR_SOURCE": "synthetic:speed=max",
           "MODE": "wefax", "LOG_LEVEL": "warning"}
    app = S.App(env, str(tmp_path))

    async def run():
        await app.start()
        try:
            for _ in range(600):
                if app.counters["images_saved"] >= 1:
                    break
                await asyncio.sleep(0.1)
            assert app.counters["images_saved"] >= 1, dict(app.counters)
            assert app.current.service == "wefax" and app.radio_status.get("state") == "streaming"
            app.set_override("navtex", [518], 10)
            for _ in range(600):
                if app.counters["navtex_messages"] >= 1:
                    break
                await asyncio.sleep(0.1)
            assert app.counters["navtex_messages"] >= 1, dict(app.counters)
            assert app.summary()["schedule"]["rule"] in ("override", "busy")
        finally:
            await app.stop()

    asyncio.run(run())
    pid_gone = app.radio.proc is None
    assert pid_gone and app.radio.state == "stopped"
    app2 = make_app(tmp_path)
    row = app2.db.list_images(1)[0]
    assert row["product"] == "Synthetic test chart" and os.path.exists(tmp_path / row["thumb"])
    assert app2._unindexed == []  # everything saved was indexed, including a partial at shutdown
    msgs = app2.db.list_messages()
    assert msgs and msgs[0]["b1"] == "W"


def test_shutdown_mid_image_saves_and_indexes_partial(tmp_path):
    env = {"DATA_DIR": str(tmp_path), "MIN_FREE_DISK_MB": "0", "SDR_SOURCE": "synthetic:speed=max",
           "MODE": "wefax", "LOG_LEVEL": "warning"}
    app = S.App(env, str(tmp_path))

    async def run():
        await app.start()
        try:
            for _ in range(600):
                if any(m.get("state") == "receiving" and (m.get("lines") or 0) >= 40 for m in app.live.values()):
                    break
                await asyncio.sleep(0.05)
            else:
                raise AssertionError("never saw a fax being received")
        finally:
            await app.stop()

    asyncio.run(run())
    app2 = make_app(tmp_path)
    rows = app2.db.query("SELECT id, partial, end_reason FROM images WHERE end_reason = 'shutdown'")
    assert len(rows) == 1 and rows[0]["partial"] == 1
    assert app2._unindexed == []


def test_every_settings_select_shows_its_current_value(tmp_path):
    import re
    app = make_app(tmp_path, LPM="60")

    async def go(c):
        return await (await c.get("/settings")).text()

    page = http(app, go)
    selects = re.findall(r'<select id="f-(\w+)" name="\w+">(.*?)</select>', page, re.S)
    assert len(selects) >= 5
    for name, body in selects:
        chosen = re.findall(r'<option value="([^"]+)" selected>', body)
        assert len(chosen) == 1, name
    assert dict((n, re.findall(r'value="([^"]+)" selected', b)[0]) for n, b in selects)["LOG_LEVEL"] == "info"



def test_app_learns_its_address_from_the_browser(tmp_path):
    """Home Assistant fetches fax images by URL, so it needs this app's LAN
    address with the host port ("8090:8080" in compose). The container can't
    see it; the first browser visit by a network address supplies it."""
    app = make_app(tmp_path)
    meta = add_image(app, time.time() - 600)
    app.publisher.on_image(meta)
    fax = lambda: app.publisher.states["fax_last_image"]["attributes"]  # noqa: E731
    assert fax()["image_url"] is None and "Open this app's web UI" in fax()["note"]

    def get(path, host):
        async def go(c):
            return await (await c.get(path, headers={"Host": host})).text()
        return go

    # a loopback visit (on the server itself) is not an address HA can use
    page = http(app, get("/settings", "127.0.0.1:8090"))
    assert app.learned_origin == "" and app.base_url() == ""
    assert "not learned yet: you opened this page at <code>http://127.0.0.1:8090</code>" in page
    http(app, get("/", "localhost:8090"))
    assert app.learned_origin == ""
    # the first visit by a network address is kept and used for HA links
    http(app, get("/", "192.168.1.20:8090"))
    assert app.base_url() == "http://192.168.1.20:8090"
    assert fax()["image_url"] == f"http://192.168.1.20:8090/images/{meta['id']}.png" and "note" not in fax()
    http(app, get("/status", "10.9.9.9:1234"))  # another address later doesn't move it
    assert app.base_url() == "http://192.168.1.20:8090"
    page = http(app, get("/settings", "10.9.9.9:1234"))
    assert "Empty: <code>http://192.168.1.20:8090</code> is used" in page
    assert "or &#39;http://192.168.1.20:8090/latest.png&#39;" in page and ":8080" not in page
    # kept across restarts
    assert make_app(tmp_path).base_url() == "http://192.168.1.20:8090"
    # PUBLIC_BASE_URL, when set, wins
    app2 = make_app(tmp_path, PUBLIC_BASE_URL="http://10.0.0.5:9000/")
    assert app2.base_url() == "http://10.0.0.5:9000"
    page = http(app2, get("/settings", "192.168.1.20:8090"))
    assert "or &#39;http://10.0.0.5:9000/latest.png&#39;" in page and "Empty: <code>" not in page


def test_waterfalls_are_compact_and_idle_channels_are_dropped(tmp_path):
    """Every new frequency (overrides, schedule changes) must not keep its
    waterfall forever: months of use would grow memory without bound."""
    app = make_app(tmp_path)
    t0 = app.clock.time()
    row = [-90.0 + i % 7 for i in range(128)]
    for k in range(40):  # 40 different frequencies over time
        app._on_event({"type": "waterfall", "channel": f"wefax-{4000 + k}", "t": 0.0, "row": row})
    app._on_event({"type": "waterfall", "channel": "navtex-518", "t": 0.0, "row": row})
    rows = app.waterfall["navtex-518"]
    assert rows[-1][1].dtype == np.float32 and rows[-1][1].nbytes == 512
    app.clock = FakeClock(start=t0 + 1800)
    app._on_event({"type": "waterfall", "channel": "navtex-518", "t": 0.0, "row": row})
    app._prune_live()
    assert len(app.waterfall) == 41  # nothing idle for an hour yet
    app.clock = FakeClock(start=t0 + 3700)
    app._prune_live()
    assert list(app.waterfall) == ["navtex-518"]  # still heard 30 min ago
