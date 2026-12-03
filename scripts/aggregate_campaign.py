#!/usr/bin/env python3
"""Aggregate the rounds of a campaign: runs/<campaign>/rNNN/manifest.json.

    python3 scripts/aggregate_campaign.py runs/baseline2
    python3 scripts/aggregate_campaign.py runs/baseline2 --out-dir /tmp/b2

Writes, into the campaign directory unless --out-dir is given:

    rounds.csv    one row per round: validity, reasons, commit, host state
    tests.csv     one row per test per round (ALL rounds, with a `valid` column)
    summary.csv   one row per (phase, direction, slice, ue, metric): statistics
                  across the rounds that count (see below)
    summary.txt   the same, readable, plus the round audit and invalid reasons

Rounds that count: valid AND protocol_conformant. Invalid rounds are never
averaged in (their numbers measure the failure, not the system), but they are
counted: the invalid rate and its reasons are part of the result. Use
--include-nonconformant to also average valid rounds run off-protocol.

Statistics per metric, across rounds (the unit of replication is the round):
n, mean, sd (sample, n-1), 95% CI half-width with Student's t (n-1 df), CV,
median, p95 (linear interpolation, numpy's default), min, max.

Only the standard library is used.
"""

import argparse
import csv
import json
import math
import sys
from collections import Counter, OrderedDict
from pathlib import Path

ROUND_GLOB = "r[0-9][0-9][0-9]*/manifest.json"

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


def load_rounds(campaign_dir: Path) -> list:
    rounds = []
    for mf in sorted(campaign_dir.glob(ROUND_GLOB)):
        try:
            m = json.loads(mf.read_text())
        except (OSError, ValueError) as e:
            # A round whose manifest cannot be read still happened: count it.
            m = {"round": mf.parent.name, "status": "unreadable",
                 "validity": {"valid": False, "reasons": [f"unreadable_manifest:{e}"]}}
        m.setdefault("round", mf.parent.name)
        rounds.append(m)
    return rounds


def reason_category(reason: str) -> str:
    """radio_link_failure:ue1 -> radio_link_failure; iperf_error:slice1/down/ue1 -> iperf_error."""
    return reason.split(":", 1)[0]


def round_counts(m: dict, include_nonconformant: bool) -> bool:
    valid = bool((m.get("validity") or {}).get("valid"))
    conformant = bool((m.get("config") or {}).get("protocol_conformant"))
    return valid and (conformant or include_nonconformant)


def round_row(m: dict) -> dict:
    host = m.get("host") or {}
    checks = m.get("checks") or {}
    hd = checks.get("host_degraded") or {}
    phases = m.get("phases") or []
    reasons = (m.get("validity") or {}).get("reasons") or []
    return OrderedDict([
        ("round", m.get("round")),
        ("status", m.get("status")),
        ("valid", (m.get("validity") or {}).get("valid")),
        ("protocol_conformant", (m.get("config") or {}).get("protocol_conformant")),
        ("reasons", ";".join(reasons)),
        ("started_at", m.get("started_at")),
        ("duration_min", round(sum(p.get("duration_s", 0) for p in phases) / 60, 2)),
        ("commit", ((m.get("git") or {}).get("commit") or "")[:12]),
        ("dirty", (m.get("git") or {}).get("dirty")),
        ("schema_version", m.get("schema_version")),
        ("boot_id", host.get("boot_id")),
        ("uptime_s", host.get("uptime_s")),
        ("kernel", host.get("kernel")),
        ("host_profile", host.get("host_profile")),
        ("spectre_v2", host.get("spectre_v2")),
        ("clocksource", host.get("clocksource")),
        ("idle_ping_worst_median_ms", hd.get("worst_median_ms")),
        ("ovs_meters", (m.get("config") or {}).get("ovs_meters")),
        ("ues_per_slice", ",".join(map(str, (m.get("config") or {}).get("ues_per_slice") or []))),
    ])


TEST_FIELDS = ["round", "valid", "counted", "phase", "kind", "direction", "slice", "ue",
               "received_mbps", "sent_mbps", "retransmits", "interval_sd_mbps", "stall", "ok",
               "rtt_median_ms", "rtt_p95_ms", "rtt_mean_ms", "loss_pct", "max_consecutive_lost"]

# (field in tests.csv, label in the summary), per kind
METRICS = {
    "iperf3": ["received_mbps", "retransmits", "interval_sd_mbps"],
    "ping": ["rtt_median_ms", "rtt_p95_ms", "loss_pct", "max_consecutive_lost"],
}


def _mbps(bps):
    return None if bps is None else bps / 1e6


