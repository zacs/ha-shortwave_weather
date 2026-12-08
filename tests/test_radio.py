"""Radio worker: capture process handling, watchdog, hot-plug, USB reset,
partial images on unplug, channel isolation, and the synthetic and file sources.

The airspyhf tools are replaced by tests/fake_airspyhf (selected by env).
"""

import json
import multiprocessing as mp
import os
import queue
import signal
import time

import numpy as np
import pytest

from marinewx.clock import Clock, FakeClock
from marinewx.config import load_config
from marinewx.navtex import encoder as NE
from marinewx.plan import Target, pack
from marinewx.radio import ChannelRunner, ImageSink, RadioWorker, worker_main
from marinewx.sdr import usb
from marinewx.sdr.sources import (DEFAULT_RATES, FileSource, NoDevice, ProcessCapture, SourceError, SyntheticSource,
                                  parse_info, sanitize)
from marinewx.storage.files import DiskGuard

FAKE = os.path.join(os.path.dirname(__file__), "fake_airspyhf")
RX = os.path.join(FAKE, "airspyhf_rx")
SERIAL = "0x3652A8C82A1B2C3D"


def make_cfg(tmp_path, **env):
    e = {"DATA_DIR": str(tmp_path), "MIN_FREE_DISK_MB": "0", "USB_RELEASE_DELAY_S": "0",
         "CAPTURE_STALL_TIMEOUT_S": "2"}
    e.update({k: str(v) for k, v in env.items()})
    c = load_config(env=e, data_dir=str(tmp_path))
    assert not c.errors, c.errors
    return c


def add_sysfs_device(root, name="1-1", serial="AIRSPYHF SN:3652A8C82A1B2C3D", vid="03eb", pid="800c"):
    d = root / name
    d.mkdir(parents=True)
    for k, v in {"idVendor": vid, "idProduct": pid, "serial": serial, "busnum": "1", "devnum": "5"}.items():
        (d / k).write_text(v + "\n")
    return d


@pytest.fixture
def fake_airspy(tmp_path, monkeypatch):
    """Fake binaries and a fake sysfs holding one Airspy HF+."""
    sysfs = tmp_path / "sysfs"
    sysfs.mkdir()
    add_sysfs_device(sysfs)
    add_sysfs_device(sysfs, "1-2", serial="Some mouse", vid="046d", pid="c077")
    (sysfs / "usb1").mkdir()
    log = tmp_path / "rx.log"
    monkeypatch.setenv("MARINEWX_AIRSPYHF_RX", RX)
    monkeypatch.setenv("MARINEWX_AIRSPYHF_INFO", os.path.join(FAKE, "airspyhf_info"))
    monkeypatch.setenv("MARINEWX_SYSFS_USB", str(sysfs))
    monkeypatch.setenv("MARINEWX_DEVFS_USB", str(tmp_path / "devfs"))
    monkeypatch.setenv("FAKE_AIRSPY_LOG", str(log))
    monkeypatch.setenv("FAKE_AIRSPY_STATE", str(tmp_path / "rx.state"))
    monkeypatch.delenv("FAKE_AIRSPY_NODEV", raising=False)
    return {"sysfs": sysfs, "log": log, "mp": monkeypatch, "data": tmp_path / "data"}


def runs(fake):
    return fake["log"].read_text().splitlines() if fake["log"].exists() else []


class Recorder:
    def __init__(self):
        self.events = []

    def __call__(self, ev, important=False):
        self.events.append(ev)

    def of(self, kind):
        return [e for e in self.events if e.get("type") == kind]


def run_until(w, pred, timeout_s, step=0.05):
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout_s:
        w.step(step)
        if pred():
            return True
    return False


def worker(fake, **env):
    fake["data"].mkdir(exist_ok=True)
    rec = Recorder()
    w = RadioWorker(make_cfg(fake["data"], SDR_SOURCE="airspyhf", **env), str(fake["data"]), rec)
    w.set_target(Target("wefax", (8682e3,)))
    return w, rec


