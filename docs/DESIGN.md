# Design: Shortwave Weather (WEFAX + NAVTEX receiver)

One amd64 Docker image. An Airspy HF+ Discovery with a YouLoop receives HF
radiofacsimile (WEFAX) and 518/490 kHz NAVTEX. Results show on a small web UI
and, optionally, in Home Assistant. **Resilience beats features**: where two
designs were possible, the simpler and more robust one was chosen.

The app is meant to run **fully offline**. Station tables (WEFAX schedules and
frequencies, NAVTEX transmit slots) are bundled in the image; fetching updates
from NOAA is optional and off by default.

## Process model

```
                         ┌──────────────────────── supervisor (PID 1's child, asyncio) ───────────────────────┐
 airspyhf_rx ──stdout──▶ │                                                                                    │
 (grandchild)  stderr──▶ │  radio worker (process)                 scheduler   storage    web (aiohttp)       │
      ▲                  │   reader thread ─▶ bounded IQ queue      (rules,    (SQLite,   HA publisher        │
      │ start/stop       │   DSP thread: channelizer ─▶ decoders     plans)     files,    retention / disk     │
      └──────────────────│   watchdog, USB reset                                JSONL)   heartbeat            │
                         │        │ events (bounded mp.Queue)  ▲ commands                                      │
                         │        └────────────────────────────┘                                            │
                         │  post-processing: one short-lived process per job, hard timeout                   │
                         └────────────────────────────────────────────────────────────────────────────────────┘
```

* **Supervisor** (`marinewx.supervisor`): an asyncio process that runs the
  web server, scheduler, storage, HA publisher, retention and a heartbeat. It
  starts and watches the other workers. `init: true` (tini) is PID 1, so
  zombies are reaped and signals are forwarded.
* **Radio worker** (`marinewx.radio`): a child process. It owns the SDR (or
  the file or synthetic source), the channelizer and all decoders. Inside it:
  * a *reader thread* reads `airspyhf_rx` stdout into a bounded queue. When the
    queue is full it drops chunks and counts the dropped samples;
  * a *stderr thread* reads `airspyhf_rx` stderr line by line, logs it and keeps
    the last lines for `/status`;
  * a *DSP thread* channelizes and runs the decoders.

  Finished images are written to disk by this worker (atomic writes). Only
  small events (paths, NAVTEX text, SNR, waterfall rows) cross the process
  boundary, through a bounded queue. If the queue is full, low-priority events
  such as SNR and waterfall rows are dropped first.
* **Post-processing**: slant refinement and thumbnails run in a new short-lived
  process per image, with a hard timeout. A hang or crash there loses at most
  the refinement or the thumbnail. The raw image is already saved.

**Events at exit.** A worker flushes its event queue before exiting (bounded
to 5 s), and the supervisor's pump drains the queue before it stops, so the
partial image saved at shutdown is still indexed and published.

**Orphans.** The radio worker watches its parent pid and exits if it changes
(the supervisor died). It compares with the pid it started with, not with 1:
without `init: true` the supervisor itself is PID 1.

Every worker is supervised: restart with backoff, a restart counter and a
"recent errors" list. A crash loop (5 crashes in 10 minutes) disables the
feature with a visible warning on `/status`. It is retried after a cool-down
(30 minutes) or from a button on `/status`, so an unattended install heals
itself. Inside the radio worker each channel is isolated in the same way: an
exception in one decoder restarts that decoder only, and a crash-looping
decoder is disabled while the other channels keep running.

## Capture: restart `airspyhf_rx` on every retune

Restarting the tool on every switch was chosen over a ctypes control-pipe
child:

* It is the simplest option. There is no C ABI in Python and no ctypes
  callback threads that can take the interpreter down.
* Every `airspyhf_rx` run calls `libusb_init`, enumerates and opens the device
  afresh. Hot-plug therefore needs no udev or libusb hotplug support inside
  the container, and a replugged or renumbered device is simply found again.
* Switches happen a few times an hour (each NAVTEX slot is entered and left).
  Each costs about 3–4 s: SIGINT; up to 3 s for the tool to stop, release the
  interface and exit, then SIGKILL if needed; a 2 s USB release pause; and the
  tool's own 1 s start-up sleep. That is negligible next to a 10-minute slot.
