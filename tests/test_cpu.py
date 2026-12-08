"""CPU budget: the DSP for one plan must cost well under one core.

Feeds 20 s of IQ (noise plus carriers) through exactly what the radio worker
runs per chunk: sanitize, the band spectrum and every channel's mixer,
decimator, decoder and meter. Prints the measured fraction of one core.
"""

import time

import numpy as np
import pytest

from marinewx.clock import FakeClock
from marinewx.plan import pack
from marinewx.radio import BandSpectrum, ChannelRunner, ImageSink
from marinewx.sdr.sources import sanitize
from marinewx.storage.files import DiskGuard
from tests.test_radio import Recorder, make_cfg

BUDGET = 0.5  # of one core, for the worst plan; typical plans use far less


def iq(rate, offsets_hz, seconds, seed=1):
    rng = np.random.default_rng(seed)
    n = int(rate * seconds)
    t = np.arange(n) / rate
    x = (rng.standard_normal(n) + 1j * rng.standard_normal(n)) * 0.05
    for off in offsets_hz:
        x += 0.3 * np.exp(2j * np.pi * (off + 400 * np.sin(2 * np.pi * 2 * t)) * t)
    return x.astype(np.complex64)


@pytest.mark.parametrize("service,freqs,rates", [
    ("wefax", [8682e3], None),                       # the default plan
    ("navtex", [518e3, 490e3], None),                # both NAVTEX channels
    ("wefax", [8682e3, 8459e3], [912000.0]),         # worst case: two faxes at the top rate
])
def test_dsp_cpu_budget(tmp_path, service, freqs, rates):
    from marinewx.sdr.sources import DEFAULT_RATES
    cfg = make_cfg(tmp_path)
    plan = pack(service, freqs, rates or DEFAULT_RATES, 0.8, 10000)
    rec = Recorder()
    sink = ImageSink(str(tmp_path), rec, DiskGuard(str(tmp_path), 0), cfg)
    clock = FakeClock()
    runners = [ChannelRunner(plan, f, cfg, rec, sink, clock) for f in plan.channels_hz]
    band = BandSpectrum()
    seconds = 20.0
    x = iq(plan.sample_rate, [f - plan.center_hz for f in plan.channels_hz], seconds)
    chunk = int(plan.sample_rate * 0.1)
    as_bytes = x.view(np.float32)  # what the capture thread hands over (cf32)
    c0 = time.process_time()
    for i in range(0, len(x), chunk):
        blk = sanitize(as_bytes[2 * i: 2 * (i + chunk)]).view(np.complex64)
        band.maybe_update(blk, plan, clock.monotonic())
        for r in runners:
            r.process(blk, clock.time())
        clock.advance(0.1)
    frac = (time.process_time() - c0) / seconds
    print(f"\n{service} {[f / 1e3 for f in freqs]} kHz at {plan.sample_rate / 1e3:g} kS/s: "
          f"{frac * 100:.1f}% of one core")
    assert frac < BUDGET, f"DSP uses {frac:.2f} of a core"
    assert not [r for r in runners if r.disabled]


def test_dsp_cpu_while_receiving_a_fax(tmp_path):
    """The decoder's busiest state: start tone, phasing and image lines."""
    from marinewx.sdr.sources import DEFAULT_RATES, SyntheticSource
    cfg = make_cfg(tmp_path)
    clock = FakeClock()
    plan = pack("wefax", [8682e3], DEFAULT_RATES, 0.8, 10000)
    src = SyntheticSource("synthetic:speed=max", clock)
    src.start(plan)
    blocks = []
    for _ in range(700):  # 70 s: into the image lines
        x, _t = src.read(1.0)
        blocks.append(x)
    rec = Recorder()
    sink = ImageSink(str(tmp_path), rec, DiskGuard(str(tmp_path), 0), cfg)
    runner = ChannelRunner(plan, plan.channels_hz[0], cfg, rec, sink, clock)
    c0 = time.process_time()
    for blk in blocks:
        runner.process(blk, clock.time())
        clock.advance(0.1)
    frac = (time.process_time() - c0) / 70.0
    print(f"\nreceiving a fax at {plan.sample_rate / 1e3:g} kS/s: {frac * 100:.1f}% of one core")
    assert rec.of("wefax_start"), [e["type"] for e in rec.events][:20]
    assert frac < BUDGET