# ------------------------------------------------------------------ helpers
def test_usb_find_select_reset(tmp_path):
    root = tmp_path / "sysfs"
    add_sysfs_device(root)
    add_sysfs_device(root, "2-1", serial="AIRSPYHF SN:00000000DEADBEEF")
    add_sysfs_device(root, "1-2", serial="x", vid="046d", pid="c077")
    devs = usb.find_devices(str(root))
    assert [d["serial"] for d in devs] == [SERIAL, "0x00000000DEADBEEF"]
    assert devs[0]["busnum"] == 1 and devs[0]["devnum"] == 5
    assert usb.select(devs, None) is devs[0]
    assert usb.select(devs, "0x00000000deadbeef") is devs[1]
    assert usb.select(devs, "0x1") is None and usb.select([], None) is None
    assert usb.find_devices(str(tmp_path / "missing")) is None
    os.environ["MARINEWX_DEVFS_USB"] = str(tmp_path / "devfs")
    try:
        assert usb.reset(devs[0]) is False  # no device node: logged, not raised
    finally:
        del os.environ["MARINEWX_DEVFS_USB"]


def test_parse_info_and_sanitize():
    d = parse_info("S/N: 0x3652A8C82A1B2C3D\nPart ID: 0x00\nFirmware Version: R3.0.7-CD\n"
                   "Available sample rates: 912 kS/s 768 kS/s 192 kS/s\n")
    assert d == [{"serial": SERIAL, "rates": [912e3, 768e3, 192e3], "part_id": "0x00",
                  "firmware": "R3.0.7-CD"}]
    x = np.array([1 + 1j, np.nan + 0j, complex(np.inf, -np.inf), 1e30 + 0.5j], dtype=np.complex64)
    y = sanitize(x)
    assert np.all(np.isfinite(y)) and y[0] == 1 + 1j and y[1] == 0 and y[3].real == 100 and y[3].imag == 0.5
    clean = np.ones(8, dtype=np.complex64)
    assert sanitize(clean) is clean


# airspyhf_info from a real HF+ Discovery (library 1.8.1), serial replaced.
REAL_INFO = """AirSpy HF library version: 1.8.1

S/N: 0x3652A8C82A1B2C3D
Part ID: 0x00000002
Firmware Version: R5.0.1-CD
Available sample rates: 912 kS/s 768 kS/s 650 kS/s 456 kS/s 384 kS/s 228 kS/s 192 kS/s
"""


def test_real_device_info_and_plans():
    (d,) = parse_info(REAL_INFO)
    rates = [912e3, 768e3, 650e3, 456e3, 384e3, 228e3, 192e3]
    assert d == {"serial": SERIAL, "rates": rates, "part_id": "0x00000002", "firmware": "R5.0.1-CD"}
    assert sorted(DEFAULT_RATES) == sorted(rates)
    assert pack("wefax", [8682e3], rates).sample_rate == 192e3
    assert pack("navtex", [518e3, 490e3], rates).sample_rate == 192e3
    assert pack("wefax", [8682e3, 8459e3], rates).sample_rate == 384e3
    # two channels about 400 kHz apart need the 650 kS/s rate
    p = pack("wefax", [8682e3, 8682e3 - 420e3], rates)
    assert p.sample_rate == 650e3 and len(p.channels_hz) == 2


@pytest.mark.parametrize("fs", [228000.0, 650000.0])
def test_navtex_at_the_newer_firmware_rates(tmp_path, fs):
    """228 and 650 kS/s give fractional decimated rates; decode must not care."""
    x, _ = NE.modulate(_navtex_bits(), NE.NavtexSignalSpec(fs=fs, carrier_offset_hz=0.3 * fs, snr_db=15, seed=3))
    p = tmp_path / f"nav_{int(518e3 - 0.3 * fs)}Hz_{int(fs)}sps.cf32"
    x.astype(np.complex64).tofile(p)
    assert FileSource(f"file:{p}", Clock()).fixed_tuning == (518e3 - 0.3 * fs, fs)
    r, _ = _decode_navtex_file(tmp_path, f"file:{p}?speed=max")
    assert (r["b1"], r["b2"], r["serial"], r["errors"]) == ("W", "A", "42", 0)


