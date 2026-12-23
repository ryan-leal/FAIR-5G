#!/usr/bin/env python3
"""Aggregate the rounds of a campaign: runs/<campaign>/rNNN/manifest.json.

    python3 scripts/aggregate_campaign.py runs/baseline2
    python3 scripts/aggregate_campaign.py runs/baseline2 --out-dir /tmp/b2
    python3 scripts/aggregate_campaign.py runs/mixed --split-by-config

Writes, into the campaign directory unless --out-dir is given:

    rounds.csv    one row per round: class, validity, reasons, main cause,
                  configuration, commit, host state
    tests.csv     one row per test per round (ALL rounds, with a `counted` column)
    summary.csv   one row per (config, phase, direction, slice, ue, metric):
                  statistics across the rounds that count (see below), and
                  n_missing = rounds that count but lack the value
    phases.csv    one row per (config, phase, metric): duration, CPU busy/steal
                  and pressure (PSI) per phase, across the rounds that count
    summary.txt   the same, readable, plus the round audit, the configurations,
                  the invalid rounds with their main cause, and [WARN] lines

Round directories: only names matching ^r\d{3,}$ (the rule of campaign.py),
in numeric order; r001_bak or r003.old are ignored. A round directory whose
manifest.json is missing (e.g. only manifest.json.tmp), is not JSON, is not
a JSON object, has fields of the wrong type, or holds two records of the same
test (one value per round is the unit of replication) is listed as unreadable.

Classes of rounds:

    eligible      status completed AND protocol_conformant (or any completed
                  round with --include-nonconformant)
    counted       eligible AND valid: the only rounds averaged
    nonconformant completed off-protocol (without --include-nonconformant)
    interrupted, runner_error, running (in progress, or killed without a
                  final status), unreadable

Invalid rate = invalid eligible rounds / eligible rounds. Interrupted, runner
error, running, unreadable and non-conformant rounds are listed apart and are
not in the rate. Invalid rounds are never averaged in (their numbers measure
the failure, not the system), but they are counted. Each invalid round gets a
main cause, with precedence host_degraded > idle_ping_no_replies >
idle_ping_loss > radio_link_failure > the first other reason recorded (an iperf_error after a
radio link failure is a consequence, not a cause). This ignores time: an
independent iperf_error recorded before a later radio link failure is still
attributed to the radio link failure; the reasons column keeps all of them.

Configuration: every round gets a fingerprint (config_id) of slices,
ues_per_slice, AMBR down/up per slice, ovs_meters, the protocol parameters and
any other key of manifest.config (so a parameter added to the runner later
splits configurations by default); only protocol_conformant, the derived
protocol_deviations (schema 3) and the per-UE details of slice_specs are
left out.
If the eligible rounds have more than one fingerprint the script stops with an
error listing them (averaging 96 and 48 Mbps from two topologies gives a
meaningless "84 +- 38"); --split-by-config adds the fingerprint to the key
instead. Mixed schema versions, commits, host profiles or boot ids among the
counted rounds, mixed guest kernels, counted rounds without host state
(schema < 2: no boot id, no host check), or a dirty tree, give [WARN] lines;
but eligible rounds without host state that come from different guest kernels
are refused (baseline1, a degraded boot, and baseline2, a fresh one, average
to a meaningless 79 +- 9 Mbps and carry no boot id); --allow-mixed-hosts turns
that refusal back into a [WARN] that records the override. One kernel does not
prove one boot (#44 was reproduced on -149): for rounds without the host check
the worst idle-ping median and loss are taken from their idle ping tests
(idle_ping_source=tests), and a counted round above IDLE_PING_LIMIT_MS is
refused (decision of 2026-12-22: baseline1 is all such rounds), and so is a
counted schema-2 round judged with a limit above it (schema 2's default was
5.0 ms, which misses the degraded state) whose median is above it (decision
of 2026-12-23); --allow-high-idle-ping pools them anyway, with a [WARN] that
records the override. A schema-3 round judged with a looser limit, or with
the check off, only gets a [WARN] (it is already off-protocol). With --split-by-config the refusals and the [WARN] lines are judged
per configuration;
with more than one boot id
or host profile summary.csv gets boot_ids / host_profiles columns.

Statistics per metric, across rounds (the unit of replication is the round):
n, mean, sd (sample, n-1), 95% CI half-width with Student's t (n-1 df), CV,
median, p95 (linear interpolation, numpy's default), min, max.

Only the standard library is used.
"""

import argparse
import csv
import hashlib
import json
import math
import re
import sys
from collections import Counter, OrderedDict
from pathlib import Path

# The same rule campaign.py uses to number round directories.
ROUND_DIR_RE = re.compile(r"^r(\d{3,})$")

# Protocol parameters that change what a round measures or how it is judged.
PROTOCOL_KEYS = ("settle_s", "idle_s", "iperf_duration_s", "iperf_omit_s", "iperf_protocol",
                 "ping_interval_s", "max_idle_ping_ms", "gap_s", "stall_min_zero_intervals")

# Main cause of an invalid round: the first of these present, else the first
# reason recorded.
MAIN_CAUSE_PRECEDENCE = ("host_degraded", "idle_ping_no_replies", "idle_ping_loss",
                         "radio_link_failure")

# config keys that do not change what a round measures: the conformance flag
# and the list of protocol deviations (schema 3) are derived from the other
# keys and from host.host_profile; slice_specs enters through ambr_mbps (its
# UE names, IMSIs and addresses follow from ues_per_slice).
FINGERPRINT_EXCLUDED = ("protocol_conformant", "protocol_deviations", "slice_specs")

# Default of campaign.py's --max-idle-ping-ms since schema 3 (calibration of
# 2026-12-09); used here to refuse rounds that predate the host check.
IDLE_PING_LIMIT_MS = 3.0