* Every switch exercises the clean-release path, so it is tested continuously,
  not only when something breaks.

The stop path is: send SIGINT; set a "stopping" flag so the reader **discards
every byte read after the signal** (`airspyhf_rx` prints `Caught signal N` to
stdout); wait 3 s; SIGKILL the process group; close the pipes; wait
`USB_RELEASE_DELAY_S` (2 s). stderr is **never** merged into stdout. Reads
keep 8-byte (I,Q float32) alignment across chunks.

The **watchdog** restarts capture when no IQ bytes arrive for
`CAPTURE_STALL_TIMEOUT_S` or the child exits. Backoff is exponential (1 s → 60 s
cap) and resets after 120 s of stable streaming. After
`USB_RESET_AFTER_FAILS` failed opens in a row (default 3), the worker resets the
device with the `USBDEVFS_RESET` ioctl. It finds the device by VID:PID
`03eb:800c` (and the serial, when one is configured) through sysfs. While no
device is present it polls sysfs every 2 s, so plugging the radio in starts
capture within seconds rather than at the next backoff step.

`airspyhf_info` is run (with a timeout) when the device is (re)discovered, to
log every device's serial, firmware and supported sample rates. Sample rates
come from the firmware and are never hardcoded. The synthetic source and the
plan packer use a default list only until a device has reported its own.

### libairspyhf version

The image builds libairspyhf and its tools from the upstream commit
`eebf116c4a1dc52a6978a3a1f7968a5fa7f065f9` (2026-11-24, library version
1.8.1). This is a deliberate deviation from "pin a release tag": the newest tag,
`1.6.8`, dates from 2020 and lacks two fixes in code that runs **on every
open/close, i.e. on every retune**:

* `0130450` fixes a use-after-free in `free_transfers()`, called from
  `airspyhf_close()`;
* `057f287` fixes a heap overflow when reading sample-rate architectures in
  `airspyhf_open()`.

Debian trixie ships `airspyhf 1.6.8-4`, so the distro package is not used. The
commit SHA pins the source content. The `airspyhf_rx` options used here (`-r
stdout -s -f -a -g -l -t -m`) and the stdout signal message were checked
against this commit's `tools/src/airspyhf_rx.c`. Notes from that source:

* `-f` is parsed with `sscanf("%f")`, which makes tuning inaccurate by a few
  Hz, so all fine shifts are done in software;
* without `-a` the first firmware rate is used, so `-a` is always passed;
* `-t` (attenuator) only applies with AGC off, and `-l` only with AGC on;
* SIGPIPE is not handled: closing our end of the pipe early would kill it
  without `airspyhf_close()`, so we always SIGINT first.

## Channelizer

One mixer and decimator per channel, all fed from the same IQ chunks:

* **Mixer**: phase-continuous. The phase is kept in float64 and advanced by
  each chunk's length, so there are no glitches at chunk boundaries.
* **Decimation**: multistage polyphase FIR (factors 2–8). Each stage keeps its
  own tail of input samples, so output is exactly what one long run would
  produce. Only the kept output samples are computed (strided windows times
  taps). Stage filters pass the whole final band flat to 0.4·f_out, and the
  stop band starts where aliases would land in it.
* **Final rates**: WEFAX ≥ 4 kHz, NAVTEX ≥ 1 kHz. The exact rate depends on the
  SDR rate; the decoders work at any rate.
* **Channel filter**: applied at the final rate for demodulation (WEFAX ±1.1
  kHz, NAVTEX ±250 Hz). SNR and the waterfall use the wider, unfiltered output.
* **SNR**: in-band power density (±500 Hz WEFAX, ±150 Hz NAVTEX) against a
  noise reference band inside the same channel (1.2–1.8 kHz from WEFAX centre,
  300–600 Hz from NAVTEX centre).

CPU is measured by `tests/test_cpu.py`: the DSP for one plan costs under 1 %
of a core at 192 kS/s and about 6 % for two faxes at 912 kS/s. The soak test
measures the whole app at about 3 % of a core in real time, synthetic signal
generation included.

