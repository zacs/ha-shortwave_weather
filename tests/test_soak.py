"""A short soak run inside the normal test suite (`make soak` runs the full hour)."""

import os

from tests.soak import run_soak


def test_short_soak(tmp_path):
    duration = float(os.environ.get("SOAK_S", "45"))
    r = run_soak(duration, str(tmp_path), port=8093, source="synthetic:speed=max", switch_s=duration / 4,
                 kill_s=duration / 3, verbose=False)
    assert r["verdict"]["ok"], r["verdict"]["problems"]
    assert r["kills"] and r["final_counters"].get("images_saved", 0) >= 1
