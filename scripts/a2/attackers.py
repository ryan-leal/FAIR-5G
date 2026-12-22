#!/usr/bin/env python3
"""A2 prototype: a registration storm from slice-1 subscribers.

    python3 scripts/a2/attackers.py seed --count 50
    python3 scripts/a2/attackers.py start --count 50 --rate 10 --batch-seconds 20
    python3 scripts/a2/attackers.py amf-counters
    python3 scripts/a2/attackers.py stop
    python3 scripts/a2/attackers.py unseed

seed/unseed   add / remove attacker subscribers in MongoDB (IMSI range
              001019000000001.., slice 1's S-NSSAI and profile). Upserts by
              IMSI, so seeding twice is harmless; unseed removes only the reserved
              range 0010190000xxxxx (a subscriber added there by hand is overwritten
              by seed and deleted by unseed).
start         runs container `a2-atk` (the UE image) with a loop:
              `nr-ue -n COUNT -t TEMPO` for BATCH seconds, kill -9, again.
              TEMPO = BATCH/COUNT, so the COUNT registrations are spread over
              the batch and the offered rate is steady at COUNT/BATCH reg/s
              (measured 2026-12-02: 50 UEs / 15 s -> 3.4 reg/s served by the AMF).
              No PDU sessions (sessions: []): the load stays on AMF/AUSF/UDM.
stop          removes the container.
amf-counters  the AMF's Prometheus registration counters (read through the
              prometheus container), to measure the rate actually served.

PROTOTYPE LIMITATION: the attackers reach the EXISTING gNB through the
`fair5g-access` Docker network, so the gNB (RLS socket, NGAP association) is
shared with the victim, and they bypass the OVS switch (M1 is not changed; the
attacker simply does not cross it). The design (notes/a2_design.md) puts them
behind a second gNB instead.
"""

import argparse
import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))
from fair5gctl.core.slicing import build_slice_specs  # noqa: E402

CONTAINER = "a2-atk"
ACCESS_NETWORK = "fair5g-access"
ATTACKER_IP = "10.34.0.150"           # below the UEs (.200+), above Docker's IPAM picks
UE_IMAGE = "fair5g-ue:v3.2.7"
IMSI_PREFIX = "00101"                 # MCC 001, MNC 01
MSIN_BASE = 9000000000                # attacker MSINs: 9000000001, 9000000002, ...
MAX_COUNT = 1000
# exactly the attacker range 00101 9000000001 .. 9000001000 (MSIN 90000 + 5 digits)
UNSEED_RE = f"^{IMSI_PREFIX}90000\\d{{5}}$"


def attacker_imsi(k: int) -> str:
    return f"{IMSI_PREFIX}{MSIN_BASE + k:010d}"


def sh(cmd: list, **kw) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, **kw)


def slice1():
    return build_slice_specs(2)[0]


def seed_js(count: int) -> str:
    s = slice1()
    ambr = {"downlink": {"value": s.ambr_down_mbps, "unit": 2},
            "uplink": {"value": s.ambr_up_mbps, "unit": 2}}
    template = {
        "subscribed_rau_tau_timer": 12, "network_access_mode": 0, "subscriber_status": 0,
        "access_restriction_data": 32,
        "slice": [{"sst": s.sst, "sd": s.sd_hex, "default_indicator": True, "session": [{
            "name": "internet", "type": 3,
            "qos": {"index": s.qos_index, "arp": {"priority_level": 8,
                                                  "pre_emption_capability": 1,
                                                  "pre_emption_vulnerability": 1}},
            "ambr": ambr, "pcc_rule": []}]}],
        "ambr": ambr,
        "security": {"k": "0" * 32, "amf": "8000", "op": None, "opc": "0" * 32},
        "schema_version": 1, "__v": 0,
    }
    imsis = [attacker_imsi(k) for k in range(1, count + 1)]
    return f"""
db = db.getSiblingDB("open5gs");
const t = {json.dumps(template)};
const ops = {json.dumps(imsis)}.map(i => ({{updateOne: {{filter: {{imsi: i}},
  update: {{$set: Object.assign({{imsi: i}}, t)}}, upsert: true}}}}));
const r = db.subscribers.bulkWrite(ops);
print(`[a2] attackers upserted=${{r.upsertedCount}} matched=${{r.matchedCount}} total=${{db.subscribers.countDocuments()}}`);
"""