**Signal displays.** Each channel's spectrum meter produces a waterfall row
about once a second. The supervisor keeps the last 300 rows per channel as
float32 arrays and drops a channel's rows after an hour without new ones, so
months of overrides on new frequencies don't grow memory. Every 2 s the radio
worker also sends a 256-bin averaged spectrum of the whole capture band
("Whole band" on `/status`), for measuring the usable bandwidth and finding
the DC spike.

## Plans and the scheduler

A **plan** is a centre frequency, a sample rate and every configured channel
that fits in the usable bandwidth (`USABLE_BW_FRACTION`, default 0.80 of the
sample rate, until measured on hardware). The packer chooses the **lowest**
firmware rate whose usable bandwidth covers the channels. It also adds
`TUNE_OFFSET_HZ` so that no channel lies on the DC spike at the tuned centre.
Channels that don't fit are listed on `/status` as "not in plan".

Scheduler rules, evaluated every second:

0. **Manual override** ("listen to X for N minutes") wins over rules 2–4. It
   still respects rule 1 unless "force" is ticked. (The spec lists the override
   last; taken literally as lowest priority it could never take effect,
   because rule 3 always settles.)
1. **Busy hold**: don't switch away while a decoder in the current plan is
   mid-reception (fax between start tone and stop/timeout, NAVTEX between
   `ZCZC` and `NNNN`). Hard caps: `MAX_IMAGE_MINUTES` for WEFAX and
   `NAVTEX_HOLD_MAX_MIN` for NAVTEX.
2. **NAVTEX slot**: during a configured station's slot ± `NAVTEX_MARGIN_MIN`,
   use the NAVTEX plan.
3. **WEFAX plan** for the current time: the `WEFAX_SCHEDULE` window if one
   matches, otherwise `WEFAX_FREQS_KHZ`.
4. **PRIORITY** decides what rules 2–3 leave open:
   * if a slot and a WEFAX plan conflict and `PRIORITY=wefax`, WEFAX keeps the
     radio, but only while the bundled schedule says a product is airing (or no
     schedule is known for that station);
   * if neither applies (e.g. outside every `WEFAX_SCHEDULE` window),
     `PRIORITY=navtex` listens to NAVTEX continuously and `PRIORITY=wefax` uses
     the fixed WEFAX frequencies.

   `MODE=wefax|navtex|both` removes a service from all rules.

Every switch is logged with its reason. `/status` shows the current plan, its
reason and the next planned switch (found by evaluating rules 2–4 minute by
minute over the next 24 h).

If a plan fails to start for plan-specific reasons (rate or frequency rejected,
a decoder failing to start), it is marked failed with backoff and the other
service's plan is used. "No SDR" is device-wide and is reported as such.

**Trade-off (documented in the README too):** while the radio is on WEFAX,
NAVTEX broadcasts outside the scheduled slots are missed, and urgent warnings
can be sent at any time. `PRIORITY=navtex` with a WEFAX schedule limited to the
products you care about reduces the gap.

**Timeline** (`timeline.py`, Status → Schedule, `schedule.timeline` in
`/api/status`). `Scheduler.target_at(t)` applies the override and rules 2–4
for any time, which works because they depend only on the time of day.
`simulate()` steps it minute by minute over the look-ahead (6 h by default,
up to 24 h), and every change of target becomes a *switch* row, marked
automatic or override. Those are merged with the WEFAX station's published
products and the followed NAVTEX slots. Each broadcast is marked heard (with
the frequencies) or missed (with the service the radio will be on), using the
simulated plan at its start time. Busy holds and failure fallbacks depend on
what happens on air, so they aren't predicted: a hold in progress is noted on
the first switch. The rows are rebuilt at most once a minute, or when the plan,
the override, the settings or what has been received change, because the
Status page polls `/api/status` every second.