# ------------------------------------------------------------------ the capture process
def test_capture_streams_and_discards_output_after_sigint(fake_airspy):
    fake_airspy["mp"].setenv("FAKE_AIRSPY_MODE", "emit")
    cap = ProcessCapture([RX, "-r", "stdout"], Clock())
    cap.start()
    got = []
    t0 = time.monotonic()
    while len(got) < 5 and time.monotonic() - t0 < 5:
        x, t = cap.read(0.5)
        if x is not None:
            got.append(x)
    assert len(got) == 5
    allx = np.concatenate(got)
    assert np.all(allx == np.complex64(0.001 - 0.002j))
    t0 = time.monotonic()
    cap.stop()
    assert time.monotonic() - t0 < 2.0
    assert cap.returncode == 0 and cap.exited
    assert cap.discarded_bytes >= len(b"Caught signal 2\n")  # read and thrown away
    assert cap.read(0.01) == (None, None)
    assert any("[low]" in s for s in cap.stderr_tail)  # stderr kept apart from samples


def test_capture_sigkill_when_sigint_ignored(fake_airspy):
    fake_airspy["mp"].setenv("FAKE_AIRSPY_MODE", "ignore_sigint")
    cap = ProcessCapture([RX], Clock())
    cap.start()
    assert cap.read(3.0)[0] is not None
    t0 = time.monotonic()
    cap.stop(sigint_wait_s=0.5)
    assert time.monotonic() - t0 < 3.0
    assert cap.returncode == -signal.SIGKILL


def test_capture_garbage_is_sanitized(fake_airspy):
    fake_airspy["mp"].setenv("FAKE_AIRSPY_MODE", "garbage")
    cap = ProcessCapture([RX], Clock())
    cap.start()
    n = 0
    t0 = time.monotonic()
    while n < 300 and time.monotonic() - t0 < 5:
        x, _ = cap.read(0.5)
        if x is not None:
            assert np.all(np.isfinite(x)) and np.max(np.abs(x.view(np.float32))) <= 100
            n += len(x)
    cap.stop()
    assert n >= 300


def test_capture_missing_binary_raises_source_error():
    cap = ProcessCapture(["/nonexistent/airspyhf_rx"], Clock())
    with pytest.raises(SourceError):
        cap.start()


# ------------------------------------------------------------------ worker: watchdog and recovery
def test_worker_argv_and_streaming(fake_airspy):
    fake_airspy["mp"].setenv("FAKE_AIRSPY_MODE", "emit")
    w, rec = worker(fake_airspy, LNA="false", AGC="true", AGC_THRESHOLD="high")
    try:
        assert run_until(w, lambda: w.state == "streaming", 5)
        argv = runs(fake_airspy)[0].split()
        assert argv[:2] == ["-r", "stdout"]
        a = dict(zip(argv[::2], argv[1::2]))
        assert a["-a"] == "192000" and a["-g"] == "on" and a["-m"] == "off" and a["-l"] == "high"
        assert a["-s"] == SERIAL
        assert abs(float(a["-f"]) * 1e6 - w.plan.center_hz) < 1 and abs(w.plan.center_hz - 8682e3) == 10000
        st = w.status_event()
        assert st["state"] == "streaming" and st["plan"]["sample_rate"] == 192000
        assert st["device"]["serial"] == SERIAL and st["channels"][0]["id"] == "wefax-8682"
    finally:
        w.close()
    assert w.source.cap is None