def mongo(js: str) -> str:
    with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False) as fh:
        fh.write(js)
        path = fh.name
    try:
        cp = sh(["docker", "cp", path, "db:/tmp/a2.js"])
        if cp.returncode:
            raise SystemExit(f"docker cp failed: {cp.stderr.strip()}")
        r = sh(["docker", "exec", "db", "mongosh", "--quiet", "--file", "/tmp/a2.js"])
        if r.returncode:
            raise SystemExit(f"mongosh failed: {r.stdout}{r.stderr}")
        return r.stdout.strip()
    finally:
        Path(path).unlink(missing_ok=True)


def cmd_seed(args) -> int:
    print(mongo(seed_js(args.count)))
    return 0


def cmd_unseed(args) -> int:
    print(mongo(f"""
db = db.getSiblingDB("open5gs");
const r = db.subscribers.deleteMany({{imsi: /{UNSEED_RE}/}});
print(`[a2] attackers deleted=${{r.deletedCount}} total=${{db.subscribers.countDocuments()}}`);
"""))
    return 0


def gnb_access_ip() -> str:
    out = sh(["docker", "inspect", "-f",
              "{{with index .NetworkSettings.Networks \"%s\"}}{{.IPAddress}}{{end}}" % ACCESS_NETWORK,
              "gnb"]).stdout.strip()
    if not re.fullmatch(r"\d+\.\d+\.\d+\.\d+", out):
        raise SystemExit(f"gnb has no address on {ACCESS_NETWORK} (got {out!r}): is the environment up?")
    return out


def ue_config(gnb_ip: str) -> str:
    s = slice1()
    return f"""supi: 'imsi-{attacker_imsi(1)}'
mcc: '001'
mnc: '01'
key: '00000000000000000000000000000000'
op: '00000000000000000000000000000000'
opType: 'OPC'
amf: '8000'
imei: '356938035643803'
imeiSv: '4370816125816151'
gnbSearchList:
  - {gnb_ip}
uacAic:
  mps: false
  mcs: false
uacAcc:
  normalClass: 0
  class11: false
  class12: false
  class13: false
  class14: false
  class15: false
sessions: []
configured-nssai:
  - sst: {s.sst}
    sd: 0x{s.sd_hex}
default-nssai:
  - sst: {s.sst}
    sd: 0x{s.sd_hex}
integrity:
  IA1: true
  IA2: true
  IA3: true
ciphering:
  EA1: true
  EA2: true
  EA3: true
integrityMaxRate:
  uplink: 'full'
  downlink: 'full'
"""


