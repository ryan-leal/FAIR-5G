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
              001019000000001.., slice 1's S-NSSAI and profile). `seed --count N`
              seeds 3N IMSIs: the three rotating sets `start --count N` uses
              with the default teardown (N with --teardown kill9). Upserts by
              IMSI, so seeding twice is harmless; unseed removes only the reserved
              range 0010190000xxxxx (a subscriber added there by hand is overwritten
              by seed and deleted by unseed).
start         runs GENERATORS containers `a2-atk-1`.. (the UE image, with
              --init), each running scripts/a2/generator.sh: every BATCH
              seconds a new `nr-ue -n K -t TEMPO` (K = COUNT/GENERATORS, TEMPO =
              BATCH/K), so each generator spreads its registrations over the
              batch and the offered rate is steady at COUNT/BATCH reg/s in
              total. --teardown dereg (default, decision I of 2026-12-23): the
              batches rotate over three IMSI sets and each batch's UEs are
              switched off one by one during the next batch, in the order
              they started and at the pace they registered (`nr-cli ...
              deregister switch-off`); the AMF also sees those
              deregistrations (so the stimulus is register + deregister, not
              the kill9 storm of 2026-12-22). --teardown kill9: the 2026-12-22
              loop (one set, the whole batch killed every BATCH s), which made
              nr-gnb segfault; only to reproduce old runs.
              One generator capped at --cpus 1.0 topped out at ~33 reg/s
              (calibration of 2026-12-22): above that, use more generators.
              No PDU sessions (sessions: []): the load stays on AMF/AUSF/UDM.
              --via gnb2 (default): the generators sit on the fair5g-attack
              network and register through A2's second gNB (`up --a2-gnb2`),
              which shares nothing with the victim but the core.
              --via gnb: the prototype of 2026-12-22, on fair5g-access through
              the victim's gNB (shared RLS socket and N2 SCTP association;
              they bypass the OVS switch, M1 is not changed).
stop          asks every dereg generator to stop (/tmp/atk_stop: the batch in
              flight finishes and is switched off gradually), waits until they
              all exit (at most 2 x BATCH + 30 s), then removes every a2-atk*
              container. --force removes them at once (UEs vanish together).
check         exit 0 when there are generators and all of them are running.
burn          the CPU control (2026-12-23): `burn --pcts 30,30,30,35,20` runs one
              container a2-cpu-<k> per value, each a busy loop capped at that
              share of one CPU by CFS (--cpu-period 10 ms, so the cap applies
              in 10 ms slices, not in 100 ms bursts), with no network and no
              subscriber: the storm's CPU load on the VM without one
              registration at the AMF. The values come from the storm's
              `docker stats` (scripts/a2/cpu_profile.py).
burn-stop     removes every a2-cpu* container.
logs          the batch log of every generator.
amf-counters  the AMF's Prometheus registration counters (read through the
              prometheus container), to measure the rate actually served.
amf-quota     the AMF CPU quota feasibility test (2026-12-23): `amf-quota --pct 5`
              caps ONLY the amf container (open5gs-amfd; AUSF, UDM, UDR, PCF,
              NSSF, NRF, SMF and the UPFs are separate containers and keep no
              cap) at 5 % of one CPU per --period-ms (default 100 ms, Docker's
              and Kubernetes' CFS period: the AMF may run 5 ms and then wait up
              to 95 ms). `amf-quota --clear` removes the cap (cpu.max "max"),
              `amf-quota --show` prints cpu.max. Every change is read back
              from the cgroup; exit 1 if it did not take. `down` recreates
              the container, so a cap never outlives the environment.