**The past** (look-back 3 h by default, up to 24 h). Predictions can't say
what happened, so the supervisor keeps a **listening log**
(`listening.py`, table `listening`): stretches of (service, frequencies,
receiving, rule, reason). A plan change starts a stretch at once; the radio
starting or stopping samples starts one only after the new state has held
20 s, dated from when it changed, so a capture restart at a switch isn't an
outage. The open stretch's end is written every minute, so a crash
overstates it by at most that. Past switches, *app started* rows, *app not
running* gaps (holes over 2 min) and *radio not receiving* outages (over 1
min) come from the log; only broadcasts carry a result. Each past broadcast
is then matched to what was stored:
* WEFAX: an image belongs to the latest product of the configured station
  scheduled no more than 1 min after it started and no more than 30 min
  before; images of other stations, or with no product near, get rows of
  their own. An image still being post-processed is *received,
  processing*; a live reception makes its product (by its start time)
  *receiving*. Otherwise the decoder can only begin at a start tone, so the
  start decides: the product is *listening* for 3 minutes after its time
  (or until the next product), then the log over its first minute rules:
  on the station's frequency and receiving for 90 % of it → *nothing
  received*; away (elsewhere, or the app not running) for more than the
  other 10 % → *missed the start* if the radio got to it later in the
  product, else *radio on …* / *app not running*; on it with no samples →
  *radio not receiving*. So at most one product is listening or receiving
  at a time.
* NAVTEX: copies whose B1 is the slot's station, heard from 1 min before
  the slot to 2 min after it; else fragments on the station's frequency
  (they have no B1); else the log over the slot (*nothing heard* if it
  heard a tenth of it or more, with how many minutes when under nine
  tenths). A message still coming in after the slot is *receiving* unless
  the next slot has begun. Copies matched to no slot are grouped per
  station (gaps under 20 min) into rows of their own.
The log is kept 30 days (pruned with retention). It is the one thing in
the database not rebuilt from files: after a rebuild the log restarts from
that minute. Stored images and messages still show as received; broadcasts
before the rebuild that left nothing show *app not running*.

## WEFAX decoder

* **Demodulation**: shift the *assigned* frequency to 0 Hz, low-pass, then an
  FM discriminator `angle(x[n]·conj(x[n−1]))`. −400…+400 Hz maps to pixel
  0…255, clipped. Pixels are boxcar averages over each pixel's duration
  (integral differences), which works at any sample rate. A carrier offset is
  estimated from the start tone (and refined from the phasing lines' black/white
  levels) and removed.
* **States**: IDLE → START → PHASING → RECEIVING → (STOP | TIMEOUT |
  SIGNAL_LOST) → IDLE.
  * *START*: Goertzel filters on the discriminator output at 300 Hz (IOC 576),
    675 Hz (IOC 288) and 450 Hz (stop), in 0.25 s blocks, normalised by block
    energy. A start tone needs ≥ 2.5 s of qualifying blocks and SNR ≥
    `MIN_SNR_DB`. **No start tone, no image**, so noise is never saved.
  * *PHASING*: fold the signal at the line period. Correlate a 5 % pulse
    template in **both polarities** to find the line start. Track the pulse
    position line by line and fit a line to it: its slope is the clock error.
    The measured error is applied only when the fit is consistent and within
    ±200 ppm; `CLOCK_PPM` is always applied first.
  * *RECEIVING*: lines are produced continuously. The partial image is flushed
    to disk every `WEFAX_FLUSH_LINES` lines; the UI shows it live.
  * *Endings*: a stop tone (≥ 2 s of 450 Hz); SNR below `MIN_SNR_DB` for
    `SIGNAL_LOSS_TIMEOUT_S` (signal lost: saved as partial); more than
    `MAX_IMAGE_MINUTES`; a capture stop or SDR unplug (saved as partial).
* **Slant refinement** (post-processing, optional): a projection-profile
  search. The shear that makes the image's column means sharpest (most
  high-pass energy) is the residual clock drift; vertical structure in charts
  (borders, grid, legend boxes) is sharp only when de-sheared. It is applied
  as a sub-pixel shear only when it clearly improves sharpness.
* **Labels**: the receive start time and channel frequency are matched against
  the bundled schedule of the station that owns that frequency (±3 min).
  Anything else is labelled "Unknown product". There is no OCR.

## NAVTEX decoder