def test_rows(m: dict, counted: bool) -> list:
    rows = []
    valid = (m.get("validity") or {}).get("valid")
    for t in m.get("tests") or []:
        row = dict.fromkeys(TEST_FIELDS)
        row.update(round=m.get("round"), valid=valid, counted=counted, phase=t.get("phase"),
                   kind=t.get("kind"), direction=t.get("direction") or "-",
                   slice=t.get("slice"), ue=t.get("ue"))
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


def slice_total_rows(rows: list) -> list:
    """Per-slice throughput when a slice has more than one UE: the sum per round."""
    groups = OrderedDict()
    for r in rows:
        if r["kind"] != "iperf3" or r["received_mbps"] is None:
            continue
        key = (r["round"], r["phase"], r["direction"], r["slice"])
        groups.setdefault(key, []).append(r)
    out = []
    for (rnd, phase, direction, slc), members in groups.items():
        if len(members) < 2:
            continue
        row = dict.fromkeys(TEST_FIELDS)
        row.update(round=rnd, valid=members[0]["valid"], counted=members[0]["counted"],
                   phase=phase, kind="iperf3", direction=direction, slice=slc, ue="*sum",
                   received_mbps=sum(x["received_mbps"] for x in members),
                   retransmits=sum(x["retransmits"] or 0 for x in members))
        out.append(row)
    return out


def phase_rows(m: dict, counted: bool) -> list:
    rows = []
    for p in m.get("phases") or []:
        rows.append({"round": m.get("round"), "counted": counted, "phase": p.get("name"),
                     "duration_s": p.get("duration_s"), **(p.get("cpu") or {}),
                     **(p.get("pressure") or {})})
    return rows


def summarize(rows: list) -> list:
    """Statistics across counted rounds, one entry per (phase, dir, slice, ue, metric)."""
    groups = OrderedDict()
    for r in rows:
        if not r["counted"]:
            continue
        for metric in METRICS.get(r["kind"], []):
            key = (r["phase"], r["direction"], r["slice"], r["ue"], r["kind"], metric)
            groups.setdefault(key, []).append(r[metric])
    out = []
    for (phase, direction, slc, ue, kind, metric), values in groups.items():
        s = describe(values)
        if s["n"] == 0:
            continue
        row = OrderedDict([("phase", phase), ("direction", direction), ("slice", slc),
                           ("ue", ue), ("kind", kind), ("metric", metric)])
        row.update(s)
        out.append(row)
    return out


def summarize_phases(rows: list) -> list:
    order, groups = [], {}
    for r in rows:
        if not r["counted"]:
            continue
        if r["phase"] not in groups:
            order.append(r["phase"])
            groups[r["phase"]] = {}
        for k, v in r.items():
            if k.endswith("_pct") or k == "duration_s":
                groups[r["phase"]].setdefault(k, []).append(v)
    out = []
    for phase in order:
        for metric, values in groups[phase].items():
            s = describe(values)
            row = OrderedDict([("phase", phase), ("metric", metric)])
            row.update(s)
            out.append(row)
    return out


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
                include_nonconformant: bool) -> str:
    L = []
    total = len(rounds)
    valid = sum(bool(r["valid"]) for r in rrows)
    counted = sum(round_counts(m, include_nonconformant) for m in rounds)
    invalid = total - valid
    L.append(f"== CAMPAIGN {name}: {total} rounds, {valid} valid, {invalid} invalid "
             f"({100.0 * invalid / total if total else 0:.1f}%), {counted} counted in the statistics")
    L.append("   counted = valid and protocol_conformant"
             + (" (or non-conformant: --include-nonconformant)" if include_nonconformant else ""))
    L.append("")
    L.append("== ROUND AUDIT")
    L.append(f"{'round':6} {'status':10} {'valid':6} {'conf':5} {'commit':8} {'boot':8} "
             f"{'idle ms':>7} {'min':>5}  reasons")
    for r in rrows:
        L.append(f"{r['round']:6} {str(r['status']):10} {str(r['valid']):6} "
                 f"{str(r['protocol_conformant']):5} {r['commit'][:8]:8} "
                 f"{(r['boot_id'] or '-')[:8]:8} {_fmt(r['idle_ping_worst_median_ms']):>7} "
                 f"{r['duration_min']:5.1f}  {r['reasons'] or '-'}")
    for label, key in (("commits", "commit"), ("boot ids", "boot_id"),
                       ("host profiles", "host_profile")):
        L.append(f"distinct {label}: {sorted({str(r[key]) for r in rrows})}")
    profiles = (rounds[0].get("config") or {}).get("slice_specs") or []
    L.append("slice profiles (index, AMBR down/up Mbps): "
             + ", ".join(f"({s.get('index')}, {s.get('ambr_down_mbps')}/{s.get('ambr_up_mbps')})"
                         for s in profiles))
    L.append("")
    L.append("== INVALID ROUNDS AND REASONS")
    if invalid == 0:
        L.append("none")
    else:
        cats = Counter()
        for r in rrows:
            if not r["valid"]:
                L.append(f"{r['round']}: {r['reasons'] or '(no reason recorded)'}")
                for c in {reason_category(x) for x in r["reasons"].split(";") if x}:
                    cats[c] += 1
        L.append("rounds per reason: " + ", ".join(f"{c} {n}" for c, n in cats.most_common()))
    L.append("")

    head = (f"{'phase':11} {'dir':4} {'sl':>2} {'ue':6} {'n':>3} {'mean':>9} {'± CI95':>7} "
            f"{'sd':>7} {'CV%':>5} {'median':>9} {'p95':>9} {'min':>9} {'max':>9}")

    def block(title, kind, metric, nd=2):
        rows = [s for s in summary if s["kind"] == kind and s["metric"] == metric]
        if not rows:
            return
        L.append(f"== {title}")
        L.append(head)
        for s in rows:
            L.append(f"{s['phase']:11} {s['direction']:4} {str(s['slice']):>2} {s['ue']:6} "
                     f"{s['n']:3d} {_fmt(s['mean'], nd):>9} {_fmt(s['ci95'], nd):>7} "
                     f"{_fmt(s['sd'], nd):>7} {_fmt(s['cv_pct'], 1):>5} "
                     f"{_fmt(s['median'], nd):>9} {_fmt(s['p95'], nd):>9} "
                     f"{_fmt(s['min'], nd):>9} {_fmt(s['max'], nd):>9}")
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
            by_phase.setdefault(s["phase"], {})[s["metric"]] = s.get("mean")
        for phase, d in by_phase.items():
            L.append(f"{phase:22} busy {_fmt(d.get('busy_pct'), 1):>5}%  "
                     f"cpu_some {_fmt(d.get('cpu_some_pct'), 1):>5}%  "
                     f"steal {_fmt(d.get('steal_pct'), 1):>4}%  "
                     f"io_some {_fmt(d.get('io_some_pct'), 1):>4}%  "
                     f"duration {_fmt(d.get('duration_s'), 1):>6} s")
    return "\n".join(L) + "\n"