CLASS_ORDER = ("eligible", "nonconformant", "interrupted", "runner_error", "running",
               "unreadable")


class MixedConfigError(Exception):
    """The eligible rounds do not share one configuration."""


class MixedHostError(Exception):
    """Eligible rounds without host state (schema < 2) come from different kernels."""


class UnjudgedHostError(Exception):
    """Counted rounds without the host check have an idle-ping median above the limit."""


# ── statistics ───────────────────────────────────────────────────────────────


def _betacf(a: float, b: float, x: float) -> float:
    """Continued fraction of the regularized incomplete beta (Numerical Recipes)."""
    tiny, eps = 1e-300, 3e-16
    qab, qap, qam = a + b, a + 1.0, a - 1.0
    c, d = 1.0, 1.0 - qab * x / qap
    d = 1.0 / (d if abs(d) > tiny else tiny)
    h = d
    for m in range(1, 300):
        m2 = 2 * m
        aa = m * (b - m) * x / ((qam + m2) * (a + m2))
        d = 1.0 + aa * d
        d = 1.0 / (d if abs(d) > tiny else tiny)
        c = 1.0 + aa / c
        c = c if abs(c) > tiny else tiny
        h *= d * c
        aa = -(a + m) * (qab + m) * x / ((a + m2) * (qap + m2))
        d = 1.0 + aa * d
        d = 1.0 / (d if abs(d) > tiny else tiny)
        c = 1.0 + aa / c
        c = c if abs(c) > tiny else tiny
        delta = d * c
        h *= delta
        if abs(delta - 1.0) < eps:
            break
    return h


def _betainc(a: float, b: float, x: float) -> float:
    if x <= 0.0:
        return 0.0
    if x >= 1.0:
        return 1.0
    ln_front = (math.lgamma(a + b) - math.lgamma(a) - math.lgamma(b)
                + a * math.log(x) + b * math.log1p(-x))
    if x < (a + 1.0) / (a + b + 2.0):
        return math.exp(ln_front) * _betacf(a, b, x) / a
    return 1.0 - math.exp(ln_front) * _betacf(b, a, 1.0 - x) / b


def t_cdf(t: float, df: float) -> float:
    """CDF of Student's t with df degrees of freedom."""
    x = df / (df + t * t)
    tail = 0.5 * _betainc(df / 2.0, 0.5, x)
    return 1.0 - tail if t >= 0 else tail


def t_quantile(p: float, df: float) -> float:
    """Inverse of t_cdf by bisection (monotone; plenty fast for a report)."""
    if not 0.0 < p < 1.0:
        raise ValueError("p must be in (0, 1)")
    if p == 0.5:
        return 0.0
    if p < 0.5:
        return -t_quantile(1.0 - p, df)
    lo, hi = 0.0, 1.0
    while t_cdf(hi, df) < p:
        hi *= 2.0
    for _ in range(200):
        mid = (lo + hi) / 2.0
        if t_cdf(mid, df) < p:
            lo = mid
        else:
            hi = mid
        if hi - lo < 1e-12:
            break
    return (lo + hi) / 2.0


def percentile(sorted_values: list, q: float):
    """Linear interpolation between closest ranks (numpy's default)."""
    if not sorted_values:
        return None
    pos = (len(sorted_values) - 1) * q
    lo = int(pos)
    hi = min(lo + 1, len(sorted_values) - 1)
    return sorted_values[lo] + (sorted_values[hi] - sorted_values[lo]) * (pos - lo)


def describe(values: list, confidence: float = 0.95) -> dict:
    xs = sorted(v for v in values if v is not None)
    n = len(xs)
    if n == 0:
        return {"n": 0}
    mean = sum(xs) / n
    sd = math.sqrt(sum((x - mean) ** 2 for x in xs) / (n - 1)) if n > 1 else None
    if n > 1:
        ci = t_quantile(0.5 + confidence / 2.0, n - 1) * sd / math.sqrt(n)
    else:
        ci = None
    return {
        "n": n,
        "mean": mean,
        "sd": sd,
        "ci95": ci,
        "cv_pct": 100.0 * sd / abs(mean) if sd is not None and mean else None,
        "median": percentile(xs, 0.5),
        "p95": percentile(xs, 0.95),
        "min": xs[0],
        "max": xs[-1],
    }


# ── reading the campaign ─────────────────────────────────────────────────────


def round_dirs(campaign_dir: Path) -> list:
    """Round directories (^r\d{3,}$), in numeric order."""
    found = []
    for p in campaign_dir.iterdir():
        m = ROUND_DIR_RE.match(p.name)
        if m and p.is_dir():
            found.append((int(m.group(1)), p.name, p))
    return [p for _, _, p in sorted(found)]


def _unreadable(name: str, why: str) -> dict:
    # A round whose manifest cannot be read still happened: list it.
    return {"round": name, "status": "unreadable",
            "validity": {"valid": False, "reasons": [f"unreadable_manifest:{why}"]}}


# Top-level fields and the JSON type the rest of the script relies on.
_SHAPE = {"validity": dict, "config": dict, "host": dict, "git": dict, "checks": dict,
          "tests": list, "phases": list}


def load_round(d: Path) -> dict:
    mf = d / "manifest.json"
    try:
        m = json.loads(mf.read_text())
    except FileNotFoundError:
        tmp = (d / "manifest.json.tmp").exists()
        return _unreadable(d.name, "only_manifest.json.tmp" if tmp else "missing")
    except (OSError, ValueError) as e:
        return _unreadable(d.name, str(e).replace(";", ","))
    if not isinstance(m, dict):
        return _unreadable(d.name, f"not_an_object:{type(m).__name__}")
    for key, typ in _SHAPE.items():
        if m.get(key) is not None and not isinstance(m[key], typ):
            return _unreadable(d.name, f"malformed:{key}")
    problem = shape_problem(m)
    if problem:
        return _unreadable(d.name, f"malformed:{problem}")
    m["round"] = d.name   # the directory is the round's identity
    return m


