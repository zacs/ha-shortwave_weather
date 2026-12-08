import json
import logging
import os
import sqlite3

from marinewx import config as C
from marinewx import logutil
from marinewx.storage import files
from marinewx.storage.db import Database


def test_defaults_need_nothing(data_dir):
    cfg = C.load_config(env={}, data_dir=data_dir)
    assert cfg.MODE == "both"
    assert cfg.WEFAX_FREQS_KHZ == [8682.0]
    assert cfg.NAVTEX_FREQS_KHZ == [518.0]
    assert not cfg.errors
    assert not cfg.ha_enabled


def test_precedence_env_over_ui_over_default(data_dir):
    files.atomic_write_json(os.path.join(data_dir, "settings.json"), {"LPM": 60, "MODE": "navtex"})
    cfg = C.load_config(env={"MODE": "wefax"}, data_dir=data_dir)
    assert cfg.MODE == "wefax" and cfg.sources["MODE"] == "env"
    assert cfg.LPM == 60 and cfg.sources["LPM"] == "ui"
    assert cfg.IOC == "auto" and cfg.sources["IOC"] == "default"


def test_invalid_values_fall_back(data_dir):
    files.atomic_write_json(os.path.join(data_dir, "settings.json"), {"ATTENUATION": 99})
    cfg = C.load_config(env={"MODE": "banana", "WEFAX_FREQS_KHZ": "abc", "NAVTEX_SLOTS": "W=9999"},
                        data_dir=data_dir)
    assert cfg.MODE == "both" and "MODE" in cfg.errors
    assert cfg.WEFAX_FREQS_KHZ == [8682.0] and "WEFAX_FREQS_KHZ" in cfg.errors
    assert cfg.ATTENUATION == 0 and "ATTENUATION" in cfg.errors
    assert cfg.NAVTEX_SLOTS == {} and "NAVTEX_SLOTS" in cfg.errors


def test_corrupt_settings_file(data_dir):
    with open(os.path.join(data_dir, "settings.json"), "w") as f:
        f.write("{not json")
    cfg = C.load_config(env={}, data_dir=data_dir)
    assert "settings.json" in cfg.errors and cfg.MODE == "both"


def test_structured_parsers():
    s = C.p_wefax_schedule("0000-0600=4346;0600-1800=8682,8459")
    assert s[1] == {"start": 360, "end": 1080, "freqs_khz": [8682.0, 8459.0]}
    slots = C.p_navtex_slots("W=0340,0740/12;Q=0240")
    assert slots["W"] == {"starts": [220, 460], "duration": 12}
    assert C.format_value("NAVTEX_SLOTS", slots) == "Q=0240;W=0340,0740/12"
    assert C.p_serial("3b52ab5dadbb5e57") == "0x3B52AB5DADBB5E57"
    assert C.p_letters("w, q") == ["W", "Q"]


def test_token_is_write_only(data_dir, tmp_path):
    tok = "abcdefSECRETTOKEN123"
    tf = tmp_path / "tok"
    tf.write_text(tok + "\n")
    cfg = C.load_config(env={"HA_TOKEN_FILE": str(tf)}, data_dir=data_dir)
    assert cfg.HA_TOKEN == tok
    assert cfg.public_dict()["HA_TOKEN"] == "set"
    assert tok not in json.dumps(cfg.public_dict())
    assert logutil.redact(f"Bearer {tok}") == "Bearer ***"


def test_ui_save_respects_env_and_secrets(data_dir):
    cfg = C.load_config(env={"MODE": "wefax"}, data_dir=data_dir)
    errs = C.save_ui_settings(cfg, {"MODE": "navtex", "LPM": "90", "HA_TOKEN": "tok-123456", "IOC": "999"})
    assert "MODE" in errs and "IOC" in errs
    cfg2 = C.load_config(env={"MODE": "wefax"}, data_dir=data_dir)
    assert cfg2.LPM == 90 and cfg2.HA_TOKEN == "tok-123456"
    # empty secret keeps the stored one; clear removes it
    C.save_ui_settings(cfg2, {"HA_TOKEN": ""})
    assert C.load_config(env={}, data_dir=data_dir).HA_TOKEN == "tok-123456"
    C.save_ui_settings(cfg2, {}, clear_secrets={"HA_TOKEN"})
    assert C.load_config(env={}, data_dir=data_dir).HA_TOKEN == ""


def test_rate_limit_filter():
    t = [0.0]
    f = logutil.RateLimitFilter(window_s=600, clock=lambda: t[0])
    def rec():
        return logging.LogRecord("x", logging.ERROR, __file__, 1, "boom %s", ("a",), None)
    assert f.filter(rec())
    for _ in range(119):
        assert not f.filter(rec())
    t[0] = 601
    r = rec()
    assert f.filter(r)
    assert "×120" in r.getMessage()


def test_formatter_one_line_and_redacts():
    logutil.register_secret("hunter2hunter2")
    fmt = logutil.OneLineRedactingFormatter()
    try:
        raise ValueError("bad token hunter2hunter2")
    except ValueError:
        import sys
        r = logging.LogRecord("x", logging.ERROR, __file__, 1, "failed", (), sys.exc_info())
    out = fmt.format(r)
    assert "\n" not in out and "hunter2hunter2" not in out and "***" in out


def test_atomic_write_and_jsonl(tmp_path):
    p = str(tmp_path / "a" / "b.json")
    files.atomic_write_json(p, {"x": 1})
    assert json.load(open(p)) == {"x": 1}
    assert not [f for f in os.listdir(tmp_path / "a") if ".tmp-" in f]
    j = str(tmp_path / "n.jsonl")
    files.append_jsonl(j, {"a": 1})
    with open(j, "a") as f:
        f.write('{"torn": ')  # simulated crash mid-line
    files.append_jsonl(j, {"a": 2})
    assert [o.get("a") for o in files.read_jsonl(j)] == [1]  # torn line swallowed the next one
    files.append_jsonl(j, {"a": 3})
    assert [o["a"] for o in files.read_jsonl(j) if "a" in o] == [1, 3]


def test_disk_guard(tmp_path):
    g = files.DiskGuard(str(tmp_path), min_free_mb=0)
    assert g.ok()
    g2 = files.DiskGuard(str(tmp_path), min_free_mb=10**12)
    assert not g2.ok()
    assert g2.usage()["low"]


def test_db_recovers_from_corruption(tmp_path):
    path = str(tmp_path / "db" / "m.sqlite")
    rebuilt = []

    def rebuild(db):
        rebuilt.append(1)
        db.upsert_image({"id": "x1", "started_at": 1.0, "quality": 50})

    db = Database(path, rebuild=rebuild)
    db.open()
    assert db.get_image("x1")["quality"] == 50  # fresh DB is built from files
    db.close()
    with open(path, "r+b") as f:  # trash the header
        f.seek(0)
        f.write(b"garbage" * 200)
    db2 = Database(path, rebuild=rebuild)
    db2.open()
    assert db2.recoveries == 1 and len(rebuilt) == 2
    assert db2.get_image("x1") is not None
    assert any(n.startswith("m.sqlite.corrupt-") for n in os.listdir(tmp_path / "db"))
    db2.close()