@pytest.mark.parametrize("mode,code", [("exit", "code 1"), ("crash", "code -11")])
def test_worker_restarts_after_exit_with_backoff(fake_airspy, mode, code):
    fake_airspy["mp"].setenv("FAKE_AIRSPY_MODE", mode)
    w, rec = worker(fake_airspy)
    try:
        assert run_until(w, lambda: w.total_failures >= 1, 5)
        assert w.state == "backoff" and code in w.state_detail and "retry in 1s" in w.state_detail
        assert run_until(w, lambda: w.total_failures >= 2, 6)
        assert "retry in 2s" in w.state_detail
        assert len(runs(fake_airspy)) >= 2
    finally:
        w.close()


def test_worker_detects_stall(fake_airspy):
    fake_airspy["mp"].setenv("FAKE_AIRSPY_MODE", "stall")
    w, rec = worker(fake_airspy)
    try:
        assert run_until(w, lambda: w.total_failures >= 1, 6)
        assert "no samples" in w.state_detail
        assert w.source.cap is None  # the stalled process was stopped
    finally:
        w.close()


def test_backoff_caps_at_60s_and_resets_after_stable(fake_airspy):
    fake_airspy["mp"].setenv("FAKE_AIRSPY_MODE", "emit")
    w, rec = worker(fake_airspy)
    seq = []
    for k in range(1, 10):
        w.fails = k
        seq.append(w._backoff())
    assert seq == [1, 2, 4, 8, 16, 32, 60, 60, 60]
    w.fails = 4
    w.clock = FakeClock()
    w.source.clock = w.clock
    try:
        assert run_until(w, lambda: w.state == "streaming", 5)
        assert w.fails == 4
        w.clock.advance(121)
        w.source.cap.last_data_mono = w.clock.monotonic()
        w._watchdog()
        assert w.fails == 0
    finally:
        w.close()


def test_usb_reset_after_k_failed_opens(fake_airspy, monkeypatch):
    fake_airspy["mp"].setenv("FAKE_AIRSPY_MODE", "never")
    calls = []
    monkeypatch.setattr(usb, "reset", lambda dev: calls.append(dev) or True)
    w, rec = worker(fake_airspy, USB_RESET_AFTER_FAILS=2)
    try:
        assert run_until(w, lambda: w.total_failures >= 2, 6)
        assert len(calls) == 1 and calls[0]["devnum"] == 5 and calls[0]["serial"] == SERIAL
        assert w.usb_resets == 1 and w.device is None  # re-probe after the reset
    finally:
        w.close()


def test_hot_plug_from_sysfs(fake_airspy):
    fake_airspy["mp"].setenv("FAKE_AIRSPY_MODE", "emit")
    import shutil
    shutil.rmtree(fake_airspy["sysfs"] / "1-1")
    w, rec = worker(fake_airspy)
    try:
        assert run_until(w, lambda: w.state == "no_device", 2)
        run_until(w, lambda: False, 0.5)
        assert runs(fake_airspy) == [] and w.total_failures == 0  # polled, no backoff, rx never run
        add_sysfs_device(fake_airspy["sysfs"])
        assert run_until(w, lambda: w.state == "streaming", 5)
    finally:
        w.close()


def test_hot_plug_without_sysfs(fake_airspy):
    mp_ = fake_airspy["mp"]
    mp_.setenv("FAKE_AIRSPY_MODE", "emit")
    mp_.setenv("MARINEWX_SYSFS_USB", "/nonexistent")
    mp_.setenv("FAKE_AIRSPY_NODEV", "1")
    w, rec = worker(fake_airspy)
    try:
        assert run_until(w, lambda: w.state == "no_device", 3)
        assert "no devices" in w.state_detail
        mp_.delenv("FAKE_AIRSPY_NODEV")
        assert run_until(w, lambda: w.state == "streaming", 6)
    finally:
        w.close()


def test_wrong_serial_is_no_device(fake_airspy):
    w, rec = worker(fake_airspy, SDR_SERIAL="0x1234")
    try:
        assert run_until(w, lambda: w.state == "no_device", 2)
        assert "0x0000000000001234" in w.state_detail
    finally:
        w.close()