"""

import argparse
import json
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))
from fair5gctl.core.slicing import build_slice_specs  # noqa: E402

CONTAINER_PREFIX = "a2-atk"           # generators a2-atk-1, a2-atk-2, ...
BURN_PREFIX = "a2-cpu"                # CPU control a2-cpu-1, ...
BURN_PERIOD_US = 10000
MAX_BURNERS = 8
MIN_BURN_PCT = 10.0                   # 1 ms (CFS's minimum quota) per 10 ms period
MAX_GENERATORS = 4
AMF_CONTAINER = "amf"
AMF_PERIOD_MS = 100                   # Docker's default CFS period (also Kubernetes')
MIN_QUOTA_US = 1000                   # CFS's minimum quota
MAX_AMF_PCT = 400.0                   # the VM has 4 vCPUs
CGROUP_FS = Path("/sys/fs/cgroup")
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
MAX_IMSIS = 1500                      # seeded attacker IMSIs at most
SETS = {"dereg": 3, "kill9": 1}       # IMSI sets per generator, per teardown
MAX_COUNT = {"dereg": 500, "kill9": 1000}   # `start --count`, per teardown
MAX_UES_PER_PROCESS = 512             # nr-ue: "Number of UEs is too big" above it
TEARDOWNS = ("dereg", "kill9")
GENERATOR_SH = Path(__file__).resolve().parent / "generator.sh"
# exactly the attacker range 00101 9000000001 .. 9000099999 (MSIN 90000 + 5 digits)
UNSEED_RE = f"^{IMSI_PREFIX}90000\\d{{5}}$"


def attacker_imsi(k: int) -> str:
    return f"{IMSI_PREFIX}{MSIN_BASE + k:010d}"


def sh(cmd: list, **kw) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, **kw)


def slice1():
    return build_slice_specs(2)[0]


def seed_js(count: int, teardown: str = "dereg") -> str:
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
    imsis = [attacker_imsi(k) for k in range(1, SETS[teardown] * count + 1)]   # every set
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
    print(mongo(seed_js(args.count, args.teardown)))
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


def plan(count: int, generators: int, batch_seconds: int, teardown: str = "dereg") -> list:
    """[(generator, [first attacker index of each IMSI set], UEs, tempo ms)].

    dereg: generator g owns 3 x UEs consecutive attacker indices, three sets
    (seeded by `seed --count COUNT`); kill9: one set, the 2026-12-22 layout.
    """
    if teardown not in TEARDOWNS:
        raise ValueError(f"unknown teardown {teardown!r}")
    if count % generators:
        raise ValueError(f"--count {count} is not a multiple of --generators {generators}")
    if count > MAX_COUNT[teardown]:
        raise ValueError(f"--count {count} is above {MAX_COUNT[teardown]} with --teardown "
                         f"{teardown} ({MAX_IMSIS} seeded IMSIs at most)")
    per = count // generators
    if per > MAX_UES_PER_PROCESS:
        raise ValueError(f"{per} UEs per generator: one nr-ue takes at most "
                         f"{MAX_UES_PER_PROCESS}; use more generators")
    if teardown == "dereg" and batch_seconds < 4:
        raise ValueError("--teardown dereg needs --batch-seconds >= 4 (the watcher's grace "
                         "is BATCH - 1 s, at most 10 s)")
    tempo = max(1, int(1000.0 * batch_seconds / per))
    n = SETS[teardown]
    return [(g, [1 + ((g - 1) * n + k) * per for k in range(n)], per, tempo)
            for g in range(1, generators + 1)]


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


def generator_cmd(per: int, tempo: int, batch_seconds: int, teardown: str = "dereg",
                  firsts=(1,)) -> str:
    # the script takes MSINs (IMSI = 00101 + MSIN), not attacker indices
    args = f"{teardown} {per} {tempo} {batch_seconds} " + " ".join(
        str(MSIN_BASE + f) for f in firsts)
    loop = ("while [ ! -f /tmp/atk_gen.sh ]; do sleep 0.2; done; "
            f"exec bash /tmp/atk_gen.sh {args}")
    # No default route: like the topology UEs (#34, network_mode none), the
    # generators must not reach the host's published ports or the internet
    # through a bridge gateway (fair5g-attack is internal: it has none). They
    # only need their gNB, on-link. NET_ADMIN is needed for that and applies
    # only to the container's own netns.
    return ("ip route del default 2>/dev/null; "
            "if ip route | grep -q '^default'; then echo 'default route left' > /tmp/atk_route_error; exit 1; fi; "
            f"{loop}")


def cmd_start(args) -> int:
    left = generator_names()
    if left:
        raise SystemExit(f"{', '.join(left)} already exist: run `stop` first")
    try:
        steps = plan(args.count, args.generators, args.batch_seconds, args.teardown)
    except ValueError as e:
        raise SystemExit(str(e))
    ip = gnb_ip(args.via)             # before creating anything: it may raise
    network = VIA[args.via]["network"]
    created = []
    try:
        for g, firsts, per, tempo in steps:
            first = firsts[0]
            name = f"{CONTAINER_PREFIX}-{g}"
            # --init: tini as PID 1 reaps the generator's double-forked nr-cli calls
            r = sh(["docker", "create", "--name", name, "--init", "--network", network,
                    "--ip", generator_ip(args.via, g), "--cpus", str(args.cpus),
                    "--cap-add", "NET_ADMIN", "--label", f"fair5g.a2.via={args.via}",
                    "--label", f"fair5g.a2.teardown={args.teardown}",
                    "--label", f"fair5g.a2.batch_s={args.batch_seconds}",
                    "--entrypoint", "sh", UE_IMAGE, "-c",
                    generator_cmd(per, tempo, args.batch_seconds, args.teardown, firsts)])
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
                    r = sh(["docker", "cp", str(GENERATOR_SH), f"{name}:/tmp/atk_gen.sh.part"])
                if r.returncode == 0:
                    r = sh(["docker", "exec", name, "mv", "/tmp/atk_gen.sh.part", "/tmp/atk_gen.sh"])
                if r.returncode == 0:
                    r = sh(["docker", "cp", cfg, f"{name}:/tmp/atk.yaml.part"])
                if r.returncode == 0:
                    r = sh(["docker", "exec", name, "mv", "/tmp/atk.yaml.part", "/tmp/atk.yaml"])
                if r.returncode:
                    raise SystemExit(f"could not start {name}: {r.stderr.strip()}")
            finally:
                Path(cfg).unlink(missing_ok=True)
            sets = " / ".join(f"{f}..{f + per - 1}" for f in firsts)
            print(f"[a2] {name} started via {args.via} ({ip}): attackers {sets}, "
                  f"one every {tempo} ms, batches of {args.batch_seconds} s, "
                  f"teardown {args.teardown}, cpus={args.cpus}")
    except SystemExit:
        for name in created:          # all or nothing
            sh(["docker", "rm", "-f", name])
        raise
    print(f"[a2] {args.generators} generator(s), {args.count} UEs -> offered "
          f"~{args.count / args.batch_seconds:.1f} reg/s in total")
    return 0


def label(name: str, key: str) -> str:
    return sh(["docker", "inspect", "-f",
               "{{index .Config.Labels \"%s\"}}" % key, name]).stdout.strip()


def running(name: str) -> bool:
    return sh(["docker", "inspect", "-f", "{{.State.Running}}", name]).stdout.strip() == "true"


def cmd_stop(args) -> int:
    """Graceful for dereg generators: /tmp/atk_stop, wait for them to exit, then rm."""
    names = generator_names()
    if not names:
        print("[a2] no generator to remove")
        return 0
    graceful = [n for n in names if not args.force and running(n)
                and label(n, "fair5g.a2.teardown") == "dereg"]
    for n in graceful:
        sh(["docker", "exec", n, "touch", "/tmp/atk_stop"])
    if graceful:
        batch = max(int(label(n, "fair5g.a2.batch_s") or 20) for n in graceful)
        deadline = time.monotonic() + 2 * batch + 30
        print(f"[a2] asked {len(graceful)} generator(s) to switch their UEs off "
              f"(up to {2 * batch + 30} s)")
        while time.monotonic() < deadline and any(running(n) for n in graceful):
            time.sleep(1)
        for n in graceful:
            state = "did not exit in time: removed by force" if running(n) else "exited"
            with tempfile.TemporaryDirectory() as tmp:
                sh(["docker", "cp", f"{n}:/tmp/atk_batches.log", f"{tmp}/log"])
                log = Path(f"{tmp}/log").read_text() if Path(f"{tmp}/log").exists() else ""
            failed = sum(int(x) for x in re.findall(r"failed=(\d+)", log))
            terms = sum(int(x) for x in re.findall(r"term=(\d+)", log))
            held = sum(int(x) for x in re.findall(r"held=(\d+)", log))
            print(f"===== {n} batch log\n{log}", end="")
            print(f"[a2] {n} {state}; failed switch-offs {failed}, batches ended by "
                  f"SIGTERM {terms}, UEs still held at a SIGTERM {held}")
    rc = 0
    for name in names:
        r = sh(["docker", "rm", "-f", name])
        print(f"[a2] {name} removed" if r.returncode == 0 else f"[a2] {r.stderr.strip()}")
        rc = rc or r.returncode
    return 1 if rc else 0


def parse_pcts(text: str) -> list:
    """'30,30.5,20' -> [30.0, 30.5, 20.0]; each in (0, 100], at most MAX_BURNERS."""
    try:
        vals = [float(x) for x in text.split(",") if x.strip()]
    except ValueError:
        raise ValueError(f"--pcts {text!r}: comma-separated numbers expected")
    if not vals or len(vals) > MAX_BURNERS or not all(MIN_BURN_PCT <= v <= 100 for v in vals):
        raise ValueError(f"--pcts {text!r}: 1..{MAX_BURNERS} values, each in "
                         f"[{MIN_BURN_PCT:g}, 100] (CFS: at least 1 ms per 10 ms period)")
    return vals


def burn_create_cmd(k: int, pct: float) -> list:
    quota = int(round(BURN_PERIOD_US * pct / 100.0))
    return ["docker", "create", "--name", f"{BURN_PREFIX}-{k}", "--init", "--network", "none",
            "--cpu-period", str(BURN_PERIOD_US), "--cpu-quota", str(quota),
            "--label", f"fair5g.a2.burn_pct={pct}",
            "--entrypoint", "bash", UE_IMAGE, "-c", "while :; do :; done"]


def burner_names() -> list:
    out = sh(["docker", "ps", "-a", "--filter", f"name=^{BURN_PREFIX}-",
              "--format", "{{.Names}}"]).stdout.split()
    return sorted(n for n in out if n.startswith(BURN_PREFIX + "-"))


def cmd_burn(args) -> int:
    if burner_names():
        raise SystemExit(f"{', '.join(burner_names())} already exist: run `burn-stop` first")
    try:
        pcts = parse_pcts(args.pcts)
    except ValueError as e:
        raise SystemExit(str(e))
    try:
        for k, pct in enumerate(pcts, start=1):
            for cmd in (burn_create_cmd(k, pct), ["docker", "start", f"{BURN_PREFIX}-{k}"]):
                r = sh(cmd)
                if r.returncode:
                    raise SystemExit(f"{' '.join(cmd[:3])} failed: {r.stderr.strip()}")
    except SystemExit:
        cmd_burn_stop(args)           # all or nothing
        raise
    print(f"[a2] CPU control: {len(pcts)} burner(s) at {', '.join(f'{p:g}' for p in pcts)} % "
          f"of one CPU, {sum(pcts):g} % in total")
    return 0


def cmd_burn_stop(_args) -> int:
    names = burner_names()
    if not names:
        print("[a2] no burner to remove")
    rc = 0
    for n in names:
        r = sh(["docker", "rm", "-f", n])
        print(f"[a2] {n} removed" if r.returncode == 0 else f"[a2] {r.stderr.strip()}")
        rc = rc or r.returncode
    return 1 if rc else 0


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
                "cat /tmp/atk_batches.log; tail -20 /tmp/atk_batch*.log"])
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


def amf_quota_cmd(pct, period_ms: int = AMF_PERIOD_MS) -> tuple:
    """(docker update argv, expected cpu.max) for a cap of pct % of one CPU,
    or for no cap when pct is None."""
    period = int(period_ms) * 1000
    if not 1000 <= period <= 1000000:
        raise ValueError(f"--period-ms {period_ms}: 1..1000 ms")
    if pct is None:
        return (["docker", "update", "--cpu-quota", "-1", AMF_CONTAINER], None)
    quota = int(round(period * pct / 100.0))
    if not (pct > 0 and pct <= MAX_AMF_PCT and quota >= MIN_QUOTA_US):
        raise ValueError(f"--pct {pct:g} with a {period_ms} ms period: quota {quota} us, "
                         f"needs >= {MIN_QUOTA_US} us and pct <= {MAX_AMF_PCT:g}")
    return (["docker", "update", "--cpu-period", str(period), "--cpu-quota", str(quota),
             AMF_CONTAINER], f"{quota} {period}")


def amf_cpu_max() -> str:
    """cpu.max of the amf container's cgroup ('max 100000' = no cap), found
    through /proc/<pid>/cgroup like scripts/a2/cgroup_cpu.py."""
    r = sh(["docker", "inspect", "-f", "{{.State.Pid}}", AMF_CONTAINER])
    pid = r.stdout.strip()
    if r.returncode or not pid.isdigit() or pid == "0":
        raise SystemExit(f"no running {AMF_CONTAINER} container: {r.stderr.strip()}")
    try:
        for line in Path(f"/proc/{pid}/cgroup").read_text().splitlines():
            if line.startswith("0::"):
                return (CGROUP_FS / line[3:].lstrip("/") / "cpu.max").read_text().strip()
    except OSError as e:
        raise SystemExit(f"cannot read the {AMF_CONTAINER} cgroup: {e}")
    raise SystemExit(f"no cgroup v2 entry for the {AMF_CONTAINER} container")


def cmd_amf_quota(args) -> int:
    if args.show:
        print(f"[a2] {AMF_CONTAINER} cpu.max {amf_cpu_max()}")
        return 0
    try:
        cmd, want = amf_quota_cmd(None if args.clear else args.pct, args.period_ms)
    except ValueError as e:
        raise SystemExit(str(e))
    r = sh(cmd)
    if r.returncode:
        print(f"[a2] docker update failed: {r.stderr.strip()}")
        return 1
    got = amf_cpu_max()
    ok = got.split()[0] == "max" if want is None else got == want
    what = "no cap" if want is None else f"{args.pct:g} % of one CPU per {args.period_ms} ms"
    print(f"[a2] {AMF_CONTAINER} CPU quota: {what}; cpu.max {got}"
          + ("" if ok else f" (expected {want or 'max'}): NOT applied"))
    return 0 if ok else 1


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    for name in ("seed", "start"):
        sp = sub.add_parser(name)
        sp.add_argument("--count", type=int, required=True)
        sp.add_argument("--teardown", choices=TEARDOWNS, default="dereg",
                        help="dereg: switch each batch's UEs off one by one (default); "
                             "kill9: kill the whole batch (2026-12-22, crashes nr-gnb); "
                             "seed: seeds the IMSI sets that teardown needs")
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
    sp = sub.add_parser("burn")
    sp.add_argument("--pcts", required=True,
                    help="comma-separated CPU shares in percent of one CPU, one burner each")
    sub.add_parser("burn-stop")
    sp = sub.add_parser("stop")
    sp.add_argument("--force", action="store_true",
                    help="remove the generators at once, without switching their UEs off")
    for name in ("unseed", "amf-counters", "check", "logs"):
        sub.add_parser(name)
    sp = sub.add_parser("amf-quota")
    g = sp.add_mutually_exclusive_group(required=True)
    g.add_argument("--pct", type=float, help="cap the amf container at this %% of one CPU")
    g.add_argument("--clear", action="store_true", help="remove the cap")
    g.add_argument("--show", action="store_true", help="print the amf cgroup's cpu.max")
    sp.add_argument("--period-ms", type=int, default=AMF_PERIOD_MS,
                    help=f"CFS period (default {AMF_PERIOD_MS} ms)")
    args = p.parse_args()
    limit = MAX_COUNT[getattr(args, "teardown", "dereg")]
    if getattr(args, "count", 1) < 1 or getattr(args, "count", 1) > limit:
        p.error(f"--count must be in 1..{limit}")
    if getattr(args, "batch_seconds", 1) < 1:
        p.error("--batch-seconds must be >= 1")
    if not 1 <= getattr(args, "generators", 1) <= MAX_GENERATORS:
        p.error(f"--generators must be in 1..{MAX_GENERATORS}")
    return {"seed": cmd_seed, "unseed": cmd_unseed, "start": cmd_start, "stop": cmd_stop,
            "check": cmd_check, "logs": cmd_logs, "burn": cmd_burn, "burn-stop": cmd_burn_stop,
            "amf-counters": cmd_amf_counters, "amf-quota": cmd_amf_quota}[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())
