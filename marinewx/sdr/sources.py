"""IQ sources: airspyhf_rx child process, recorded file, synthetic signals.

Every source has the same small interface used by the radio worker:
`probe()` (device info and sample rates), `start(plan)`, `read(timeout)`,
`stop()`, plus `exited`, `last_data_mono` and `status()`.
"""

from __future__ import annotations

import json
import logging
import math
import os
import queue
import re
import signal
import subprocess
import threading
import time
from collections import deque
from urllib.parse import parse_qs

import numpy as np

from ..clock import Clock
from ..plan import Plan
from . import usb

log = logging.getLogger("sdr")

# Used only by the synthetic source, and by the planner until a real device
# has reported its own rates. These are what an HF+ Discovery with firmware
# R5.0.1-CD reports (airspyhf_info, library 1.8.1).
DEFAULT_RATES = [192000.0, 228000.0, 384000.0, 456000.0, 650000.0, 768000.0, 912000.0]


class NoDevice(Exception):
    """No radio present: poll, don't back off."""


class SourceError(Exception):
    """The source failed to start or run."""


SAMPLE_LIMIT = 100.0  # libairspyhf scales samples to about ±1; anything far beyond is corruption


def sanitize(x: np.ndarray) -> np.ndarray:
    """Garbage in the stream (NaN, Inf, absurd values) must never poison stateful
    filters: zero the non-finite values and clip the rest. One pass when clean."""
    if not len(x):
        return x
    v = x.view(np.float32)
    m = np.max(np.abs(v))
    if not m <= SAMPLE_LIMIT:  # also true for NaN
        v = np.nan_to_num(v, nan=0.0, posinf=0.0, neginf=0.0)
        np.clip(v, -SAMPLE_LIMIT, SAMPLE_LIMIT, out=v)
        x = v.view(np.complex64)
    return x


# ------------------------------------------------------------------ process capture
class ProcessCapture:
    """Run a command that writes interleaved float32 I/Q to stdout.

    stdout and stderr are separate pipes, each read by its own thread. After
    stop() sends SIGINT, every byte read is discarded (airspyhf_rx prints
    "Caught signal N" to stdout).
    """

    def __init__(self, argv: list[str], clock: Clock, queue_max: int = 48, read_bytes: int = 1 << 18) -> None:
        self.argv = argv
        self.clock = clock
        self.q: queue.Queue = queue.Queue(maxsize=queue_max)
        self.read_bytes = read_bytes
        self.proc: subprocess.Popen | None = None
        self.stopping = threading.Event()
        self.dropped_samples = 0
        self.samples = 0
        self.last_data_mono: float | None = None
        self.started_mono = clock.monotonic()
        self.stderr_tail: deque = deque(maxlen=20)
        self._threads: list[threading.Thread] = []
        self.eof = False
        self.discarded_bytes = 0

    def start(self) -> None:
        try:
            self.proc = subprocess.Popen(self.argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                         stderr=subprocess.PIPE, bufsize=0, start_new_session=True,
                                         close_fds=True)
        except OSError as e:
            raise SourceError(f"cannot run {self.argv[0]}: {e}") from e
        self.started_mono = self.clock.monotonic()
        for target, name in ((self._read_stdout, "iq-reader"), (self._read_stderr, "stderr-reader")):
            t = threading.Thread(target=target, name=name, daemon=True)
            t.start()
            self._threads.append(t)

    def _read_stdout(self) -> None:
        fd = self.proc.stdout.fileno()
        rem = b""
        while True:
            try:
                data = os.read(fd, self.read_bytes)
            except OSError:
                break
            if not data:
                break
            if self.stopping.is_set():
                self.discarded_bytes += len(data)  # discard: may contain "Caught signal N"
                continue
            data = rem + data
            n = len(data) // 8 * 8  # keep (I,Q) float32 pairs aligned across reads
            rem = data[n:]
            if not n:
                continue
            x = sanitize(np.frombuffer(data[:n], dtype=np.float32).view(np.complex64).copy())
            self.last_data_mono = self.clock.monotonic()
            self.samples += len(x)
            try:
                self.q.put_nowait((x, self.clock.time()))
            except queue.Full:
                self.dropped_samples += len(x)
        self.eof = True

    def _read_stderr(self) -> None:
        f = self.proc.stderr
        while True:
            try:
                line = f.readline()
            except (OSError, ValueError):
                break
            if not line:
                break
            text = line.decode("utf-8", "replace").rstrip()
            if text:
                self.stderr_tail.append(text)
                log.info("%s: %s", os.path.basename(self.argv[0]), text)

    def read(self, timeout: float) -> tuple[np.ndarray | None, float | None]:
        try:
            return self.q.get(timeout=timeout)
        except queue.Empty:
            return None, None

    @property
    def exited(self) -> bool:
        return self.proc is None or self.proc.poll() is not None

    @property
    def returncode(self) -> int | None:
        return None if self.proc is None else self.proc.poll()

    def stop(self, sigint_wait_s: float = 3.0) -> None:
        self.stopping.set()
        p = self.proc
        if p is None:
            return
        if p.poll() is None:
            try:
                p.send_signal(signal.SIGINT)
            except OSError:
                pass
            try:
                p.wait(timeout=sigint_wait_s)
            except subprocess.TimeoutExpired:
                log.warning("%s ignored SIGINT for %.0fs; killing", os.path.basename(self.argv[0]), sigint_wait_s)
                try:
                    os.killpg(p.pid, signal.SIGKILL)
                except OSError:
                    pass
                try:
                    p.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    log.error("child %d did not die after SIGKILL", p.pid)
        for s in (p.stdout, p.stderr):
            try:
                s.close()
            except Exception:
                pass
        for t in self._threads:
            t.join(timeout=2)
        while not self.q.empty():
            try:
                self.q.get_nowait()
            except queue.Empty:
                break


