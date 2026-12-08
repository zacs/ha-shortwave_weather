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