* **Demodulation**: shift the assigned frequency to 0 Hz and low-pass to ±250
  Hz. AFC finds the ±85 Hz tone pair in the spectrum every 2 s (±40 Hz range).
  Each tone gets a matched (one-bit) integrator. The soft bit is
  `(|m+|² − |m−|²)/(|m+|² + |m−|²)`, which is immune to fading. Gardner timing
  recovery runs one step per bit with a PI loop.
* **Polarity**: both are tried; the one with the higher valid-character rate
  wins.
* **SITOR-B FEC** (ITU-R M.476/M.625, NAVTEX per M.540). Characters are 7 bits
  with four 1s and three 0s; the first bit received is the LSB. The code table,
  phasing signals and interleave were cross-checked between two independent
  open-source decoders (fldigi and SDRangel, read only, no code copied):
  phasing 1 = `0x0F` (in RX positions), phasing 2 = `0x66` (in DX positions),
  LTRS `0x5A`, FIGS `0x36`. Each character goes out in a DX slot and again in
  the RX slot five slots (35 bits) later. They differ only in national-use
  figure-shift punctuation; ITA2 is used.
  * *Alignment*: try all 7 bit offsets and both slot parities. Score by valid
    characters plus DX/RX repeat matches.
  * *Per character*: use the copy that is valid. If both are valid but differ,
    use the one with the higher soft confidence. If neither is valid, output
    `*`.
* **Shift state**: tracked from LTRS/FIGS. After an error it is re-checked one
  word at a time: if the figure reading of the next word is implausible (not
  digits or common punctuation) and the letter reading is all letters, the
  state reverts to letters. It is also forced to letters at `ZCZC`.
* **Assembler**: `ZCZC`, `NNNN` and the header are matched in **code space**,
  independent of shift state. A header needs `ZCZC` with at most one error, a
  valid B1 (A–X), B2 (A–Z) and B3B4 (digits), **and** two gates: a
  valid-character rate ≥ 75 % over the last 20 characters, and DX/RX
  agreement (both copies valid and equal) on at least half of the last 12.
  Random noise often makes valid 4-of-7 characters but almost never two
  matching copies 35 bits apart, so noise never makes a header (tested over
  30 minutes of noise).
  * A message ends at `NNNN` (three of four, the fourth an error), a new
    `ZCZC`, signal loss (15 s without an agreeing character; the text is cut
    back to the last one), a capture stop or the size cap. All but the first
    mark it incomplete.
  * Headerless text with a good valid rate becomes a *fragment*, hidden by
    default in the UI.
* **Dedup**: the same B1B2B3B4 within `NAVTEX_DEDUP_HOURS` is one message. The
  copy with the fewest errors becomes the text, and every copy is kept with its
  receive time. Serial `00` also needs text similarity ≥ 0.85, computed on
  non-error characters. Copies of equal length (or aligned blocks of equal
  length) are merged character by character, filling `*` from other copies.
* **Stations heard**: built from received headers.

## Storage (`/data`)

```
settings.json                    UI-saved settings (token stored here if set in UI)
db/marine.sqlite                 index (WAL); rebuilt from the files below if corrupt
wefax/YYYY/MM/DD/<id>.png        decoded image (immutable once complete)
wefax/YYYY/MM/DD/<id>.json       sidecar: metadata, source of truth for rebuild
wefax/thumbs/<id>.jpg            thumbnails
wefax/live/<channel>.png         in-progress image
navtex/YYYY-MM-DD.jsonl          every copy and fragment as heard (source of truth)
cache/                           optional downloaded schedules
state/                           HA flags etc.
```

* Every write goes to a temp file, then fsync, then `os.replace`. JSONL lines
  are appended with one `write()` on an `O_APPEND` descriptor; malformed
  trailing lines are ignored when rebuilding.
* If the database fails `PRAGMA quick_check` at startup, or raises "malformed"
  at runtime, it is moved aside and rebuilt from the sidecars and JSONL.
* The `listening` table (what the radio was on, for the Status timeline's
  past rows) exists only in the database: it is not rebuilt, and is pruned
  after 30 days.