def aggregate(campaign_dir: Path, out_dir: Path, include_nonconformant: bool = False) -> str:
    rounds = load_rounds(campaign_dir)
    if not rounds:
        raise SystemExit(f"no rNNN/manifest.json under {campaign_dir}")
    rrows, trows, prows = [], [], []
    for m in rounds:
        counted = round_counts(m, include_nonconformant)
        rrows.append(round_row(m))
        rows = test_rows(m, counted)
        trows.extend(rows + slice_total_rows(rows))
        prows.extend(phase_rows(m, counted))
    summary = summarize(trows)
    phase_summary = summarize_phases(prows)

    out_dir.mkdir(parents=True, exist_ok=True)
    write_csv(out_dir / "rounds.csv", rrows)
    write_csv(out_dir / "tests.csv", trows, TEST_FIELDS)
    write_csv(out_dir / "summary.csv", summary,
              ["phase", "direction", "slice", "ue", "kind", "metric", "n", "mean", "sd",
               "ci95", "cv_pct", "median", "p95", "min", "max"])
    write_csv(out_dir / "phases.csv", phase_summary,
              ["phase", "metric", "n", "mean", "sd", "ci95", "cv_pct", "median", "p95",
               "min", "max"])
    text = render_text(campaign_dir.name, rounds, rrows, summary, phase_summary,
                       include_nonconformant)
    (out_dir / "summary.txt").write_text(text)
    return text


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="Aggregate the rounds of a FAIR-5G campaign.")
    p.add_argument("campaign_dir", type=Path, help="runs/<campaign>")
    p.add_argument("--out-dir", type=Path, default=None,
                   help="where to write the CSVs and summary.txt (default: the campaign dir)")
    p.add_argument("--include-nonconformant", action="store_true",
                   help="also average valid rounds that ran off-protocol")
    p.add_argument("--quiet", action="store_true", help="do not print the summary")
    args = p.parse_args(argv)
    if not args.campaign_dir.is_dir():
        p.error(f"{args.campaign_dir} is not a directory")
    out = args.out_dir or args.campaign_dir
    try:
        text = aggregate(args.campaign_dir, out, args.include_nonconformant)
    except PermissionError as e:
        print(f"[ERROR] cannot write into {out} ({e}); use --out-dir", file=sys.stderr)
        return 1
    if not args.quiet:
        print(text, end="")
        print(f"wrote rounds.csv, tests.csv, summary.csv, phases.csv, summary.txt in {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