def test_retune_restarts_only_when_the_plan_changes(fake_airspy):
    fake_airspy["mp"].setenv("FAKE_AIRSPY_MODE", "emit")
    w, rec = worker(fake_airspy)
    try:
        assert run_until(w, lambda: w.state == "streaming", 5)
        w.set_target(Target("wefax", (8682e3,)))
        assert w.running and len(runs(fake_airspy)) == 1
        w.set_target(Target("navtex", (518e3,)))
        assert not w.running
        assert run_until(w, lambda: w.state == "streaming", 5)
        assert len(runs(fake_airspy)) == 2 and w.plan.service == "navtex"
        w.set_config(make_cfg(fake_airspy["data"], SDR_SOURCE="airspyhf", LNA="false"))
        assert not w.running
        assert run_until(w, lambda: w.state == "streaming", 5)
        assert "-m off" in runs(fake_airspy)[-1]
    finally:
        w.close()


# ------------------------------------------------------------------ decoding through the worker
class Unplugged(SyntheticSource):
    """Synthetic signal until `after_s` of samples, then the device 'goes away'."""

    def __init__(self, spec, clock, after_s):
        super().__init__(spec, clock)
        self.after_s = after_s

    def read(self, timeout):
        if self.plan and self.samples >= self.after_s * self.plan.sample_rate:
            return None, None
        return super().read(timeout)

    @property
    def exited(self):
        return bool(self.plan) and self.samples >= self.after_s * self.plan.sample_rate


def test_unplug_mid_image_saves_partial(tmp_path):
    rec = Recorder()
    w = RadioWorker(make_cfg(tmp_path, SDR_SOURCE="synthetic:speed=max"), str(tmp_path), rec)
    w.source = Unplugged("synthetic:speed=max", w.clock, after_s=110)
    w.set_target(Target("wefax", (8682e3,)))
    try:
        assert run_until(w, lambda: rec.of("image"), 30, step=0.0)
        m = rec.of("image")[0]["meta"]
        assert m["partial"] and m["end_reason"] == "capture_lost" and 100 < m["height"] < 200
        assert os.path.exists(tmp_path / m["png"]) and os.path.exists(tmp_path / m["sidecar"])
        assert w.state == "backoff" and w.total_failures == 1
        assert not os.listdir(tmp_path / "wefax" / "live")  # live file removed
    finally:
        w.close()


def test_synthetic_end_to_end(tmp_path):
    rec = Recorder()
    w = RadioWorker(make_cfg(tmp_path, SDR_SOURCE="synthetic:speed=max"), str(tmp_path), rec)
    w.set_target(Target("wefax", (8682e3,)))
    seen_busy = []
    try:
        assert run_until(w, lambda: seen_busy.append(w.busy()) or rec.of("image"), 40, step=0.0)
        assert any(b and b["service"] == "wefax" for b in seen_busy)
        m = rec.of("image")[0]["meta"]
        assert not m["partial"] and m["end_reason"] == "stop" and m["height"] >= 230 and m["quality"] > 80
        assert m["product"] == "Synthetic test chart" and m["id"].endswith("_8682k")
        with open(tmp_path / m["sidecar"]) as f:
            assert json.load(f)["id"] == m["id"]
        from PIL import Image
        with Image.open(tmp_path / m["png"]) as im:
            assert im.size == (m["width"], m["height"]) and im.mode == "L"
        assert rec.of("wefax_progress") and rec.of("waterfall") and rec.of("status")
        w.set_target(Target("navtex", (518e3, 490e3)))
        assert run_until(w, lambda: len(rec.of("navtex")) >= 2, 40, step=0.0)
        recs = [e["record"] for e in rec.of("navtex")]
        assert {r["freq_hz"] for r in recs} == {518e3, 490e3}
        assert all(r["b1"] == "W" and r["b2"] == "E" and r["errors"] == 0 and r["complete"] for r in recs)
    finally:
        w.close()