_NUMERIC_TEST_FIELDS = ("received_bps", "sent_bps", "retransmits", "loss_pct",
                        "max_consecutive_lost")


def _is_number(v) -> bool:
    return v is None or (isinstance(v, (int, float)) and not isinstance(v, bool))


def _is_value(v) -> bool:
    """A real number (not None, not a bool): what can be compared with a limit."""
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def shape_problem(m: dict):
    """What the rest of the script would trip on, or None."""
    reasons = (m.get("validity") or {}).get("reasons")
    if reasons is not None and (not isinstance(reasons, list)
                                or not all(isinstance(r, str) for r in reasons)):
        return "validity.reasons"
    seen = set()
    for t in m.get("tests") or []:
        if not isinstance(t, dict) or not isinstance(t.get("phase"), str) \
                or not isinstance(t.get("kind"), str) or not isinstance(t.get("ue"), str):
            return "tests"
        if not all(_is_number(t.get(k)) for k in _NUMERIC_TEST_FIELDS):
            return "tests"
        for sub in ("rtt_ms", "interval_bps"):
            d = t.get(sub)
            if d is not None and (not isinstance(d, dict)
                                  or not all(_is_number(v) for v in d.values())):
                return "tests"
        key = (t["phase"], t.get("direction"), t.get("slice"), t["ue"], t["kind"])
        if key in seen:
            return "duplicate_test"
        seen.add(key)
    for ph in m.get("phases") or []:
        if not isinstance(ph, dict) or not isinstance(ph.get("name"), str) \
                or not _is_number(ph.get("duration_s")):
            return "phases"
        for sub in ("cpu", "pressure"):
            d = ph.get(sub)
            if d is not None and (not isinstance(d, dict)
                                  or not all(_is_number(v) for v in d.values())):
                return "phases"
    return None


def load_rounds(campaign_dir: Path) -> list:
    return [load_round(d) for d in round_dirs(campaign_dir)]


def reason_category(reason: str) -> str:
    """radio_link_failure:ue1 -> radio_link_failure; iperf_error:slice1/down/ue1 -> iperf_error."""
    return reason.split(":", 1)[0]


def reasons_of(m: dict) -> list:
    return [str(r) for r in (m.get("validity") or {}).get("reasons") or []]


def main_cause(reasons: list):
    """The category that best explains an invalid round (see MAIN_CAUSE_PRECEDENCE)."""
    cats = [reason_category(r) for r in reasons]
    for c in MAIN_CAUSE_PRECEDENCE:
        if c in cats:
            return c
    return cats[0] if cats else None


def round_class(m: dict, include_nonconformant: bool) -> str:
    status = m.get("status")
    if status == "unreadable":
        return "unreadable"
    if status == "interrupted":
        return "interrupted"
    if status == "error":
        return "runner_error"
    if status != "completed":
        return "running"
    if not (m.get("config") or {}).get("protocol_conformant") and not include_nonconformant:
        return "nonconformant"
    return "eligible"


def is_valid(m: dict) -> bool:
    return (m.get("validity") or {}).get("valid") is True


def round_counts(m: dict, include_nonconformant: bool) -> bool:
    return round_class(m, include_nonconformant) == "eligible" and is_valid(m)


def _norm(v):
    """5.0 and 5 are the same parameter value."""
    if isinstance(v, float) and v.is_integer():
        return int(v)
    if isinstance(v, list):
        return [_norm(x) for x in v]
    if isinstance(v, dict):
        return {k: _norm(x) for k, x in v.items()}
    return v


def config_fingerprint(m: dict) -> OrderedDict:
    """What makes two rounds comparable: topology, slice profiles, meters, protocol."""
    c = m.get("config") or {}
    specs = [s for s in c.get("slice_specs") or [] if isinstance(s, dict)]
    specs.sort(key=lambda s: (s.get("index") is None, str(s.get("index"))))
    fp = OrderedDict([
        ("slices", c.get("slices")),
        ("ues_per_slice", c.get("ues_per_slice")),
        ("ambr_mbps", [[s.get("index"), s.get("ambr_down_mbps"), s.get("ambr_up_mbps")]
                       for s in specs]),
        ("ovs_meters", c.get("ovs_meters")),
    ])
    for k in PROTOCOL_KEYS:
        fp[k] = c.get(k)
    # Any other key the runner records (a parameter added later) counts too.
    for k in sorted(c):
        if k not in fp and k not in FINGERPRINT_EXCLUDED:
            fp[k] = c[k]
    return OrderedDict((k, _norm(v)) for k, v in fp.items())


def config_id(fp: dict) -> str:
    return hashlib.sha1(json.dumps(fp, sort_keys=True).encode()).hexdigest()[:8]


def config_label(fp: dict) -> str:
    ambr = ",".join(f"s{i}:{d}/{u}" for i, d, u in fp["ambr_mbps"]) or "-"
    ues = ",".join(map(str, fp["ues_per_slice"] or [])) or "-"
    rest = " ".join(f"{k}={json.dumps(fp[k]) if isinstance(fp[k], (dict, list)) else fp[k]}"
                    for k in fp if k not in ("slices", "ues_per_slice", "ambr_mbps",
                                             "ovs_meters"))
    return (f"slices={fp['slices']} ues_per_slice={ues} ambr_mbps={ambr} "
            f"ovs_meters={fp['ovs_meters']} {rest}")


