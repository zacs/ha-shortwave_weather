"""aiohttp web UI and JSON API (server-rendered, a little vanilla JS for live values).

Routes: / /image/{id} /navtex /navtex/{id} /status /settings /latest.png
/images/{id}.png /thumbs/{id}.jpg /live/{channel}.png /status/waterfall/{channel}.png
/api/status /api/images /api/navtex /api/navtex/{id} /healthz
"""

from __future__ import annotations

import base64
import binascii
import datetime as _dt
import email.utils
import hmac
import json
import logging
import math
import os
import re
from urllib.parse import quote, urlsplit

import jinja2
from aiohttp import web

from .. import __version__
from ..config import SECTIONS, SETTINGS, format_value
from ..navtex import stations as navtex_stations
from ..navtex.subjects import SUBJECTS
from ..storage.images import safe_path
from ..storage.png import placeholder_png
from . import render

log = logging.getLogger("web")

HERE = os.path.dirname(os.path.abspath(__file__))
ID_RE = re.compile(r"^\d{8}T\d{6}Z_[0-9p]+k$")
CHANNEL_RE = re.compile(r"^(wefax|navtex)-[0-9p]+$")
LETTER_RE = re.compile(r"^[A-Z]$")
_key = (lambda name: web.AppKey(name, object)) if hasattr(web, "AppKey") else (lambda name: name)
APP_KEY = _key("marinewx")
JINJA_KEY = _key("jinja")
PLACEHOLDER_KEY = _key("placeholder")
IMMUTABLE = "public, max-age=31536000, immutable"
CSP = ("default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; "
       "frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
PAGE = 24


# ------------------------------------------------------------------ helpers
def _app(request: web.Request):
    return request.app[APP_KEY]


def _tz(cfg):
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(cfg.TZ) if cfg.TZ and cfg.TZ.upper() != "UTC" else _dt.timezone.utc
    except Exception:
        return _dt.timezone.utc


def _missing(x) -> bool:
    return x is None or isinstance(x, jinja2.Undefined) or x == ""


def make_env(app) -> jinja2.Environment:
    env = jinja2.Environment(loader=jinja2.FileSystemLoader(os.path.join(HERE, "templates")),
                             autoescape=jinja2.select_autoescape(["html"]), trim_blocks=True, lstrip_blocks=True)

    def dt(ts, fmt="%Y-%m-%d %H:%M", zone=True):
        if _missing(ts):
            return "—"
        d = _dt.datetime.fromtimestamp(float(ts), _tz(app.cfg))
        return d.strftime(fmt) + (" " + (d.tzname() or "UTC") if zone else "")

    def ago(ts):
        if _missing(ts):
            return "—"
        s = app.clock.time() - float(ts)
        if s < 0:
            s = -s
            return "in " + _span(s)
        return _span(s) + " ago"

    def khz(hz):
        if _missing(hz):
            return "—"
        return f"{float(hz) / 1000:.1f}".rstrip("0").rstrip(".") + " kHz"

    def num(x, digits=1):
        if _missing(x):
            return "—"
        try:
            return f"{float(x):.{digits}f}"
        except (TypeError, ValueError):
            return str(x)

    def mb(x):
        return "—" if _missing(x) else f"{float(x):,.0f} MB"

    def hhmm(m):
        m = int(m) % 1440
        return f"{m // 60:02d}{m % 60:02d}"

    env.filters.update(dt=dt, ago=ago, khz=khz, num=num, mb=mb, span=_span, hhmm=hhmm)
    env.globals.update(version=__version__, subjects=SUBJECTS, station_name=_station_name)
    return env


def _span(s: float) -> str:
    if _missing(s):
        return "—"
    s = abs(float(s))
    if s < 90:
        return f"{s:.0f} s"
    if s < 5400:
        return f"{s / 60:.0f} min"
    if s < 2 * 86400:
        return f"{s / 3600:.1f} h"
    return f"{s / 86400:.0f} days"


def _station_name(letter: str) -> str:
    try:
        info = navtex_stations.station_info(letter)
    except Exception:
        info = None
    return (info or {}).get("name") or ""


def alerts(app) -> list[dict]:
    out = []
    s = app.summary_cache()
    disk = s["storage"]["disk"]
    if disk.get("low"):
        out.append({"level": "error", "text": f"Free disk space is below {app.cfg.MIN_FREE_DISK_MB} MB: new images "
                                              "and messages are not being saved."})
    st = s["radio"]["state"]
    if st == "no_device":
        out.append({"level": "warn", "text": "No radio: " + (s["radio"]["detail"] or "Airspy HF+ not found") +
                    ". Plug it in; capture starts within seconds."})
    elif st == "backoff":
        out.append({"level": "warn", "text": "Capture problem: " + (s["radio"]["detail"] or "")})
    if s["worker"]["state"] == "disabled":
        out.append({"level": "error", "text": "The radio worker kept crashing and is paused. It retries "
                                              "automatically; you can also re-enable it on the Status page."})
    if s["config_errors"]:
        out.append({"level": "warn", "text": "Some settings are invalid and use their defaults: "
                                             + ", ".join(sorted(s["config_errors"])) + "."})
    for ch in s["radio"]["channels"]:
        if ch.get("disabled"):
            out.append({"level": "warn", "text": f"Decoder {ch['id']} is paused after repeated errors."})
    return out


def html(request: web.Request, name: str, status: int = 200, **ctx) -> web.Response:
    app = _app(request)
    if status == 200 and hasattr(app, "learn_origin"):
        app.learn_origin(_origin(request))  # Home Assistant's image links need it
    ctx.setdefault("alerts", alerts(app))
    ctx.setdefault("msg", request.query.get("msg"))
    ctx.setdefault("msg_ok", request.query.get("ok") == "1")
    ctx["path"] = request.path
    ctx["cfg"] = app.cfg
    text = request.app[JINJA_KEY].get_template(name).render(**ctx)
    return web.Response(text=text, content_type="text/html", charset="utf-8", status=status)


def redirect(location: str, msg: str | None = None, ok: bool = True) -> web.HTTPSeeOther:
    if msg:
        sep = "&" if "?" in location else "?"
        frag = ""
        if "#" in location:
            location, frag = location.split("#", 1)
            frag = "#" + frag
        location = f"{location}{sep}msg={quote(msg[:500])}&ok={1 if ok else 0}{frag}"
    return web.HTTPSeeOther(location)


def _int(v, default: int, lo: int, hi: int) -> int:
    try:
        return max(lo, min(hi, int(v)))
    except (TypeError, ValueError):
        return default


def _image_urls(app, row: dict) -> dict:
    r = dict(row)
    r["url"] = f"/images/{row['id']}.png"
    r["thumb_url"] = f"/thumbs/{row['id']}.jpg"
    r["page_url"] = f"/image/{row['id']}"
    base = app.base_url()
    if base:
        r["absolute_url"] = base + r["url"]
    return r


# ------------------------------------------------------------------ middlewares
@web.middleware
async def errors_mw(request: web.Request, handler):
    try:
        return await handler(request)
    except web.HTTPException:
        raise
    except Exception:
        log.exception("error handling %s %s", request.method, request.path)
        return web.Response(status=500, text="Internal error (it has been logged).")


def _public(app, path: str) -> bool:
    if path == "/healthz":
        return True
    if app.cfg.WEB_PUBLIC_IMAGES and (path == "/latest.png" or path.startswith("/images/")
                                      or path.startswith("/thumbs/")):
        return True
    return False


@web.middleware
async def auth_mw(request: web.Request, handler):
    app = _app(request)
    user, pw = app.cfg.WEB_USERNAME, app.cfg.WEB_PASSWORD
    if user and pw and not _public(app, request.path):
        ok = False
        hdr = request.headers.get("Authorization", "")
        if hdr.startswith("Basic "):
            try:
                u, _, p = base64.b64decode(hdr[6:], validate=True).decode("utf-8").partition(":")
                ok = hmac.compare_digest(u.encode(), user.encode()) & hmac.compare_digest(p.encode(), pw.encode())
            except (binascii.Error, UnicodeDecodeError, ValueError):
                ok = False
        if not ok:
            return web.Response(status=401, text="Authentication required.",
                                headers={"WWW-Authenticate": 'Basic realm="Shortwave Weather", charset="UTF-8"'})
    return await handler(request)


@web.middleware
async def same_origin_mw(request: web.Request, handler):
    """Refuse cross-site form posts (CSRF): browsers send Origin on POST."""
    if request.method not in ("GET", "HEAD", "OPTIONS"):
        origin = request.headers.get("Origin") or request.headers.get("Referer")
        if origin is not None:
            host = urlsplit(origin).netloc if origin != "null" else "null"
            if host != request.host:
                log.warning("refused cross-origin %s %s from %s", request.method, request.path, origin[:100])
                return web.Response(status=403, text="Cross-origin request refused.")
    return await handler(request)


async def _security_headers(request: web.Request, response: web.StreamResponse) -> None:
    h = response.headers
    h.setdefault("X-Content-Type-Options", "nosniff")
    h.setdefault("Referrer-Policy", "same-origin")
    h.setdefault("X-Frame-Options", "DENY")
    if (response.content_type or "").startswith("text/html"):
        h.setdefault("Content-Security-Policy", CSP)
        h.setdefault("Cache-Control", "no-store")


# ------------------------------------------------------------------ pages
async def index(request: web.Request) -> web.Response:
    app = _app(request)
    page = _int(request.query.get("page"), 1, 1, 100000)
    rows = [_image_urls(app, r) for r in app.db.list_images(PAGE, (page - 1) * PAGE)]
    total = app.db.count_images()
    latest = None
    if page == 1 and rows:
        best = app.db.latest_image(include_partial=False)  # the newest complete chart, else whatever is newest
        latest = _image_urls(app, best) if best else rows[0]
    return html(request, "index.html", images=rows, latest=latest, page=page,
                pages=max(1, math.ceil(total / PAGE)), total=total, live=app.summary_cache()["live"])


async def image_page(request: web.Request) -> web.Response:
    app = _app(request)
    iid = request.match_info["id"]
    if not ID_RE.match(iid):
        raise web.HTTPNotFound()
    row = app.db.get_image(iid)
    if row is None:
        raise web.HTTPNotFound(text="No such image.")
    prev = app.db.one("SELECT id FROM images WHERE started_at < ? ORDER BY started_at DESC LIMIT 1",
                      (row["started_at"],))
    nxt = app.db.one("SELECT id FROM images WHERE started_at > ? ORDER BY started_at ASC LIMIT 1",
                     (row["started_at"],))
    skip = {"id", "png", "thumb", "sidecar", "meta"}
    extra = {k: v for k, v in sorted(row.items()) if k not in skip and not isinstance(v, (dict, list))}
    return html(request, "image.html", img=_image_urls(app, row), prev=prev and prev["id"],
                next=nxt and nxt["id"], extra=extra)


async def navtex_page(request: web.Request) -> web.Response:
    app = _app(request)
    station = request.query.get("station", "").upper()
    mtype = request.query.get("type", "").upper()
    station = station if LETTER_RE.match(station) else ""
    mtype = mtype if LETTER_RE.match(mtype) else ""
    page = _int(request.query.get("page"), 1, 1, 100000)
    show_frag = request.query.get("fragments") == "1"
    msgs = app.db.list_messages(station or None, mtype or None, 100, (page - 1) * 100)
    for m in msgs:
        m["first_line"] = next((ln for ln in m["text"].splitlines() if ln.strip()), "")[:120]
    heard = app.db.stations_heard()
    return html(request, "navtex.html", messages=msgs, station=station, mtype=mtype, page=page,
                show_fragments=show_frag, fragments=app.db.list_fragments(50) if show_frag else [],
                heard=heard, slots=app.scheduler.navtex_slots())


async def navtex_message(request: web.Request) -> web.Response:
    app = _app(request)
    try:
        mid = int(request.match_info["id"])
    except ValueError:
        raise web.HTTPNotFound()
    m = app.db.get_message(mid)
    if m is None:
        raise web.HTTPNotFound(text="No such message.")
    return html(request, "navtex_msg.html", m=m)


TIMELINE_CHOICES = (3, 6, 12, 24)
TIMELINE_BACK_CHOICES = (0, 1, 3, 6, 12, 24)


async def status_page(request: web.Request) -> web.Response:
    app = _app(request)
    s = app.summary()
    sc = s["schedule"]
    hours = _int(request.query.get("hours"), int(sc["timeline_hours"]), 1, 24)
    back = _int(request.query.get("back"), int(sc["timeline_back_hours"]), 0, 24)
    if (hours, back) != (sc["timeline_hours"], sc["timeline_back_hours"]):
        sc["timeline"] = app.timeline(float(hours), float(back))
        sc["timeline_hours"], sc["timeline_back_hours"] = hours, back
    plan = s["radio"].get("plan") or {}
    band = render.band_polyline(s["radio"].get("band"), usable_frac=app.cfg.USABLE_BW_FRACTION,
                                channels=plan.get("channels_hz") or [])
    plan_channels = [c["id"] for c in s["radio"]["channels"]]
    wf = [ch for ch in plan_channels if ch in app.waterfall] or \
        [ch for ch in app.waterfall if app.waterfall[ch]][:4]
    return html(request, "status.html", s=s, band=band, waterfalls=wf, timeline_choices=TIMELINE_CHOICES,
                timeline_back_choices=TIMELINE_BACK_CHOICES,
                status_json=json.dumps(s, indent=1, default=str))


def _settings_fields(app, submitted: dict | None = None, errs: dict | None = None) -> list[dict]:
    cfg = app.cfg
    out = []
    for sec in SECTIONS:
        fields = []
        for s in SETTINGS:
            if s.section != sec:
                continue
            v = cfg.get(s.name)
            f = {"name": s.name, "help": s.help, "widget": s.widget, "choices": s.choices,
                 "secret": s.secret, "env": cfg.is_env(s.name), "source": cfg.sources.get(s.name),
                 "error": (errs or {}).get(s.name) or cfg.errors.get(s.name)}
            if s.secret:
                f["is_set"] = bool(v)
                f["value"] = ""
            elif submitted is not None and s.name in submitted and (errs or {}).get(s.name):
                f["value"] = submitted[s.name]
            else:
                f["value"] = format_value(s.name, v)
            f["checked"] = bool(v) if s.widget == "bool" else False
            fields.append(f)
        out.append({"name": sec, "fields": fields})
    return out


async def settings_page(request: web.Request) -> web.Response:
    app = _app(request)
    app.learn_origin(_origin(request))  # before the hints below are worked out
    return html(request, "settings.html", sections=_settings_fields(app), ha=app.publisher.status(),
                image_url_template=_image_template(app, request), this_origin=_origin(request),
                learned_origin=app.learned_origin)


def _origin(request: web.Request) -> str:
    """This app's address as the browser sees it, with the host port.

    Inside the container the app can't know which host port compose
    published, but the browser that opened the page does."""
    return f"{request.scheme}://{request.host}"


def _image_template(app, request: web.Request) -> str:
    base = app.base_url() or _origin(request)
    p = app.cfg.HA_ENTITY_PREFIX
    return "{{ state_attr('sensor.%s_fax_last_image', 'image_url') or '%s/latest.png' }}" % (p, base)


async def settings_post(request: web.Request) -> web.Response:
    app = _app(request)
    form = await request.post()
    updates: dict = {}
    clear: set = set()
    for s in SETTINGS:
        if app.cfg.is_env(s.name):
            continue
        if s.widget == "bool":
            if form.get(s.name):
                updates[s.name] = "true"
            elif form.get("present_" + s.name):  # rendered but unticked (a partial POST leaves it alone)
                updates[s.name] = "false"
        elif s.secret:
            if form.get("clear_" + s.name):
                clear.add(s.name)
            elif form.get(s.name):
                updates[s.name] = str(form.get(s.name))
        elif s.name in form:
            updates[s.name] = str(form.get(s.name))
    errs = app.save_settings(updates, clear)
    if errs:
        return html(request, "settings.html", sections=_settings_fields(app, updates, errs),
                    ha=app.publisher.status(), image_url_template=_image_template(app, request),
                    this_origin=_origin(request), learned_origin=app.learned_origin,
                    msg="Some fields were not saved: " + ", ".join(sorted(errs)), msg_ok=False)
    raise redirect("/settings", "Settings saved.")


async def ha_test(request: web.Request) -> web.Response:
    ok, msg = await _app(request).publisher.test()
    raise redirect("/settings#ha", msg, ok)


async def ha_image_entity(request: web.Request) -> web.Response:
    ok, msg = await _app(request).publisher.create_image_entity()
    raise redirect("/settings#ha", msg, ok)


async def override_post(request: web.Request) -> web.Response:
    app = _app(request)
    form = await request.post()
    service = str(form.get("service", ""))
    freqs_txt = str(form.get("freqs_khz", "")).strip()
    try:
        freqs = [float(x) for x in re.split(r"[,\s;]+", freqs_txt) if x] or None
        minutes = float(form.get("minutes", 30))
        if freqs:
            lo, hi = (1000, 31000) if service == "wefax" else (9, 1800)
            if any(not lo <= f <= hi for f in freqs):
                raise ValueError(f"frequencies must be {lo}–{hi} kHz")
        app.set_override(service, freqs, minutes, bool(form.get("force")))
    except (ValueError, TypeError) as e:
        raise redirect("/status#schedule", f"Override not set: {e}", False)
    raise redirect("/status#schedule", "Override set.")


async def override_clear(request: web.Request) -> web.Response:
    _app(request).clear_override()
    raise redirect("/status#schedule", "Override cleared.")


async def radio_enable(request: web.Request) -> web.Response:
    _app(request).enable_radio()
    raise redirect("/status", "Radio worker re-enabled.")


# ------------------------------------------------------------------ images
def _http_date(ts: float) -> str:
    return email.utils.formatdate(ts, usegmt=True)


async def image_png(request: web.Request) -> web.StreamResponse:
    app = _app(request)
    iid = request.match_info["id"]
    row = app.db.get_image(iid) if ID_RE.match(iid) else None
    path = safe_path(app.data_dir, row["png"]) if row else None
    if not path or not os.path.exists(path):
        raise web.HTTPNotFound()
    return web.FileResponse(path, headers={"Cache-Control": IMMUTABLE, "Content-Type": "image/png"})


async def thumb_jpg(request: web.Request) -> web.StreamResponse:
    app = _app(request)
    iid = request.match_info["id"]
    row = app.db.get_image(iid) if ID_RE.match(iid) else None
    if not row:
        raise web.HTTPNotFound()
    path = safe_path(app.data_dir, row.get("thumb"))
    ctype = "image/jpeg"
    if not path or not os.path.exists(path):  # not made yet: the full image, scaled by the browser
        path = safe_path(app.data_dir, row["png"])
        ctype = "image/png"
        cache = "no-cache"
    else:
        cache = IMMUTABLE
    if not path or not os.path.exists(path):
        raise web.HTTPNotFound()
    return web.FileResponse(path, headers={"Cache-Control": cache, "Content-Type": ctype})


async def latest_png(request: web.Request) -> web.Response:
    """The newest image under a fixed URL, with ETag and Last-Modified."""
    app = _app(request)
    row = app.db.latest_image(include_partial=app.cfg.HA_IMAGE_INCLUDE_PARTIAL)
    path = safe_path(app.data_dir, row["png"]) if row else None
    if not path or not os.path.exists(path):
        body = request.app[PLACEHOLDER_KEY]
        etag, mtime = '"placeholder"', app.started_at
    else:
        with open(path, "rb") as f:
            body = f.read()
        etag = f'"{row["id"]}-{os.path.getsize(path)}"'
        mtime = float(row.get("ended_at") or row["started_at"])
    headers = {"ETag": etag, "Last-Modified": _http_date(mtime), "Cache-Control": "no-cache"}
    inm = request.headers.get("If-None-Match")
    if inm is not None:
        if etag in [t.strip() for t in inm.split(",")] or inm.strip() == "*":
            return web.Response(status=304, headers=headers)
    else:
        ims = request.headers.get("If-Modified-Since")
        if ims:
            try:
                if email.utils.parsedate_to_datetime(ims).timestamp() >= int(mtime):
                    return web.Response(status=304, headers=headers)
            except (TypeError, ValueError, IndexError):
                pass
    return web.Response(body=body, content_type="image/png", headers=headers)


async def live_png(request: web.Request) -> web.StreamResponse:
    app = _app(request)
    ch = request.match_info["channel"]
    if not CHANNEL_RE.match(ch):
        raise web.HTTPNotFound()
    path = os.path.join(app.data_dir, "wefax", "live", ch + ".png")
    if not os.path.exists(path):
        raise web.HTTPNotFound()
    return web.FileResponse(path, headers={"Cache-Control": "no-store", "Content-Type": "image/png"})


async def waterfall_png(request: web.Request) -> web.Response:
    app = _app(request)
    ch = request.match_info["channel"]
    rows = app.waterfall.get(ch) if CHANNEL_RE.match(ch) else None
    if not rows:
        raise web.HTTPNotFound()
    return web.Response(body=render.waterfall_png([r for _, r in rows]), content_type="image/png",
                        headers={"Cache-Control": "no-store"})


# ------------------------------------------------------------------ API
def _json(data, status: int = 200) -> web.Response:
    return web.Response(text=json.dumps(data, default=str), content_type="application/json", status=status)


async def api_status(request: web.Request) -> web.Response:
    return _json(_app(request).summary())


async def api_images(request: web.Request) -> web.Response:
    app = _app(request)
    limit = _int(request.query.get("limit"), 50, 1, 200)
    offset = _int(request.query.get("offset"), 0, 0, 10 ** 9)
    rows = [_image_urls(app, r) for r in app.db.list_images(limit, offset)]
    return _json({"images": rows, "total": app.db.count_images(), "limit": limit, "offset": offset})


async def api_navtex(request: web.Request) -> web.Response:
    app = _app(request)
    station = request.query.get("station", "").upper()
    mtype = request.query.get("type", "").upper()
    limit = _int(request.query.get("limit"), 100, 1, 500)
    offset = _int(request.query.get("offset"), 0, 0, 10 ** 9)
    out = {"messages": app.db.list_messages(station if LETTER_RE.match(station) else None,
                                            mtype if LETTER_RE.match(mtype) else None, limit, offset),
           "stations_heard": app.db.stations_heard()}
    if request.query.get("fragments") == "1":
        out["fragments"] = app.db.list_fragments(limit)
    return _json(out)


async def api_navtex_message(request: web.Request) -> web.Response:
    try:
        m = _app(request).db.get_message(int(request.match_info["id"]))
    except ValueError:
        m = None
    if m is None:
        raise web.HTTPNotFound()
    return _json(m)


async def healthz(request: web.Request) -> web.Response:
    h = _app(request).health()
    return _json({"status": "ok" if h["ok"] else "stale", **h}, status=200 if h["ok"] else 503)


# ------------------------------------------------------------------ app
def create_app(app) -> web.Application:
    # cache the summary briefly: pages call alerts() and the summary does several queries
    cache = {"t": -1e9, "v": None}

    def summary_cache():
        now = app.clock.monotonic()
        if cache["v"] is None or now - cache["t"] > 1.0:
            cache["v"], cache["t"] = app.summary(), now
        return cache["v"]

    app.summary_cache = summary_cache
    w = web.Application(middlewares=[errors_mw, same_origin_mw, auth_mw], client_max_size=256 * 1024)
    w[APP_KEY] = app
    w[JINJA_KEY] = make_env(app)
    w[PLACEHOLDER_KEY] = placeholder_png()
    w.on_response_prepare.append(_security_headers)
    r = w.router
    r.add_get("/", index)
    r.add_get("/image/{id}", image_page)
    r.add_get("/images/{id}.png", image_png)
    r.add_get("/thumbs/{id}.jpg", thumb_jpg)
    r.add_get("/latest.png", latest_png)
    r.add_get("/live/{channel}.png", live_png)
    r.add_get("/navtex", navtex_page)
    r.add_get("/navtex/{id}", navtex_message)
    r.add_get("/status", status_page)
    r.add_get("/status/waterfall/{channel}.png", waterfall_png)
    r.add_post("/status/override", override_post)
    r.add_post("/status/override/clear", override_clear)
    r.add_post("/status/radio/enable", radio_enable)
    r.add_get("/settings", settings_page)
    r.add_post("/settings", settings_post)
    r.add_post("/settings/ha-test", ha_test)
    r.add_post("/settings/ha-image-entity", ha_image_entity)
    r.add_get("/api/status", api_status)
    r.add_get("/api/images", api_images)
    r.add_get("/api/navtex", api_navtex)
    r.add_get("/api/navtex/{id}", api_navtex_message)
    r.add_get("/healthz", healthz)
    r.add_static("/static", os.path.join(HERE, "static"), append_version=False)
    return w
