#!/usr/bin/env python3
"""A2 prototype: repeat registration + PDU session of one UE and time each cycle.

    python3 scripts/a2/victim_cycles.py --ue ue2_2 --cycles 10 --interval 8 \\
        --out runs/a2proto/victim_i0.csv

Each cycle, inside the UE's container (mn.<ue>):

  1. `nr-cli imsi-<x> -e "deregister switch-off"` so the AMF and SMF drop the
     UE context and the session, then stop nr-ue;
  2. start nr-ue with a log of its own (/tmp/<ue>.a2cycleNN.log);
  3. wait for the PDU session (or --timeout seconds);
  4. parse the log (ue_log_timing.py): t_reg_ms, t_pdu_ms, t_total_ms, status.

The UE ends the run registered with a session, like after `up`, but logging
to the last cycle's file: run it on a UE that no other measurement uses
(--ues-per-slice 1,2 gives ue2_1 for the negative control and ue2_2 here).
The environment must be up. Only the standard library is used.
"""

import argparse
import csv
import importlib.util
import re
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
_spec = importlib.util.spec_from_file_location("ue_log_timing", HERE / "ue_log_timing.py")
timing = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(timing)

FIELDS = ["cycle", "started_at", "status", "t_reg_ms", "t_pdu_ms", "t_total_ms", "tun_ip",
          "auth_resyncs", "nas_timers_expired", "rlf", "dereg_rc", "wall_s", "log"]

# nr-cli finds a UE through /tmp/UERANSIM.proc-table/<hash> = "3 2 7 <pid> <port> 1 <node>".
# A UE that exits after `deregister switch-off` leaves its entry behind, and
# the mn.* containers do not reap children, so the dead nr-ue stays a zombie
# and still passes nr-cli's liveness test. nr-cli then sends to the dead port
# and waits forever (rc 124 under `timeout`; measured 2026-12-22: 5 of 6
# cycles without this cleanup, 0 of 6 with it), so the victim was never
# deregistered. Remove the entries whose pid is gone or a zombie.
CLEAN_PROC_TABLE = (
    'for f in /tmp/UERANSIM.proc-table/*; do [ -f "$f" ] || continue; '
    'p=$(cut -d" " -f4 "$f"); st=$(awk \'/^State:/{print $2}\' /proc/$p/status 2>/dev/null); '
    'if [ -z "$st" ] || [ "$st" = Z ]; then rm -f "$f"; fi; done; true')


def dexec(container: str, cmd: str, timeout: float = 30) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(["docker", "exec", container, "sh", "-c", cmd],
                              capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(cmd, 124, "", f"timeout after {timeout} s")


def ue_imsi(container: str, ue: str) -> str:
    out = dexec(container, f"cat /UERANSIM/config/{ue}.yaml").stdout
    m = re.search(r"supi:\s*'?(imsi-\d+)'?", out)
    if not m:
        raise SystemExit(f"no supi in /UERANSIM/config/{ue}.yaml inside {container}")
    return m.group(1)


def stop_ue(container: str, imsi: str):
    """Deregister (switch-off) and stop nr-ue; returns nr-cli's exit code."""
    dexec(container, CLEAN_PROC_TABLE)
    # 3 s is plenty for a live UE (~70 ms); the timeout guards against a hang.
    r = dexec(container, f"echo \"== $(date +%T.%N)\" >> /tmp/a2_nrcli.log; "
                         f"timeout 3 /UERANSIM/nr-cli {imsi} -e 'deregister switch-off' "
                         ">> /tmp/a2_nrcli.log 2>&1; rc=$?; echo \"rc=$rc\" >> /tmp/a2_nrcli.log; "
                         "echo $rc", timeout=10)
    try:
        rc = int(r.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        rc = None
    time.sleep(1.0)
    dexec(container, "pkill -f '[/]UERANSIM/nr-ue'; true")
    for _ in range(20):
        if dexec(container, "pgrep -f '[/]UERANSIM/nr-ue' >/dev/null").returncode != 0:
            return rc
        time.sleep(0.25)
    dexec(container, "pkill -9 -f '[/]UERANSIM/nr-ue'; true")
    return rc


def run_cycle(container: str, ue: str, imsi: str, n: int, timeout: float) -> dict:
    log = f"/tmp/{ue}.a2cycle{n:02d}.log"
    dereg_rc = stop_ue(container, imsi)
    started = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    t0 = time.monotonic()
    dexec(container, f"rm -f {log}; nohup /UERANSIM/nr-ue -c /UERANSIM/config/{ue}.yaml "
                     f"> {log} 2>&1 &")
    text = ""
    while time.monotonic() - t0 < timeout:
        text = dexec(container, f"cat {log}").stdout
        if "TUN interface[" in text or "Registration Reject" in text:
            break
        time.sleep(0.2)
    wall = time.monotonic() - t0
    r = timing.parse_log(text)
    return {"cycle": n, "started_at": started, "wall_s": round(wall, 3), "log": log,
            "dereg_rc": dereg_rc,
            **{k: r[k] for k in FIELDS if k in r}}


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--ue", default="ue2_2", help="UE name (container mn.<ue>)")
    p.add_argument("--cycles", type=int, default=10)
    p.add_argument("--interval", type=float, default=8.0,
                   help="seconds between cycle starts")
    p.add_argument("--timeout", type=float, default=30.0,
                   help="seconds to wait for the session (T3510 is 15 s)")
    p.add_argument("--out", type=Path, required=True, help="CSV file")
    args = p.parse_args()

    container = f"mn.{args.ue}"
    imsi = ue_imsi(container, args.ue)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    logdir = args.out.with_suffix("")
    logdir.mkdir(exist_ok=True)
    print(f"victim {args.ue} ({imsi}): {args.cycles} cycles every {args.interval} s")
    with open(args.out, "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=FIELDS)
        w.writeheader()
        for n in range(1, args.cycles + 1):
            t_start = time.monotonic()
            row = run_cycle(container, args.ue, imsi, n, args.timeout)
            w.writerow(row)
            fh.flush()
            (logdir / Path(row["log"]).name).write_text(dexec(container, f"cat {row['log']}").stdout)
            print(f"  cycle {n:2d}: {row['status']:24} reg {row['t_reg_ms']} ms  "
                  f"pdu {row['t_pdu_ms']} ms  ip {row['tun_ip']}")
            rest = args.interval - (time.monotonic() - t_start)
            if rest > 0 and n < args.cycles:
                time.sleep(rest)
    return 0


if __name__ == "__main__":
    sys.exit(main())
