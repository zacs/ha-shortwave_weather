"""Soak test: run the real app for a long time and look for leaks.

Starts `python -m marinewx` as a subprocess with a synthetic source, then for
the whole run:

* switches the plan every SWITCH_S through the override form (WEFAX on two
  frequencies, NAVTEX on one and on two channels, and back to the schedule);
* SIGKILLs the radio worker (and any post-processing job) at random times;
* hits the web UI and /healthz, and samples the app's memory, file
  descriptors, threads, child processes and CPU time from /proc.

At the end it sends SIGTERM and checks a clean exit. It writes a JSON report
and fails (exit 1) if memory grew, descriptors leaked, a zombie stayed, the
web server missed a probe, the worker did not come back or shutdown was not
clean.

    python -m tests.soak --duration 3600 --report soak.json
"""

from __future__ import annotations

import argparse
import json
import os
import random
import signal
import statistics
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PLANS = [
    ("wefax", "8682"),
    ("navtex", "518"),
    ("wefax", "12786"),
    ("navtex", "518, 490"),
    (None, None),  # clear the override: back to the schedule
]


# ------------------------------------------------------------------ /proc helpers
def _status(pid: int) -> dict:
    out = {}
    try:
        with open(f"/proc/{pid}/status") as f:
            for line in f:
                k, _, v = line.partition(":")
                out[k] = v.strip()
    except OSError:
        pass
    return out


def rss_mb(pid: int) -> float | None:
    v = _status(pid).get("VmRSS")
    return round(int(v.split()[0]) / 1024, 1) if v else None


def n_fds(pid: int) -> int | None:
    try:
        return len(os.listdir(f"/proc/{pid}/fd"))
    except OSError:
        return None


def _stat(pid: int) -> list[str] | None:
    try:
        with open(f"/proc/{pid}/stat") as f:
            s = f.read()
    except OSError:
        return None
    return s[s.rindex(")") + 2:].split()  # fields from "state" on


def cpu_s(pid: int) -> float:
    """CPU seconds of pid, its reaped children and its live descendants."""
    tck = os.sysconf("SC_CLK_TCK")
    st = _stat(pid)
    if st is None:
        return 0.0
    total = sum(int(st[i]) for i in (11, 12, 13, 14)) / tck  # utime stime cutime cstime
    for c in children(pid):
        total += cpu_s(c["pid"])
    return total


def children(pid: int) -> list[dict]:
    out = []
    for d in os.listdir("/proc"):
        if not d.isdigit():
            continue
        st = _stat(int(d))
        if st is None or int(st[1]) != pid:
            continue
        try:
            with open(f"/proc/{d}/cmdline", "rb") as f:
                cmd = f.read().replace(b"\0", b" ").decode(errors="replace").strip()
        except OSError:
            cmd = ""
        out.append({"pid": int(d), "state": st[0], "cmd": cmd[:120], "rss_mb": rss_mb(int(d))})
    return out


# ------------------------------------------------------------------ HTTP helpers
def http(base: str, path: str, data: dict | None = None, timeout: float = 10.0) -> tuple[int, bytes]:
    body = None if data is None else urllib.parse.urlencode(data).encode()
    req = urllib.request.Request(base + path, data=body)

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a, **k):
            return None

    opener = urllib.request.build_opener(NoRedirect)
    try:
        with opener.open(req, timeout=timeout) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()
    except (urllib.error.URLError, OSError) as e:
        return 0, str(e).encode()


