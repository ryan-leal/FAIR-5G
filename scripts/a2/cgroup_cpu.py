#!/usr/bin/env python3
"""Exact CPU time per container from cgroup v2 (A2: CPU profile inside the rounds).

    python3 scripts/a2/cgroup_cpu.py snapshot > before.json
    python3 scripts/a2/cgroup_cpu.py diff before.json after.json [--names amf,gnb2]

`snapshot` reads cpu.stat and cpu.max of every running container (its
cgroup v2 directory is taken from /proc/<pid>/cgroup of the container's main
process, so Containernet's mn.* containers are found too) and prints JSON
{"t": epoch s, "containers": {name: {...}}}. It warns on stderr when it reads
no container at all. Unlike two
`docker stats` samples, the difference of two snapshots is the CPU each
container used over the whole interval.

`diff` prints, per container present in both: CPU % of one CPU over the
interval (usage), its user and system parts, the CFS periods in which the
container was throttled (nr_throttled / nr_periods; 0/0 without a quota) and
the throttled time, plus cpu.max at the end. nr_periods counts only the
periods in which the container had work to run, so throttled_pct is the
share of its active periods that hit the quota. A container whose id changed
between the snapshots (recreated) is left out. Softirq work of the bridges and
veths is charged to no container (see notes/a2_design.md, decision K).

Standard library only. Needs docker and read access to /sys/fs/cgroup.
"""

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path

CGROUP_FS = Path("/sys/fs/cgroup")
PROC = Path("/proc")
STAT_KEYS = ("usage_usec", "user_usec", "system_usec", "nr_periods", "nr_throttled",
             "throttled_usec")


def parse_cpu_stat(text: str) -> dict:
    out = {}
    for line in text.splitlines():
        f = line.split()
        if len(f) == 2 and f[0] in STAT_KEYS:
            try:
                out[f[0]] = int(f[1])
            except ValueError:
                pass
    return out


def containers() -> dict:
    """{name: (full id, main pid)} of the running containers."""
    r = subprocess.run(["docker", "ps", "-q", "--no-trunc"], capture_output=True, text=True)
    if r.returncode:
        raise SystemExit(f"docker ps failed: {r.stderr.strip()}")
    ids = r.stdout.split()
    if not ids:
        return {}
    r = subprocess.run(["docker", "inspect", "-f", "{{.Name}} {{.Id}} {{.State.Pid}}", *ids],
                       capture_output=True, text=True)
    out = {}
    for line in r.stdout.splitlines():       # a container gone meanwhile: no line
        f = line.split()
        if len(f) == 3 and f[2].isdigit() and f[2] != "0":
            out[f[0].lstrip("/")] = (f[1], int(f[2]))
    return out


def cgroup_dir(pid: int, proc: Path = PROC, cgfs: Path = CGROUP_FS):
    """The cgroup v2 directory of a process ("0::/path" in /proc/<pid>/cgroup)."""
    for line in (proc / str(pid) / "cgroup").read_text().splitlines():
        if line.startswith("0::"):
            return cgfs / line[3:].lstrip("/")
    return None


def snapshot(entries: dict = None, proc: Path = PROC, cgfs: Path = CGROUP_FS) -> dict:
    entries = containers() if entries is None else entries
    out = {}
    stamps = []
    for name, (cid, pid) in entries.items():
        try:
            d = cgroup_dir(pid, proc, cgfs)
            if d is None:
                continue
            stamps.append(time.time())
            st = parse_cpu_stat((d / "cpu.stat").read_text())
            st["cpu_max"] = (d / "cpu.max").read_text().strip()
        except OSError:
            continue                    # exited between docker inspect and the read
        st["id"] = cid
        out[name] = st
    if entries and not out:
        print(f"[WARN] cgroup_cpu: read none of {len(entries)} containers", file=sys.stderr)
    # the time of the reads (not of the docker calls before them)
    t = sum(stamps) / len(stamps) if stamps else time.time()
    return {"t": t, "containers": out}


def diff(a: dict, b: dict) -> dict:
    """Per container in both snapshots: CPU % of one CPU and throttling over b - a."""
    dt = b["t"] - a["t"]
    if dt <= 0:
        raise ValueError("the second snapshot is not later than the first")
    out = {}
    for name, sb in b["containers"].items():
        sa = a["containers"].get(name)
        if sa is None or any(k not in sa or k not in sb for k in STAT_KEYS):
            continue
        if sa.get("id") != sb.get("id"):  # recreated in between
            continue
        d = {k: sb[k] - sa[k] for k in STAT_KEYS}
        if d["usage_usec"] < 0:         # the container was recreated in between
            continue
        out[name] = {
            "cpu_pct": 100.0 * d["usage_usec"] / 1e6 / dt,
            "user_pct": 100.0 * d["user_usec"] / 1e6 / dt,
            "sys_pct": 100.0 * d["system_usec"] / 1e6 / dt,
            "nr_periods": d["nr_periods"], "nr_throttled": d["nr_throttled"],
            "throttled_pct": (100.0 * d["nr_throttled"] / d["nr_periods"]
                              if d["nr_periods"] else 0.0),
            "throttled_ms": d["throttled_usec"] / 1000.0,
            "cpu_max": sb.get("cpu_max"),
        }
    return {"interval_s": dt, "containers": out}


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("snapshot")
    sp = sub.add_parser("diff")
    sp.add_argument("before", type=Path)
    sp.add_argument("after", type=Path)
    sp.add_argument("--names", default="", help="comma-separated containers to print (default all)")
    sp.add_argument("--json", action="store_true", help="print JSON instead of a table")
    args = p.parse_args(argv)
    if args.cmd == "snapshot":
        print(json.dumps(snapshot(), indent=1, sort_keys=True))
        return 0
    try:
        d = diff(json.loads(args.before.read_text()), json.loads(args.after.read_text()))
    except (OSError, ValueError, KeyError) as e:
        print(f"[ERROR] {e}", file=sys.stderr)
        return 2
    want = [n for n in args.names.split(",") if n]
    rows = {n: v for n, v in d["containers"].items() if not want or n in want}
    if args.json:
        print(json.dumps({"interval_s": d["interval_s"], "containers": rows}, indent=1,
                         sort_keys=True))
        return 0
    print(f"interval {d['interval_s']:.1f} s")
    print(f"{'container':22} {'cpu%':>6} {'usr%':>6} {'sys%':>6} {'thr/per':>11} {'thr%':>5} "
          f"{'thr ms':>8}  cpu.max")
    for n, v in sorted(rows.items(), key=lambda kv: -kv[1]["cpu_pct"]):
        print(f"{n:22} {v['cpu_pct']:6.2f} {v['user_pct']:6.2f} {v['sys_pct']:6.2f} "
              f"{v['nr_throttled']:>5}/{v['nr_periods']:<5} {v['throttled_pct']:5.1f} "
              f"{v['throttled_ms']:8.1f}  {v['cpu_max']}")
    total = sum(v["cpu_pct"] for v in d["containers"].values())
    print(f"{'(all containers)':22} {total:6.2f}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
