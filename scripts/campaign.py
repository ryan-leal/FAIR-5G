#!/usr/bin/env python3
"""Run ONE round of the FAIR-5G measurement campaign protocol (issue #21).

A round, in order:

  1. down               clean slate, whatever the previous round left behind
  2. up                 scripts/up_v0.sh in detached mode (FAIR5G_DETACH=1)
  3. verify             scripts/verify_up.py in strict mode
  4. session check      one tunnel per UE, tunnel addresses where expected;
                        OVS meters on the switch as requested (off by default)
  5. settle   (60 s)    let registration traffic and caches calm down
  6. idle     (120 s)   ping through each UE's tunnel, no load
  7. per_slice          each slice alone: iperf3 uplink 30 s, then downlink 30 s
                        (plus 2 s discarded at the start of each test, -O)
  8. concurrent         every slice at once, uplink then downlink, ping in parallel

  9. collect            M4 counters, OVS flows/meters, ONOS meters, logs, images
 10. down               always, even after a failure or Ctrl-C

After every batch the UEs' logs are checked for a radio link failure; if one
happened the round stops there, INVALID with radio_link_failure:<ue>.
After the idle phase, BEFORE that radio check, the median idle RTT of every
UE is compared with --max-idle-ping-ms (3 ms): above it the VM is in the
degraded state of #44 (resumed after a host reboot), INVALID with host_degraded;
a UE whose idle ping got no reply makes the round INVALID with
idle_ping_no_replies:<ue> (the VM could not be verified), and a UE that lost
more than --max-idle-ping-loss-pct (5 %) of its idle pings makes it INVALID
with idle_ping_loss:<ue>. Neither of these two applies to a UE that lost the
radio at the same point: the lost cell already explains the silence. Both checks are recorded even when both fail, and the
reasons keep the order host_degraded, idle_ping_no_replies, idle_ping_loss,
radio_link_failure.

Everything lands in runs/<campaign>/rNNN/ with a manifest.json describing the
round: commit, configuration, timestamps, per-phase CPU/memory/IO pressure and
steal time, the result of every check, every test, and whether the round is
VALID. Invalid rounds are kept and counted, never deleted: dropping them would
hide exactly the failures (#30 stall, shifted UE addresses) the campaign must
quantify.

Usage (from the repository root, inside tmux, as root):

    sudo python3 scripts/campaign.py --campaign baseline
    sudo python3 scripts/campaign.py --campaign baseline --ues-per-slice 2,1
    sudo python3 scripts/campaign.py --campaign baseline \
        --host-profile vmware17-ulm-hyperv,mitig-on,4vcpu,8gb
    sudo python3 scripts/campaign.py --campaign gnb2base --a2-gnb2 \
        --host-profile vmware17-ulm-hyperv,mitig-on,4vcpu,8gb    # A2's second gNB up, idle
    (invalid a2_gnb2_mismatch when gnb2 is not up and NG-set-up as requested,
    or is running without --a2-gnb2)

Without --host-profile the host is recorded as 'unknown' and the round is
marked protocol_conformant=false: fine for a quick test, never for data.

Short smoke test (rounds are marked protocol_conformant=false):

    sudo python3 scripts/campaign.py --campaign smoke --settle 5 --idle 10 --duration 5

Exit status, for the loop that will drive several rounds:

    0    round valid
    3    round INVALID (recorded; the next round may proceed)
    1    runner error (environment may be dirty: stop the loop and look)
    130  interrupted

Only the standard library is used: `sudo python3` does not see a virtualenv.
"""

import argparse
import base64
import fcntl
import ipaddress
import json
import math
import os
import platform
import re
import shutil
import signal
import subprocess
import sys
import time
import urllib.request
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from fair5gctl.core.slicing import build_slice_specs  # noqa: E402

# 2: host state (boot id, uptime, spectre_v2, clocksource, host_profile) and
#    the host_degraded check (#45). Fields were only added.
# 3: the validity rules changed (#45, review): max_idle_ping_ms 5.0 -> 3.0,
#    idle_ping_loss:<ue> (config.max_idle_ping_loss_pct), host_profile
#    'unknown' -> protocol_conformant=false (config.protocol_deviations).
#    Fields were only added.
SCHEMA_VERSION = 3

# Values approved for the protocol on #21. Any round run with other values is
# still recorded, but flagged protocol_conformant=false so it never ends up in
# the aggregated statistics by accident.
PROTOCOL = {
    "settle_s": 60,
    "idle_s": 120,
    "iperf_duration_s": 30,
    # The gNB's AMBR token bucket starts full with one second of credit, so the
    # first second of every test runs at ~1.5-2x the AMBR (#41). iperf3 -O
    # discards those seconds; the measured window stays iperf_duration_s.
    "iperf_omit_s": 2,
    "ping_interval_s": 0.2,
    # OVS meters off: the AMBR is enforced by the gNB only (#41). Rounds with the
    # meters on are ablation rounds and must not mix with the baseline.
    "ovs_meters": False,
    # Median idle RTT through the tunnel (THIS runner's idle phase: ping -I
    # uesimtun0 to the UPF gateway, 0.2 s, 120 s) above which the VM counts as
    # degraded (#44/#45). Calibration, 2026-12-09, round idle ping only:
    #   good VM      1.0-2.66 ms  (baseline2, check45, check45b; worst median
    #                              of any UE per round, 2.66 in baseline2)
    #   degraded VM  3.45-3.86 ms (all 8 rounds of baseline1, the slow boot
    #                              -11, slice 1 DL ~60 Mbps instead of ~96)
    # The 9.3 ms often quoted for the degraded VM is the CANARY's idle ping
    # (~/host_bench.sh), another measurement: do not compare it with this one.
    # This is a calibration, not a validation: the same rounds chose the value,
    # every degraded round comes from ONE boot (-11), and the good VM shows two
    # unexplained levels (~1.0 ms in check45/check45b, ~2.5 ms in baseline2).
    # It holds for --ues-per-slice 1,1 only: the check takes the WORST UE, so
    # more UEs raise that maximum by themselves; recalibrate (one round per
    # topology on a fresh VM) before A2's 2,1.
    # The margin is thin (0.34 ms on the good side, 0.45 ms on the bad side):
    # the idle ping is a WEAK separator, and the canary stays required at the
    # start and end of every campaign. The strong one is the canary's packet
    # rate with MSS 350 (good ~34k pkt/s, degraded ~5.8k), which belongs to
    # the N-round loop, not to this per-round check.
    "max_idle_ping_ms": 3.0,
    # Idle ping loss above which a UE makes the round invalid
    # (idle_ping_loss:<ue>): every calibration round above lost 0 %. loss_pct
    # is over the probes actually transmitted (ping -c N -w T may send more
    # than N when replies are lost), so near the limit it reads slightly low.
    # A short stall (e.g. 4 s = 20 probes, 3.3 %) passes this check; it stays
    # visible in max_consecutive_lost.
    "max_idle_ping_loss_pct": 5.0,
}

HOST_PROFILE_DEFAULT = "unknown"
HOST_PROFILE_RE = re.compile(r"^[A-Za-z0-9_.,:=+-]{1,128}$")

PID_FILE = REPO_ROOT / ".fair5g_topology.pid"
RUNS_DIR = REPO_ROOT / "runs"
LOCK_FILE = RUNS_DIR / ".campaign.lock"