# ------------------------------------------------------------------ airspyhf
def parse_info(text: str) -> list[dict]:
    devices: list[dict] = []
    cur: dict | None = None
    for line in text.splitlines():
        m = re.match(r"\s*S/N:\s*0x([0-9A-Fa-f]+)", line)
        if m:
            cur = {"serial": "0x" + m.group(1).upper().zfill(16), "rates": []}
            devices.append(cur)
            continue
        if cur is None:
            continue
        m = re.match(r"\s*Firmware Version:\s*(.+)", line)
        if m:
            cur["firmware"] = m.group(1).strip()
        m = re.match(r"\s*Part ID:\s*(\S+)", line)
        if m:
            cur["part_id"] = m.group(1)
        if "sample rate" in line.lower():
            cur["rates"] = [float(r) * 1000 for r in re.findall(r"(\d+(?:\.\d+)?)\s*kS/s", line)]
    return devices


class AirspyHFSource:
    kind = "airspyhf"

    def __init__(self, cfg, clock: Clock) -> None:
        self.cfg = cfg
        self.clock = clock
        self.rx_bin = os.environ.get("MARINEWX_AIRSPYHF_RX", "airspyhf_rx")
        self.info_bin = os.environ.get("MARINEWX_AIRSPYHF_INFO", "airspyhf_info")
        self.cap: ProcessCapture | None = None
        self.device: dict | None = None
        self.devices: list[dict] = []
        self.plan: Plan | None = None

    def present(self) -> bool | None:
        """True/False from sysfs, None if sysfs cannot tell."""
        devs = usb.find_devices()
        if devs is None:
            return None
        return usb.select(devs, self.cfg.SDR_SERIAL or None) is not None

    def probe(self, timeout: float = 10.0) -> dict:
        if self.present() is False:
            raise NoDevice("no Airspy HF+ (03eb:800c) on USB" +
                           (f" with serial {self.cfg.SDR_SERIAL}" if self.cfg.SDR_SERIAL else ""))
        argv = [self.info_bin]
        try:
            r = subprocess.run(argv, capture_output=True, timeout=timeout)
        except subprocess.TimeoutExpired as e:
            raise SourceError("airspyhf_info timed out") from e
        except OSError as e:
            raise SourceError(f"cannot run {self.info_bin}: {e}") from e
        out = r.stdout.decode("utf-8", "replace")
        err = r.stderr.decode("utf-8", "replace").strip()
        self.devices = parse_info(out)
        if not self.devices:
            if "No devices" in err or "No devices" in out:
                raise NoDevice("airspyhf_info: no devices attached")
            raise SourceError(f"airspyhf_info found no device ({err[:200] or 'no output'})")
        for d in self.devices:
            log.info("Airspy HF device %s firmware %s rates %s", d["serial"], d.get("firmware"),
                     ",".join(f"{r / 1000:g}k" for r in d["rates"]))
        serial = self.cfg.SDR_SERIAL
        self.device = next((d for d in self.devices if not serial or d["serial"] == serial), None)
        if self.device is None:
            raise NoDevice(f"device with serial {serial} not found (have {[d['serial'] for d in self.devices]})")
        if not self.device["rates"]:
            raise SourceError("device reported no sample rates")
        return self.device

    def rates(self) -> list[float]:
        return list(self.device["rates"]) if self.device else []

    def argv(self, plan: Plan) -> list[str]:
        c = self.cfg
        a = [self.rx_bin, "-r", "stdout", "-f", f"{plan.center_hz / 1e6:.6f}", "-a", str(int(plan.sample_rate)),
             "-g", "on" if c.AGC else "off", "-m", "on" if c.LNA else "off"]
        if c.AGC:
            a += ["-l", c.AGC_THRESHOLD]
        else:
            a += ["-t", str(c.ATTENUATION)]
        serial = c.SDR_SERIAL or (self.device or {}).get("serial")
        if serial:
            a += ["-s", serial]
        return a

    def start(self, plan: Plan) -> None:
        self.plan = plan
        self.cap = ProcessCapture(self.argv(plan), self.clock)
        log.info("starting capture: %s", " ".join(self.cap.argv))
        self.cap.start()

    def read(self, timeout: float):
        return self.cap.read(timeout) if self.cap else (None, None)

    @property
    def exited(self) -> bool:
        return self.cap is None or self.cap.exited

    @property
    def last_data_mono(self) -> float | None:
        return self.cap.last_data_mono if self.cap else None

    def stop(self) -> None:
        if self.cap:
            self.cap.stop()
            log.info("capture stopped (exit %s, %d samples, %d dropped)", self.cap.returncode, self.cap.samples,
                     self.cap.dropped_samples)
        self.cap = None

    def status(self) -> dict:
        s = {"kind": self.kind, "device": self.device, "devices": self.devices}
        if self.cap:
            s.update({"running": not self.cap.exited, "returncode": self.cap.returncode,
                      "samples": self.cap.samples, "dropped_samples": self.cap.dropped_samples,
                      "stderr_tail": list(self.cap.stderr_tail)[-8:], "argv": self.cap.argv})
        return s

    def usb_reset(self) -> bool:
        devs = usb.find_devices() or []
        d = usb.select(devs, self.cfg.SDR_SERIAL or (self.device or {}).get("serial"))
        return usb.reset(d) if d else False


