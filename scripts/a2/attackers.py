#!/usr/bin/env python3
"""A2: a registration storm from slice-1 subscribers, from N generators.

    python3 scripts/a2/attackers.py seed --count 400
    python3 scripts/a2/attackers.py start --count 400 --batch-seconds 10 --generators 2
    python3 scripts/a2/attackers.py check      # exit 1 unless every generator runs
    python3 scripts/a2/attackers.py logs       # batch log of every generator
    python3 scripts/a2/attackers.py amf-counters
    python3 scripts/a2/attackers.py stop
    python3 scripts/a2/attackers.py unseed

seed/unseed   add / remove attacker subscribers in MongoDB (IMSI range
              001019000000001.., slice 1's S-NSSAI and profile). Upserts by
              IMSI, so seeding twice is harmless; unseed removes only the reserved
              range 0010190000xxxxx (a subscriber added there by hand is overwritten
              by seed and deleted by unseed).
start         runs GENERATORS containers `a2-atk-1`.. (the UE image), each with
              COUNT/GENERATORS distinct IMSIs and a loop: `nr-ue -n K -t TEMPO`
              for BATCH seconds, kill -9, again. TEMPO = BATCH/K, so each
              generator spreads its registrations over the batch and the
              offered rate is steady at COUNT/BATCH reg/s in total.
              One generator capped at --cpus 1.0 topped out at ~33 reg/s
              (calibration of 2026-12-22): above that, use more generators.
              No PDU sessions (sessions: []): the load stays on AMF/AUSF/UDM.
              --via gnb2 (default): the generators sit on the fair5g-attack
              network and register through A2's second gNB (`up --a2-gnb2`),
              which shares nothing with the victim but the core.
              --via gnb: the prototype of 2026-12-22, on fair5g-access through
              the victim's gNB (shared RLS socket and N2 SCTP association;
              they bypass the OVS switch, M1 is not changed).
stop          removes every a2-atk* container.
check         exit 0 when there are generators and all of them are running.
logs          the batch log of every generator.
amf-counters  the AMF's Prometheus registration counters (read through the
              prometheus container), to measure the rate actually served.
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

CONTAINER_PREFIX = "a2-atk"           # generators a2-atk-1, a2-atk-2, ...
MAX_GENERATORS = 4
# Where the generators sit and which gNB they register through. Fixed
# addresses: below the UEs (.200+) on the access network, and above Docker's
# IPAM picks on both networks.
VIA = {
    "gnb2": {"gnb": "gnb2", "network": "fair5g-attack", "first_ip": "10.35.0.100"},
    "gnb": {"gnb": "gnb", "network": "fair5g-access", "first_ip": "10.34.0.150"},
}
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


def gnb_ip(via: str) -> str:
    v = VIA[via]
    out = sh(["docker", "inspect", "-f",
              "{{with index .NetworkSettings.Networks \"%s\"}}{{.IPAddress}}{{end}}" % v["network"],
              v["gnb"]]).stdout.strip()
    if not re.fullmatch(r"\d+\.\d+\.\d+\.\d+", out):
        hint = " (started with --a2-gnb2?)" if via == "gnb2" else ""
        raise SystemExit(f"{v['gnb']} has no address on {v['network']} (got {out!r}): "
                         f"is the environment up{hint}?")
    return out


def generator_ip(via: str, g: int) -> str:
    a, b, c, d = VIA[via]["first_ip"].split(".")
    return f"{a}.{b}.{c}.{int(d) + g - 1}"


def plan(count: int, generators: int, batch_seconds: int) -> list:
    """[(generator, first attacker index, UEs, tempo ms)] for `start`."""
    if count % generators:
        raise ValueError(f"--count {count} is not a multiple of --generators {generators}")
    per = count // generators
    tempo = max(1, int(1000.0 * batch_seconds / per))
    return [(g, 1 + (g - 1) * per, per, tempo) for g in range(1, generators + 1)]


def generator_names() -> list:
    out = sh(["docker", "ps", "-a", "--filter", f"name=^{CONTAINER_PREFIX}",
              "--format", "{{.Names}}"]).stdout.split()
    return sorted(n for n in out if n == CONTAINER_PREFIX or n.startswith(CONTAINER_PREFIX + "-"))


def ue_config(gnb_ip: str, first: int = 1) -> str:
    s = slice1()
    return f"""supi: 'imsi-{attacker_imsi(first)}'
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


def generator_cmd(per: int, tempo: int, batch_seconds: int) -> str:
    loop = (f"i=0; while true; do i=$((i+1)); "
            f"echo \"[a2] batch $i $(date -u +%FT%T.%3NZ)\" >> /tmp/atk_batches.log; "
            f"/UERANSIM/nr-ue -c /tmp/atk.yaml -n {per} -t {tempo} -l "
            f"> /tmp/atk_batch.log 2>&1 & p=$!; sleep {batch_seconds}; "
            f"kill -9 $p 2>/dev/null; wait $p 2>/dev/null; done")
    # No default route: like the topology UEs (#34, network_mode none), the
    # generators must not reach the host's published ports or the internet
    # through a bridge gateway (fair5g-attack is internal: it has none). They
    # only need their gNB, on-link. NET_ADMIN is needed for that and applies
    # only to the container's own netns.
    return ("ip route del default 2>/dev/null; "
            "if ip route | grep -q '^default'; then echo 'default route left' > /tmp/atk_route_error; exit 1; fi; "
            f"while [ ! -f /tmp/atk.yaml ]; do sleep 0.2; done; {loop}")