def test_channel_crash_isolation(tmp_path):
    cfg = make_cfg(tmp_path)
    clock = FakeClock()
    rec = Recorder()
    plan = pack("navtex", [518e3, 490e3], [192000.0], 0.8, 10000)
    sink = ImageSink(str(tmp_path), rec, DiskGuard(str(tmp_path), 0), cfg)
    a, b = (ChannelRunner(plan, f, cfg, rec, sink, clock) for f in plan.channels_hz)
    orig = a._build

    def broken():
        orig()

        def boom(*args):
            raise RuntimeError("decoder bug")
        a.decoder.feed = boom

    a._build = broken
    broken()
    x = (np.random.default_rng(1).standard_normal(19200) * 0.01).astype(np.complex64)
    for k in range(6):
        a.process(x, 1000.0 + k)
        b.process(x, 1000.0 + k)
    assert a.disabled and a.status()["disabled"] and "decoder bug" in a.last_error
    assert not b.disabled and b.last_error is None and b.status()["decoder"]
    assert len(rec.of("error")) == 1
    del a._build  # the bug is "fixed"; after the cool-down the channel comes back
    clock.advance(1801)
    a.process(x, 2000.0)
    assert not a.disabled
    a.process(x, 2001.0)
    assert a.last_error == "RuntimeError: decoder bug" and not a.disabled


# ------------------------------------------------------------------ file source
def test_file_source_tuning_and_reading(tmp_path):
    p = tmp_path / "rec_516000Hz_12000sps.cf32"
    np.zeros(3000, dtype=np.complex64).tofile(p)
    s = FileSource(f"file:{p}?speed=max", Clock())
    assert s.fixed_tuning == (516000.0, 12000.0) and s.probe()["rates"] == [12000.0]
    s.start(None)
    n = 0
    while not s.ended:
        x, t = s.read(0.1)
        n += 0 if x is None else len(x)
    assert n == 3000 and not s.exited
    s2 = FileSource(f"file:{p}?center_khz=8672&rate=12000", Clock())
    assert s2.fixed_tuning == (8672000.0, 12000.0)
    q = tmp_path / "noname.cf32"
    q.write_bytes(b"")
    bad = FileSource(f"file:{q}", Clock())
    assert bad.fixed_tuning is None
    with pytest.raises(SourceError):
        bad.probe()
    with pytest.raises(NoDevice):
        FileSource(f"file:{tmp_path}/missing.cf32", Clock()).probe()


def test_file_source_navtex_decode_through_worker(tmp_path):
    fs = 12000.0
    bits = NE.transmission_bits([NE.message_text("W", "A", 42, NE.SAMPLE_BODIES[1])])
    x, info = NE.modulate(bits, NE.NavtexSignalSpec(fs=fs, carrier_offset_hz=2000.0, snr_db=15, seed=3))
    p = tmp_path / "nav_516000Hz_12000sps.cf32"
    x.astype(np.complex64).tofile(p)
    rec = Recorder()
    w = RadioWorker(make_cfg(tmp_path, SDR_SOURCE=f"file:{p}?speed=max"), str(tmp_path), rec)
    w.set_target(Target("navtex", (518e3,)))
    try:
        assert run_until(w, lambda: rec.of("navtex"), 20, step=0.0)
        r = rec.of("navtex")[0]["record"]
        assert (r["b1"], r["b2"], r["serial"]) == ("W", "A", "42") and r["errors"] == 0
        assert w.plan.center_hz == 516000.0 and w.plan.sample_rate == fs
        # a target outside the recording cannot be planned: reported, not fatal
        w.set_target(Target("wefax", (8682e3,)))
        assert run_until(w, lambda: w.state == "plan_failed", 2)
        assert rec.of("plan_failed")
    finally:
        w.close()


def _navtex_bits(serial=42):
    return NE.transmission_bits([NE.message_text("W", "A", serial, NE.SAMPLE_BODIES[1])])


def _decode_navtex_file(tmp_path, spec):
    rec = Recorder()
    w = RadioWorker(make_cfg(tmp_path, SDR_SOURCE=spec), str(tmp_path), rec)
    w.set_target(Target("navtex", (518e3,)))
    try:
        assert run_until(w, lambda: rec.of("navtex"), 30, step=0.0), (w.state, w.state_detail)
        return rec.of("navtex")[0]["record"], w
    finally:
        w.close()