def idle_ping_worst(m: dict) -> tuple:
    """(worst median ms, worst loss %, source) of the idle ping of a round.

    From checks.host_degraded (schema >= 2) when it has a median, else from the
    idle ping tests (schema 1 records them too, without judging them).
    """
    hd = (m.get("checks") or {}).get("host_degraded") or {}
    if hd.get("worst_median_ms") is not None:
        return hd.get("worst_median_ms"), hd.get("worst_loss_pct"), "host_check"
    meds, losses = [], []
    for t in m.get("tests") or []:
        if isinstance(t, dict) and t.get("phase") == "idle" and t.get("kind") == "ping":
            med = (t.get("rtt_ms") or {}).get("median")
            if _is_value(med):          # a UE without replies has median null
                meds.append(med)
            if _is_value(t.get("loss_pct")):
                losses.append(t.get("loss_pct"))
    if not meds and not losses:
        return None, None, None
    return (max(meds) if meds else None), (max(losses) if losses else None), "tests"


def round_row(m: dict, cls: str, cfg: str, label: str) -> dict:
    host = m.get("host") or {}
    worst_med, worst_loss, idle_src = idle_ping_worst(m)
    phases = m.get("phases") or []
    reasons = reasons_of(m)
    git = m.get("git") or {}
    return OrderedDict([
        ("round", m.get("round")),
        ("class", cls),
        ("status", m.get("status")),
        ("valid", (m.get("validity") or {}).get("valid")),
        ("protocol_conformant", (m.get("config") or {}).get("protocol_conformant")),
        ("reasons", ";".join(reasons)),
        ("main_cause", None if is_valid(m) else main_cause(reasons)),
        ("config_id", cfg),
        ("config", label),
        ("started_at", m.get("started_at")),
        ("duration_min", round(sum((p.get("duration_s") or 0) for p in phases
                                   if isinstance(p, dict)) / 60, 2)),
        ("commit", str(git.get("commit") or "")[:12]),
        ("dirty", git.get("dirty")),
        ("schema_version", m.get("schema_version")),
        ("boot_id", host.get("boot_id")),
        ("uptime_s", host.get("uptime_s")),
        ("kernel", host.get("kernel")),
        ("host_profile", host.get("host_profile")),
        ("spectre_v2", host.get("spectre_v2")),
        ("clocksource", host.get("clocksource")),
        ("idle_ping_worst_median_ms", worst_med),
        ("idle_ping_worst_loss_pct", worst_loss),
        ("idle_ping_source", idle_src),
        ("ovs_meters", (m.get("config") or {}).get("ovs_meters")),
        ("ues_per_slice", ",".join(map(str, (m.get("config") or {}).get("ues_per_slice") or []))),
    ])


TEST_FIELDS = ["round", "config_id", "valid", "counted", "phase", "kind", "direction", "slice",
               "ue", "received_mbps", "sent_mbps", "retransmits", "interval_sd_mbps", "stall",
               "ok", "rtt_median_ms", "rtt_p95_ms", "rtt_mean_ms", "loss_pct",
               "max_consecutive_lost"]

# (field in tests.csv, label in the summary), per kind
METRICS = {
    "iperf3": ["received_mbps", "retransmits", "interval_sd_mbps"],
    "ping": ["rtt_median_ms", "rtt_p95_ms", "loss_pct", "max_consecutive_lost"],
}


def _mbps(bps):
    return None if bps is None else bps / 1e6


def test_rows(m: dict, counted: bool, cfg: str) -> list:
    rows = []
    valid = (m.get("validity") or {}).get("valid")
    for t in m.get("tests") or []:
        if not isinstance(t, dict):
            continue
        row = dict.fromkeys(TEST_FIELDS)
        row.update(round=m.get("round"), config_id=cfg, valid=valid, counted=counted,
                   phase=t.get("phase"), kind=t.get("kind"),
                   direction=t.get("direction") or "-", slice=t.get("slice"), ue=t.get("ue"))
        if t.get("kind") == "iperf3":
            row.update(received_mbps=_mbps(t.get("received_bps")),
                       sent_mbps=_mbps(t.get("sent_bps")),
                       retransmits=t.get("retransmits"),
                       interval_sd_mbps=_mbps((t.get("interval_bps") or {}).get("std")),
                       stall=t.get("stall"), ok=t.get("ok"))
        elif t.get("kind") == "ping":
            rtt = t.get("rtt_ms") or {}
            row.update(rtt_median_ms=rtt.get("median"), rtt_p95_ms=rtt.get("p95"),
                       rtt_mean_ms=rtt.get("mean"), loss_pct=t.get("loss_pct"),
                       max_consecutive_lost=t.get("max_consecutive_lost"))
        rows.append(row)
    return rows


def expected_ues(m: dict) -> dict:
    """slice index -> number of UEs the round was configured with."""
    ups = (m.get("config") or {}).get("ues_per_slice") or []
    return {i + 1: n for i, n in enumerate(ups) if isinstance(n, int)}


def slice_total_rows(rows: list, expected: dict = None) -> list:
    """Per-slice throughput when a slice has more than one UE: the sum per round.

    If any UE of the slice has no value, or fewer UEs have a record than the
    slice was configured with (`expected`), the sum is missing too: a partial
    sum would look like a slice that got less throughput.
    """
    expected = expected or {}
    groups = OrderedDict()
    for r in rows:
        if r["kind"] != "iperf3" or r["ue"] == "*sum":
            continue
        key = (r["round"], r["phase"], r["direction"], r["slice"])
        groups.setdefault(key, []).append(r)
    out = []
    for (rnd, phase, direction, slc), members in groups.items():
        want = expected.get(slc, len(members))
        if max(want, len(members)) < 2:
            continue
        complete = (len(members) >= want
                    and all(x["received_mbps"] is not None for x in members))
        row = dict.fromkeys(TEST_FIELDS)
        row.update(round=rnd, config_id=members[0]["config_id"], valid=members[0]["valid"],
                   counted=members[0]["counted"], phase=phase, kind="iperf3",
                   direction=direction, slice=slc, ue="*sum",
                   received_mbps=sum(x["received_mbps"] for x in members) if complete else None,
                   retransmits=(sum(x["retransmits"] for x in members)
                                if complete and all(x["retransmits"] is not None
                                                    for x in members) else None))
        out.append(row)
    return out