# ------------------------------------------------------------------ the run
def run_soak(duration_s: float, data_dir: str, port: int = 8097, source: str = "synthetic",
             switch_s: float | None = None, kill_s: float | None = None, seed: int = 7,
             log_path: str | None = None, verbose: bool = True) -> dict:
    rng = random.Random(seed)
    switch_s = switch_s or max(10.0, duration_s / 20)
    kill_s = kill_s or max(15.0, duration_s / 8)
    sample_s = max(2.0, min(30.0, duration_s / 40))
    base = f"http://127.0.0.1:{port}"
    env = dict(os.environ, DATA_DIR=data_dir, WEB_HOST="127.0.0.1", WEB_PORT=str(port), SDR_SOURCE=source,
               MIN_FREE_DISK_MB="0", LOG_LEVEL="info", MODE="both")
    env.pop("HA_URL", None)
    logf = open(log_path or os.path.join(data_dir, "soak-app.log"), "ab")
    proc = subprocess.Popen([sys.executable, "-m", "marinewx"], cwd=ROOT, env=env, stdin=subprocess.DEVNULL,
                            stdout=logf, stderr=subprocess.STDOUT)
    say = (lambda *a: print(*a, flush=True)) if verbose else (lambda *a: None)
    samples, probes_failed, kills, switches, notes = [], [], [], [], []
    seen_children: set[int] = set()
    report: dict = {"duration_s": duration_s, "source": source, "switch_s": switch_s, "kill_s": kill_s}
    try:
        t_end = time.monotonic() + 60
        while time.monotonic() < t_end and http(base, "/healthz", timeout=2)[0] != 200:
            time.sleep(0.5)
        t0 = time.monotonic()
        cpu0 = cpu_s(proc.pid)
        next_sample, next_switch = t0, t0 + switch_s
        next_kill = t0 + kill_s * rng.uniform(0.5, 1.5)
        plan_i, last_kill = 0, -1e9
        pages = ["/", "/status", "/navtex", "/settings", "/api/status", "/api/images", "/latest.png"]
        while time.monotonic() - t0 < duration_s:
            now = time.monotonic()
            if proc.poll() is not None:
                notes.append(f"app exited with {proc.returncode} during the soak")
                break
            if now >= next_switch:
                service, freqs = PLANS[plan_i % len(PLANS)]
                plan_i += 1
                if service is None:
                    code, _ = http(base, "/status/override/clear", {})
                else:
                    code, _ = http(base, "/status/override", {"service": service, "freqs_khz": freqs,
                                                               "minutes": "30", "force": "1"})
                switches.append({"t": round(now - t0), "plan": f"{service} {freqs}", "http": code})
                say(f"[{now - t0:6.0f}s] switch to {service or 'schedule'} {freqs or ''} -> {code}")
                next_switch = now + switch_s
            if now >= next_kill:
                st = json.loads(http(base, "/api/status")[1] or b"{}")
                pid = (st.get("worker") or {}).get("pid")
                victims = [c["pid"] for c in children(proc.pid) if "marinewx.postprocess" in c["cmd"]]
                if pid:
                    victims.append(pid)
                for v in victims:
                    try:
                        os.kill(v, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                kills.append({"t": round(now - t0), "pids": victims})
                say(f"[{now - t0:6.0f}s] SIGKILL {victims}")
                last_kill = now
                next_kill = now + kill_s * rng.uniform(0.5, 1.5)
            if now >= next_sample:
                t_probe = time.monotonic()
                code, body = http(base, "/healthz", timeout=5)
                lat = time.monotonic() - t_probe
                if code != 200:
                    probes_failed.append({"t": round(now - t0), "code": code, "body": body[:200].decode(errors="replace")})
                page = pages[len(samples) % len(pages)]
                pcode = http(base, page, timeout=10)[0]
                if pcode != 200:
                    probes_failed.append({"t": round(now - t0), "page": page, "code": pcode})
                st = json.loads(http(base, "/api/status")[1] or b"{}")
                kids = children(proc.pid)
                seen_children.update(c["pid"] for c in kids)
                worker = st.get("worker") or {}
                wpid = worker.get("pid")
                s = {"t": round(now - t0, 1), "rss_mb": rss_mb(proc.pid), "fds": n_fds(proc.pid),
                     "threads": int(_status(proc.pid).get("Threads", 0)), "children": len(kids),
                     "zombies": sum(c["state"] == "Z" for c in kids), "since_kill_s": round(now - last_kill, 1),
                     "worker_pid": wpid, "worker_state": worker.get("state"),
                     "worker_rss_mb": rss_mb(wpid) if wpid else None, "healthz_ms": round(lat * 1000),
                     "cpu_s": round(cpu_s(proc.pid) - cpu0, 1), "counters": st.get("counters", {}),
                     "radio_state": (st.get("radio") or {}).get("state")}
                samples.append(s)
                say(f"[{now - t0:6.0f}s] rss {s['rss_mb']} MB fds {s['fds']} thr {s['threads']} kids {s['children']}"
                    f" zombies {s['zombies']} worker {s['worker_state']} {s['worker_rss_mb']} MB"
                    f" cpu {s['cpu_s']} s images {s['counters'].get('images_saved', 0)}"
                    f" navtex {s['counters'].get('navtex_messages', 0)}")
                next_sample = now + sample_s
            time.sleep(0.2)
        wall = time.monotonic() - t0
        final = json.loads(http(base, "/api/status")[1] or b"{}")
        report["cpu_core_fraction"] = round((cpu_s(proc.pid) - cpu0) / max(wall, 1e-9), 3)
    finally:
        t_stop = time.monotonic()
        alive_children = [c["pid"] for c in children(proc.pid)]
        if proc.poll() is None:
            proc.send_signal(signal.SIGTERM)
        try:
            rc = proc.wait(timeout=30)
        except subprocess.TimeoutExpired:
            proc.kill()
            rc = "killed after 30 s"
        stop_s = time.monotonic() - t_stop
        logf.close()
    leftovers = [p for p in seen_children | set(alive_children) if os.path.exists(f"/proc/{p}")
                 and (_stat(p) or ["Z"])[0] != "Z"]
    report.update({"samples": samples, "kills": kills, "switches": switches, "probes_failed": probes_failed,
                   "exit_code": rc, "stop_s": round(stop_s, 1), "leftover_processes": leftovers, "notes": notes,
                   "final_counters": final.get("counters", {}), "final_worker": final.get("worker", {})})
    report["verdict"] = judge(report)
    return report


def judge(r: dict) -> dict:
    """Pass/fail checks on a soak report."""
    s = r["samples"]
    problems = []
    if len(s) < 8:
        problems.append(f"only {len(s)} samples")
        return {"ok": False, "problems": problems}
    n = len(s)
    warm = s[n // 4: n // 2]  # after start-up: imports, caches, first images
    last = s[-max(3, n // 4):]
    rss_warm = statistics.median(x["rss_mb"] for x in warm)
    rss_last = statistics.median(x["rss_mb"] for x in last)
    growth = rss_last - rss_warm
    allowed = max(16.0, 0.10 * rss_warm)
    if growth > allowed:
        problems.append(f"app memory grew {growth:.1f} MB ({rss_warm} -> {rss_last}; allowed {allowed:.0f})")
    fd_warm = max(x["fds"] for x in warm)
    fd_last = max(x["fds"] for x in last)
    if fd_last > fd_warm + 4:
        problems.append(f"file descriptors grew {fd_warm} -> {fd_last}")
    thr_warm = max(x["threads"] for x in warm)
    thr_last = max(x["threads"] for x in last)
    if thr_last > thr_warm + 4:
        problems.append(f"threads grew {thr_warm} -> {thr_last}")
    late_zombies = [x["t"] for x in s if x["zombies"] and x["since_kill_s"] > 10]
    if late_zombies:
        problems.append(f"zombie children at t={late_zombies[:5]}")
    if r["probes_failed"]:
        problems.append(f"{len(r['probes_failed'])} failed web probes, first: {r['probes_failed'][0]}")
    worker = r.get("final_worker") or {}
    if worker.get("state") != "running":
        problems.append(f"radio worker ends {worker.get('state')}")
    if r["kills"] and worker.get("restarts", 0) < len(r["kills"]):
        problems.append(f"{len(r['kills'])} kills but {worker.get('restarts')} restarts")
    if any(x["worker_state"] == "disabled" for x in s):
        problems.append("radio worker was disabled during the soak")
    bad_switch = [x for x in r["switches"] if x["http"] != 303]
    if bad_switch:
        problems.append(f"override form failed: {bad_switch[:3]}")
    if r["exit_code"] != 0:
        problems.append(f"exit code {r['exit_code']} after SIGTERM")
    if r["stop_s"] > 30:
        problems.append(f"shutdown took {r['stop_s']} s")
    if r["leftover_processes"]:
        problems.append(f"processes left after exit: {r['leftover_processes']}")
    problems.extend(r["notes"])
    # radio worker memory within each lifetime (a fresh process after every kill)
    by_pid: dict = {}
    for x in s:
        if x["worker_pid"] and x["worker_rss_mb"]:
            by_pid.setdefault(x["worker_pid"], []).append(x["worker_rss_mb"])
    worker_growth = max([v[-1] - v[1] for v in by_pid.values() if len(v) >= 6] or [0.0])
    if worker_growth > 64:
        problems.append(f"radio worker memory grew {worker_growth:.0f} MB within one lifetime")
    return {"ok": not problems, "problems": problems, "rss_warm_mb": rss_warm, "rss_last_mb": rss_last,
            "rss_max_mb": max(x["rss_mb"] for x in s), "fds_warm": fd_warm, "fds_last": fd_last,
            "threads_last": thr_last, "worker_rss_growth_mb": worker_growth,
            "worker_rss_max_mb": max((x["worker_rss_mb"] or 0) for x in s),
            "healthz_ms_max": max(x["healthz_ms"] for x in s), "cpu_core_fraction": r.get("cpu_core_fraction")}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--duration", type=float, default=3600)
    ap.add_argument("--source", default="synthetic")
    ap.add_argument("--port", type=int, default=8097)
    ap.add_argument("--switch", type=float, default=None, help="seconds between plan switches")
    ap.add_argument("--kill", type=float, default=None, help="mean seconds between worker kills")
    ap.add_argument("--data-dir", default=None)
    ap.add_argument("--report", default="soak-report.json")
    a = ap.parse_args(argv)
    data_dir = a.data_dir or tempfile.mkdtemp(prefix="marinewx-soak-")
    r = run_soak(a.duration, data_dir, a.port, a.source, a.switch, a.kill)
    with open(a.report, "w") as f:
        json.dump(r, f, indent=1)
    v = r["verdict"]
    print(json.dumps({k: v[k] for k in v if k != "problems"}))
    print("counters:", json.dumps(r["final_counters"]))
    print("PASS" if v["ok"] else "FAIL:\n  " + "\n  ".join(v["problems"]))
    return 0 if v["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