* Retention runs hourly: maximum age, then maximum total size (oldest first).
  Below `MIN_FREE_DISK_MB`, decoding continues but nothing is saved, and the UI
  shows a warning.

## Home Assistant

The REST backend sits behind a small `Publisher` interface, so an MQTT
discovery backend could be added later. Design points:

* An asyncio queue holds the latest state per entity (coalesced) and a bounded
  event queue (oldest dropped and counted).
* Backoff runs from 1 s to 5 min. All states are republished every
  `HA_REPUBLISH_S` and immediately after a reconnect, because HA forgets
  REST-set entities on restart.
* State strings are cut to 255 characters. Attribute text is truncated to 8 KB
  and a link to the full message in the web UI is added, to stay under HA's
  16 KB recorder limit.
* The token is **write-only**. It is never returned by any API, never rendered
  into HTML and never logged: a logging filter redacts it from messages,
  arguments and exception text.
* **This app's address.** The image entity's URL is fetched by the HA server,
  so it must be absolute: this app's LAN address with the *host* port. From
  inside a bridge-networked container the app sees only its container IP and
  port 8080. The browser knows the real one, so the first page view by a
  non-loopback `Host` is kept in `state/web_origin.json` and used when
  `PUBLIC_BASE_URL` is empty. It is not updated by later visits: a changing
  base would change `image_url`, and HA would then see a "new" image and fire
  automations falsely. When the address becomes known, the last image's links
  are filled in and republished. Trade-offs: with basic auth off, any device
  on the LAN that opens the UI first sets it, and a reverse proxy's scheme
  isn't seen (`X-Forwarded-*` is not trusted). `PUBLIC_BASE_URL` overrides it
  for those cases.

**Image entity** (checked against Home Assistant `dev` source, 2026-12):

* The template integration's config flow has a `user` menu step with an
  `image` option. Its form takes `name`, `url` (a template) and `verify_ssl`
  (`homeassistant/components/template/config_flow.py`).
* `TemplateImage._update_url` sets `image_last_updated = utcnow()` and clears
  the cached image whenever the rendered URL changes
  (`template/image.py`). So a unique URL per image makes the entity update,
  and its state (last-updated time) changes with it.

The app creates the helper over REST in three steps:

1. `POST /api/config/config_entries/flow {"handler":"template"}` (needs an admin
   token);
2. `POST …/flow/{id} {"next_step_id":"image"}`;
3. `POST …/flow/{id} {name, url, verify_ssl}`.

Before that it checks `GET /api/config/config_entries/entry?domain=template`
for an entry with the same title, so it never creates a duplicate. On failure
the flow is aborted and the UI shows the manual UI and YAML steps. The Generic
Camera fallback was not needed and is documented only as a manual
alternative.

## Configuration

* Precedence: env var > `/data/settings.json` (UI) > default. Env-set fields
  are read-only in the UI ("set in compose").
* An invalid value is logged, falls back to its default and is listed on
  `/status`.
* `HA_TOKEN` comes from the env var, `HA_TOKEN_FILE` (Docker secret) or the
  UI.
* `SDR_SOURCE=airspyhf | file:/path?... | synthetic`. A file is raw cf32 I/Q
  or a WAV: two channels are I/Q, one channel is a receiver's USB audio
  (`?dial_khz=`), turned into complex baseband by a quarter-rate shift and a
  low-pass (audio f → RF dial + f). Files are memory-mapped and can't retune;
  targets outside their band are reported as plan failures.

## Bundled station data (offline)

* **WEFAX**: `marinewx/data/wefax_stations.json` is generated at development
  time by `tools/build_station_tables.py`. Its inputs are NOAA's *Worldwide
  Marine Radiofacsimile Broadcast Schedules* (`rfax.pdf`) and the per-station
  NOAA `hf*.txt` files, both US-government works. The sources and their dates
  are recorded in the file. Runtime refresh from NOAA
  (`WEFAX_SCHEDULE_AUTO_UPDATE`) is off by default.
