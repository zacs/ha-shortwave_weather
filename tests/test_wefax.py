"""WEFAX round trips: encoder → (channelizer) → decoder, across impairments."""

import os

import numpy as np
import pytest
from PIL import Image

from marinewx.dsp.channelizer import Channel
from marinewx.wefax import encoder as E
from marinewx.wefax import slant
from marinewx.wefax.decoder import NullSink, WefaxDecoder, WefaxParams

FIX = os.path.join(os.path.dirname(__file__), "fixtures")
FS = 4800.0


def fixture_img(name="noaa_PPAE00_surface_analysis.png", lines=200):
    im = np.array(Image.open(os.path.join(FIX, name)).convert("L"))
    return im[:lines]


def run(x, fs=FS, params=None, chunk=4096, close=True):
    sink = NullSink()
    d = WefaxDecoder(fs, params or WefaxParams(), sink)
    for i in range(0, len(x), chunk):
        d.feed(x[i:i + chunk], t_end=1.8e9 + (i + chunk) / fs)
    if close:
        d.close()
    return d, sink


def similarity(ref, got, search_x=10, search_y=3):
    """Best Pearson correlation over small shifts (decoder vs source)."""
    W = got.shape[1]
    ref = E._resample_line(ref, W)
    best = -1.0
    h = min(len(ref), len(got))
    for dy in range(-search_y, search_y + 1):
        a = ref[max(0, dy):h + min(0, dy)]
        b0 = got[max(0, -dy):h - max(0, dy)].astype(float)
        n = min(len(a), len(b0))
        for dx in range(-search_x, search_x + 1):
            b = np.roll(b0[:n], dx, axis=1)
            c = np.corrcoef(a[:n].ravel(), b.ravel())[0, 1]
            best = max(best, c)
    return best


MATRIX = [
    # snr_db, offset_hz, ppm, white_pulse, min_similarity
    (None, 0, 0, True, 0.97),
    (25, 50, 0, True, 0.95),
    (25, -50, 20, False, 0.95),
    (18, 30, -20, True, 0.92),
    (14, -40, 10, False, 0.88),
    (11, 50, 20, True, 0.80),
    (11, -50, -20, False, 0.80),
]


@pytest.mark.parametrize("snr,off,ppm,white,min_sim", MATRIX)
def test_round_trip_matrix(snr, off, ppm, white, min_sim):
    img = fixture_img(lines=200)
    x, info = E.encode(img, E.WefaxSignalSpec(fs=FS, snr_db=snr, carrier_offset_hz=off, clock_ppm=ppm,
                                              phasing_white_pulse=white, seed=abs(off) + 3))
    d, sink = run(x)
    assert len(sink.images) == 1
    meta, px = sink.images[0]
    assert meta["end_reason"] == "stop" and not meta["partial"]
    assert px.shape[1] == 1810
    assert abs(len(px) - 200) <= 3
    assert abs(meta["offset_hz"] - off) < 15
    assert abs(meta["clock_ppm_measured"] - ppm) < 8
    sim = similarity(img, px)
    assert sim >= min_sim, sim


def test_second_fixture_and_ioc288():
    img = fixture_img("noaa_PYAA10.png", lines=120)
    x, _ = E.encode(img, E.WefaxSignalSpec(fs=FS, ioc=288, snr_db=20))
    d, sink = run(x)
    assert len(sink.images) == 1
    meta, px = sink.images[0]
    assert meta["ioc"] == 288 and px.shape[1] == 905
    assert similarity(img, px) > 0.9


@pytest.mark.parametrize("fs", [5078.125, 4750.0, 7125.0])
def test_decoder_rates_from_real_firmware_rates(fs):
    """What the channelizer hands the decoder at 650, 228/912 and 456 kS/s."""
    img = fixture_img(lines=120)
    x, _ = E.encode(img, E.WefaxSignalSpec(fs=fs, snr_db=18, carrier_offset_hz=30, clock_ppm=-20, seed=5))
    d, sink = run(x, fs=fs)
    assert len(sink.images) == 1
    meta, px = sink.images[0]
    assert meta["end_reason"] == "stop" and not meta["partial"]
    assert similarity(img, px) > 0.92


@pytest.mark.parametrize("lpm", [60, 90, 240])
def test_other_lpm(lpm):
    img = E.test_chart(height=60)
    x, _ = E.encode(img, E.WefaxSignalSpec(fs=FS, lpm=lpm, snr_db=25, phasing_s=20))
    d, sink = run(x, params=WefaxParams(lpm=lpm))
    assert len(sink.images) == 1
    assert similarity(img, sink.images[0][1]) > 0.9


def test_short_fade_survives_long_dropout_closes_partial():
    img = fixture_img(lines=200)
    # 20 s fade to -40 dB inside the image: shorter than the loss timeout
    x, info = E.encode(img, E.WefaxSignalSpec(fs=FS, snr_db=20, fades=[(60, 20, 40)]))
    d, sink = run(x, params=WefaxParams(signal_loss_timeout_s=30))
    assert len(sink.images) == 1 and sink.images[0][0]["end_reason"] == "stop"
    # a 60 s dropout: longer than the timeout -> partial, trailing noise trimmed
    x, info = E.encode(img, E.WefaxSignalSpec(fs=FS, snr_db=20, dropouts=[(80, 200)]))
    d, sink = run(x, params=WefaxParams(signal_loss_timeout_s=20))
    assert len(sink.images) == 1
    meta, px = sink.images[0]
    assert meta["partial"] and meta["end_reason"] == "signal_lost"
    image_lines_before_drop = (80 - info["marks"]["image"]) / 0.5
    assert abs(len(px) - image_lines_before_drop) <= 6


