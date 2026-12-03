#!/usr/bin/env python3
"""Registration and PDU session timing from a UERANSIM v3.2.7 UE log (A2).

    python3 scripts/a2/ue_log_timing.py /tmp/ue2_2.cycle01.log

The UE logs every NAS step with a millisecond timestamp:

    [2026-11-19 01:25:47.155] [nas] [debug] Sending Initial Registration
    [2026-11-19 01:25:47.174] [nas] [info] Initial Registration is successful
    [2026-11-19 01:25:47.174] [nas] [debug] Sending PDU Session Establishment Request
    [2026-11-19 01:25:47.410] [nas] [info] PDU Session establishment is successful PSI[1]
    [2026-11-19 01:25:47.431] [app] [info] Connection setup for PDU session[1] is
        successful, TUN interface[uesimtun0, 10.46.0.2] is up.

t_reg_ms   Sending Initial Registration -> Initial Registration is successful
t_pdu_ms   Sending PDU Session Establishment Request -> PDU Session establishment is successful
t_total_ms first log line -> TUN interface up

Only the FIRST occurrence of each event counts: the log of one cycle holds one
registration. Logs of several UEs (nr-ue -n) are not supported.
"""

import json
import re
import sys
from datetime import datetime

LINE_RE = re.compile(r"^\[(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\.\d{3})\] \[([^\]]+)\] \[(\w+)\] (.*)$")

EVENTS = [
    ("reg_start", re.compile(r"^Sending Initial Registration")),
    ("reg_ok", re.compile(r"^Initial Registration is successful")),
    ("pdu_start", re.compile(r"^Sending PDU Session Establishment Request")),
    ("pdu_ok", re.compile(r"^PDU Session establishment is successful")),
    ("tun_up", re.compile(r"TUN interface\[[^,\]]+, ([\d.]+)\] is up")),
    ("reg_reject", re.compile(r"registration reject", re.I)),
    ("pdu_reject", re.compile(r"PDU Session Establishment Reject", re.I)),
    ("rlf", re.compile(r"radio link failure|signal lost", re.I)),
]
AUTH_RESYNC_RE = re.compile(r"Authentication Failure due to SQN out of range")
TIMER_RE = re.compile(r"NAS timer\[(\d+)\] expired")


def _ts(text: str) -> datetime:
    return datetime.strptime(text, "%Y-%m-%d %H:%M:%S.%f")


def _ms(a, b):
    if a is None or b is None:
        return None
    return round((b - a).total_seconds() * 1000.0, 3)


def parse_log(text: str) -> dict:
    first = None
    seen = {}
    tun_ip = None
    resyncs = 0
    timers = []
    for line in text.splitlines():
        m = LINE_RE.match(line.strip())
        if not m:
            continue
        ts, msg = _ts(m.group(1)), m.group(4)
        if first is None:
            first = ts
        if AUTH_RESYNC_RE.search(msg):
            resyncs += 1
        t = TIMER_RE.search(msg)
        if t:
            timers.append(int(t.group(1)))
        for name, rx in EVENTS:
            if name in seen:
                continue
            hit = rx.search(msg)
            if hit:
                seen[name] = ts
                if name == "tun_up":
                    tun_ip = hit.group(1)

    if first is None:
        status = "no_log"
    elif "reg_reject" in seen:
        status = "registration_rejected"
    elif "reg_ok" not in seen:
        status = "registration_incomplete"
    elif "pdu_reject" in seen:
        status = "pdu_rejected"
    elif "pdu_ok" not in seen:
        status = "pdu_incomplete"
    else:
        status = "ok"

    return {
        "status": status,
        "t_reg_ms": _ms(seen.get("reg_start"), seen.get("reg_ok")),
        "t_pdu_ms": _ms(seen.get("pdu_start"), seen.get("pdu_ok")),
        "t_total_ms": _ms(first, seen.get("tun_up")),
        "tun_ip": tun_ip,
        "auth_resyncs": resyncs,
        "nas_timers_expired": timers,
        "rlf": "rlf" in seen,
        "first_line_at": first.isoformat(timespec="milliseconds") if first else None,
    }


def main(argv) -> int:
    if len(argv) != 2:
        print(__doc__.splitlines()[2].strip(), file=sys.stderr)
        return 2
    with open(argv[1], errors="replace") as fh:
        print(json.dumps(parse_log(fh.read()), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