# Files that up_v0.sh generates. When the runner runs as root they come out
# owned by root, and the next `./fair5g up` run as the normal user fails to
# rewrite them. Ownership is handed back at the end of every round.
GENERATED_PATHS = [
    REPO_ROOT / ".env",
    REPO_ROOT / "configs" / "runtime",
    REPO_ROOT / "compose-files" / "network-slicing" / "docker-compose.slices.generated.yaml",
    REPO_ROOT / "open5gs" / "seed" / "subscribers.generated.js",
    REPO_ROOT / ".fair5g_state.json",
]

IPERF_BASE_PORT = 5201          # UE k of a slice uses port 5201 + k - 1 on its UPF
STALL_MIN_ZERO_INTERVALS = 3    # #30: >= 3 consecutive 1-s intervals at zero
GAP_S = 5                       # pause between iperf3 batches
UP_TIMEOUT_S = 900
DOWN_TIMEOUT_S = 300
TOPOLOGY_STOP_TIMEOUT_S = 30

EXIT_VALID, EXIT_ERROR, EXIT_INVALID, EXIT_INTERRUPTED = 0, 1, 3, 130

CAMPAIGN_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_.-]{0,63}$")
ROUND_DIR_RE = re.compile(r"^r(\d{3,})$")

# Kill iperf3 inside a container without relying on procps, which the UPF image
# (plain ubuntu + open5gs) does not ship.
KILL_IPERF_SH = (
    'for p in /proc/[0-9]*; do '
    '[ "$(cat "$p/comm" 2>/dev/null)" = iperf3 ] && kill "${p#/proc/}" 2>/dev/null; '
    'done; true'
)


class RunnerError(Exception):
    """The runner itself could not proceed (not a property of the round)."""


class RoundInvalid(Exception):
    """The round cannot produce usable data; stop measuring, keep the record.

    Carries one or more reasons, most important first (e.g. host_degraded
    before a radio_link_failure seen at the same point).
    """

    def __init__(self, *reasons: str):
        if not reasons:
            raise ValueError("RoundInvalid needs at least one reason")
        super().__init__(*reasons)
        self.reasons = list(reasons)


class Interrupted(Exception):
    pass


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


# ── host counters ────────────────────────────────────────────────────────────

def read_pressure() -> dict:
    """PSI counters: {"cpu_some": {"avg10":..., "total":...}, ...}.

    `total` is cumulative stall time in microseconds; its delta over a phase is
    an exact measure of contention during that phase, unlike the avgN values,
    which are moving averages.
    """
    out = {}
    for resource in ("cpu", "memory", "io"):
        try:
            text = Path(f"/proc/pressure/{resource}").read_text()
        except OSError:
            continue
        for line in text.splitlines():
            kind, *fields = line.split()
            out[f"{resource}_{kind}"] = {
                k: float(v) for k, v in (f.split("=", 1) for f in fields)
            }
    return out


CPU_FIELDS = ["user", "nice", "system", "idle", "iowait", "irq", "softirq", "steal"]


def read_cpu_jiffies() -> dict:
    with open("/proc/stat") as fh:
        first = fh.readline().split()
    # guest/guest_nice are already accounted inside user/nice: leave them out.
    return dict(zip(CPU_FIELDS, (int(v) for v in first[1:1 + len(CPU_FIELDS)])))


def pressure_delta_pct(before: dict, after: dict, seconds: float) -> dict:
    if seconds <= 0:
        return {}
    result = {}
    for key, fields in after.items():
        if key in before and "total" in fields:
            stalled_us = fields["total"] - before[key]["total"]
            result[f"{key}_pct"] = round(100.0 * stalled_us / (seconds * 1e6), 3)
    return result


def cpu_delta_pct(before: dict, after: dict) -> dict:
    total = sum(after[k] - before[k] for k in CPU_FIELDS)
    if total <= 0:
        return {}
    busy = total - (after["idle"] - before["idle"]) - (after["iowait"] - before["iowait"])
    return {
        "steal_pct": round(100.0 * (after["steal"] - before["steal"]) / total, 3),
        "busy_pct": round(100.0 * busy / total, 3),
        "iowait_pct": round(100.0 * (after["iowait"] - before["iowait"]) / total, 3),
    }


def _read_first_line(path: Path):
    try:
        return path.read_text().splitlines()[0].strip()
    except (OSError, IndexError, ValueError):   # ValueError: undecodable bytes
        return None


def read_host_state(root: Path = Path("/")) -> dict:
    """State of the VM that the measurements depend on but git does not see (#45).

    boot_id changes on every boot, so rounds of one campaign can be grouped by
    boot and a campaign that spans a power cycle is visible. uptime_s tells a
    fresh boot from a long-running one. Neither tells whether the VM was
    suspended and resumed after a host reboot (the degraded state of #44): the
    idle-ping check covers that, and host_profile records what the guest
    cannot see (hypervisor, mitigation setting, vCPUs, memory).

    `root` exists for the tests; every value is None when unreadable.
    """
    uptime = _read_first_line(root / "proc" / "uptime")
    try:
        uptime_s = round(float(uptime.split()[0]), 1) if uptime else None
    except ValueError:
        uptime_s = None
    return {
        "boot_id": _read_first_line(root / "proc" / "sys" / "kernel" / "random" / "boot_id"),
        "uptime_s": uptime_s,
        "kernel": _read_first_line(root / "proc" / "sys" / "kernel" / "osrelease"),
        "spectre_v2": _read_first_line(
            root / "sys" / "devices" / "system" / "cpu" / "vulnerabilities" / "spectre_v2"),
        "clocksource": _read_first_line(
            root / "sys" / "devices" / "system" / "clocksource" / "clocksource0"
            / "current_clocksource"),
    }


def evaluate_idle_ping(tests: list, max_median_ms: float, expected_ues=None,
                       radio_lost=(),
                       max_loss_pct: float = PROTOCOL["max_idle_ping_loss_pct"]) -> dict:
    """The host_degraded check (#45) over the idle-phase ping records.

    The VM is degraded when the median idle RTT of ANY UE exceeds
    max_median_ms: in the degraded state every tunnel is slow, so one UE is
    enough, and a single slow slice is just as unusable for a baseline.

    The check fails closed: a UE without a median (no reply, or no idle ping
    record at all for a UE in `expected_ues`) means the VM was NOT verified, so
    the round is invalid with idle_ping_no_replies:<ue>. Nothing later in the
    round would catch it otherwise: with no UE answering, the round would pass
    without the VM ever being checked.

    A UE that answered but lost more than max_loss_pct of its idle pings is
    listed in lossy_ues and makes the round invalid with idle_ping_loss:<ue>:
    a median over a few replies says little about the VM, and loss on an idle
    tunnel is itself a fault. A UE whose loss is unknown (no ping summary, so
    the ping did not end normally) counts as lossy: fail closed again.
    A UE with no reply at all is only in no_replies, never also in lossy_ues.

    A UE in `radio_lost` (radio link failure detected at the same point) is
    still listed in no_replies / lossy_ues, but gives no idle_ping_no_replies
    or idle_ping_loss reason: the lost cell explains the silence, and
    radio_link_failure is the cause.

    max_median_ms <= 0 disables the check (all three reasons); the medians and
    losses are still recorded, and `degraded` is then always False (it is only
    meaningful when `enabled`). max_loss_pct = 0 tolerates no loss at all.
    `ok` is False whenever a reason applies or an enabled check left a UE
    unverified. `reasons` lists what invalidates the round, in the order
    host_degraded, idle_ping_no_replies, idle_ping_loss.
    """
    per_ue, loss_per_ue, slow, missing, lossy = {}, {}, [], [], []
    for t in tests:
        if t.get("phase") != "idle" or t.get("kind") != "ping":
            continue
        ue = t.get("ue")
        median = (t.get("rtt_ms") or {}).get("median")
        loss = t.get("loss_pct")
        per_ue[ue] = median
        loss_per_ue[ue] = loss
        if median is None:
            missing.append(ue)
            continue
        if max_median_ms > 0 and median > max_median_ms:
            slow.append(ue)
        if loss is None or loss > max_loss_pct:
            lossy.append(ue)
    for ue in expected_ues or []:
        if ue not in per_ue:
            per_ue[ue] = None
            loss_per_ue[ue] = None
            missing.append(ue)
    enabled = max_median_ms > 0
    lost = set(radio_lost)
    unexplained = [u for u in missing if u not in lost]
    unexplained_loss = [u for u in lossy if u not in lost]
    reasons = []
    if slow:
        reasons.append("host_degraded")
    if enabled and unexplained:
        reasons.append(f"idle_ping_no_replies:{','.join(unexplained)}")
    if enabled and unexplained_loss:
        reasons.append(f"idle_ping_loss:{','.join(unexplained_loss)}")
    medians = [m for m in per_ue.values() if m is not None]
    losses = [v for v in loss_per_ue.values() if v is not None]
    return {
        "ok": not reasons and not (enabled and (missing or lossy)),
        "enabled": enabled,
        "degraded": bool(slow),
        "max_idle_ping_ms": max_median_ms,
        "max_idle_ping_loss_pct": max_loss_pct,
        "idle_median_ms": per_ue,
        "idle_loss_pct": loss_per_ue,
        "worst_median_ms": max(medians) if medians else None,
        "worst_loss_pct": max(losses) if losses else None,
        "slow_ues": slow,
        "no_replies": missing,
        "no_replies_after_radio_loss": [u for u in missing if u in lost],
        "lossy_ues": lossy,
        "lossy_after_radio_loss": [u for u in lossy if u in lost],
        "reasons": reasons,
    }