def cmd_start(args) -> int:
    if sh(["docker", "inspect", CONTAINER]).returncode == 0:
        raise SystemExit(f"{CONTAINER} already exists: run `stop` first")
    gnb_ip = gnb_access_ip()          # before creating anything: it may raise
    tempo = max(1, int(1000.0 * args.batch_seconds / args.count))
    loop = (f"i=0; while true; do i=$((i+1)); "
            f"echo \"[a2] batch $i $(date -u +%FT%T.%3NZ)\" >> /tmp/atk_batches.log; "
            f"/UERANSIM/nr-ue -c /tmp/atk.yaml -n {args.count} -t {tempo} -l "
            f"> /tmp/atk_batch.log 2>&1 & p=$!; sleep {args.batch_seconds}; "
            f"kill -9 $p 2>/dev/null; wait $p 2>/dev/null; done")
    # No default route: like the topology UEs (#34, network_mode none), the
    # attackers must not reach the host's published ports or the internet
    # through the access bridge's gateway. They only need the gNB, on-link.
    # (NET_ADMIN is needed for that and only applies to this container's netns.)
    r = sh(["docker", "create", "--name", CONTAINER, "--network", ACCESS_NETWORK,
            "--ip", ATTACKER_IP, "--cpus", str(args.cpus), "--cap-add", "NET_ADMIN",
            "--entrypoint", "sh", UE_IMAGE, "-c",
            "ip route del default 2>/dev/null; "
            "if ip route | grep -q '^default'; then echo 'default route left' > /tmp/atk_route_error; exit 1; fi; "
            f"while [ ! -f /tmp/atk.yaml ]; do sleep 0.2; done; {loop}"])
    if r.returncode:
        raise SystemExit(f"docker create failed: {r.stderr.strip()}")
    with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False) as fh:
        fh.write(ue_config(gnb_ip))
        cfg = fh.name
    try:
        sh(["docker", "start", CONTAINER])
        # copy under another name and rename: the loop must never read a half-written file
        r = sh(["docker", "cp", cfg, f"{CONTAINER}:/tmp/atk.yaml.part"])
        if r.returncode == 0:
            r = sh(["docker", "exec", CONTAINER, "mv", "/tmp/atk.yaml.part", "/tmp/atk.yaml"])
        if r.returncode:
            sh(["docker", "rm", "-f", CONTAINER])
            raise SystemExit(f"could not install the attacker config: {r.stderr.strip()}")
    finally:
        Path(cfg).unlink(missing_ok=True)
    print(f"[a2] {CONTAINER} started: {args.count} UEs, one every {tempo} ms, batches of "
          f"{args.batch_seconds} s -> offered ~{args.count / args.batch_seconds:.1f} reg/s, "
          f"cpus={args.cpus}")
    return 0


def cmd_stop(_args) -> int:
    r = sh(["docker", "rm", "-f", CONTAINER])
    print(f"[a2] {CONTAINER} removed" if r.returncode == 0 else f"[a2] {r.stderr.strip()}")
    return 0


AMF_COUNTER_RE = re.compile(r"^(fivegs_amffunction_rm_reg\w+|ran_ue|amf_session|gnb)(\{[^}]*\})?\s+([\d.e+-]+)$")


def cmd_amf_counters(_args) -> int:
    r = sh(["docker", "exec", "prometheus", "wget", "-qO-", "http://amf.open5gs.org:9090/metrics"])
    if r.returncode:
        raise SystemExit(f"could not read the AMF metrics: {r.stderr.strip()}")
    counters = {}
    for line in r.stdout.splitlines():
        m = AMF_COUNTER_RE.match(line.strip())
        if m:
            counters[m.group(1) + (m.group(2) or "")] = float(m.group(3))
    print(json.dumps(counters, indent=2, sort_keys=True))
    return 0


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    for name in ("seed", "start"):
        sp = sub.add_parser(name)
        sp.add_argument("--count", type=int, required=True)
        if name == "start":
            sp.add_argument("--batch-seconds", type=int, default=20,
                            help="offered rate = count / batch-seconds registrations/s")
            sp.add_argument("--cpus", type=float, default=1.0,
                            help="docker --cpus cap for the attacker container")
    for name in ("stop", "unseed", "amf-counters"):
        sub.add_parser(name)
    args = p.parse_args()
    if getattr(args, "count", 1) < 1 or getattr(args, "count", 1) > MAX_COUNT:
        p.error(f"--count must be in 1..{MAX_COUNT}")
    if getattr(args, "batch_seconds", 1) < 1:
        p.error("--batch-seconds must be >= 1")
    return {"seed": cmd_seed, "unseed": cmd_unseed, "start": cmd_start, "stop": cmd_stop,
            "amf-counters": cmd_amf_counters}[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())
