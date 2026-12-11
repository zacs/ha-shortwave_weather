# Shortwave Weather

A self-contained Docker image (amd64) that receives two marine weather
services with an **Airspy HF+ Discovery** and a **YouLoop** antenna:

* **WEFAX**: HF radiofax weather charts, saved as PNG images;
* **NAVTEX**: 518/490 kHz text warnings and forecasts.

Results show on a small web UI. They can also be published to **Home Assistant** as sensors, events and an image
entity. It runs fully offline: station schedules are bundled in the image.
It is built to run unattended for months: workers restart themselves, the
radio is re-opened after every retune, unplug and replug, and memory stays
flat.

> **Read first**
> * Everything here was tested **without the radio**, on synthetic and
>   recorded signals. See [Unverified without hardware](#unverified-without-hardware)
>   for the checklist to run on the real HF+.
> * **WEFAX may be going away in the Pacific Northwest.** In Public
>   Information Statement 26-48 (June 2026) the NWS proposed ending HF
>   radiofax from NMC Point Reyes, NOJ Kodiak, KVM70 Honolulu, NMF Boston and
>   NMG New Orleans "towards the end of 2026". As of 2026-12-08 no Service
>   Change Notice had been published. The decoder works with any station.

Design notes and the reasons behind them: [docs/DESIGN.md](docs/DESIGN.md).

## Contents

* [Install with Docker Compose](#install-with-docker-compose)
* [Finding the radio's serial number](#finding-the-radios-serial-number)
* [Aiming the YouLoop](#aiming-the-youloop)
* [WEFAX frequencies](#wefax-frequencies)
* [NAVTEX stations](#navtex-stations)
* [Home Assistant](#home-assistant)
* [Web UI and API](#web-ui-and-api)
* [Settings, data and logs](#settings-data-and-logs)
* [Testing](#testing)
* [Troubleshooting](#troubleshooting)
* [Unverified without hardware](#unverified-without-hardware)

## Install with Docker Compose

`compose.yaml` is the install. The web port, the data folder and every
setting are in that one file. Until a ready-made image is published, Compose
builds the image from this repository, so the file stays next to the source.

You need a Linux x86-64 host with Docker Engine and the Compose plugin, the
HF+ Discovery on a USB port, and the YouLoop on its HF input.

1. **Turn off USB autosuspend for the radio** on the host (once).
   Autosuspend can stop the HF+ between retunes. For a quick test:

   ```bash
   echo -1 | sudo tee /sys/module/usbcore/parameters/autosuspend
   ```

   To make it permanent for this device only, put this in
   `/etc/udev/rules.d/52-airspyhf.rules`, then replug the radio:

   ```
   ACTION=="add", SUBSYSTEM=="usb", ATTR{idVendor}=="03eb", ATTR{idProduct}=="800c", TEST=="power/control", ATTR{power/control}="on"
   ```

   Laptop power managers such as TLP have their own USB autosuspend setting.
   Exclude `03eb:800c` there too.

2. **Get the files.** The first build fetches Debian packages and the
   libairspyhf source, so it needs internet. After that, nothing does.

   ```bash
   git clone https://github.com/zacs/ha-shortwave_weather.git
   ```
   ```bash
   cd ha-shortwave_weather
   ```

3. **Edit `compose.yaml`.** Two lines are marked `>>>`:

   * **Web port:** `- "8080:8080"`, meaning *port on this machine : port
     in the container*. If 8080 is already used on this machine, change the
     **first** number only, e.g. `- "8090:8080"`. Leave the second at 8080.
   * **Data folder:** `- ./data:/data`. Images, the NAVTEX log, the
     database and settings saved on the Settings page are kept here. Change
     the left side to keep them somewhere else.

   Under `environment:` every setting is listed, commented out, with its
   default. Uncomment one to fix its value:

   ```yaml
       environment:
         DATA_DIR: /data
         TZ: America/Los_Angeles
         NAVTEX_STATIONS: W
   ```

   A setting fixed here shows read-only (*set in compose*) on the Settings
   page. Anything left commented out can be changed on the Settings page
   instead, and is saved in the data folder.

4. **Optional: the Home Assistant token and the web password.** These don't
   go in `compose.yaml`. Enter them on the Settings page, or copy
   `.env.example` to `.env` next to `compose.yaml` and fill them in. `.env`
   is gitignored.

5. **Start it.**

   ```bash
   docker compose up -d --build
   ```

6. Open `http://<host>:8080/`, using the first number of your port line.
   The **Status** page shows the radio state and, under **Schedule**, a
   timeline of what the radio is on, every upcoming switch and broadcast,
   and how the past ones went. Within a few seconds it should say
   *streaming*.

The defaults are WEFAX from NMC Point Reyes on 8682 kHz, plus NAVTEX on
518 kHz during USCG Astoria's (W) slots. Change them on **Settings**, or in
`compose.yaml`.

**Changing `compose.yaml` later.** Run `docker compose up -d` after editing:
Compose recreates the container with the new values. Changes on the Settings
page apply at once.

**Updating.** Pull and rebuild:

```bash
git pull
```
```bash
docker compose up -d --build
```

If `git pull` refuses because you edited `compose.yaml`, set your edits
aside, pull, and put them back:

```bash
git stash
```
```bash
git pull
```
```bash
git stash pop
```

Once an image is published, `compose.yaml` on its own will be the whole
install: its `build: .` line goes and `image:` names the published image.

**How the container reaches the radio.** `compose.yaml` mounts the whole
`/dev/bus/usb` and allows USB character devices (`device_cgroup_rules:
['c 189:* rmw']`). So unplugging, replugging and renumbering keep working
without a restart. Don't map a single `/dev/bus/usb/BBB/DDD` path: it changes
on every replug. If the radio is not found on a host where the cgroup rule
doesn't work (some NAS systems, rootless Docker), use `privileged: true`
instead (commented out in `compose.yaml`).

**Running as a non-root user** (optional). The container runs as root
because libusb must open the device node read-write, and host device nodes
are root-owned unless a udev rule says otherwise. To run as a normal user:

1. Add a udev rule on the host that gives the HF+ to a group, then replug:

   ```
   SUBSYSTEM=="usb", ATTR{idVendor}=="03eb", ATTR{idProduct}=="800c", MODE="0660", GROUP="plugdev"
   ```

2. In `compose.yaml`, add `user: "1000:1000"` and `group_add: ["<gid of
   plugdev on the host>"]`. The gid comes from `getent group plugdev`.
3. Make `./data` writable by that user.

The USB reset that recovers a stuck radio needs the same access.

## Finding the radio's serial number

With one HF+ you don't need the serial: the first one found is used. With
several, or to pin this one:

* **From the app:** the **Status** page shows the device's serial, firmware
  and supported sample rates. The log has a line like
  `Airspy HF device 0x3652A8C82A1B2C3D firmware R5.0.1-CD rates 912k,768k,…`.
* **With `airspyhf_info`.** Stop the app first, because the radio can be open
  in only one program at a time.

  ```bash
  docker compose stop
  ```
  ```bash
  docker compose run --rm marinewx airspyhf_info
  ```
  ```bash
  docker compose start
  ```

  The output looks like this (firmware R5.0.1):

  ```
  AirSpy HF library version: 1.8.1

  S/N: 0x3652A8C82A1B2C3D
  Part ID: 0x00000002
  Firmware Version: R5.0.1-CD
  Available sample rates: 912 kS/s 768 kS/s 650 kS/s 456 kS/s 384 kS/s 228 kS/s 192 kS/s
  ```

  Look for `S/N: 0x…`. Set `SDR_SERIAL` (Settings → Radio, or compose) to
  that value. Upper or lower case and leading zeros don't matter.

## Aiming the YouLoop

A loop is directional: it picks up least from the directions its plane faces
(the nulls). Use them to null out local noise, not to point at the station.

1. On **Status → Schedule**, use **Listen to** to pick the service and
   frequency you want to improve, e.g. NAVTEX on 518 kHz or WEFAX on
   8682 kHz. Set 30 minutes and tick **force**, so the scheduler doesn't
   switch away.
2. Watch the **Signal** panel. Per channel it shows:
   * a big **SNR** number and a meter, updated every second (green above
     15 dB, red below 6 dB);
   * the level and the decoder's state. For WEFAX that is *idle*, *start*,
     *phasing* or *receiving, N lines*; for NAVTEX *searching*, *locked* or
     *receiving WA42*;
   * a **waterfall**, newest row at the top. A WEFAX signal is a band about
     800 Hz wide. NAVTEX is two lines 170 Hz apart, around the channel
     centre.
3. Turn the loop slowly, a few degrees at a time, and wait about 5 s at each
   position: the SNR is averaged over a few seconds. The aim is the highest
   **SNR**, not the highest level. A position that raises the level and
   lowers the SNR is pointing a null away from a noise source.
4. Look at **Whole band** too. It shows the spectrum of the entire capture,
   with the usable part and the channels marked. Wide humps and combs there
   are local noise (switching supplies, LED drivers, chargers). Turning the
   loop's null toward them helps more than anything else.
5. Clear the override when done.

NAVTEX transmits only in its slots: with no signal outside them, SNR reads
low there. WEFAX transmits on a schedule too, so aim during a broadcast.
The **Status → Schedule** timeline lists the station's next products and
the NAVTEX slots, and shows which ones the radio will be tuned for. Its past
rows say what came of each one, so you can compare aims over a few hours.

`LNA` (preamp) and `AGC` are on by default. With strong local stations, try
AGC with threshold `high`, or turn AGC off and use `ATTENUATION`.

## WEFAX frequencies

**Use the assigned (centre) frequency, the one in NOAA's schedules.** A
receiver in USB mode is tuned 1.9 kHz lower: that is the dial (carrier)
frequency. For 8682 kHz assigned, the dial is 8680.1 kHz. This app
demodulates around the assigned frequency itself, so enter 8682.

NMC Point Reyes, per the bundled NOAA schedule (`hfreyes.txt`):

| kHz (assigned) | Hours (UTC) | Typical use |
|---|---|---|
| 4346 | 0140–1608 | night |
| 8682 | all broadcasts | day and night (default) |
| 12786 | all broadcasts | day |
| 17151.2 | all broadcasts | midday, long range |
| 22527 | 1840–2356 | midday, long range |

NOJ Kodiak (Alaska) uses 2054, 4298, 8459 and 12412.5 kHz. The bundled table
also holds the other US stations and the worldwide schedule (NOAA `rfax.pdf`).

* **One frequency all day:** set `WEFAX_FREQS_KHZ`, e.g. `8682`.
* **Several in one plan:** `8682,8459` works when both fit in one capture
  band. They are decoded in parallel at the lowest sample rate that covers
  them. Frequencies that don't fit together are reported and skipped.
* **By time of day:** `WEFAX_SCHEDULE`, e.g.
  `0000-0600=4346;0600-1800=8682;1800-2400=12786` (UTC).
* `WEFAX_STATION` (default `NMC`) names the station whose schedule labels the
  images ("Surface analysis …"). Broadcasts that don't match the schedule
  are labelled "Unknown product". No OCR is done.
* An image is only saved after a start tone. Noise never makes images; a
  fax that fades away is saved as *partial*.

`WEFAX_SCHEDULE_AUTO_UPDATE=true` fetches fresh station schedules from NOAA
once a day. It is off by default: the bundled tables keep everything offline.

## NAVTEX stations

Each NAVTEX station has a letter (B1) and transmits for 10 minutes every 4
hours. The scheduler switches the radio to NAVTEX during the slots of the
letters in `NAVTEX_STATIONS` (± `NAVTEX_MARGIN_MIN`) and does WEFAX the rest
of the time. A NAVTEX message still being received holds the radio up to
`NAVTEX_HOLD_MAX_MIN`.

**Trade-off:** messages from other stations, or outside the followed slots,
are missed while the radio is on WEFAX. Set `MODE=navtex` to listen to NAVTEX
all the time.

**Bundled and verified:** the US Coast Guard stations, from the NWS page
<https://www.weather.gov/marine/uscg_broadcasts> (retrieved 2026-12-08),
518 kHz:

| Letter | Station | Slot starts (UTC) |
|---|---|---|
| W | Astoria, Oregon (default) | 0340 0740 1140 1540 1940 2340 |
| C | San Francisco, California | 0020 0420 0820 1220 1620 2020 |
| Q | Cambria, California | 0240 0640 1040 1440 1840 2240 |
| J | Kodiak, Alaska | 0130 0530 0930 1330 1730 2130 |
| X | Kodiak, Alaska | 0350 0750 1150 1550 1950 2350 |
| O | Honolulu, Hawaii | 0220 0620 1020 1420 1820 2220 |
| V | Guam | 0330 0730 1130 1530 1930 2330 |

The East coast, Gulf and Caribbean stations (A, E, F, G, N, R) are bundled
too. All of
these times match the IMO standard allocation.

**Not verified: Canadian Coast Guard (Tofino, Prince Rupert).** Their
official pages could not be reached while this was built (the Canadian
government site and the USCG NAVCEN site both refused automated access).
They are **not enabled**. Before enabling them, confirm the letters and times
in the CCG publication *Radio Aids to Marine Navigation (Pacific)*. The
letters believed to be in use are:

```yaml
# UNVERIFIED: confirm in CCG "Radio Aids to Marine Navigation (Pacific)" first.
# NAVTEX_STATIONS: WHD          # W Astoria + H Prince Rupert + D Tofino (unverified letters)
# NAVTEX_SLOTS: H=0110,0510,0910,1310,1710,2110;D=0030,0430,0830,1230,1630,2030   # IMO standard times
```

A letter not in the bundled table gets the IMO standard slot (A at 0000,
each next letter 10 minutes later, every 4 hours). It is shown as
**unverified** on **Status**. `NAVTEX_SLOTS` sets any station's times
explicitly, as in `W=0340,0740,1140,1540,1940,2340`; separate stations with
`;`. A `/N` after a time makes that station's slots N minutes long instead of
10, as in `Q=0240,0640,1040,1440,1840,2240/12`.

The **NAVTEX** page lists messages, with repeats merged (same ID within
`NAVTEX_DEDUP_HOURS`; serial 00 also needs matching text). It also has a
**Stations heard** table built from received headers. The message-type names
(B2: A navigational warning, B meteorological warning, D search and rescue,
E forecast, …) come from ITU-R M.540 as published by open sources. They were
not checked against the ITU document itself.

## Home Assistant

The app publishes over Home Assistant's REST API with a long-lived access
token. No integration needs installing in HA.

1. In HA: your profile → **Security** → **Long-lived access tokens** →
   create one. To create the image entity automatically it must belong to an
   **administrator**.
2. On **Settings → Home Assistant**, or in `.env`:

   ```
   HA_URL=http://192.168.1.10:8123
   HA_TOKEN=eyJ...
   ```

   * Use an **IP address**. `homeassistant.local` usually does not resolve
     inside Docker, because mDNS doesn't reach containers.
   * The token is write-only: it never appears in a page, the API or the
     logs.

   **This app's address.** HA fetches each fax image from this app by URL,
   so it needs this app's address on your network, with the port from
   `compose.yaml`, e.g. `http://192.168.1.20:8090`. Nothing is public: it's
   a LAN address. The app can't see that address from inside Docker, so it
   learns it from your browser. The first time you open the web UI by the
   machine's network address (not `localhost`), it remembers that address.
   **Settings → PUBLIC_BASE_URL** shows the address in use. Set it only if HA
   reaches this app by a different address, e.g. through a reverse proxy.
3. Press **Test connection** on Settings.

### What gets published

| Entity / event | State | Attributes / data |
|---|---|---|
| `sensor.marine_status` | e.g. `listening WEFAX`, `receiving fax`, `no_device` | service, frequencies, reason, next switch |
| `sensor.marine_fax_snr` | SNR in dB | — |
| `sensor.marine_fax_last_image` | time the fax started | `image_url`, `page_url`, product, station, frequency, quality, partial |
| `sensor.marine_navtex_last_message` | `WA42: first line…` | `text`, station, type, subject, serial, copies, errors, `url` |
| `sensor.marine_navtex_<station>_<type>` | latest per station and type, e.g. `sensor.marine_navtex_w_met_warning` | as above |
| event `marine_fax_image` | — | fired for each new fax |
| event `marine_navtex_message` | — | fired once per new message (repeats are not re-sent) |

* `HA_NAVTEX_TYPES` (e.g. `ABD`) and `HA_NAVTEX_STATIONS` (e.g. `W`) filter
  what is sent.
* Faxes below `WEFAX_MIN_QUALITY` are not sent, and neither are partial
  ones unless `HA_IMAGE_INCLUDE_PARTIAL`.
* NAVTEX copies noisier than `NAVTEX_MAX_ERROR_RATE` are not sent.
* State is cut to HA's 255 characters. Long message text is cut to stay under
  the 16 KB attribute limit; `url` links to the full message.
* Sensors set over REST disappear from HA when HA restarts. The app sends
  everything again after reconnecting and every `HA_REPUBLISH_S` (60 s).
  They can't be edited in HA's UI, because they have no unique ID.
* While HA is down nothing blocks. Events queue (the newest 200 are kept) and
  are sent when it comes back.
* `HA_ENTITY_PREFIX` (default `marine`) changes the `marine_` prefix.

### The fax image entity

An `image` entity shows the latest fax on dashboards. It is a template image
helper whose URL follows `sensor.marine_fax_last_image`.

**Automatically:** press **Create the fax image entity** on Settings, or set
`HA_CREATE_IMAGE_ENTITY=true` to do it on the first connection. It is created
once. If a helper called `marine fax` already exists, it is left alone. It
appears as `image.marine_fax`. It needs an administrator's token and a Home
Assistant with template image helpers. If it fails, the button's message and
the steps below say what to do.

**By hand, in the UI:** **Settings → Devices & services → Helpers → Create
helper → Template → Image**. Name it `marine fax` and set the URL to:

```
{{ state_attr('sensor.marine_fax_last_image', 'image_url') or 'http://192.168.1.20:8080/latest.png' }}
```

**By hand, in YAML** (`configuration.yaml`, then restart HA):

```yaml
template:
  - image:
      - name: "marine fax"
        url: "{{ state_attr('sensor.marine_fax_last_image', 'image_url') or 'http://192.168.1.20:8080/latest.png' }}"
        verify_ssl: false
```

Each fax has its own URL (`/images/<id>.png`), so the entity updates when a
new one arrives. Those image paths are served without login even when the
web UI has a password (`WEB_PUBLIC_IMAGES=true`), because HA fetches them
without credentials.

### Picture card for the latest fax

```yaml
type: picture-entity
entity: image.marine_fax
name: Latest weather fax
show_state: false
tap_action:
  action: url
  url_path: http://192.168.1.20:8080/
```

Without the image entity, a plain picture card works too:
`type: picture` with `image: http://192.168.1.20:8080/latest.png`.

### Automation: notify on NAVTEX type B and D messages

B is a meteorological warning, D a search-and-rescue or piracy warning. The
event fires once per new message, so repeats don't notify again.

```yaml
alias: NAVTEX warnings to phone
description: New NAVTEX meteorological (B) and search-and-rescue (D) warnings
mode: queued
triggers:
  - trigger: event
    event_type: marine_navtex_message
conditions:
  - condition: template
    value_template: "{{ trigger.event.data.type in ['B', 'D'] }}"
actions:
  - action: notify.mobile_app_your_phone     # your notify service
    data:
      title: "NAVTEX {{ trigger.event.data.message_id }} · {{ trigger.event.data.subject }}"
      message: "{{ trigger.event.data.text | truncate(900) }}"
      data:
        url: "{{ trigger.event.data.url }}"
```

## Web UI and API

| Path | |
|---|---|
| `/` | latest fax, receiving now, image list |
| `/image/{id}` | one fax with its details |
| `/navtex`, `/navtex/{id}` | messages, fragments, stations heard; one message with all its copies |
| `/status` | radio, signal meters, waterfalls, band spectrum, schedule timeline (`?back=0`…`24` hours past, `?hours=3`…`24` ahead), override, workers, storage, HA, errors |
| `/settings` | all settings; HA test and image-entity buttons |
| `/latest.png` | newest complete fax (ETag/Last-Modified; a placeholder until the first one) |
| `/images/{id}.png` | a fax (immutable, cached for a year) |
| `/api/status`, `/api/images`, `/api/navtex` | JSON |
| `/healthz` | 200 while the web server answers and the supervisor's heartbeat is fresh |

Optional basic auth for the whole UI: `WEB_USERNAME` and `WEB_PASSWORD`.
`/healthz` and, by default, the image paths stay public. Form posts must come
from the app's own pages.

**The schedule timeline** on Status is one table, in time order, for the
last 3 hours and the next 6 (choose 0 to 24 hours either way):

| Row | Type | What it says | Frequency | Result |
|---|---|---|---|---|
| **now** | service on air | *automatic*, *override*, or *holding for a reception*, and the rule's reason | current frequencies | |
| **Switch** | service switched to | *automatic* (schedule rules) or *override*, and the reason, e.g. `NAVTEX slot W (Astoria) 1540+10m` | new frequencies | |
| **App started** | service it started on | the rule's reason | frequencies | |
| **Override ends** | | when an override runs out without a change of frequency | | |
| broadcast | WEFAX or NAVTEX | the WEFAX product from the station's published schedule, or a followed NAVTEX station's slot | where it is (was) heard | see below |
| **Radio not receiving** | | the radio was on the plan but delivered no samples, with the radio's reason and for how long | | |
| **App not running** | | a hole in the record (stopped, restarted, power cut) and for how long | | |

Only broadcasts have a result; the other rows say what happened themselves.

What came of a past broadcast:

| Result | Meaning |
|---|---|
| ✓ *received · quality 88*, ✓ *2 messages, 1 new* | decoded; the links open the fax (`/image/…`) or each message (`/navtex/…`) |
| ◐ *partial*, ◐ *fragments only* | a fax cut short, NAVTEX copies without a complete ending, or text with no decodable header |
| ✓ *received, processing* | decoded, being post-processed (a minute or so) |
| ✗ *nothing received* / *nothing heard* | the radio was on the right frequency and delivering samples, and nothing was decoded. Usually no signal (aim, propagation, or the station not transmitting). For a fax: no start tone within 3 minutes of its time. *(on it 4 of 10 min)*: the part of a NAVTEX slot it heard |
| ✗ *radio not receiving* | the radio was on it but delivered no samples (device unplugged, capture restarting) |
| – *missed the start: …* | a fax can only be received from its start tone; the radio got to it later (after a switch, or the app starting), even by a few seconds |
| – *radio on …* | the plan had the radio elsewhere |
| – *app not running* | |
| ● *listening* / *receiving* | on air now: one fax at most (waiting for its start tone, or being received) and the NAVTEX slot under way |

Faxes and NAVTEX messages that fit no scheduled broadcast (another station,
a station you don't follow, a message outside its slot) get rows of their
own. A future broadcast the plan will miss says *will be missed: radio on …*.

Past rows come from a log of what the radio was on and whether it was
delivering samples, checked every second and written to the database on
each change and once a minute (kept 30 days; lost if the database is ever
rebuilt).
Future switches are predicted with the same rules the scheduler uses live. A
switch can wait while a fax or message is still being received
(`MAX_IMAGE_MINUTES`, `NAVTEX_HOLD_MAX_MIN`). `/api/status` has the same rows
under `schedule.timeline`, each past one with `"past": true` and a `result`
(`status`: `ok`, `partial`, `fail`, `skip`, `none` or `live`, `text`, and
`links`).

`/healthz`, and so Docker's health status, does **not** depend on the radio.
No SDR, no signal or a quiet band is normal on HF and a restart would not
fix it. Radio state is shown separately on `/status` and in
`sensor.marine_status`.

## Settings, data and logs

* **Precedence:** environment (compose or `.env`) > saved on Settings >
  default. Fields set in the environment show as read-only ("set in compose").
  `compose.yaml` lists every setting, commented out, with its default and
  meaning. An invalid value is logged, replaced by its default and listed on
  `/status`.
* **Data** lives in `./data` (`/data` in the container):
  * `wefax/YYYY/MM/DD/<id>.png` and a `.json` sidecar per fax;
  * `navtex/YYYY-MM-DD.jsonl`, every copy as heard;
  * `db/marine.sqlite`, an index rebuilt from those files if it is ever
    corrupt;
  * `settings.json`, settings saved on Settings.

  Retention removes data older than `RETENTION_DAYS` and keeps images under
  `RETENTION_MAX_GB`. Below `MIN_FREE_DISK_MB` free, decoding continues but
  nothing is saved.
* **Logs:** `docker compose logs -f`. One line per event; repeated errors are
  summarised. Docker rotates them (3 × 10 MB).
* **Updating:** `git pull && docker compose up -d --build`. Data and saved
  settings are kept.

## Testing

Everything runs in Docker:

```bash
make test
```

This builds the image's test stage and runs the whole suite inside it (about
two minutes).

* WEFAX encode → decode round trips with noise, ±50 Hz offset, ±20 ppm clock
  error, fades and dropouts.
* NAVTEX encode → decode with noise, offset, clock error, fades and error
  bursts; header parsing, dedup and merge.
* 30 minutes of pure noise must give no image and no NAVTEX message.
* Scheduler on a fake clock: slots, holds, overrides, every `MODE`/`PRIORITY`
  combination and plan packing.
* A fake `airspyhf_rx` that streams, stalls, exits, crashes, writes garbage
  or never appears. Capture must recover and the web server stay up.
* USB reset, hot-plug and unplug mid-image (a partial is saved).
* Home Assistant against a mock server: states, events, 401, timeouts, HA
  down then back, image-entity creation, and the token never logged.
* A short soak run, and the DSP's CPU cost per plan.

```bash
make soak
```

This runs the app for an hour on a synthetic source. It switches plans every
3 minutes and SIGKILLs the radio worker and post-processing at random. It
then checks that memory and file descriptors stay flat, the web server
answers throughout and shutdown is clean. `SOAK_S=600 make soak` gives a
shorter run. The report goes to `soak/soak-report.json`.

Measured with `make soak` on the release code (one hour; 19 plan switches; 9
radio-worker kills, each followed by a restart; 11 faxes and 26 NAVTEX
copies decoded). The main process stayed at 117.2 MB from the first minute
to the last. It held 17 file descriptors and 4 threads, and no zombies
appeared. `/healthz` never failed and its slowest reply took 48 ms. The
whole app averaged 3.1 % of one core. SIGTERM exited cleanly in 0.7 s and
left no processes behind.

**Playing a recording instead of the radio:** set `SDR_SOURCE`:

* `file:/data/rec_8672000Hz_192000sps.cf32`: raw I/Q as `airspyhf_rx -r`
  writes it. Record one with the app stopped:

  ```bash
  docker compose run --rm marinewx airspyhf_rx -r /data/rec_8672000Hz_192000sps.cf32 -f 8.672 -a 192000 -n 23040000
  ```
* `file:/data/SDRSharp_..._518000Hz_IQ.wav`: an I/Q WAV. The centre frequency
  comes from the name or `?center_khz=`.
* `file:/data/fax.wav?dial_khz=8680.1`: audio from any receiver in USB mode,
  mono WAV. The dial frequency is required.

Add `&speed=max` to run faster than real time, or `&loop=1` to repeat. A
file can't retune, so only targets inside its band are decoded.
`SDR_SOURCE=synthetic` generates test signals for whatever the scheduler
asks for.

## Troubleshooting

| Symptom | Likely cause | What to do |
|---|---|---|
| Status says `no_device` | Radio not visible in the container | Check `lsusb` on the host shows `03eb:800c`; check `compose.yaml` mounts `/dev/bus/usb` with the cgroup rule; try `privileged: true` |
| `device with serial … not found` | `SDR_SERIAL` doesn't match | Clear it, or copy the serial from Status |
| Streams, then stops after minutes or hours | USB autosuspend or power | Turn off autosuspend (setup step 3); use a powered hub or a short cable; Status shows restarts and USB resets |
| `usb_resets` keeps rising | Radio wedged, cable or power | Replug; try another port (not a front-panel one); check `dmesg` on the host |
| Streaming but SNR near 0 everywhere | No antenna, or local noise | Check the YouLoop connection; look at Whole band for noise humps; move the loop away from the computer |
| NAVTEX never decodes | Wrong slots, or out of range at that hour | Check the slot table on Status; try `MODE=navtex` for a day; Stations heard shows what you can receive |
| Faxes are slanted | SDR clock error | Add the image page's *Clock error (phasing)* to `CLOCK_PPM` |
| Fax shifted sideways | Phasing signal too weak to find, so it was received unaligned | Usually one image; if it is frequent, improve SNR (aim, frequency) |
| A broadcast is missing | Joined after its start tone (e.g. right after a NAVTEX slot) | By design: without a start tone nothing is saved, so noise never makes images |
| Many *partial* faxes | Fading | Try another frequency for that time of day (`WEFAX_SCHEDULE`); lower `MIN_SNR_DB` a little |
| "Unknown product" labels | No schedule match | Set `WEFAX_STATION`; schedules change, see `WEFAX_SCHEDULE_AUTO_UPDATE` |
| HA test: cannot connect | Name doesn't resolve in Docker, firewall, https | Use the IP address in `HA_URL`; for https with a self-signed certificate set `HA_VERIFY_SSL=false` |
| HA test: 401 | Token wrong or revoked | Create a new long-lived token |
| Image entity: forbidden (403) | Token isn't an administrator's | Use an admin's token once, or create the helper by hand |
| HA image entity shows nothing | HA can't fetch the image | Settings → `PUBLIC_BASE_URL` shows the address in use. Open `<that address>/latest.png` from the HA host. If it fails, set `PUBLIC_BASE_URL` to an address HA can reach |
| Status → Home Assistant: "This app's address isn't known yet" | The web UI was only opened via `localhost` | Open it once from another device by the machine's IP, or set `PUBLIC_BASE_URL` |
| Sensors vanish after an HA restart | Expected for REST states | They come back within `HA_REPUBLISH_S` |
| `docker compose up`: `Bind for 0.0.0.0:8080 failed: port is already allocated` | Another program or container uses port 8080 on this machine | In `compose.yaml` change the port line to e.g. `- "8090:8080"` (first number only) and run `docker compose up -d`. Use the new port in the browser. To see what holds 8080: `docker ps --filter publish=8080` or `sudo ss -ltnp 'sport = :8080'` |
| Container unhealthy | Web server or supervisor stuck | `docker compose logs`; a restart is automatic (`unless-stopped` plus the healthcheck); report it |
| Settings field greyed out | Set in `compose.yaml` or `.env` | Change it there and run `docker compose up -d` |
| Status: "Free disk space is below … MB" | Below `MIN_FREE_DISK_MB`; decoding continues, nothing is saved | Free space, or lower `RETENTION_DAYS`/`RETENTION_MAX_GB` |

## Unverified without hardware

This was built without an HF+ Discovery. These parts were tested **only** on
synthetic signals, recordings made by the built-in encoders, NOAA chart
images run through the encoder, a fake `airspyhf_rx`, mocked sysfs and USB
ioctls, and a mock Home Assistant:

* the real `airspyhf_rx` against a real device. Its options (`-r stdout -s -f
  -a -g -l -t -m`) and its stdout signal message were checked against the
  pinned source, not run;
* releasing and re-opening the real device on every retune, and the
  `USBDEVFS_RESET` recovery;
* unplug and replug of the real device, and USB autosuspend;
* real sample rates from the firmware, the usable bandwidth (assumed 80 % of
  the rate), the DC spike and the 10 kHz tune offset;
* the HF+'s clock error and the slant it causes;
* every decoder on real off-air signals: real fading, interference,
  transmitter quirks and phasing;
* NAVTEX slot timing for Astoria as actually transmitted;
* CPU use with the real capture process (DSP measured at under 6 % of one
  core even for the worst plan);
* Home Assistant itself: the REST calls and the template image config flow
  follow HA's source, but ran against a mock.

### Checklist for the real radio

Do these in order and note the results. Each step says what "good" looks
like.

1. **Device seen.** Plug in the HF+ and run `lsusb` on the host: expect
   `03eb:800c`. Then run `docker compose run --rm marinewx airspyhf_info`:
   expect `S/N: 0x…`, a firmware version and a list of sample rates.
   (Seen on one device with firmware R5.0.1-CD: 912, 768, 650, 456, 384, 228
   and 192 kS/s. The app picks the lowest rate that covers the plan, and all
   seven decode in tests.)
2. **Streaming.** `docker compose up -d`, open Status. Within 10 s you
   should see:
   * state *streaming*;
   * the device's serial and rates;
   * on the *Capture* line, no samples dropped.
3. **CPU.** Run `docker stats marinewx` for a minute: expect well under one
   core. Note the figure.
4. **Band shape.** Override WEFAX 8682 at the lowest rate. On Status → Whole
   band, note where the spectrum rolls off and where the DC spike is.
   * If the usable band is narrower than the shaded part, lower
     `USABLE_BW_FRACTION`.
   * If the spike lands on a channel, raise `TUNE_OFFSET_HZ`.
5. **Aim the loop** (see above) and note the best SNR on 518 kHz in an
   Astoria slot (e.g. 1540 UTC) and on 8682 kHz in a broadcast.
6. **Retune endurance.** Force overrides between NAVTEX 518 and WEFAX 8682
   every few minutes for an hour, or set `NAVTEX_MARGIN_MIN=0` and let it run
   a day. On Status → Capture, *starts* should go up by one per switch, and
   *failures* and *USB resets* should stay at 0.
7. **Unplug and replug** while streaming, mid-fax if you can. Status should
   show *no device*. After replugging, *streaming* within a few seconds, and
   the interrupted fax saved as partial.
8. **First real fax.** Wait for a WEFAX broadcast that the Status →
   Schedule timeline shows with a frequency (not *will be missed*).
   * Expect *receiving*, then a saved image labelled from the schedule, and
     a ✓ with a link on that broadcast's row afterwards.
   * Note *Clock error (phasing)* on the image page over a few images. If it
     is steady (e.g. +1.5 ppm), add it to `CLOCK_PPM`, so faxes joined after
     phasing are straight too.
9. **Overnight.** Leave it a night. Expect no images made of noise. Every
   saved image should be a real chart, complete or partial.
10. **First real NAVTEX.** In an Astoria slot, expect a message with a `W…`
    ID on the NAVTEX page. Check that the type names (B2) match the text
    (e.g. B for gale warnings), and that W appears in Stations heard. After
    the slot, its timeline row says ✓ with links, or ✗ *nothing heard*:
    then aim (see above) and watch the next slot.
11. **Canadian stations** (optional). Confirm the letters and times as
    described in [NAVTEX stations](#navtex-stations), then enable them.
12. **Home Assistant.**
    * Test connection, then create the image entity.
    * Check `sensor.marine_*` and `image.marine_fax` update.
    * Fire a test with the automation above (or wait for a B/D message).
    * Restart HA: the sensors should come back within a minute.
13. **A week unattended.** Check Status → Workers: restarts, disabled
    workers, errors. The app's memory (`docker stats`) should be flat.
