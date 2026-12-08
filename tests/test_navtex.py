"""NAVTEX: code table, SITOR-B FEC, demodulator, assembler and dedup store."""

import difflib
import json
import os

import numpy as np
import pytest

from marinewx.navtex import ccir476 as C
from marinewx.navtex import encoder as E
from marinewx.navtex.assembler import Assembler
from marinewx.navtex.receiver import NavtexReceiver
from marinewx.navtex.sitor import SitorBDecoder
from marinewx.navtex.store import NavtexStore, merge_texts, similarity
from marinewx.storage.db import Database

BODY = E.SAMPLE_BODIES


def cer(ref: str, got: str) -> float:
    sm = difflib.SequenceMatcher(None, ref, got, autojunk=False)
    return 1.0 - sm.ratio()


def receive(x, fs, chunk=1000, close=True, signal_lost_s=15.0):
    out = []
    rx = NavtexReceiver(fs, out.append, freq_hz=518000.0, signal_lost_s=signal_lost_s)
    for i in range(0, len(x), chunk):
        rx.feed(x[i:i + chunk], (i + chunk) / fs)
    if close:
        rx.close()
    return rx, out


def messages(out):
    return [c for c in out if c.kind == "message"]


# ------------------------------------------------------------------ code table
def test_code_table():
    assert len(C.CODE) == 35
    assert all(C.is_valid(c) for c in C.CODE.values())
    assert sum(1 for c in range(128) if C.is_valid(c)) == 35
    # known points of the ITU table (first bit sent first, B = 1)
    assert C.bits_of(C.CODE["A"]) == [1, 1, 1, 0, 0, 0, 1]
    assert C.LTRS == 0x5A and C.FIGS == 0x36 and C.ALPHA == 0x0F and C.RQ == 0x66
    text = "ZCZC WA12\n46-12.5N 124-05.3W (BUOY 2W) OFF STATION?"
    assert C.codes_to_text(C.text_to_codes(text)).replace("\r", "") == text


def test_shift_resync_after_error():
    codes = C.text_to_codes("WIND 25 KT SEAS")
    # lose the LTRS code after "25": "KT SEAS" would read in figures
    i = len(C.text_to_codes("WIND 25"))
    assert codes[i + 1] == C.LTRS
    damaged = codes[:i + 1] + [None] + codes[i + 2:]
    assert C.codes_to_text(damaged) == "WIND 25 *KT SEAS"
    # without an error the figure shift is trusted
    assert C.codes_to_text(C.text_to_codes("12 34")) == "12 34"


# ------------------------------------------------------------------ FEC alone
def _fec_decode(soft):
    dec = SitorBDecoder()
    ev = []
    times = np.arange(len(soft)) * 0.01
    for i in range(0, len(soft), 97):
        ev += dec.feed(soft[i:i + 97], times[i:i + 97])
    ev += dec.flush()
    return dec, ev


@pytest.mark.parametrize("invert", [False, True])
def test_fec_clean_both_polarities(invert):
    msgs = [E.message_text("W", "E", 12, BODY[0]), E.message_text("W", "A", 34, BODY[1])]
    bits = E.transmission_bits(msgs)
    rng = np.random.default_rng(1)
    soft = np.concatenate([rng.standard_normal(53), 2.0 * bits - 1]).astype(np.float32)
    if invert:
        soft = -soft
    dec, ev = _fec_decode(soft)
    text = C.codes_to_text([e.code for e in ev if e.kind == "char"])
    assert text.replace("\r", "") == "".join(msgs)
    assert dec.locks == 1


