"""The listening log: what the radio was on and whether samples were flowing."""

from marinewx.listening import DEBOUNCE_S, ListeningLog
from marinewx.plan import Target
from marinewx.storage.db import Database

W = Target("wefax", (8682e3,))
N = Target("navtex", (518e3, 490e3))


def make(tmp_path):
    db = Database(str(tmp_path / "db.sqlite"))
    db.open()
    return db, ListeningLog(db)


def run(log, t0, t1, target, receiving, detail="", step=1.0):
    t = t0
    while t < t1:
        log.update(t, target, receiving, "wefax" if target.service == "wefax" else "navtex_slot",
                   f"why {target.service}", detail)
        t += step
    return t


def test_switches_split_at_once_and_short_dropouts_do_not(tmp_path):
    db, log = make(tmp_path)
    t = run(log, 1000, 1100, W, True)
    t = run(log, t, t + 5, W, False, "capture restarting")  # a capture restart: not an outage
    t = run(log, t, 1400, W, True)
    t = run(log, t, t + 3, N, False)  # a switch: the new capture takes a moment
    t = run(log, t, 2000, N, True)
    rows = log.rows(0, 3000, now=t)
    assert [(r["service"], r["receiving"], r["start"]) for r in rows] == [("wefax", True, 1000), ("navtex", True, 1400)]
    assert rows[0]["end"] == 1400 and rows[1]["open"] and rows[1]["end"] == t
    assert rows[1]["freqs_khz"] == [518.0, 490.0] and rows[1]["rule"] == "navtex_slot"


def test_an_outage_starts_when_the_samples_stopped(tmp_path):
    db, log = make(tmp_path)
    t = run(log, 1000, 1500, W, True)
    t = run(log, t, t + 300, W, False, "no samples for 10s")
    t = run(log, t, t + 100, W, True)
    rows = log.rows(0, 9999, now=t)
    assert [(r["start"], r["end"], r["receiving"]) for r in rows] == [
        (1000, 1500, True), (1500, 1800, False), (1800, t, True)]
    assert rows[1]["detail"] == "no samples for 10s" and rows[1]["reason"] == "why wefax"


def test_a_radio_that_never_starts_leaves_no_empty_receiving_row(tmp_path):
    db, log = make(tmp_path)
    t = run(log, 1000, 1000 + DEBOUNCE_S + 5, W, False, "no device")
    rows = log.rows(0, 9999, now=t)
    assert [(r["start"], r["receiving"], r["detail"]) for r in rows] == [(1000, False, "no device")]


def test_heartbeat_close_prune_and_a_restart(tmp_path):
    db, log = make(tmp_path)
    run(log, 1000, 1185, W, True)
    # the open row's end is kept within a minute in the database (a crash loses at most that)
    assert 1120 <= db.one("SELECT end FROM listening")["end"] <= 1184
    log.close(1185)
    assert db.one("SELECT end FROM listening")["end"] == 1185
    log2 = ListeningLog(db)  # after a restart
    run(log2, 1300, 1400, W, True)
    rows = log2.rows(0, 9999, now=1400)
    assert [(r["start"], r["end"], r["open"]) for r in rows] == [(1000, 1185, False), (1300, 1400, True)]
    log2.prune(1200)
    assert [r["start"] for r in log2.rows(0, 9999, now=1400)] == [1300]


def test_logging_carries_on_after_the_database_is_rebuilt(tmp_path):
    db, log = make(tmp_path)
    t = run(log, 1000, 1100, W, True)
    db.execute("DELETE FROM listening")  # as after a rebuild: the open row is gone
    t = run(log, t, t + 130, W, True)
    rows = log.rows(0, 9999, now=t)
    assert len(rows) == 1 and rows[0]["open"] and 1100 <= rows[0]["start"] <= 1161 and rows[0]["service"] == "wefax"