# ── statistics and parsers ───────────────────────────────────────────────────

def percentile(sorted_values: list, q: float) -> float:
    """Linear interpolation between closest ranks (numpy's default)."""
    if not sorted_values:
        return None
    pos = (len(sorted_values) - 1) * q
    lo = int(pos)
    hi = min(lo + 1, len(sorted_values) - 1)
    return sorted_values[lo] + (sorted_values[hi] - sorted_values[lo]) * (pos - lo)


def describe(values: list) -> dict:
    if not values:
        return {"n": 0}
    s = sorted(values)
    n = len(s)
    mean = sum(s) / n
    std = (sum((v - mean) ** 2 for v in s) / (n - 1)) ** 0.5 if n > 1 else 0.0
    return {
        "n": n,
        "mean": round(mean, 4),
        "std": round(std, 4),
        "min": round(s[0], 4),
        "median": round(percentile(s, 0.5), 4),
        "p95": round(percentile(s, 0.95), 4),
        "max": round(s[-1], 4),
    }


PING_REPLY_RE = re.compile(r"icmp_seq=(\d+).*?time=([\d.]+) ms")
PING_SUMMARY_RE = re.compile(r"(\d+) packets transmitted, (\d+) received")


def summarize_ping(text: str) -> dict:
    replies = PING_REPLY_RE.findall(text)
    seqs = sorted({int(s) for s, _ in replies})
    rtts = [float(t) for _, t in replies]
    m = PING_SUMMARY_RE.search(text)
    tx, rx = (int(m.group(1)), int(m.group(2))) if m else (None, None)

    # Longest run of consecutive lost probes: a stall shows up here as a long
    # gap, even when the overall loss percentage looks small.
    max_lost_run = 0
    if tx:
        received = set(seqs)
        run = 0
        for seq in range(1, tx + 1):
            run = 0 if seq in received else run + 1
            max_lost_run = max(max_lost_run, run)

    return {
        "transmitted": tx,
        "received": rx,
        "loss_pct": round(100.0 * (tx - rx) / tx, 3) if tx else None,
        "max_consecutive_lost": max_lost_run,
        "rtt_ms": describe(rtts),
    }


def longest_zero_run(values: list) -> int:
    best = run = 0
    for v in values:
        run = run + 1 if v == 0 else 0
        best = max(best, run)
    return best


def summarize_iperf(data: dict) -> dict:
    intervals = [iv.get("sum", {}) for iv in data.get("intervals", [])]
    interval_bytes = [iv.get("bytes", 0) for iv in intervals if not iv.get("omitted")]
    interval_bps = [iv.get("bits_per_second", 0.0) for iv in intervals if not iv.get("omitted")]
    end = data.get("end", {})
    sent = end.get("sum_sent", {})
    received = end.get("sum_received", {})
    zero_run = longest_zero_run(interval_bytes)
    error = data.get("error")
    return {
        "ok": error is None and bool(sent) and bool(received),
        "error": error,
        "sent_bps": sent.get("bits_per_second"),
        "received_bps": received.get("bits_per_second"),
        "retransmits": sent.get("retransmits"),
        "intervals": len(interval_bytes),
        "interval_bps": describe(interval_bps),
        "longest_zero_run": zero_run,
        "stall": zero_run >= STALL_MIN_ZERO_INTERVALS,
    }


# ── the round ────────────────────────────────────────────────────────────────

def protocol_deviations(args) -> list:
    """What makes a round non-conformant to the protocol, sorted; empty if none.

    Every PROTOCOL parameter must have its protocol value, and the host must be
    named: a round with host_profile 'unknown' cannot be told apart from a
    round on another host, so it never counts as protocol data. The N-round
    loop will require --host-profile; single rounds keep it optional for
    quick tests.
    """
    used = {
        "settle_s": args.settle, "idle_s": args.idle,
        "iperf_duration_s": args.duration, "iperf_omit_s": args.omit,
        "ping_interval_s": args.ping_interval, "ovs_meters": args.ovs_meters,
        "max_idle_ping_ms": args.max_idle_ping_ms,
        "max_idle_ping_loss_pct": args.max_idle_ping_loss_pct,
    }
    assert set(used) == set(PROTOCOL), "protocol_deviations() must cover every PROTOCOL key"
    deviations = sorted(k for k, v in used.items() if v != PROTOCOL[k])
    if args.host_profile == HOST_PROFILE_DEFAULT:
        deviations.append("host_profile")
    return deviations