# ------------------------------------------------------------------ file
WAV_MAX_UNMAPPED = 256 * 1024 * 1024  # 24-bit WAV can't be memory-mapped: read whole only up to this


class _Cf32Reader:
    """Raw interleaved float32 I/Q."""
    kind = "cf32"

    def __init__(self, path: str) -> None:
        self.f = open(path, "rb")

    def read(self, n: int) -> np.ndarray:
        data = self.f.read(n * 8)
        return np.frombuffer(data[: len(data) // 8 * 8], dtype=np.float32).view(np.complex64).copy()

    def rewind(self) -> None:
        self.f.seek(0)

    def close(self) -> None:
        self.f.close()


def read_wav(path: str):
    """(rate, frames) of a PCM or float WAV, memory-mapped when possible."""
    from scipy.io import wavfile
    try:
        try:
            rate, data = wavfile.read(path, mmap=True)
        except ValueError:  # e.g. 24-bit samples can't be mapped
            if os.path.getsize(path) > WAV_MAX_UNMAPPED:
                raise SourceError(f"{path}: this WAV format can't be streamed; convert it to 16-bit PCM") from None
            rate, data = wavfile.read(path)
    except SourceError:
        raise
    except Exception as e:
        raise SourceError(f"{path}: not a readable WAV file ({type(e).__name__}: {e})") from None
    if data.ndim == 1:
        data = data[:, None]
    return float(rate), data


class _WavReader:
    """WAV recordings. Two channels are I/Q (left = I, unless `swap_iq=1`).
    One channel (or `audio=1`) is the audio of a receiver in USB mode: it is
    turned into complex baseband by a quarter-rate shift and a low-pass, so an
    audio tone at f Hz lands at RF dial + f, with the centre at dial + rate/4."""

    def __init__(self, data: np.ndarray, rate: float, audio: bool, swap: bool) -> None:
        from ..dsp.channelizer import FirDecimator, design_lowpass
        self.data = data
        self.pos = 0
        self.audio = audio
        self.swap = swap
        self.kind = "wav-audio" if audio else "wav-iq"
        dt = data.dtype
        if dt.kind == "u":
            self.offset, self.scale = 2.0 ** (dt.itemsize * 8 - 1), 2.0 ** -(dt.itemsize * 8 - 1)
        elif dt.kind == "i":
            self.offset, self.scale = 0.0, 2.0 ** -(dt.itemsize * 8 - 1)
        else:
            self.offset, self.scale = 0.0, 1.0
        self.n = 0  # samples shifted so far (phase of the quarter-rate mixer)
        if audio:
            self.lpf = FirDecimator(design_lowpass(rate, 0.21 * rate, 0.27 * rate, 60.0), 1)

    def read(self, n: int) -> np.ndarray:
        blk = self.data[self.pos: self.pos + n]
        self.pos += len(blk)
        if not len(blk):
            return np.zeros(0, dtype=np.complex64)
        v = (np.asarray(blk, dtype=np.float32) - self.offset) * self.scale
        if not self.audio:
            i, q = (v[:, 1], v[:, 0]) if self.swap else (v[:, 0], v[:, 1] if v.shape[1] > 1 else 0 * v[:, 0])
            x = np.empty(len(v), dtype=np.complex64)
            x.real, x.imag = i, q
            return x
        rot = np.array([1, -1j, -1, 1j], dtype=np.complex64)  # exp(-j*pi/2*n): shift by -rate/4
        x = v[:, 0] * rot[(self.n + np.arange(len(v))) % 4]
        self.n = (self.n + len(v)) % 4
        return self.lpf.process(x.astype(np.complex64))

    def rewind(self) -> None:
        self.pos = 0

    def close(self) -> None:
        self.data = None


class FileSource:
    """A recording, played back as if it were the radio. A file can't retune:
    the scheduler's targets are fitted into its fixed band.

    * `.cf32`: raw interleaved float32 I/Q, as `airspyhf_rx -r file.cf32`
      writes it. Tuning comes from the options (`?center_khz=8672&rate=192000`),
      else from `<file>.json` ({"center_hz": ..., "sample_rate": ...}), else
      from a name like `..._<center>Hz_<rate>sps...`.
    * `.wav` with two channels: I/Q. The rate comes from the header; the centre
      from `?center_khz=`, `<file>.json` or a name containing `_<n>Hz` or
      `_<n>kHz` (as SDR# and SDRuno name their recordings). `swap_iq=1` if I
      and Q are the other way round.
    * `.wav` with one channel (or `audio=1`): audio from a receiver in USB
      mode. Needs the dial frequency: `?dial_khz=8680.1` (WEFAX: assigned
      frequency − 1.9 kHz, so the fax is centred at 1900 Hz audio).

    Other options: `speed=max` (no real-time pacing) and `loop=1`.
    """
    kind = "file"

    def __init__(self, spec: str, clock: Clock) -> None:
        path, _, q = spec[len("file:"):].partition("?")
        self.path = path
        opts = {k: v[-1] for k, v in parse_qs(q).items()}
        self.speed_max = opts.get("speed") == "max"
        self.loop = opts.get("loop") in ("1", "true", "yes")
        self.clock = clock
        self.opts = opts
        self.is_wav = path.lower().endswith(".wav")
        self.format = "wav" if self.is_wav else "cf32"
        try:
            self.center_hz, self.rate = self._tuning()
            self.error = None
        except SourceError as e:  # reported by probe(): a bad setting must not kill the worker
            self.center_hz, self.rate, self.error = 0.0, 0.0, str(e)
        self.reader = None
        self.ended = False
        self.last_data_mono: float | None = None
        self.samples = 0
        self.t0_wall = 0.0
        self.t0_mono = 0.0

    def _sidecar(self) -> dict | None:
        side = self.path + ".json"
        if os.path.exists(side):
            try:
                with open(side) as f:
                    return json.load(f)
            except (OSError, ValueError) as e:
                raise SourceError(f"{side}: {e}") from None
        return None

    def _opt_hz(self, name: str) -> float | None:
        if name + "_khz" not in self.opts:
            return None
        try:
            return float(self.opts[name + "_khz"]) * 1000
        except ValueError:
            raise SourceError(f"bad file option {name}_khz={self.opts[name + '_khz']!r}") from None

    def _tuning(self) -> tuple[float, float]:
        if self.is_wav:
            return self._wav_tuning()
        if "center_khz" in self.opts and "rate" in self.opts:
            try:
                return float(self.opts["center_khz"]) * 1000, float(self.opts["rate"])
            except ValueError as e:
                raise SourceError(f"bad file options: {e}") from e
        m = self._sidecar()
        if m is not None:
            return float(m["center_hz"]), float(m["sample_rate"])
        m = re.search(r"_(\d+(?:\.\d+)?)Hz_(\d+)sps", os.path.basename(self.path))
        if m:
            return float(m.group(1)), float(m.group(2))
        raise SourceError(f"{self.path}: no tuning metadata (add {os.path.basename(self.path)}.json)")

    def _wav_tuning(self) -> tuple[float, float]:
        if not os.path.exists(self.path):
            return 0.0, 0.0  # probe() reports the missing file
        rate, data = read_wav(self.path)
        self.channels = data.shape[1]
        self.audio = self.channels == 1 or self.opts.get("audio") in ("1", "true", "yes")
        del data
        side = self._sidecar() or {}
        if self.audio:
            if rate < 8000:
                raise SourceError(f"{self.path}: audio at {rate:g} Hz is too slow; record at 8 kHz or more")
            dial = self._opt_hz("dial") or side.get("dial_hz")
            if not dial:
                raise SourceError(f"{self.path}: USB audio needs the dial frequency, e.g. ?dial_khz=8680.1")
            self.format = "wav-audio"
            return float(dial) + rate / 4, rate
        self.format = "wav-iq"
        center = self._opt_hz("center") or side.get("center_hz")
        if not center:
            name = os.path.basename(self.path)
            m = re.search(r"_(\d+(?:\.\d+)?)(k?)Hz(?![a-z])", name, re.IGNORECASE)
            if m:
                center = float(m.group(1)) * (1000 if m.group(2).lower() == "k" else 1)
        if not center:
            raise SourceError(f"{self.path}: no centre frequency (add ?center_khz=… or a name like rec_518000Hz.wav)")
        return float(center), rate

    def probe(self, timeout: float = 0) -> dict:
        if not os.path.exists(self.path):
            raise NoDevice(f"file {self.path} not found")
        if self.error:
            raise SourceError(self.error)
        return {"serial": None, "rates": [self.rate], "file": self.path}

    def rates(self) -> list[float]:
        return [self.rate]

    @property
    def fixed_tuning(self) -> tuple[float, float] | None:
        return None if self.error or not self.rate else (self.center_hz, self.rate)

    def _open(self):
        if not self.is_wav:
            return _Cf32Reader(self.path)
        rate, data = read_wav(self.path)
        return _WavReader(data, rate, self.audio, self.opts.get("swap_iq") in ("1", "true", "yes"))

    def start(self, plan: Plan) -> None:
        try:
            self.reader = self._open()
        except OSError as e:
            raise SourceError(str(e)) from e
        self.ended = False
        self.samples = 0
        self.t0_wall = self.clock.time()
        self.t0_mono = self.clock.monotonic()

    def read(self, timeout: float):
        if self.reader is None or self.ended:
            time.sleep(min(timeout, 0.05))
            return None, None
        n = int(self.rate * 0.1)
        if not self.speed_max:
            due = self.t0_mono + self.samples / self.rate
            wait = due - self.clock.monotonic()
            if wait > 0:
                time.sleep(min(wait, timeout))
                if due > self.clock.monotonic():
                    return None, None
        x = self.reader.read(n)
        if not len(x):
            if self.loop:
                self.reader.rewind()
                return None, None
            self.ended = True
            return None, None
        x = sanitize(x)
        self.samples += len(x)
        self.last_data_mono = self.clock.monotonic()
        return x, self.t0_wall + self.samples / self.rate

    @property
    def exited(self) -> bool:
        return False  # the end of a file is not a fault: it just stops delivering

    def stop(self) -> None:
        if self.reader:
            self.reader.close()
        self.reader = None

    def status(self) -> dict:
        return {"kind": self.kind, "file": self.path, "format": self.format, "center_hz": self.center_hz,
                "sample_rate": self.rate, "ended": self.ended, "samples": self.samples}


# ------------------------------------------------------------------ synthetic
class _Emitter:
    """A repeating program of instantaneous frequency (Hz) at a low rate."""

    def __init__(self, dev: np.ndarray, fs_low: float, offset_hz: float, amp: float, gap_s: float) -> None:
        self.dev = np.concatenate((dev, np.full(int(gap_s * fs_low), np.nan)))
        self.fs_low = fs_low
        self.offset_hz = offset_hz
        self.amp = amp
        self.phase = 0.0

    def block(self, t: np.ndarray, fs: float) -> np.ndarray:
        idx = (np.floor(t * self.fs_low).astype(np.int64)) % len(self.dev)
        d = self.dev[idx]
        on = ~np.isnan(d)
        f = np.where(on, d, 0.0) + self.offset_hz
        ph = self.phase + 2 * math.pi * np.cumsum(f) / fs
        self.phase = float(ph[-1] % (2 * math.pi))
        return np.where(on, self.amp, 0.0) * np.exp(1j * ph)


class SyntheticSource:
    """Generated signals for every channel of the plan, in real time.

    WEFAX channels carry a test chart (start tone, phasing, 240 lines, stop),
    then a minute of silence, repeating. NAVTEX channels carry a test message
    every two minutes. Options: `synthetic:speed=max` runs as fast as possible.
    """
    kind = "synthetic"

    def __init__(self, spec: str, clock: Clock, snr_db: float = 20.0) -> None:
        opts = dict(p.split("=", 1) for p in spec.partition(":")[2].split(",") if "=" in p)
        self.speed_max = opts.get("speed") == "max"
        self.clock = clock
        self.snr_db = float(opts.get("snr", snr_db))
        self.plan: Plan | None = None
        self.emitters: list[_Emitter] = []
        self.samples = 0
        self.last_data_mono: float | None = None
        self.rng = np.random.default_rng(int(opts.get("seed", 1)))
        self.t0_wall = 0.0
        self.t0_mono = 0.0

    def probe(self, timeout: float = 0) -> dict:
        return {"serial": "synthetic", "rates": DEFAULT_RATES}

    def rates(self) -> list[float]:
        return list(DEFAULT_RATES)

    def start(self, plan: Plan) -> None:
        from ..navtex import encoder as NE
        from ..wefax import encoder as WE
        self.plan = plan
        self.emitters = []
        for f in plan.channels_hz:
            off = f - plan.center_hz
            if plan.service == "wefax":
                img = WE.test_chart(height=240)
                dev, _ = WE.deviation(img, WE.WefaxSignalSpec(fs=4800.0, lead_s=3.0))
                self.emitters.append(_Emitter(dev, 4800.0, off, 1.0, gap_s=60.0))
            else:
                body = NE.SAMPLE_BODIES[0]
                bits = NE.transmission_bits([NE.message_text("W", "E", 1 + int(f) % 98, body)])
                dev = np.repeat(np.where(bits == 1, 85.0, -85.0), 10)
                dev = np.concatenate((np.full(2000, np.nan), dev))
                self.emitters.append(_Emitter(dev, 1000.0, off, 1.0, gap_s=60.0))
        self.samples = 0
        self.t0_wall = self.clock.time()
        self.t0_mono = self.clock.monotonic()

    def read(self, timeout: float):
        if self.plan is None:
            return None, None
        fs = self.plan.sample_rate
        n = int(fs * 0.1)
        if not self.speed_max:
            due = self.t0_mono + (self.samples + n) / fs
            wait = due - self.clock.monotonic()
            if wait > 0:
                if wait > timeout:
                    time.sleep(timeout)
                    return None, None
                time.sleep(wait)
        t = (self.samples + np.arange(n)) / fs
        # noise: SNR in a 2.5 kHz bandwidth for a unit-amplitude carrier
        sigma2 = 10 ** (-self.snr_db / 10) * fs / 2500.0
        x = (self.rng.standard_normal(n) + 1j * self.rng.standard_normal(n)) * math.sqrt(sigma2 / 2)
        for e in self.emitters:
            x = x + e.block(t, fs)
        self.samples += n
        self.last_data_mono = self.clock.monotonic()
        return x.astype(np.complex64), self.t0_wall + self.samples / fs

    @property
    def exited(self) -> bool:
        return False

    def stop(self) -> None:
        self.plan = None

    def status(self) -> dict:
        return {"kind": self.kind, "snr_db": self.snr_db, "samples": self.samples}


def make_source(cfg, clock: Clock):
    s = cfg.SDR_SOURCE
    if s == "airspyhf":
        return AirspyHFSource(cfg, clock)
    if s.startswith("file:"):
        return FileSource(s, clock)
    return SyntheticSource(s, clock)