def test_fec_survives_bit_slips():
    msgs = [E.message_text("W", "E", 12, BODY[0] + "\n" + BODY[2])]
    bits = (2.0 * E.transmission_bits(msgs) - 1).astype(np.float32)
    n = len(bits)
    # one extra bit, later one missing bit (receiver clock slips)
    soft = np.concatenate([bits[: n // 3], [1.0], bits[n // 3: 2 * n // 3], bits[2 * n // 3 + 1:]])
    dec, ev = _fec_decode(soft.astype(np.float32))
    text = C.codes_to_text([e.code for e in ev if e.kind == "char"]).replace("\r", "")
    assert dec.slips >= 2 and dec.locks == 1
    assert cer("".join(msgs), text) < 0.03


# ------------------------------------------------------------------ over the air
MATRIX = [
    # snr_db (500 Hz), offset Hz, baud ppm, fs, max CER
    (None, 0, 0, 1000.0, 0.0),
    (12, 25, 50, 1000.0, 0.002),
    (6, -30, -80, 1781.25, 0.01),
    (3, 15, 100, 4000.0, 0.03),
]


@pytest.mark.parametrize("snr,off,ppm,fs,max_cer", MATRIX)
def test_round_trip(snr, off, ppm, fs, max_cer):
    msgs = [(("W", "E", 12), BODY[0]), (("W", "A", 34), BODY[1]), (("Q", "D", 0), BODY[2])]
    bits = E.transmission_bits([E.message_text(b1, b2, s, body) for (b1, b2, s), body in msgs])
    x, _ = E.modulate(bits, E.NavtexSignalSpec(fs=fs, snr_db=snr, carrier_offset_hz=off, baud_ppm=ppm,
                                               seed=int(abs(off)) + 1, tail_s=3))
    x = np.concatenate([x, E.noise(20, fs, power=1e-3 if snr is None else 10 ** (-snr / 10) * fs / 500)])
    rx, out = receive(x, fs)
    got = messages(out)
    assert [m.msg_id for m in got] == ["WE12", "WA34", "QD00"]
    for m, (_, body) in zip(got, msgs):
        assert m.complete and m.end_reason == "nnnn"
        assert cer(body, m.text) <= max_cer, (m.text, body)
    assert not [c for c in out if c.kind == "fragment"]


def test_missing_nnnn_ends_on_signal_loss_and_trims_noise():
    text = E.message_text("W", "E", 12, BODY[0])
    text = text[: text.index("NNNN")]  # transmitter stops without NNNN
    bits = E.transmission_bits([text], end_s=0)
    x, info = E.modulate(bits, E.NavtexSignalSpec(snr_db=12, tail_s=0))
    x = np.concatenate([x, E.noise(40, 1000, seed=3, power=10 ** (-1.2) * 2)])
    rx, out = receive(x, 1000, close=False, signal_lost_s=15)
    got = messages(out)
    assert len(got) == 1
    m = got[0]
    assert not m.complete and m.end_reason == "signal_lost"
    assert cer(BODY[0], m.text) < 0.01  # no trailing junk
    assert not rx.busy


def test_new_header_ends_open_message():
    a = E.message_text("W", "E", 12, BODY[0])
    a = a[: a.index("NNNN")]
    b = E.message_text("W", "A", 34, BODY[1])
    codes = C.text_to_codes(a) + C.text_to_codes(b)
    bits = E.slots_to_bits(E.fec_slots(codes))
    x, _ = E.modulate(bits, E.NavtexSignalSpec(snr_db=15, tail_s=2))
    rx, out = receive(np.concatenate([x, E.noise(5, 1000, power=0.06)]), 1000)
    got = messages(out)
    assert [m.msg_id for m in got] == ["WE12", "WA34"]
    assert got[0].end_reason == "new_header" and not got[0].complete
    assert got[1].complete


def test_headerless_text_is_a_fragment():
    full = E.message_text("W", "E", 12, BODY[0])
    bits = E.transmission_bits([full], phasing_s=0.5)
    cut = 7 * 2 * 40  # start listening 40 characters in: the header is gone
    x, _ = E.modulate(bits[cut:], E.NavtexSignalSpec(snr_db=15))
    rx, out = receive(np.concatenate([x, E.noise(25, 1000, power=0.06)]), 1000)
    assert not messages(out)
    frags = [c for c in out if c.kind == "fragment"]
    assert len(frags) == 1 and "SMALL CRAFT ADVISORY" in frags[0].text


def test_capture_stop_closes_partial():
    bits = E.transmission_bits([E.message_text("W", "E", 12, BODY[0])])
    x, info = E.modulate(bits, E.NavtexSignalSpec(snr_db=15))
    half = int((info["t_bits_start"] + 0.75 * info["n_bits"] * info["bit_s"]) * 1000)
    rx, out = receive(x[:half], 1000, close=False)
    assert rx.busy
    rx.close("capture_stopped")
    m = messages(out)[0]
    assert m.end_reason == "capture_stopped" and not m.complete
    assert BODY[0].startswith(m.text[:40])


def test_fade_inside_message_keeps_one_message():
    bits = E.transmission_bits([E.message_text("W", "E", 12, BODY[0])])
    x, info = E.modulate(bits, E.NavtexSignalSpec(snr_db=15, fades=[(16, 3, 40)]))
    rx, out = receive(np.concatenate([x, E.noise(5, 1000, power=0.06)]), 1000)
    got = messages(out)
    assert len(got) == 1 and got[0].complete
    assert cer(BODY[0], got[0].text) < 0.15


def test_noise_never_makes_messages_30min():
    out = []
    rx = NavtexReceiver(1000.0, out.append)
    for k in range(30):
        x = E.noise(60, 1000.0, seed=200 + k)
        for i in range(0, len(x), 4000):
            rx.feed(x[i:i + 4000], k * 60 + (i + 4000) / 1000.0)
    rx.close()
    assert out == []
    assert rx.asm.headers == 0


def test_assembler_header_gate():
    """A header needs a good valid rate and DX/RX agreement around it."""
    from marinewx.navtex.sitor import CharEvent

    def run(before, agree):
        asm = Assembler(lambda c: None)
        t = 0.0
        for code in before:
            t += 0.14
            asm.push(CharEvent("char", code, t, agree=agree))
        for code in C.text_to_codes("ZCZC WA12\n"):
            t += 0.14
            asm.push(CharEvent("char", code, t, dx_ok=True, rx_ok=agree, agree=agree))
        return asm.headers

    garbage = [None] * 30
    clean = C.text_to_codes("NAVAREA XII 1234 ")
    assert run(clean, agree=True) == 1  # control
    assert run(garbage, agree=True) == 0  # bad valid rate
    assert run(clean, agree=False) == 0  # single copies only


# ------------------------------------------------------------------ store
def _copy(b1="W", b2="E", serial="12", text="GALE WARNING", heard=1.8e9, errors=None, complete=True):
    errors = text.count("*") if errors is None else errors
    length = len(text.replace("\n", ""))
    return {"kind": "message", "b1": b1, "b2": b2, "serial": serial, "started_at": heard, "ended_at": heard + 30,
            "text": text, "errors": errors, "length": length, "error_rate": errors / length,
            "complete": complete, "end_reason": "nnnn" if complete else "signal_lost", "freq_hz": 518000.0}


@pytest.fixture
def store(data_dir):
    db = Database(os.path.join(data_dir, "index.sqlite"))
    db.open()
    yield NavtexStore(db, data_dir, dedup_hours=72)
    db.close()


def test_dedup_keeps_best_copy_and_merges(store):
    r1 = store.add(_copy(text="GALE W*RNING FOR AREA *"))
    r2 = store.add(_copy(text="GALE WARNING FOR AR*A 3", heard=1.8e9 + 4 * 3600))
    assert r1["new"] and not r2["new"] and r1["message_id"] == r2["message_id"]
    m = store.db.get_message(r1["message_id"])
    assert m["copies"] == 2 and len(m["copies_list"]) == 2
    assert m["text"] == "GALE WARNING FOR AREA 3" and m["errors"] == 0
    assert m["first_heard"] == 1.8e9 and m["last_heard"] == 1.8e9 + 4 * 3600
    # a complete copy beats an incomplete one with fewer errors
    r3 = store.add(_copy(serial="13", text="SHORT", complete=False))
    store.add(_copy(serial="13", text="SHORT BUT COMPL*TE", heard=1.8e9 + 60))
    m3 = store.db.get_message(r3["message_id"])
    assert m3["complete"] == 1 and m3["text"] == "SHORT BUT COMPL*TE"


def test_dedup_window_and_serial_00(store):
    a = store.add(_copy(serial="05"))
    b = store.add(_copy(serial="05", heard=1.8e9 + 73 * 3600))  # outside 72 h
    assert b["new"] and a["message_id"] != b["message_id"]
    s1 = store.add(_copy(b2="D", serial="00", text="MAYDAY RELAY VESSEL SINKING POSITION 46-10N 124-30W"))
    s2 = store.add(_copy(b2="D", serial="00", text="PAN PAN OVERDUE KAYAKER NEAR CAPE DISAPPOINTMENT"))
    s3 = store.add(_copy(b2="D", serial="00", text="MAYDAY RELAY VESSEL SINK*NG POSITION 46-10N 124-30W",
                         heard=1.8e9 + 600))
    assert s1["new"] and s2["new"] and not s3["new"]
    assert s3["message_id"] == s1["message_id"]
    assert store.db.one("SELECT COUNT(*) n FROM navtex_messages WHERE serial='00'")["n"] == 2
    assert [r["letter"] for r in store.db.stations_heard()] == ["W"]


def test_rebuild_from_jsonl_matches(store, data_dir):
    store.add(_copy(text="GALE W*RNING"))
    store.add(_copy(text="GALE WARNING", heard=1.8e9 + 100))
    store.add({"kind": "fragment", "started_at": 1.8e9 + 200, "text": "SOME TEXT WITHOUT HEADER HERE",
               "errors": 0, "length": 29, "error_rate": 0.0, "end_reason": "signal_lost"})
    path = store.files()[0]
    with open(path, "ab") as f:
        f.write(b'{"kind": "message", "b1": "W"')  # torn write
    store.add(_copy(serial="99", text="AFTER THE TORN LINE"))
    before = store.db.query("SELECT b1,b2,serial,text,copies,errors FROM navtex_messages ORDER BY id")
    db2 = Database(os.path.join(data_dir, "rebuilt.sqlite"))
    db2.open()
    s2 = NavtexStore(db2, data_dir)
    assert s2.rebuild() == 4
    after = db2.query("SELECT b1,b2,serial,text,copies,errors FROM navtex_messages ORDER BY id")
    assert before == after
    assert len(db2.list_fragments()) == 1
    assert s2.rebuild() == 4  # idempotent: copy_uid is unique
    assert db2.one("SELECT COUNT(*) n FROM navtex_copies")["n"] == 3
    lines = open(path).read().splitlines()
    assert sum(1 for ln in lines if ln.startswith("{") and ln.endswith("}")) >= 4
    json.loads(lines[-1])
    db2.close()


def test_similarity_and_merge_helpers():
    assert similarity("ABC*EF", "ABCDEF") > 0.9
    assert similarity("GALE WARNING", "FOG ADVISORY TODAY") < 0.85
    assert merge_texts("A*C*", ["AB**", "***D", "TOOLONG"]) == "ABCD"[:2] + "C" + "D"