def phase_rows(m: dict, counted: bool, cfg: str) -> list:
    rows = []
    for p in m.get("phases") or []:
        if not isinstance(p, dict):
            continue
        rows.append({"round": m.get("round"), "config_id": cfg, "counted": counted,
                     "phase": p.get("name"), "duration_s": p.get("duration_s"),
                     **(p.get("cpu") or {}), **(p.get("pressure") or {})})
    return rows


def summarize(rows: list, counted_rounds: dict, round_info: dict = None,
              extra_columns: tuple = ()) -> list:
    """Statistics across counted rounds, one entry per (config, phase, dir, slice, ue, metric).

    counted_rounds: config_id -> number of counted rounds with that config, so
    n_missing = rounds that count but lack the value (no test, or no number).
    round_info / extra_columns: per-round values (e.g. boot_id) listed per row.
    """
    groups, members = OrderedDict(), {}
    for r in rows:
        if not r["counted"]:
            continue
        for metric in METRICS.get(r["kind"], []):
            key = (r["config_id"], r["phase"], r["direction"], r["slice"], r["ue"], r["kind"],
                   metric)
            groups.setdefault(key, []).append(r[metric])
            if r[metric] is not None:
                members.setdefault(key, set()).add(r["round"])
    out = []
    for key, values in groups.items():
        cfg, phase, direction, slc, ue, kind, metric = key
        s = describe(values)
        row = OrderedDict([("config_id", cfg), ("phase", phase), ("direction", direction),
                           ("slice", slc), ("ue", ue), ("kind", kind), ("metric", metric)])
        row.update(dict.fromkeys(("n", "mean", "sd", "ci95", "cv_pct", "median", "p95",
                                  "min", "max")))
        row.update(s)
        row["n_missing"] = counted_rounds.get(cfg, 0) - s["n"]
        for col, field in extra_columns:
            row[col] = ";".join(sorted({str((round_info or {}).get(rnd, {}).get(field))
                                        for rnd in members.get(key, ())}))
        out.append(row)
    return out


def summarize_phases(rows: list) -> list:
    order, groups = [], {}
    for r in rows:
        if not r["counted"]:
            continue
        key = (r["config_id"], r["phase"])
        if key not in groups:
            order.append(key)
            groups[key] = {}
        for k, v in r.items():
            if k.endswith("_pct") or k == "duration_s":
                groups[key].setdefault(k, []).append(v)
    out = []
    for key in order:
        for metric, values in groups[key].items():
            s = describe(values)
            row = OrderedDict([("config_id", key[0]), ("phase", key[1]), ("metric", metric)])
            row.update(s)
            out.append(row)
    return out


def mixing_warnings(counted: list) -> list:
    """[WARN] lines for counted rounds that differ in what the config does not cover."""
    warns = []
    for label, get in (("schema_version", lambda m: m.get("schema_version")),
                       ("commit", lambda m: (m.get("git") or {}).get("commit")),
                       ("host_profile", lambda m: (m.get("host") or {}).get("host_profile")),
                       ("boot_id", lambda m: (m.get("host") or {}).get("boot_id")),
                       ("kernel", lambda m: (m.get("host") or {}).get("kernel"))):
        values = Counter(str(get(m)) for m in counted)
        if len(values) > 1:
            warns.append(f"[WARN] counted rounds mix {len(values)} values of {label}: "
                         + ", ".join(f"{v} ({n} rounds)" for v, n in sorted(values.items())))
    no_state = [m.get("round") for m in counted if not (m.get("host") or {}).get("boot_id")]
    if no_state:
        warns.append(f"[WARN] {len(no_state)} counted rounds have no host state (schema < 2: "
                     "no boot id, no host_degraded check), so one boot and a healthy VM "
                     f"cannot be verified: {', '.join(no_state)}")
    high = high_idle_unjudged(counted)
    if high:
        warnings_line = (f"[WARN] {len(high)} counted rounds without the host check have an idle "
                         f"ping median above {IDLE_PING_LIMIT_MS} ms (the #45 limit; a degraded "
                         f"VM, #44?): {', '.join(high)}")
        warns.append(warnings_line)
    # schema 2 rounds are refused instead (decision of 2026-12-23), see aggregate()
    loose = loosely_judged_high_idle([m for m in counted if not before_schema3(m)])
    if loose:
        warns.append(f"[WARN] {len(loose)} counted rounds were judged with an idle-ping limit "
                     f"above {IDLE_PING_LIMIT_MS} ms (or none) and have a median above it "
                     f"(a degraded VM, #44?): {', '.join(loose)}")
    dirty = [m.get("round") for m in counted if (m.get("git") or {}).get("dirty")]
    if dirty:
        warns.append(f"[WARN] counted rounds ran on a dirty tree (dirty=True): {', '.join(dirty)}")
    return warns


# ── output ───────────────────────────────────────────────────────────────────


def _fmt(v, nd=2):
    if v is None:
        return "-"
    if isinstance(v, float):
        return f"{v:.{nd}f}"
    return str(v)