def test_wav_iq_recording(tmp_path):
    """An SDR#-style IQ WAV: int16 stereo, centre in the name, rate in the header."""
    from scipy.io import wavfile
    fs = 48000.0
    x, _ = NE.modulate(_navtex_bits(), NE.NavtexSignalSpec(fs=fs, carrier_offset_hz=2000.0, snr_db=15, seed=3))
    x = x / np.max(np.abs(x)) * 0.5
    p = tmp_path / "SDRSharp_20261208_034000Z_516000Hz_IQ.wav"
    wavfile.write(p, int(fs), (np.stack([x.real, x.imag], axis=1) * 32767).astype(np.int16))
    s = FileSource(f"file:{p}?speed=max", Clock())
    assert s.fixed_tuning == (516000.0, fs) and s.format == "wav-iq"
    r, w = _decode_navtex_file(tmp_path, f"file:{p}?speed=max")
    assert (r["b1"], r["b2"], r["serial"]) == ("W", "A", "42") and r["errors"] == 0
    # I and Q swapped is a mirror image: the tones come out on the wrong side
    q = tmp_path / "swapped_516000Hz.wav"
    wavfile.write(q, int(fs), (np.stack([x.imag, x.real], axis=1) * 32767).astype(np.int16))
    r2, _ = _decode_navtex_file(tmp_path / "b", f"file:{q}?speed=max&swap_iq=1")
    assert r2["errors"] == 0


def test_wav_usb_audio_navtex_and_wefax(tmp_path):
    """Receiver audio in USB mode: mono, the dial frequency in the options."""
    from scipy.io import wavfile

    from marinewx.wefax import encoder as WE
    fs = 11025
    x, _ = NE.modulate(_navtex_bits(7), NE.NavtexSignalSpec(fs=float(fs), carrier_offset_hz=1000.0, snr_db=15, seed=5))
    audio = (x.real / np.max(np.abs(x.real)) * 0.5 * 32767).astype(np.int16)
    p = tmp_path / "navtex_audio.wav"
    wavfile.write(p, fs, audio)
    s = FileSource(f"file:{p}?dial_khz=517", Clock())
    assert s.format == "wav-audio" and s.fixed_tuning == (517000.0 + fs / 4, float(fs))
    r, w = _decode_navtex_file(tmp_path, f"file:{p}?dial_khz=517&speed=max")
    assert (r["b1"], r["serial"]) == ("W", "07") and r["errors"] == 0
    with pytest.raises(SourceError, match="dial"):
        FileSource(f"file:{p}", Clock()).probe()

    # WEFAX: the dial is 1.9 kHz below the assigned frequency, the fax sits at 1900 Hz audio
    img = WE.test_chart(height=120)
    z, _ = WE.encode(img, WE.WefaxSignalSpec(fs=float(fs), carrier_offset_hz=1900.0, snr_db=25, lead_s=2.0))
    q = tmp_path / "fax_audio.wav"
    wavfile.write(q, fs, (z.real / np.max(np.abs(z.real)) * 0.5).astype(np.float32))
    rec = Recorder()
    w = RadioWorker(make_cfg(tmp_path / "fax", SDR_SOURCE=f"file:{q}?dial_khz=8680.1&speed=max"),
                    str(tmp_path / "fax"), rec)
    w.set_target(Target("wefax", (8682e3,)))
    try:
        assert run_until(w, lambda: rec.of("image"), 60, step=0.0), (w.state, w.state_detail)
        meta = rec.of("image")[0]["meta"]
        assert not meta["partial"] and meta["quality"] > 80, meta
    finally:
        w.close()