def test_missing_stop_tone_times_out():
    img = fixture_img(lines=120)
    x, _ = E.encode(img, E.WefaxSignalSpec(fs=FS, snr_db=20, omit_stop=True))
    x = np.concatenate((x, E.noise(40, FS, power=1e-3)))
    d, sink = run(x, params=WefaxParams(signal_loss_timeout_s=15))
    assert len(sink.images) == 1
    assert sink.images[0][0]["partial"] and sink.images[0][0]["end_reason"] == "signal_lost"


def test_max_image_length_cap():
    img = fixture_img(lines=200)
    x, _ = E.encode(img, E.WefaxSignalSpec(fs=FS, snr_db=25))
    d, sink = run(x, params=WefaxParams(max_image_minutes=1.0))
    assert sink.images[0][0]["end_reason"] == "max_length"
    assert len(sink.images[0][1]) == 120


def test_capture_stop_saves_partial():
    img = fixture_img(lines=200)
    x, info = E.encode(img, E.WefaxSignalSpec(fs=FS, snr_db=25))
    cut = int((info["marks"]["image"] + 40) * FS)
    d, sink = run(x[:cut], close=False)
    assert d.busy and not sink.images
    d.close("capture_stopped")
    meta, px = sink.images[0]
    assert meta["partial"] and meta["end_reason"] == "capture_stopped"
    assert abs(len(px) - 80) <= 3


def test_noise_never_makes_images_30min():
    """30 minutes of pure noise, squelch wide open: zero images, zero starts."""
    sink = NullSink()
    d = WefaxDecoder(FS, WefaxParams(min_snr_db=-20), sink)
    for k in range(30):
        x = E.noise(60, FS, seed=100 + k)
        for i in range(0, len(x), 8192):
            d.feed(x[i:i + 8192], t_end=k * 60 + i / FS)
    assert sink.images == [] and sink.starts == []


def test_wideband_through_channelizer():
    """IQ at 48 kHz with the station 9.3 kHz off centre, through the channelizer."""
    fs_wide = 48000.0
    img = fixture_img(lines=100)
    x, _ = E.encode(img, E.WefaxSignalSpec(fs=fs_wide, snr_db=None, tone_shift_hz=9300.0, carrier_offset_hz=7))
    rng = np.random.default_rng(5)
    x = x + (0.05 * (rng.standard_normal(len(x)) + 1j * rng.standard_normal(len(x)))).astype(np.complex64)
    ch = Channel(fs_wide, 9300.0, 4000.0)
    sink = NullSink()
    d = WefaxDecoder(ch.fs_out, WefaxParams(), sink)
    step = 12345  # odd chunk size on purpose
    for i in range(0, len(x), step):
        y = ch.process(x[i:i + step])
        d.feed(y, t_end=i / fs_wide)
    d.close()
    assert len(sink.images) == 1
    meta, px = sink.images[0]
    assert meta["end_reason"] == "stop"
    assert abs(meta["offset_hz"] - 7) < 10
    assert similarity(img, px) > 0.9


def test_channelizer_chunk_invariance():
    rng = np.random.default_rng(1)
    x = (rng.standard_normal(200000) + 1j * rng.standard_normal(200000)).astype(np.complex64)
    a = Channel(192000, 12345.0, 4000.0)
    b = Channel(192000, 12345.0, 4000.0)
    ya = a.process(x)
    yb = np.concatenate([b.process(x[i:i + n]) for i, n in
                         zip(np.cumsum([0, 1000, 7, 65536, 3, 50000]), [1000, 7, 65536, 3, 50000, 100000])])
    assert len(ya) == len(yb)
    assert np.max(np.abs(ya - yb)) < 1e-3 * np.max(np.abs(ya))


def test_channelizer_frequency_response():
    fs = 384000.0
    ch = Channel(fs, 100000.0, 4000.0)
    t = np.arange(int(fs)) / fs
    def level(f_hz):
        c = Channel(fs, 100000.0, 4000.0)
        y = c.process(np.exp(2j * np.pi * f_hz * t).astype(np.complex64))[200:]
        return 20 * np.log10(np.sqrt(np.mean(np.abs(y) ** 2)) + 1e-12)
    assert abs(level(100000 + 500)) < 0.5  # passband flat
    assert abs(level(100000 + 0.35 * ch.fs_out)) < 1.0
    assert level(100000 + 30000) < -60  # strong rejection of a neighbour
    assert level(100000 - 5 * ch.fs_out + 300) < -60  # alias image


def test_slant_refinement():
    img = E.test_chart(height=200)
    # apply_shear(img, p) moves line k left by k*p, i.e. content drifts by -p per line
    sheared = slant.apply_shear(img, -0.08)
    est, conf = slant.estimate_slant(sheared)
    assert abs(est - 0.08) < 0.01 and conf > 0.5
    fixed, info = slant.refine(sheared)
    assert info["slant_applied"]
    c_before = np.corrcoef(sheared.ravel().astype(float), img.ravel().astype(float))[0, 1]
    c_after = np.corrcoef(fixed.ravel().astype(float), img.ravel().astype(float))[0, 1]
    assert c_after > 0.95 and c_after > c_before
    # straight images are left alone (synthetic and real charts)
    for straight in (img, fixture_img(lines=300), fixture_img("noaa_PYAA10.png", lines=300)):
        same, info = slant.refine(straight)
        assert not info["slant_applied"] and same is straight, info
