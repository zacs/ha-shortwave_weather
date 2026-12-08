"""Worker functions for SupervisedProcess tests (importable by spawned children)."""

import os
import queue
import time


def crash_worker(cmd_q, evt_q):
    os._exit(3)


def hang_worker(cmd_q, evt_q):
    evt_q.put({"type": "status", "state": "hello"})
    while True:
        time.sleep(1)


def good_worker(cmd_q, evt_q):
    n = 0
    while True:
        try:
            cmd = cmd_q.get(timeout=0.1)
            if cmd.get("type") == "shutdown":
                evt_q.put({"type": "bye", "n": n})
                return
            evt_q.put({"type": "echo", "cmd": cmd})
        except queue.Empty:
            pass
        n += 1
        evt_q.put({"type": "status", "n": n})


def middle_parent(data_dir, conn):
    """Stands in for the supervisor: starts a radio worker, reports its pid and
    drains its events until killed."""
    import multiprocessing as mp
    import queue

    from marinewx.radio import worker_main
    ctx = mp.get_context("spawn")
    cmd_q, evt_q = ctx.Queue(), ctx.Queue(maxsize=50)
    env = {"DATA_DIR": data_dir, "SDR_SOURCE": "synthetic", "MIN_FREE_DISK_MB": "0", "LOG_LEVEL": "warning"}
    p = ctx.Process(target=worker_main, args=(cmd_q, evt_q, env, data_dir))
    p.start()
    cmd_q.put({"type": "target", "service": "navtex", "freqs_hz": [518e3]})
    conn.send(p.pid)
    while True:
        try:
            evt_q.get(timeout=1)
        except queue.Empty:
            pass