def test_bad_wav_files_are_reported_not_fatal(tmp_path):
    bad = tmp_path / "junk.wav"
    bad.write_bytes(b"RIFF....not a wav")
    with pytest.raises(SourceError, match="not a readable WAV"):
        FileSource(f"file:{bad}", Clock()).probe()
    from scipy.io import wavfile
    nocentre = tmp_path / "iq.wav"
    wavfile.write(nocentre, 48000, np.zeros((100, 2), dtype=np.int16))
    with pytest.raises(SourceError, match="centre"):
        FileSource(f"file:{nocentre}", Clock()).probe()
    assert FileSource(f"file:{nocentre}?center_khz=516", Clock()).fixed_tuning == (516000.0, 48000.0)
    slow = tmp_path / "slow.wav"
    wavfile.write(slow, 4000, np.zeros(100, dtype=np.int16))
    with pytest.raises(SourceError, match="too slow"):
        FileSource(f"file:{slow}?dial_khz=517", Clock()).probe()


def test_bad_file_setting_backs_off(tmp_path):
    q = tmp_path / "noname.cf32"
    q.write_bytes(b"")
    rec = Recorder()
    w = RadioWorker(make_cfg(tmp_path, SDR_SOURCE=f"file:{q}"), str(tmp_path), rec)
    w.set_target(Target("navtex", (518e3,)))
    assert run_until(w, lambda: w.state == "backoff", 2)
    assert "no tuning metadata" in w.state_detail


# ------------------------------------------------------------------ the worker process
def test_worker_process_runs_and_stops_on_sigterm(tmp_path):
    ctx = mp.get_context("spawn")
    cmd_q, evt_q = ctx.Queue(), ctx.Queue(maxsize=200)
    env = {"DATA_DIR": str(tmp_path), "SDR_SOURCE": "synthetic", "MIN_FREE_DISK_MB": "0", "LOG_LEVEL": "warning"}
    p = ctx.Process(target=worker_main, args=(cmd_q, evt_q, env, str(tmp_path)), daemon=True)
    p.start()
    try:
        cmd_q.put({"type": "target", "service": "navtex", "freqs_hz": [518e3]})
        state = None
        t0 = time.monotonic()
        while time.monotonic() - t0 < 20 and state != "streaming":
            try:
                ev = evt_q.get(timeout=1)
            except queue.Empty:
                continue
            if ev["type"] == "status":
                state = ev["state"]
        assert state == "streaming"
        os.kill(p.pid, signal.SIGTERM)
        t0 = time.monotonic()
        while p.is_alive() and time.monotonic() - t0 < 10:
            try:
                evt_q.get(timeout=0.2)  # keep draining so the child can flush and exit
            except queue.Empty:
                pass
        assert not p.is_alive() and p.exitcode == 0
    finally:
        if p.is_alive():
            p.kill()


def _proc_state(pid):
    try:
        with open(f"/proc/{pid}/stat") as f:
            return f.read().rsplit(")", 1)[1].split()[0]
    except OSError:
        return None  # gone


def test_worker_exits_when_its_supervisor_dies(tmp_path):
    """The worker watches its own parent, whatever its pid. Without `init: true`
    the supervisor is PID 1, so "parent is 1" must not mean "orphaned"."""
    from tests import helpers_workers as HW
    ctx = mp.get_context("spawn")
    rx, tx = ctx.Pipe(duplex=False)
    mid = ctx.Process(target=HW.middle_parent, args=(str(tmp_path), tx))
    mid.start()
    try:
        assert rx.poll(30)
        wpid = rx.recv()
        time.sleep(3)
        assert _proc_state(wpid) not in (None, "Z")  # parent alive: the worker keeps running
        os.kill(mid.pid, signal.SIGKILL)
        mid.join(5)
        t0 = time.monotonic()
        while time.monotonic() - t0 < 15 and _proc_state(wpid) not in (None, "Z"):
            time.sleep(0.2)
        assert _proc_state(wpid) in (None, "Z"), "orphaned radio worker kept running"
    finally:
        if mid.is_alive():
            mid.kill()
        try:
            os.kill(wpid, signal.SIGKILL)
        except (ProcessLookupError, NameError):
            pass