def cmd_start(args) -> int:
    left = generator_names()
    if left:
        raise SystemExit(f"{', '.join(left)} already exist: run `stop` first")
    try:
        steps = plan(args.count, args.generators, args.batch_seconds)
    except ValueError as e:
        raise SystemExit(str(e))
    ip = gnb_ip(args.via)             # before creating anything: it may raise
    network = VIA[args.via]["network"]
    created = []
    try:
        for g, first, per, tempo in steps:
            name = f"{CONTAINER_PREFIX}-{g}"
            r = sh(["docker", "create", "--name", name, "--network", network,
                    "--ip", generator_ip(args.via, g), "--cpus", str(args.cpus),
                    "--cap-add", "NET_ADMIN", "--label", f"fair5g.a2.via={args.via}",
                    "--entrypoint", "sh", UE_IMAGE, "-c", generator_cmd(per, tempo, args.batch_seconds)])
            if r.returncode:
                raise SystemExit(f"docker create {name} failed: {r.stderr.strip()}")
            created.append(name)
            with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False) as fh:
                fh.write(ue_config(ip, first))
                cfg = fh.name
            try:
                r = sh(["docker", "start", name])
                # copy under another name and rename: the loop must never read a half-written file
                if r.returncode == 0:
                    r = sh(["docker", "cp", cfg, f"{name}:/tmp/atk.yaml.part"])
                if r.returncode == 0:
                    r = sh(["docker", "exec", name, "mv", "/tmp/atk.yaml.part", "/tmp/atk.yaml"])
                if r.returncode:
                    raise SystemExit(f"could not start {name}: {r.stderr.strip()}")
            finally:
                Path(cfg).unlink(missing_ok=True)
            print(f"[a2] {name} started via {args.via} ({ip}): attackers {first}..{first + per - 1}, "
                  f"one every {tempo} ms, batches of {args.batch_seconds} s, cpus={args.cpus}")
    except SystemExit:
        for name in created:          # all or nothing
            sh(["docker", "rm", "-f", name])
        raise
    print(f"[a2] {args.generators} generator(s), {args.count} UEs -> offered "
          f"~{args.count / args.batch_seconds:.1f} reg/s in total")
    return 0


def cmd_stop(_args) -> int:
    names = generator_names()
    if not names:
        print("[a2] no generator to remove")
    for name in names:
        r = sh(["docker", "rm", "-f", name])
        print(f"[a2] {name} removed" if r.returncode == 0 else f"[a2] {r.stderr.strip()}")
    return 0


def cmd_check(_args) -> int:
    names = generator_names()
    states = {n: sh(["docker", "inspect", "-f", "{{.State.Running}}", n]).stdout.strip()
              for n in names}
    for n, st in states.items():
        print(f"[a2] {n} running={st}")
    if not names:
        print("[a2] no generator")
    return 0 if names and all(st == "true" for st in states.values()) else 1


def cmd_logs(_args) -> int:
    for n in generator_names():
        r = sh(["docker", "exec", n, "sh", "-c",
                "cat /tmp/atk_batches.log; tail -40 /tmp/atk_batch.log"])
        print(f"===== {n}\n{r.stdout}{r.stderr}")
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
                            help="docker --cpus cap of EACH generator container")
            sp.add_argument("--generators", type=int, default=1,
                            help=f"generator containers (1..{MAX_GENERATORS}); --count is "
                                 "split evenly among them")
            sp.add_argument("--via", choices=sorted(VIA), default="gnb2",
                            help="gnb2: A2's second gNB (needs `up --a2-gnb2`); gnb: the "
                                 "victim's gNB (the shared-gNB prototype)")
    for name in ("stop", "unseed", "amf-counters", "check", "logs"):
        sub.add_parser(name)
    args = p.parse_args()
    if getattr(args, "count", 1) < 1 or getattr(args, "count", 1) > MAX_COUNT:
        p.error(f"--count must be in 1..{MAX_COUNT}")
    if getattr(args, "batch_seconds", 1) < 1:
        p.error("--batch-seconds must be >= 1")
    if not 1 <= getattr(args, "generators", 1) <= MAX_GENERATORS:
        p.error(f"--generators must be in 1..{MAX_GENERATORS}")
    return {"seed": cmd_seed, "unseed": cmd_unseed, "start": cmd_start, "stop": cmd_stop,
            "check": cmd_check, "logs": cmd_logs,
            "amf-counters": cmd_amf_counters}[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())