class Round:
    def __init__(self, campaign: str, args, specs):
        self.campaign = campaign
        self.args = args
        self.specs = specs
        self.dir = self._allocate_dir(RUNS_DIR / campaign)
        self.name = self.dir.name
        self._log = open(self.dir / "runner.log", "a", buffering=1)
        self._cmdlog = open(self.dir / "commands.log", "a", buffering=1)
        self.up_proc = None
        self.vmstat_proc = None
        self.tunnel_ips = {}   # ue name -> tunnel address
        deviations = protocol_deviations(args)
        conformant = not deviations
        self.manifest = {
            "schema_version": SCHEMA_VERSION,
            "campaign": campaign,
            "round": self.name,
            "status": "running",
            "started_at": utcnow(),
            "finished_at": None,
            "runner": {"script": "scripts/campaign.py", "argv": sys.argv[1:]},
            "git": {},
            "host": {},
            "config": {
                "slices": len(specs),
                "ues_per_slice": [len(s.ues) for s in specs],
                "settle_s": args.settle,
                "idle_s": args.idle,
                "iperf_duration_s": args.duration,
                "iperf_omit_s": args.omit,
                "iperf_protocol": "tcp",
                "ovs_meters": args.ovs_meters,
                **({"a2_gnb2": True} if args.a2_gnb2 else {}),
                "ping_interval_s": args.ping_interval,
                "max_idle_ping_ms": args.max_idle_ping_ms,
                "max_idle_ping_loss_pct": args.max_idle_ping_loss_pct,
                "gap_s": GAP_S,
                "stall_min_zero_intervals": STALL_MIN_ZERO_INTERVALS,
                "protocol_conformant": conformant,
                "protocol_deviations": deviations,
                "slice_specs": [
                    {
                        "index": s.index,
                        "sst": s.sst,
                        "sd": s.sd_hex,
                        "upf_subnet": s.upf_subnet,
                        "upf_gateway": s.upf_gateway,
                        "ambr_down_mbps": s.ambr_down_mbps,
                        "ambr_up_mbps": s.ambr_up_mbps,
                        "ues": [
                            {"name": u.name, "imsi": u.imsi, "access_ip": u.access_ip}
                            for u in s.ues
                        ],
                    }
                    for s in specs
                ],
            },
            "images": {},
            "phases": [],
            "checks": {},
            "tests": [],
            "validity": {"valid": None, "reasons": []},
            "teardown": {},
            "errors": [],
        }
        self.save_manifest()

    @staticmethod
    def _allocate_dir(campaign_dir: Path) -> Path:
        campaign_dir.mkdir(parents=True, exist_ok=True)
        numbers = [int(m.group(1)) for p in campaign_dir.iterdir()
                   if (m := ROUND_DIR_RE.match(p.name))]
        n = max(numbers, default=0) + 1
        while True:
            path = campaign_dir / f"r{n:03d}"
            try:
                path.mkdir()          # exist_ok=False: never reuse a round dir
                return path
            except FileExistsError:
                n += 1

    # ── bookkeeping

    def log(self, msg: str) -> None:
        line = f"{utcnow()} [{self.campaign}/{self.name}] {msg}"
        print(line, flush=True)
        self._log.write(line + "\n")

    def save_manifest(self) -> None:
        # Write-then-rename: a crash mid-write must not leave a truncated JSON.
        tmp = self.dir / "manifest.json.tmp"
        tmp.write_text(json.dumps(self.manifest, indent=2, sort_keys=False) + "\n")
        os.replace(tmp, self.dir / "manifest.json")

    def invalidate(self, reason: str) -> None:
        reasons = self.manifest["validity"]["reasons"]
        if reason not in reasons:
            reasons.append(reason)
            self.log(f"[INVALID] {reason}")
        self.save_manifest()

    def error(self, msg: str) -> None:
        self.manifest["errors"].append({"at": utcnow(), "message": msg})
        self.log(f"[ERROR] {msg}")
        self.save_manifest()

    def run(self, cmd: list, *, timeout: float = 120, out: str = None,
            env: dict = None, cwd: Path = None) -> subprocess.CompletedProcess:
        """Run a command, log it, optionally save its output under the round dir.

        Never raises on a non-zero exit or a timeout: the caller decides what a
        failure means for the round.
        """
        t0 = time.monotonic()
        try:
            proc = subprocess.run(
                cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                errors="replace", timeout=timeout, env=env, cwd=cwd,
            )
            rc, output = proc.returncode, proc.stdout
        except subprocess.TimeoutExpired as e:
            rc = 124
            output = (e.stdout.decode(errors="replace") if isinstance(e.stdout, bytes)
                      else (e.stdout or "")) + f"\n[campaign] TIMEOUT after {timeout}s\n"
        except FileNotFoundError as e:
            rc, output = 127, f"[campaign] {e}\n"
        self._cmdlog.write(f"{utcnow()} rc={rc} t={time.monotonic() - t0:.1f}s "
                           f"$ {' '.join(map(str, cmd))}\n")
        if out:
            (self.dir / out).write_text(output)
        return subprocess.CompletedProcess(cmd, rc, output, None)

    def spawn(self, cmd: list, out: str) -> subprocess.Popen:
        self._cmdlog.write(f"{utcnow()} spawn $ {' '.join(map(str, cmd))}\n")
        fh = open(self.dir / out, "w")
        proc = subprocess.Popen(cmd, stdout=fh, stderr=subprocess.STDOUT,
                                stdin=subprocess.DEVNULL)
        proc._campaign_out = fh  # closed by wait_all
        return proc

    @contextmanager
    def phase(self, name: str):
        rec = {"name": name, "start": utcnow()}
        self.manifest["phases"].append(rec)
        self.save_manifest()
        self.log(f"── phase {name}")
        t0 = time.monotonic()
        p0, j0 = read_pressure(), read_cpu_jiffies()
        try:
            yield rec
        finally:
            seconds = time.monotonic() - t0
            p1, j1 = read_pressure(), read_cpu_jiffies()
            rec.update({
                "end": utcnow(),
                "duration_s": round(seconds, 3),
                "pressure": pressure_delta_pct(p0, p1, seconds),
                "cpu": cpu_delta_pct(j0, j1),
            })
            with open(self.dir / "pressure.jsonl", "a") as fh:
                fh.write(json.dumps({"phase": name, "start": p0, "end": p1,
                                     "cpu_start": j0, "cpu_end": j1}) + "\n")
            self.save_manifest()