def write_csv(path: Path, rows: list, fields: list = None) -> None:
    fields = fields or (list(rows[0]) if rows else [])
    with open(path, "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=fields, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow({k: (round(v, 6) if isinstance(v, float) else v) for k, v in r.items()})


def render_text(name: str, rounds: list, rrows: list, summary: list, phase_summary: list,
                include_nonconformant: bool, split: bool, configs: OrderedDict,
                warnings: list) -> str:
    L = []
    total = len(rounds)
    by_class = OrderedDict((c, [r for r in rrows if r["class"] == c]) for c in CLASS_ORDER)
    eligible = by_class["eligible"]
    n_valid = sum(r["valid"] is True for r in eligible)
    n_invalid = len(eligible) - n_valid
    rate = f"{100.0 * n_invalid / len(eligible):.1f}%" if eligible else "-"
    what = ("complete (conformant or not: --include-nonconformant)" if include_nonconformant
            else "complete and conformant")
    L.append(f"== CAMPAIGN {name}: {total} rounds; {len(eligible)} {what}: {n_valid} valid, "
             f"{n_invalid} invalid ({rate}); {n_valid} counted in the statistics")
    L.append("   invalid rate = invalid / (complete and conformant); counted = those valid")
    for cls in CLASS_ORDER[1:]:
        if by_class[cls]:
            L.append(f"   not in the rate, {cls}: {len(by_class[cls])} "
                     f"({', '.join(r['round'] for r in by_class[cls])})")
    for w in warnings:
        L.append(w)
    L.append("")

    L.append("== CONFIGURATIONS (every distinct one, all rounds)")
    for cfg, info in configs.items():
        L.append(f"{cfg}: {info['rounds']} rounds, {info['eligible']} eligible, "
                 f"{info['counted']} counted"
                 + (f", invalid {100.0 * (info['eligible'] - info['counted']) / info['eligible']:.1f}%"
                    if split and info["eligible"] else ""))
        L.append(f"    {info['label']}")
    L.append("")

    L.append("== ROUND AUDIT")
    L.append(f"{'round':6} {'class':13} {'valid':6} {'config':8} {'commit':8} {'boot':8} "
             f"{'idle ms':>7} {'loss%':>5} {'min':>5}  main cause / reasons")
    for r in rrows:
        cause = f"{r['main_cause']} / {r['reasons']}" if r["main_cause"] else (r["reasons"] or "-")
        L.append(f"{r['round']:6} {r['class']:13} {str(r['valid']):6} {str(r['config_id'] or '-'):8} "
                 f"{r['commit'][:8]:8} {str(r['boot_id'] or '-')[:8]:8} "
                 f"{_fmt(r['idle_ping_worst_median_ms']):>7} "
                 f"{_fmt(r['idle_ping_worst_loss_pct'], 1):>5} {r['duration_min']:5.1f}  {cause}")
    for label, key in (("commits", "commit"), ("boot ids", "boot_id"),
                       ("host profiles", "host_profile")):
        L.append(f"distinct {label}: {sorted({str(r[key]) for r in rrows})}")
    L.append("")

    L.append("== INVALID ROUNDS (eligible) AND MAIN CAUSE")
    invalid_rows = [r for r in eligible if r["valid"] is not True]
    if not invalid_rows:
        L.append("none")
    else:
        cats, causes = Counter(), Counter()
        for r in invalid_rows:
            L.append(f"{r['round']}: main cause {r['main_cause'] or '(no reason recorded)'}; "
                     f"reasons {r['reasons'] or '-'}")
            causes[r["main_cause"] or "(none)"] += 1
            for c in dict.fromkeys(reason_category(x) for x in r["reasons"].split(";") if x):
                cats[c] += 1
        L.append("rounds per main cause: " + ", ".join(f"{c} {n}" for c, n in causes.most_common()))
        L.append("rounds per reason: " + ", ".join(f"{c} {n}" for c, n in cats.most_common()))
    others = [r for r in rrows if r["class"] != "eligible"]
    if others:
        L.append("not in the rate:")
        for r in others:
            L.append(f"  {r['round']} ({r['class']}): {r['reasons'] or '-'}")
    L.append("")

    cfg_col = f"{'config':8} " if split else ""
    head = (f"{cfg_col}{'phase':11} {'dir':4} {'sl':>2} {'ue':6} {'n':>3} {'miss':>4} "
            f"{'mean':>9} {'± CI95':>7} {'sd':>7} {'CV%':>5} {'median':>9} {'p95':>9} "
            f"{'min':>9} {'max':>9}")

    def block(title, kind, metric, nd=2):
        rows = [s for s in summary if s["kind"] == kind and s["metric"] == metric]
        if not rows:
            return
        L.append(f"== {title}")
        L.append(head)
        for s in rows:
            cfg = f"{s['config_id']:8} " if split else ""
            L.append(f"{cfg}{s['phase']:11} {s['direction']:4} {str(s['slice']):>2} "
                     f"{s['ue']:6} {s['n']:3d} {s['n_missing']:4d} {_fmt(s['mean'], nd):>9} "
                     f"{_fmt(s['ci95'], nd):>7} {_fmt(s['sd'], nd):>7} "
                     f"{_fmt(s['cv_pct'], 1):>5} {_fmt(s['median'], nd):>9} "
                     f"{_fmt(s['p95'], nd):>9} {_fmt(s['min'], nd):>9} {_fmt(s['max'], nd):>9}")
        L.append("")

    block("IPERF3 TCP, received Mbps (per round, across rounds)", "iperf3", "received_mbps")
    block("IPERF3 retransmits per test", "iperf3", "retransmits", 0)
    block("PING, median RTT ms of each round", "ping", "rtt_median_ms")
    block("PING, p95 RTT ms of each round", "ping", "rtt_p95_ms")
    block("PING, loss %", "ping", "loss_pct")

    if phase_summary:
        L.append("== CPU AND PRESSURE PER PHASE (mean across counted rounds)")
        by_phase = OrderedDict()
        for s in phase_summary:
            by_phase.setdefault((s["config_id"], s["phase"]), {})[s["metric"]] = s.get("mean")
        for (cfg, phase), d in by_phase.items():
            prefix = f"{cfg:8} " if split else ""
            L.append(f"{prefix}{phase:22} busy {_fmt(d.get('busy_pct'), 1):>5}%  "
                     f"cpu_some {_fmt(d.get('cpu_some_pct'), 1):>5}%  "
                     f"steal {_fmt(d.get('steal_pct'), 1):>4}%  "
                     f"io_some {_fmt(d.get('io_some_pct'), 1):>4}%  "
                     f"duration {_fmt(d.get('duration_s'), 1):>6} s")
    return "\n".join(L) + "\n"


SUMMARY_FIELDS = ["config_id", "phase", "direction", "slice", "ue", "kind", "metric", "n",
                  "n_missing", "mean", "sd", "ci95", "cv_pct", "median", "p95", "min", "max"]


def before_schema3(m: dict) -> bool:
    """True unless the manifest says schema 3 or later (a numeric schema_version
    >= 3). A string or missing version counts as older: refused, not warned."""
    sv = m.get("schema_version")
    return not (_is_value(sv) and sv >= 3)


def high_idle_unjudged(rounds: list) -> list:
    """'rNNN (x ms)' for rounds without the host check whose idle-ping median > the limit."""
    return [f"{m.get('round')} ({med} ms)" for m in rounds
            for med, _loss, src in [idle_ping_worst(m)]
            if src == "tests" and _is_value(med) and med > IDLE_PING_LIMIT_MS]


def loosely_judged_high_idle(rounds: list) -> list:
    """'rNNN (x ms, limit y)' for rounds whose host check used a limit above
    IDLE_PING_LIMIT_MS (schema 2: 5.0 ms) or was off, and whose idle-ping
    median is above IDLE_PING_LIMIT_MS: the runner let them through."""
    out = []
    for m in rounds:
        hd = (m.get("checks") or {}).get("host_degraded") or {}
        med, limit = hd.get("worst_median_ms"), hd.get("max_idle_ping_ms")
        if not _is_value(med) or med <= IDLE_PING_LIMIT_MS:
            continue
        off = hd.get("enabled") is False or not _is_value(limit) or limit <= 0
        if off or limit > IDLE_PING_LIMIT_MS:
            out.append(f"{m.get('round')} ({med} ms, limit {'off' if off else limit})")
    return out


def mixed_host_problem(eligible: list):
    """Why eligible rounds cannot be pooled for lack of host state, or None.

    Rounds without a boot id (schema < 2) carry no host_degraded check, so the
    guest kernel is the only trace of which boot they come from; two kernels
    mean two boots, and one of them may be the degraded VM of #44.
    """
    no_state = [m.get("round") for m in eligible if not (m.get("host") or {}).get("boot_id")]
    kernels = Counter(str((m.get("host") or {}).get("kernel")) for m in eligible)
    if no_state and len(kernels) > 1:
        return (f"{len(no_state)} eligible rounds have no host state (no boot id, so no "
                f"host_degraded check: schema < 2) and the eligible rounds come from {len(kernels)} "
                "guest kernels: " + ", ".join(f"{k} ({n} rounds)" for k, n in sorted(kernels.items()))
                + ". They may mix a degraded VM with a healthy one (#44).")
    return None


def aggregate(campaign_dir: Path, out_dir: Path, include_nonconformant: bool = False,
              split_by_config: bool = False, allow_mixed_hosts: bool = False,
              allow_high_idle_ping: bool = False) -> str:
    rounds = load_rounds(campaign_dir)
    if not rounds:
        raise SystemExit(f"no rNNN/manifest.json under {campaign_dir}")

    classes, cfgs, configs = {}, {}, OrderedDict()
    for m in rounds:
        cls = round_class(m, include_nonconformant)
        classes[m["round"]] = cls
        if cls == "unreadable":
            cfgs[m["round"]] = None
            continue
        fp = config_fingerprint(m)
        cfg = config_id(fp)
        cfgs[m["round"]] = cfg
        info = configs.setdefault(cfg, {"label": config_label(fp), "rounds": 0,
                                        "eligible": 0, "counted": 0})
        info["rounds"] += 1
        info["eligible"] += cls == "eligible"
        info["counted"] += cls == "eligible" and is_valid(m)

    eligible_cfgs = Counter(cfgs[m["round"]] for m in rounds if classes[m["round"]] == "eligible")
    if len(eligible_cfgs) > 1 and not split_by_config:
        lines = [f"  {cfg}: {n} eligible rounds: {configs[cfg]['label']}"
                 for cfg, n in eligible_cfgs.most_common()]
        raise MixedConfigError(
            f"{campaign_dir}: the eligible rounds have {len(eligible_cfgs)} different "
            "configurations; averaging them would mix topologies or protocols:\n"
            + "\n".join(lines)
            + "\nUse --split-by-config to aggregate each configuration apart.")

    # Pooling happens per configuration with --split-by-config, else across all.
    def groups(ms):
        if not split_by_config:
            return [(None, ms)]
        by = OrderedDict()
        for m in ms:
            by.setdefault(cfgs[m["round"]], []).append(m)
        return list(by.items())

    def tag(cfg, line):
        return line if cfg is None else line.replace("[WARN] ", f"[WARN] config {cfg}: ", 1)

    eligible_rounds = [m for m in rounds if classes[m["round"]] == "eligible"]
    overrides = []
    for cfg, ms in groups(eligible_rounds):
        problem = mixed_host_problem(ms)
        if not problem:
            continue
        where = "" if cfg is None else f" (configuration {cfg})"
        if not allow_mixed_hosts:
            raise MixedHostError(f"{campaign_dir}{where}: {problem}\nUse --allow-mixed-hosts to "
                                 "pool them anyway (the summary then carries a [WARN]).")
        overrides.append(tag(cfg, f"[WARN] --allow-mixed-hosts overrode a refusal: {problem}"))

    counted_rounds = [m for m in rounds if round_counts(m, include_nonconformant)]
    for cfg, ms in groups(counted_rounds):
        high, loose2 = high_idle_unjudged(ms), loosely_judged_high_idle(
            [m for m in ms if before_schema3(m)])
        if not high and not loose2:
            continue
        where = "" if cfg is None else f" (configuration {cfg})"
        parts = []
        if high:
            parts.append(f"{len(high)} counted rounds have no host check (idle ping read from "
                         f"the tests) and an idle ping median above "
                         f"{IDLE_PING_LIMIT_MS} ms: {', '.join(high)}")
        if loose2:
            parts.append(f"{len(loose2)} counted rounds before schema 3 were judged with an idle-ping "
                         f"limit above {IDLE_PING_LIMIT_MS} ms (or none) and have a median above "
                         f"it: {', '.join(loose2)}")
        problem = ("; ".join(parts) + f". {IDLE_PING_LIMIT_MS} ms is the #45 limit: a degraded "
                   "VM (#44) is likely.")
        if not allow_high_idle_ping:
            raise UnjudgedHostError(f"{campaign_dir}{where}: {problem}\nUse "
                                    "--allow-high-idle-ping to pool them anyway (the summary "
                                    "then carries a [WARN]).")
        overrides.append(tag(cfg, f"[WARN] --allow-high-idle-ping overrode a refusal: {problem}"))
    counted_per_cfg = Counter(cfgs[m["round"]] for m in counted_rounds)
    warnings = list(overrides)
    for cfg, ms in groups(counted_rounds):
        warnings += [tag(cfg, w) for w in mixing_warnings(ms)]
    extra = []
    for col, field in (("boot_ids", "boot_id"), ("host_profiles", "host_profile")):
        if len({str((m.get("host") or {}).get(field)) for m in counted_rounds}) > 1:
            extra.append((col, field))
    round_info = {m["round"]: (m.get("host") or {}) for m in counted_rounds}

    rrows, trows, prows = [], [], []
    for m in rounds:
        rnd = m["round"]
        counted = round_counts(m, include_nonconformant)
        cfg = cfgs[rnd]
        rrows.append(round_row(m, classes[rnd], cfg, configs[cfg]["label"] if cfg else None))
        rows = test_rows(m, counted, cfg)
        trows.extend(rows + slice_total_rows(rows, expected_ues(m)))
        prows.extend(phase_rows(m, counted, cfg))
    summary = summarize(trows, counted_per_cfg, round_info, tuple(extra))
    phase_summary = summarize_phases(prows)

    out_dir.mkdir(parents=True, exist_ok=True)
    write_csv(out_dir / "rounds.csv", rrows)
    write_csv(out_dir / "tests.csv", trows, TEST_FIELDS)
    write_csv(out_dir / "summary.csv", summary, SUMMARY_FIELDS + [c for c, _ in extra])
    write_csv(out_dir / "phases.csv", phase_summary,
              ["config_id", "phase", "metric", "n", "mean", "sd", "ci95", "cv_pct", "median",
               "p95", "min", "max"])
    text = render_text(campaign_dir.name, rounds, rrows, summary, phase_summary,
                       include_nonconformant, split_by_config, configs, warnings)
    (out_dir / "summary.txt").write_text(text)
    return text


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="Aggregate the rounds of a FAIR-5G campaign.")
    p.add_argument("campaign_dir", type=Path, help="runs/<campaign>")
    p.add_argument("--out-dir", type=Path, default=None,
                   help="where to write the CSVs and summary.txt (default: the campaign dir)")
    p.add_argument("--include-nonconformant", action="store_true",
                   help="also average valid rounds that ran off-protocol")
    p.add_argument("--split-by-config", action="store_true",
                   help="aggregate each configuration (topology, AMBR, meters, protocol) apart "
                        "instead of refusing a campaign that mixes them")
    p.add_argument("--allow-mixed-hosts", action="store_true",
                   help="pool rounds without host state (schema < 2) that come from different "
                        "guest kernels, with a [WARN], instead of refusing them")
    p.add_argument("--allow-high-idle-ping", action="store_true",
                   help=f"pool counted rounds whose idle ping median is above "
                        f"{IDLE_PING_LIMIT_MS} ms without the host check (schema 1) or judged "
                        "with a looser limit (schema 2), with a [WARN], instead of refusing them")
    p.add_argument("--quiet", action="store_true", help="do not print the summary")
    args = p.parse_args(argv)
    if not args.campaign_dir.is_dir():
        p.error(f"{args.campaign_dir} is not a directory")
    out = args.out_dir or args.campaign_dir
    try:
        text = aggregate(args.campaign_dir, out, args.include_nonconformant,
                         args.split_by_config, args.allow_mixed_hosts,
                         args.allow_high_idle_ping)
    except (MixedConfigError, MixedHostError, UnjudgedHostError) as e:
        print(f"[ERROR] {e}", file=sys.stderr)
        return 2
    except PermissionError as e:
        where = Path(e.filename) if e.filename else None
        if where is not None and where.resolve().is_relative_to(out.resolve()):
            print(f"[ERROR] cannot write into {out} ({e}); use --out-dir", file=sys.stderr)
        else:
            print(f"[ERROR] cannot read the campaign ({e})", file=sys.stderr)
        return 1
    if not args.quiet:
        print(text, end="")
        print(f"wrote rounds.csv, tests.csv, summary.csv, phases.csv, summary.txt in {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