* **NAVTEX**: `marinewx/data/navtex_stations.json` records a provenance per
  station:
  * *verified*: US stations, from the NWS page
    <https://www.weather.gov/marine/uscg_broadcasts>, read 2026-12-08. These
    times equal the IMO formula (letter index × 10 min, every 4 h).
  * *not bundled*: Canadian and other non-US stations could not be fetched
    from an official source in this build environment (canada.ca unreachable,
    NAVCEN refuses automated access). They are not in the table. Any letter
    not in the table gets the IMO standard slot and is labelled *unverified*
    on `/status`. The README lists the Canadian Pacific letters as a
    commented-out, unverified example to confirm before use.

  `NAVTEX_SLOTS` overrides any station's times.

## Docker

* **Stages** (`Dockerfile`): `airspyhf` builds the library and tools from the
  pinned commit; `base` is `debian:trixie-slim` with Python 3.13, numpy,
  scipy, aiohttp, Jinja2 and Pillow **from Debian packages** (security
  fixes arrive with a rebuild, no pip, no compiler in the image); `test` adds
  pytest and the tests; `runtime` (the default target) adds the healthcheck.
  The suite runs on Debian's versions (aiohttp 3.11, numpy 2.2, scipy 1.15,
  Pillow 11), so no newer API is used.
* **Root.** The container runs as root because libusb must open the device
  node read-write and host nodes are root-owned without a udev rule. The
  README documents a non-root setup with a udev rule and `group_add`.
* **USB.** The whole `/dev/bus/usb` is mounted with `c 189:* rmw`: a replugged
  or renumbered device appears under a new path, which a single-device mapping
  would lose. `privileged: true` is the documented fallback.
* **Health.** The HEALTHCHECK runs Python's urllib against `/healthz` (no curl
  in the image). It stays healthy with no SDR.
* **Compose is the install.** `compose.yaml` holds the port, the data folder
  and every setting (commented, with defaults that a test checks against the
  code); `.env` is optional and only for the HA token and web password, which
  can also be entered in the UI. The app always listens on 8080 inside the
  container, and the host port is the first number of one literal `ports`
  line. An earlier `${HOST_PORT:-8080}` in `.env` fell back to 8080 silently
  when the variable wasn't where Compose looks, and listing `WEB_PORT` with
  the settings invited changing the inside port, which breaks the mapping and
  the healthcheck. `build: .` stays
  until an image is published; then `image:` alone makes the file the whole
  install.
* **Tests.** `make test` builds the `test` target and runs the suite in it;
  `make soak` runs `tests/soak.py` there for an hour: the real app as a
  subprocess, plan switches through the override form, random SIGKILLs of the
  radio worker and post-processing, and checks of memory, descriptors,
  threads, zombies, web probes and a clean SIGTERM exit.

## Assumptions

* Usable bandwidth is 80 % of the sample rate. This is a guess until it is
  measured on hardware; `/status` shows a band spectrum for measuring it.
* `TUNE_OFFSET_HZ` defaults to 10 kHz to keep channels off the DC spike of
  zero-IF rates.
* The WEFAX phasing pulse is about 5 % of the line. Its polarity is detected,
  not assumed.
* NAVTEX transmitters' bit clocks are accurate to well under 0.1 %.

## Open questions

1. **NWS proposes discontinuing HF radiofax from NMC Point Reyes, NOJ Kodiak,
   KVM70 Honolulu, NMF Boston and NMG New Orleans "towards the end of 2026"**
   (Public Information Statement 26-48, June 2026). As of 2026-12-08 no
   Service Change Notice has been listed. The decoder is station-agnostic and
   the bundled table includes non-US stations, but in the Pacific Northwest
   there may soon be little WEFAX to receive. Default remains NMC 8682 kHz as
   requested.
2. The Canadian Coast Guard NAVTEX data (Tofino, Prince Rupert) is unverified;
   see the README for how to confirm and enable it.
3. The NMC schedule text dates from 2023, and NWS discontinued some products in
   2026 (e.g. SCN 26-101, the High Wind/Seas graphic). Some labels may be
   stale; unmatched broadcasts are labelled "Unknown product".
4. Measuring the HF+'s real usable bandwidth, DC spike and clock error needs
   hardware (see "Unverified without hardware" in the README).