def wait_all(procs: list, timeout: float) -> None:
    deadline = time.monotonic() + timeout
    for p in procs:
        try:
            p.wait(timeout=max(1.0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            p.kill()
            p.wait()
        p._campaign_out.close()


# ── steps ────────────────────────────────────────────────────────────────────

def preflight(args) -> dict:
    """Checks that need no environment. Returns the env for up_v0.sh."""
    if os.geteuid() != 0:
        raise RunnerError("run as root: sudo python3 scripts/campaign.py ...")
    missing = [t for t in ("docker", "git", "vmstat", "ovs-ofctl") if not shutil.which(t)]
    if missing:
        raise RunnerError(f"missing tools on the host: {', '.join(missing)}")

    env = dict(os.environ)
    env["FAIR5G_DETACH"] = "1"
    env["FAIR5G_SLICE_COUNT"] = str(args.slices)
    env.pop("FAIR5G_UES_PER_SLICE", None)
    if args.ues_per_slice:
        env["FAIR5G_UES_PER_SLICE"] = args.ues_per_slice
    # Always explicit, never inherited: a FAIR5G_OVS_METERS left in the shell
    # must not change what the round measures behind the manifest's back.
    env["FAIR5G_OVS_METERS"] = "1" if args.ovs_meters else "0"
    env["FAIR5G_A2_GNB2"] = "1" if args.a2_gnb2 else "0"
    env.pop("FAIR5G_A2_AMF_SACK_MS", None)   # never from the shell: the core must be the default

    # render_slice_configs.py needs jinja2. bootstrap_ubuntu.sh installs it with
    # `pip --user`, which root's python3 does not see. Borrow the invoking
    # user's site-packages rather than failing halfway through `up`.
    probe = [sys.executable, "-c", "import jinja2"]
    if subprocess.run(probe, capture_output=True, env=env).returncode != 0:
        user = os.environ.get("SUDO_USER")
        site = ""
        if user:
            site = subprocess.run(
                ["sudo", "-H", "-u", user, "python3", "-c",
                 "import site; print(site.getusersitepackages())"],
                capture_output=True, text=True).stdout.strip()
        if site:
            env["PYTHONPATH"] = site + (":" + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
        if subprocess.run(probe, capture_output=True, env=env).returncode != 0:
            raise RunnerError("jinja2 is not importable by root's python3 "
                              "(install it with: sudo apt-get install python3-jinja2)")
    return env


def record_git_and_host(rnd: Round) -> None:
    # safe.directory: as root, git refuses a repository owned by another user.
    # --no-optional-locks: `git status` must not rewrite .git/index as root,
    # or the user's next git command fails on a root-owned index.
    git = ["git", "-c", f"safe.directory={REPO_ROOT}", "--no-optional-locks",
           "-C", str(REPO_ROOT)]
    commit = rnd.run(git + ["rev-parse", "HEAD"]).stdout.strip()
    branch = rnd.run(git + ["rev-parse", "--abbrev-ref", "HEAD"]).stdout.strip()
    status = rnd.run(git + ["status", "--porcelain"]).stdout.splitlines()
    rnd.manifest["git"] = {"commit": commit, "branch": branch,
                           "dirty": bool(status), "dirty_files": status}
    if status:
        rnd.log(f"[WARN] working tree is dirty ({len(status)} file(s)); recorded in the manifest")

    meminfo = Path("/proc/meminfo").read_text().splitlines()
    mem_total = next((l.split()[1] for l in meminfo if l.startswith("MemTotal:")), None)
    rnd.manifest["host"] = {
        "cpus": os.cpu_count(),
        "mem_total_kb": int(mem_total) if mem_total else None,
        "python": platform.python_version(),
        "docker": rnd.run(["docker", "version", "--format", "{{.Server.Version}}"]).stdout.strip(),
        "host_profile": rnd.args.host_profile,
        **read_host_state(),
    }
    if rnd.args.host_profile == HOST_PROFILE_DEFAULT:
        rnd.log("[WARN] --host-profile not given; recorded as 'unknown', "
                "so the round is NOT protocol-conformant")
    rnd.save_manifest()


def record_host_degraded(rnd: Round, radio_lost=(), quiet: bool = False) -> list:
    """Evaluate the idle ping (#44, #45), record it, and return the reasons it gives.

    Does not raise: the caller decides when to stop, so this record is written
    even when a later check (radio) fails at the same point.
    """
    expected = [ue.name for spec in rnd.specs for ue in spec.ues]
    result = evaluate_idle_ping(rnd.manifest["tests"], rnd.args.max_idle_ping_ms, expected,
                                radio_lost, rnd.args.max_idle_ping_loss_pct)
    rnd.manifest["checks"]["host_degraded"] = result
    rnd.save_manifest()
    if quiet:
        return result["reasons"]
    if result["no_replies"]:
        rnd.log(f"  idle ping without replies: {', '.join(result['no_replies'])}"
                + (" -> the VM could not be verified" if result["enabled"] else ""))
    if result["lossy_ues"]:
        rnd.log(f"  idle ping loss above {rnd.args.max_idle_ping_loss_pct} % (or unknown): "
                + ", ".join(f"{u}=" + ("unknown" if result["idle_loss_pct"][u] is None
                                       else f"{result['idle_loss_pct'][u]} %")
                            for u in result["lossy_ues"])
                + (" -> the VM could not be verified" if result["enabled"] else ""))
    if result["degraded"]:
        rnd.log(f"  idle ping median above {rnd.args.max_idle_ping_ms} ms: "
                + ", ".join(f"{u}={result['idle_median_ms'][u]} ms" for u in result["slow_ues"])
                + " -> the VM looks degraded (#44): power-cycle it before the campaign")
    return result["reasons"]


def check_host_degraded(rnd: Round) -> None:
    """Stop the round when the idle RTT says the VM is degraded or unverified."""
    reasons = record_host_degraded(rnd)
    if reasons:
        raise RoundInvalid(*reasons)


def record_invalid(rnd: Round, exc: RoundInvalid) -> None:
    """Record EVERY reason the round stopped for, in the order they were given."""
    for reason in exc.reasons:
        rnd.invalidate(reason)


def check_after_idle(rnd: Round) -> None:
    """The checks that follow the idle phase, host state FIRST, then radio.

    The idle-ping record is written before the radio check runs, so a degraded
    VM that also lost the radio is recorded as both, with host_degraded first:
    the RLF may be a consequence of the degraded VM, never the other way round.
    """
    reasons = record_host_degraded(rnd)
    try:
        check_radio(rnd, "idle")
    except RoundInvalid as e:
        # A UE that lost the cell cannot answer the ping: re-judge so its
        # silence is not reported as a second, independent failure.
        lost = list((rnd.manifest["checks"].get("radio") or {}).get("events") or {})
        reasons = record_host_degraded(rnd, radio_lost=lost, quiet=True) + e.reasons
    if reasons:
        raise RoundInvalid(*reasons)


def run_down(rnd: Round, out: str) -> bool:
    """`./fair5g down`: signals the detached topology, then down_v0.sh."""
    proc = rnd.run([sys.executable, str(REPO_ROOT / "fair5gctl.py"), "down"],
                   timeout=DOWN_TIMEOUT_S, out=out, cwd=REPO_ROOT)
    return proc.returncode == 0


def bring_up(rnd: Round, env: dict) -> None:
    try:
        PID_FILE.unlink()
    except FileNotFoundError:
        pass
    rnd.log("starting scripts/up_v0.sh (detached)")
    log = open(rnd.dir / "up.log", "w")
    # Own session: a Ctrl-C in the tmux pane reaches only this runner, which
    # then tears the topology down through the normal path in `finally`.
    rnd.up_proc = subprocess.Popen(
        ["bash", str(REPO_ROOT / "scripts" / "up_v0.sh")], cwd=REPO_ROOT, env=env,
        stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
        start_new_session=True,
    )
    deadline = time.monotonic() + UP_TIMEOUT_S
    while time.monotonic() < deadline:
        if PID_FILE.exists():
            rnd.log(f"topology up (pid {PID_FILE.read_text().strip()})")
            return
        if rnd.up_proc.poll() is not None:
            tail = "\n".join((rnd.dir / "up.log").read_text(errors="replace").splitlines()[-10:])
            rnd.log(f"up_v0.sh exited with {rnd.up_proc.returncode}; last lines:\n{tail}")
            raise RoundInvalid("up_failed")
        time.sleep(1)
    raise RoundInvalid("up_timeout")


def run_verify(rnd: Round, env: dict) -> None:
    venv = dict(env, FAIR5G_STRICT="1")
    venv.pop("FAIR5G_DETACH", None)
    proc = rnd.run([sys.executable, str(REPO_ROOT / "scripts" / "verify_up.py")],
                   timeout=300, out="verify.txt", env=venv, cwd=REPO_ROOT)
    ok = proc.returncode == 0
    rnd.manifest["checks"]["verify"] = {"ok": ok, "rc": proc.returncode}
    rnd.save_manifest()
    if not ok:
        raise RoundInvalid("verify_failed")


TUN_ADDR_RE = re.compile(r"^\d+:\s+(\S+)\s+inet\s+([\d.]+)/", re.M)


def check_sessions(rnd: Round) -> None:
    """Exactly one PDU session per UE, at the address a clean core assigns.

    Leftover contexts in the AMF/SMF show up as a second tunnel or as shifted
    addresses (.3 instead of .2): the round would then measure a core carrying
    state from a previous run.
    """
    per_ue, problems = {}, []
    for spec in rnd.specs:
        net = ipaddress.ip_network(spec.upf_subnet)
        # net[1] is the gateway on the UPF; a clean SMF hands out .2, .3, ...
        expected = {str(net[1 + k]) for k in range(1, len(spec.ues) + 1)}
        actual = set()
        for ue in spec.ues:
            out = rnd.run(["docker", "exec", ue.container, "ip", "-o", "-4", "addr", "show"]).stdout
            tunnels = [(i, a) for i, a in TUN_ADDR_RE.findall(out) if i.startswith("uesimtun")]
            per_ue[ue.name] = {"slice": spec.index, "tunnels": [f"{i}={a}" for i, a in tunnels]}
            if len(tunnels) != 1 or tunnels[0][0] != "uesimtun0":
                problems.append(f"{ue.name}: tunnels={tunnels}")
                continue
            addr = tunnels[0][1]
            if ipaddress.ip_address(addr) not in net:
                problems.append(f"{ue.name}: {addr} outside {spec.upf_subnet}")
            actual.add(addr)
            rnd.tunnel_ips[ue.name] = addr
        if actual != expected:
            problems.append(f"slice {spec.index}: addresses {sorted(actual)} != expected {sorted(expected)}")

    ok = not problems
    rnd.manifest["checks"]["sessions"] = {"ok": ok, "per_ue": per_ue, "problems": problems}
    rnd.save_manifest()
    if not ok:
        for p in problems:
            rnd.log(f"  session check: {p}")
        bad_count = any("tunnels=" in p for p in problems)
        raise RoundInvalid("pdu_session_count" if bad_count else "tunnel_ip_shift")


def check_ovs_meters(rnd: Round) -> None:
    """The meters on the switch match what the round asked for (#41).

    Read from the switch, not from ONOS: the switch is what enforces. A
    mismatch (for example a checkout without #41, which always installs
    meters) would put an ablation round in the baseline or vice versa.
    """
    out = rnd.run(["ovs-ofctl", "-O", "OpenFlow13", "dump-meters", "s1"],
                  out="ovs_meters_at_start.txt").stdout
    rates = sorted(int(r) for r in re.findall(r"rate=(\d+)", out))
    want = rnd.args.ovs_meters
    ok = bool(rates) == want
    rnd.manifest["checks"]["ovs_meters"] = {"ok": ok, "requested": want,
                                            "switch_rates_kbps": rates}
    rnd.save_manifest()
    if not ok:
        rnd.log(f"  OVS meters: requested={'on' if want else 'off'}, switch has {rates or 'none'}")
        raise RoundInvalid("ovs_meters_mismatch")


def check_a2_gnb2(rnd: Round) -> None:
    """A2's second gNB is up and connected to the AMF exactly when requested.

    With --a2-gnb2 the AMF sees two gNBs (the topology differs from the
    baseline's, so the manifest records config.a2_gnb2); without it a gnb2 left
    running would change the core's load behind the manifest's back.
    """
    want = rnd.args.a2_gnb2
    running = rnd.run(["docker", "inspect", "-f", "{{.State.Running}}", "gnb2"]).stdout.strip() == "true"
    ng_setup = False
    if running:
        for _ in range(15):
            log = rnd.run(["docker", "logs", "gnb2"], out="gnb2_log_at_start.txt").stdout
            if "NG Setup procedure is successful" in log:
                ng_setup = True
                break
            time.sleep(2)
    ok = (running and ng_setup) if want else not running
    rnd.manifest["checks"]["a2_gnb2"] = {"ok": ok, "requested": want, "running": running,
                                         "ng_setup": ng_setup}
    rnd.save_manifest()
    if not ok:
        rnd.log(f"  A2 gnb2: requested={'on' if want else 'off'}, running={running}, "
                f"NG setup={ng_setup}")
        raise RoundInvalid("a2_gnb2_mismatch")


RLF_RE = re.compile(r"radio link failure|signal lost", re.I)


def check_radio(rnd: Round, after: str) -> None:
    """Stop the round if any UE lost its (simulated) radio link.

    UERANSIM's UE drops the cell after 2 s without a heartbeat answer and never
    reattaches (#41). Every later test of that UE would fail for that reason
    alone, so the round stops here, with the cause named, instead of piling up
    iperf_error entries that hide it. Runs after each batch, outside the phase
    timing.
    """
    radio = rnd.manifest["checks"].setdefault("radio", {"ok": True, "events": {}})
    lost = []
    for spec in rnd.specs:
        for ue in spec.ues:
            out = rnd.run(["docker", "exec", ue.container, "sh", "-c",
                           f"grep -iE 'radio link failure|signal lost' /tmp/{ue.name}.log; true"]).stdout
            hits = [line for line in out.splitlines() if RLF_RE.search(line)]
            if hits and ue.name not in radio["events"]:
                radio["events"][ue.name] = {"detected_after": after, "lines": hits[:5]}
                lost.append(ue.name)
    if lost:
        radio["ok"] = False
        rnd.save_manifest()
        for name in lost:
            rnd.log(f"  radio link lost: {name} (after {after})")
        raise RoundInvalid(f"radio_link_failure:{','.join(lost)}")
    rnd.save_manifest()


def record_images(rnd: Round) -> None:
    names = rnd.run(["docker", "ps", "--format", "{{.Names}}"]).stdout.split()
    if not names:
        return
    out = rnd.run(["docker", "inspect", "--format",
                   "{{.Name}}\t{{.Config.Image}}\t{{.Image}}"] + names,
                  out="containers.tsv").stdout
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) == 3:
            rnd.manifest["images"][parts[0].lstrip("/")] = {"image": parts[1], "id": parts[2]}
    ue = rnd.specs[0].ues[0].container
    rnd.manifest["host"]["iperf3_ue"] = rnd.run(
        ["docker", "exec", ue, "iperf3", "--version"]).stdout.splitlines()[:1]
    rnd.save_manifest()


def docker_stats(rnd: Round, out: str) -> None:
    rnd.run(["docker", "stats", "--no-stream", "--format", "{{json .}}"], timeout=60, out=out)


def restart_iperf_servers(rnd: Round, specs) -> None:
    """Fresh iperf3 servers before every batch.

    A test that dies mid-way can leave a -D server stuck in "busy", which would
    then fail every later test on that port. Restarting costs ~1 s, inside the
    gap between batches.
    """
    for spec in specs:
        upf = f"upf{spec.index}"
        rnd.run(["docker", "exec", upf, "sh", "-c", KILL_IPERF_SH])
        for k, _ue in enumerate(spec.ues):
            port = IPERF_BASE_PORT + k
            rnd.run(["docker", "exec", upf, "iperf3", "-s", "-D", "-p", str(port),
                     "--logfile", f"/tmp/iperf3_{port}.log"])
    time.sleep(1)
    for spec in specs:
        listening = rnd.run(["docker", "exec", f"upf{spec.index}", "ss", "-ltnH"]).stdout
        for k, _ue in enumerate(spec.ues):
            if f":{IPERF_BASE_PORT + k} " not in listening:
                rnd.error(f"iperf3 server not listening on upf{spec.index}:{IPERF_BASE_PORT + k}")
                raise RoundInvalid("iperf_server_failed")


def ping_cmd(rnd: Round, ue, gateway: str, seconds: int) -> list:
    count = max(1, int(round(seconds / rnd.args.ping_interval)))
    return ["docker", "exec", ue.container, "ping", "-I", "uesimtun0", "-D",
            "-i", str(rnd.args.ping_interval), "-c", str(count), "-w", str(seconds + 10),
            gateway]


def ping_record(rnd: Round, phase: str, direction, spec, ue, out: str) -> dict:
    text = (rnd.dir / out).read_text(errors="replace")
    return {"phase": phase, "kind": "ping", "direction": direction, "slice": spec.index,
            "ue": ue.name, "file": out, **summarize_ping(text)}


def run_idle(rnd: Round) -> None:
    procs, meta = [], []
    for spec in rnd.specs:
        for ue in spec.ues:
            out = f"idle_ping_{ue.name}.txt"
            procs.append(rnd.spawn(ping_cmd(rnd, ue, spec.upf_gateway, rnd.args.idle), out))
            meta.append((spec, ue, out))
    wait_all(procs, rnd.args.idle + 30)
    for spec, ue, out in meta:
        rnd.manifest["tests"].append(ping_record(rnd, "idle", None, spec, ue, out))
    rnd.save_manifest()


def run_iperf_batch(rnd: Round, phase: str, specs, direction: str, with_ping: bool) -> None:
    """Every UE of `specs` transmits at once in `direction` ("up" or "down").

    The caller restarts the iperf3 servers BEFORE opening the phase, so the
    restart does not count in the phase's pressure and steal figures.
    """
    dur, omit = rnd.args.duration, rnd.args.omit
    procs, meta = [], []
    for spec in specs:
        for k, ue in enumerate(spec.ues):
            tun = rnd.tunnel_ips[ue.name]
            out = f"{phase}_{direction}_{ue.name}.json"
            # -O: iperf3 runs omit + dur seconds and reports only the last dur;
            # the omitted intervals are flagged in the JSON and skipped by
            # summarize_iperf.
            cmd = ["docker", "exec", ue.container, "iperf3", "-c", spec.upf_gateway,
                   "-p", str(IPERF_BASE_PORT + k), "-B", tun, "-t", str(dur),
                   "-O", str(omit), "-i", "1", "-J", "--connect-timeout", "5000"]
            if direction == "down":
                cmd.append("-R")
            procs.append(rnd.spawn(cmd, out))
            meta.append(("iperf3", spec, ue, out))
            if with_ping:
                # The ping spans the whole test, omitted seconds included.
                pout = f"{phase}_{direction}_{ue.name}_ping.txt"
                procs.append(rnd.spawn(ping_cmd(rnd, ue, spec.upf_gateway, dur + omit), pout))
                meta.append(("ping", spec, ue, pout))
    wait_all(procs, dur + omit + 60)

    for kind, spec, ue, out in meta:
        if kind == "ping":
            rnd.manifest["tests"].append(ping_record(rnd, phase, direction, spec, ue, out))
            continue
        test_id = f"{phase}/{direction}/{ue.name}"
        try:
            summary = summarize_iperf(json.loads((rnd.dir / out).read_text()))
        except (OSError, ValueError) as e:
            summary = {"ok": False, "error": f"unreadable iperf3 output: {e}", "stall": False}
        rnd.manifest["tests"].append({"phase": phase, "kind": "iperf3", "direction": direction,
                                      "slice": spec.index, "ue": ue.name, "file": out, **summary})
        if not summary["ok"]:
            rnd.invalidate(f"iperf_error:{test_id}")
        if summary.get("stall"):
            rnd.invalidate(f"stall:{test_id}")
        # A client killed by the timeout leaves its iperf3 running inside the UE.
        rnd.run(["docker", "exec", ue.container, "sh", "-c", KILL_IPERF_SH])
    rnd.save_manifest()


def collect(rnd: Round) -> None:
    """Snapshot of the enforcement state at the end of the round.

    Counters only mean something while the environment is up, so this runs
    before teardown, also for rounds that went invalid.
    """
    (rnd.dir / "collect").mkdir(exist_ok=True)
    c = "collect/"
    for spec in rnd.specs:
        upf = f"upf{spec.index}"
        rnd.run(["docker", "exec", upf, "iptables", "-L", "-n", "-v", "-x"], out=f"{c}m4_{upf}.txt")
        rnd.run(["docker", "exec", upf, "iptables", "-t", "nat", "-L", "-n", "-v", "-x"],
                out=f"{c}nat_{upf}.txt")
        for ue in spec.ues:
            rnd.run(["docker", "exec", ue.container, "cat", f"/tmp/{ue.name}.log"],
                    out=f"{c}nr-ue_{ue.name}.log")
    rnd.run(["ovs-ofctl", "-O", "OpenFlow13", "dump-flows", "s1"], out=f"{c}ovs_flows.txt")
    rnd.run(["ovs-ofctl", "-O", "OpenFlow13", "meter-stats", "s1"], out=f"{c}ovs_meter_stats.txt")
    rnd.run(["ovs-ofctl", "-O", "OpenFlow13", "dump-meters", "s1"], out=f"{c}ovs_meters.txt")
    rnd.run(["iptables-legacy", "-L", "FORWARD", "-n", "-v", "-x"], out=f"{c}host_forward_legacy.txt")
    for name in ["amf", "gnb"] + (["gnb2"] if rnd.args.a2_gnb2 else []) + [f"smf{s.index}" for s in rnd.specs] + [f"upf{s.index}" for s in rnd.specs]:
        rnd.run(["docker", "logs", "--tail", "300", name], out=f"{c}log_{name}.txt")
    try:
        user = os.getenv("FAIR5G_ONOS_USER", "onos")
        password = os.getenv("FAIR5G_ONOS_PASS", "rocks")
        req = urllib.request.Request("http://localhost:8181/onos/v1/meters")
        token = base64.b64encode(f"{user}:{password}".encode()).decode()
        req.add_header("Authorization", f"Basic {token}")
        with urllib.request.urlopen(req, timeout=10) as r:
            (rnd.dir / c / "onos_meters.json").write_bytes(r.read())
    except Exception as e:
        rnd.error(f"could not read ONOS meters: {e}")


def teardown(rnd: Round) -> bool:
    proc = rnd.up_proc
    # Still bringing up (no pid file yet): stop up_v0.sh itself, or it would keep
    # creating containers while `down` removes them.
    if proc is not None and proc.poll() is None and not PID_FILE.exists():
        rnd.log("stopping up_v0.sh before it finished")
        try:
            os.killpg(proc.pid, signal.SIGTERM)
            proc.wait(timeout=TOPOLOGY_STOP_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()
        except ProcessLookupError:
            pass

    rnd.log("down")
    ok = run_down(rnd, "down.log")

    if proc is not None and proc.poll() is None:
        try:
            proc.wait(timeout=60)
        except subprocess.TimeoutExpired:
            rnd.error("up_v0.sh still alive after down; killing its process group")
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.wait()
    if not ok:
        rnd.error("down failed; see down.log")
    rnd.manifest["teardown"] = {"ok": ok, "up_rc": proc.returncode if proc else None}
    rnd.save_manifest()
    return ok


def restore_ownership(paths: list) -> None:
    uid, gid = os.environ.get("SUDO_UID"), os.environ.get("SUDO_GID")
    if not uid or not gid:
        return
    uid, gid = int(uid), int(gid)
    for root in paths:
        if not root.exists():
            continue
        targets = [root]
        if root.is_dir():
            targets += [Path(d) / n for d, dirs, files in os.walk(root) for n in dirs + files]
        for t in targets:
            try:
                os.chown(t, uid, gid, follow_symlinks=False)
            except OSError:
                pass


# ── main ─────────────────────────────────────────────────────────────────────

def parse_args():
    p = argparse.ArgumentParser(description="Run one round of the FAIR-5G campaign (#21).")
    p.add_argument("--campaign", required=True,
                   help="campaign name; the round goes to runs/<campaign>/rNNN/")
    p.add_argument("--slices", type=int, default=2)
    p.add_argument("--ues-per-slice", default=None, help='e.g. "1,1" or "2,1" (default: 1 per slice)')
    p.add_argument("--settle", type=int, default=PROTOCOL["settle_s"], help="seconds")
    p.add_argument("--idle", type=int, default=PROTOCOL["idle_s"], help="seconds")
    p.add_argument("--duration", type=int, default=PROTOCOL["iperf_duration_s"],
                   help="iperf3 seconds per test")
    p.add_argument("--omit", type=int, default=PROTOCOL["iperf_omit_s"],
                   help="iperf3 seconds discarded at the start of each test (-O)")
    p.add_argument("--ping-interval", type=float, default=PROTOCOL["ping_interval_s"])
    p.add_argument("--ovs-meters", action="store_true",
                   help="also install the OVS slice meters (ablation; off in the protocol)")
    p.add_argument("--a2-gnb2", action="store_true",
                   help="also start A2's second gNB (attackers only, off the OVS switch); "
                        "recorded as config.a2_gnb2, a different topology from the baseline")
    p.add_argument("--host-profile", default=HOST_PROFILE_DEFAULT,
                   help="what the guest cannot see about its host, recorded in the manifest, "
                        "e.g. vmware17-ulm-hyperv,mitig-on,4vcpu,8gb (default: unknown, "
                        "which makes the round NOT protocol-conformant)")
    p.add_argument("--max-idle-ping-ms", type=float, default=PROTOCOL["max_idle_ping_ms"],
                   help="median idle RTT above which the round is INVALID with host_degraded; "
                        "a UE whose idle ping gets no reply makes it INVALID with "
                        "idle_ping_no_replies:<ue>, one that loses more than "
                        "--max-idle-ping-loss-pct INVALID with idle_ping_loss:<ue> "
                        "(default: %(default)s; 0 disables all three)")
    p.add_argument("--max-idle-ping-loss-pct", type=float,
                   default=PROTOCOL["max_idle_ping_loss_pct"],
                   help="idle ping loss (%%) above which a UE makes the round INVALID with "
                        "idle_ping_loss:<ue>; 0 tolerates no loss (default: %(default)s)")
    args = p.parse_args()
    if not HOST_PROFILE_RE.match(args.host_profile):
        p.error("--host-profile: 1-128 characters from [A-Za-z0-9_.,:=+-]")
    if not math.isfinite(args.max_idle_ping_ms) or args.max_idle_ping_ms < 0:
        p.error("--max-idle-ping-ms must be a finite number >= 0")
    if not math.isfinite(args.max_idle_ping_loss_pct) or not 0 <= args.max_idle_ping_loss_pct <= 100:
        p.error("--max-idle-ping-loss-pct must be a finite number in [0, 100]")
    if args.omit < 0:
        p.error("--omit must be >= 0")
    if not CAMPAIGN_NAME_RE.match(args.campaign):
        # Starting with a letter also keeps campaigns apart from the
        # timestamped run ids that `./fair5g up` creates under runs/.
        p.error("--campaign must start with a letter and use only [A-Za-z0-9_.-]")
    if args.ping_interval < 0.2:
        p.error("--ping-interval below 0.2 s floods the tunnel and perturbs the measurement")
    return args


def _raise_interrupted(signum, _frame):
    raise Interrupted(f"signal {signum}")


def main() -> int:
    args = parse_args()
    try:
        specs = build_slice_specs(args.slices, args.ues_per_slice)
    except ValueError as e:
        print(f"[ERROR] {e}")
        return EXIT_ERROR
    try:
        up_env = preflight(args)
    except RunnerError as e:
        print(f"[ERROR] {e}")
        return EXIT_ERROR

    RUNS_DIR.mkdir(exist_ok=True)
    lock = open(LOCK_FILE, "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print("[ERROR] another campaign round is running (runs/.campaign.lock is held)")
        return EXIT_ERROR

    for sig in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, _raise_interrupted)

    rnd = Round(args.campaign, args, specs)
    rnd.log(f"round dir: {rnd.dir}")
    exit_code = EXIT_ERROR
    vmstat_out = None
    try:
        record_git_and_host(rnd)
        vmstat_out = open(rnd.dir / "vmstat.txt", "w")
        rnd.vmstat_proc = subprocess.Popen(["vmstat", "-n", "-t", "1"], stdout=vmstat_out,
                                           stderr=subprocess.STDOUT)
        try:
            with rnd.phase("down_pre"):
                if not run_down(rnd, "down_pre.log"):
                    raise RunnerError("initial down failed; see down_pre.log")
            with rnd.phase("up"):
                bring_up(rnd, up_env)
            with rnd.phase("verify"):
                run_verify(rnd, up_env)
                check_sessions(rnd)
                check_ovs_meters(rnd)
                check_a2_gnb2(rnd)
                check_radio(rnd, "verify")
                record_images(rnd)
            with rnd.phase("settle"):
                time.sleep(args.settle)
            docker_stats(rnd, "docker_stats_idle_start.jsonl")
            with rnd.phase("idle"):
                run_idle(rnd)
            check_after_idle(rnd)
            docker_stats(rnd, "docker_stats_idle_end.jsonl")
            for spec in specs:
                for direction in ("up", "down"):
                    restart_iperf_servers(rnd, [spec])
                    time.sleep(GAP_S)
                    with rnd.phase(f"per_slice_s{spec.index}_{direction}"):
                        run_iperf_batch(rnd, f"slice{spec.index}", [spec], direction,
                                        with_ping=False)
                    check_radio(rnd, f"per_slice_s{spec.index}_{direction}")
            for direction in ("up", "down"):
                restart_iperf_servers(rnd, specs)
                time.sleep(GAP_S)
                with rnd.phase(f"concurrent_{direction}"):
                    run_iperf_batch(rnd, "concurrent", specs, direction, with_ping=True)
                check_radio(rnd, f"concurrent_{direction}")
        except RoundInvalid as e:
            record_invalid(rnd, e)
        finally:
            # Collect whenever the environment got far enough to have counters.
            if PID_FILE.exists():
                try:
                    with rnd.phase("collect"):
                        collect(rnd)
                except Exception as e:  # noqa: BLE001 - collection is best effort
                    rnd.error(f"collect failed: {e}")
            with rnd.phase("down"):
                teardown_ok = teardown(rnd)

        valid = not rnd.manifest["validity"]["reasons"]
        rnd.manifest["validity"]["valid"] = valid
        rnd.manifest["status"] = "completed"
        exit_code = EXIT_VALID if valid else EXIT_INVALID
        if not teardown_ok:
            exit_code = EXIT_ERROR
    except (Interrupted, KeyboardInterrupt) as e:
        # The inner `finally` already tried to collect and tear down; a second
        # Ctrl-C during that teardown is the one case that leaves things up.
        rnd.invalidate("interrupted")
        rnd.manifest["status"] = "interrupted"
        torn_down = rnd.manifest["teardown"].get("ok")
        rnd.error(f"interrupted ({e or 'Ctrl-C'}); teardown "
                  f"{'completed' if torn_down else 'NOT confirmed: run ./fair5g down'}")
        exit_code = EXIT_INTERRUPTED
    except Exception as e:  # noqa: BLE001 - record any runner failure in the manifest
        rnd.invalidate("runner_error")
        rnd.manifest["status"] = "error"
        rnd.error(f"{type(e).__name__}: {e}")
        exit_code = EXIT_ERROR
    finally:
        if rnd.vmstat_proc is not None:
            rnd.vmstat_proc.terminate()
            rnd.vmstat_proc.wait()
        if vmstat_out is not None:
            vmstat_out.close()
        if rnd.manifest["validity"]["valid"] is None:
            rnd.manifest["validity"]["valid"] = False
        rnd.manifest["finished_at"] = utcnow()
        rnd.save_manifest()
        restore_ownership(GENERATED_PATHS + [RUNS_DIR / args.campaign, LOCK_FILE])
        verdict = "VALID" if rnd.manifest["validity"]["valid"] else \
            f"INVALID ({', '.join(rnd.manifest['validity']['reasons'])})"
        rnd.log(f"round finished: {verdict}; exit {exit_code}")
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
