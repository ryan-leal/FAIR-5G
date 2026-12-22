#!/usr/bin/env python3
"""Summarize the A2 preliminary rounds written by prelim_round.sh.

    python3 scripts/a2/summarize_prelim.py runs/a2prelim [--out runs/a2prelim/summary]

Reads every rNNN/ with a `status` file. Per round and block (i0, storm): the
victim's cycles (status ok / other), median and p95 of t_reg_ms and t_pdu_ms,
the negative control (ue2_1 TCP DL Mbps and ping median through the tunnel),
and the AMF's registration counters (initial registration requests / s over
the block). Across the VALID rounds: per block, the mean of the per-round
medians, and Vargha-Delaney A12 = P(storm > i0) + 0.5 P(tie), both on the
per-round medians (the unit of replication, n = rounds) and on the pooled
cycles (more values, but cycles of one round are not independent: indicative
only). A12 = 0.5 means no effect; 1.0 means every storm value is larger.

Writes rounds.csv (one row per round and block) and summary.txt. Standard
library only.
"""

import argparse
import csv
import json
import math
import re
import statistics
import sys
from pathlib import Path

ROUND_RE = re.compile(r"^r\d{3,}$")
BLOCKS = ("i0", "storm")
REG_REQ = "fivegs_amffunction_rm_reginitreq"
REG_SUCC = "fivegs_amffunction_rm_reginitsucc"


def a12(x: list, y: list):
    """Vargha-Delaney A12: probability that a value of x is larger than one of y."""
    if not x or not y:
        return None
    gt = sum(1 for a in x for b in y if a > b)
    eq = sum(1 for a in x for b in y if a == b)
    return (gt + 0.5 * eq) / (len(x) * len(y))


def percentile(values: list, q: float):
    """Linear interpolation (numpy's default); +inf values (failed cycles) allowed."""
    v = sorted(values)
    if not v:
        return None
    k = (len(v) - 1) * q
    lo = int(k)
    hi = min(lo + 1, len(v) - 1)
    frac = k - lo
    if frac == 0 or v[hi] == v[lo]:
        return v[lo]
    if math.isinf(v[hi]):
        return math.inf
    return v[lo] + (v[hi] - v[lo]) * frac


def median(values: list):
    return statistics.median(values) if values else None


def read_cycles(path: Path) -> list:
    if not path.exists():
        return []
    with open(path) as fh:
        return list(csv.DictReader(fh))


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def counter_sum(d: dict, name: str):
    vals = [v for k, v in d.items() if k == name or k.startswith(name + "{")]
    return sum(vals) if vals else None


def amf_rate(rdir: Path, block: str):
    try:
        a = json.loads((rdir / f"amf_{block}_before.json").read_text())
        b = json.loads((rdir / f"amf_{block}_after.json").read_text())
        ta = float((rdir / f"amf_{block}_before.t").read_text())
        tb = float((rdir / f"amf_{block}_after.t").read_text())
    except (OSError, ValueError):
        return None, None
    out = []
    for name in (REG_REQ, REG_SUCC):
        x, y = counter_sum(a, name), counter_sum(b, name)
        out.append(None if x is None or y is None or tb <= ta else (y - x) / (tb - ta))
    return tuple(out)


def negctl(rdir: Path, block: str):
    try:
        d = json.loads((rdir / f"negctl_{block}.json").read_text())
        return d["end"]["sum_received"]["bits_per_second"] / 1e6
    except (OSError, ValueError, KeyError, TypeError):
        return None


def ping_median(path: Path):
    if not path.exists():
        return None, None
    text = path.read_text()
    rtts = [float(x) for x in re.findall(r"time=([\d.]+)", text)]
    m = re.search(r"(\d+) packets transmitted, (\d+) received", text)
    loss = None
    if m and int(m.group(1)):
        loss = 100.0 * (1 - int(m.group(2)) / int(m.group(1)))
    return median(rtts), loss


def meta(rdir: Path) -> dict:
    out = {}
    p = rdir / "meta.txt"
    if p.exists():
        for line in p.read_text().splitlines():
            for tok in line.split():
                if "=" in tok:
                    k, v = tok.split("=", 1)
                    out[k] = v
    return out


# A cycle slower than this from the first log line to the TUN interface spent
# time outside registration and session setup (seen: ~2.5 s of cell selection
# under the storm, 2026-12-22).
SLOW_CYCLE_MS = 1000.0


def cycle_times(cycles: list) -> dict:
    """Per-cycle times; a failed cycle counts as +inf (the worst outcome, not dropped)."""
    out = {"t_reg": [], "t_reg_pdu": [], "t_total": [], "t_pdu": []}
    for c in cycles:
        if c.get("status") != "ok":
            for k in ("t_reg", "t_reg_pdu", "t_total"):
                out[k].append(math.inf)
            continue
        reg, pdu, tot = _num(c.get("t_reg_ms")), _num(c.get("t_pdu_ms")), _num(c.get("t_total_ms"))
        out["t_reg"].append(math.inf if reg is None else reg)
        out["t_reg_pdu"].append(math.inf if reg is None or pdu is None else reg + pdu)
        out["t_total"].append(math.inf if tot is None else tot)
        if pdu is not None:
            out["t_pdu"].append(pdu)
    return out


def ran_ue(rdir: Path, block: str):
    try:
        return json.loads((rdir / f"amf_{block}_before.json").read_text()).get("ran_ue")
    except (OSError, ValueError, AttributeError):
        return None


def round_rows(rdir: Path) -> list:
    status = (rdir / "status").read_text().strip() if (rdir / "status").exists() else "running"
    md = meta(rdir)
    rows = []
    for block in BLOCKS:
        cycles = read_cycles(rdir / f"victim_{block}.csv")
        ok = [c for c in cycles if c.get("status") == "ok"]
        t = cycle_times(cycles)
        req, succ = amf_rate(rdir, block)
        pmed, ploss = ping_median(rdir / f"ping_{block}.txt")
        ips = {c.get("tun_ip") for c in ok if c.get("tun_ip")}
        rows.append({
            "round": rdir.name, "status": status, "order": md.get("order"), "block": block,
            "offered_reg_s": md.get("offered_reg_s") if block == "storm" else "0",
            "cycles": len(cycles), "cycles_ok": len(ok),
            "fail_rate": (len(cycles) - len(ok)) / len(cycles) if cycles else None,
            "cycles_failed": ";".join(f"{c.get('cycle')}:{c.get('status')}" for c in cycles
                                      if c.get("status") != "ok"),
            "t_reg_median_ms": median(t["t_reg"]), "t_reg_p95_ms": percentile(t["t_reg"], 0.95),
            "t_reg_max_ms": max(t["t_reg"]) if t["t_reg"] else None,
            "t_pdu_median_ms": median(t["t_pdu"]),
            "t_reg_pdu_median_ms": median(t["t_reg_pdu"]),
            "t_reg_pdu_p95_ms": percentile(t["t_reg_pdu"], 0.95),
            "t_total_median_ms": median(t["t_total"]),
            "t_total_p95_ms": percentile(t["t_total"], 0.95),
            "t_total_max_ms": max(t["t_total"]) if t["t_total"] else None,
            "slow_cycles": sum(1 for x in t["t_total"] if x > SLOW_CYCLE_MS),
            "amf_reginit_req_s": req, "amf_reginit_succ_s": succ,
            "amf_ran_ue_at_start": ran_ue(rdir, block),
            "negctl_dl_mbps": negctl(rdir, block),
            "negctl_ping_median_ms": pmed, "negctl_ping_loss_pct": ploss,
            "victim_distinct_ips": len(ips),
            "victim_rlf_cycles": sum(1 for c in cycles if str(c.get("rlf")) == "True"),
            # "" = nr-cli gave no exit code: a failure too (only "0" is a deregistration)
            "victim_dereg_failed": sum(1 for c in cycles if str(c.get("dereg_rc", "0")) != "0"),
            "victim_nas_timer_cycles": sum(1 for c in cycles
                                           if str(c.get("nas_timers_expired") or "[]") != "[]"),
            "idle_ping_median_ms": md.get("idle_ping_median_ms"),
            "boot_id": md.get("boot_id"), "a2_commit": md.get("a2_commit"),
            "a2_dirty": md.get("a2_dirty"),
            "_t": t,
        })
    return rows


def _f(v, nd=1):
    if v is None:
        return "-"
    if isinstance(v, float) and math.isinf(v):
        return "inf"
    return f"{v:.{nd}f}"


class MixedRoundsError(Exception):
    """Valid rounds that differ in intensity, protocol, code or boot."""


# via/generators/... are absent from the rounds of 2026-12-22 (all A2_VIA=gnb,
# one generator, default SACK): None there, so they never pool with new ones.
MIX_KEYS = ("offered_reg_s", "count", "batch_s", "cycles", "interval_s", "settle_s",
            "a2_commit", "repo_commit", "boot_id", "via", "generators", "gen_cpus", "amf_sack_ms",
            "amf_sack_timeout_ms")


def summarize(camp: Path, allow_mixed: bool = False) -> tuple:
    rdirs = sorted((d for d in camp.iterdir() if d.is_dir() and ROUND_RE.match(d.name)),
                   key=lambda d: int(d.name[1:]))
    rows = [r for d in rdirs for r in round_rows(d)]
    valid = [r for r in rows if r["status"] == "valid"]
    valid_dirs = [d for d in rdirs if any(r["round"] == d.name for r in valid)]
    mixes = {k: sorted({str(meta(d).get(k)) for d in valid_dirs}) for k in MIX_KEYS}
    mixes = {k: v for k, v in mixes.items() if len(v) > 1}
    if mixes and not allow_mixed:
        raise MixedRoundsError(f"{camp}: the valid rounds differ in " + "; ".join(
            f"{k} {v}" for k, v in mixes.items()) + " (use --allow-mixed to pool them anyway)")
    L = [f"== A2 preliminary: {camp.name}: {len(rdirs)} rounds, "
         f"{len({r['round'] for r in valid})} valid"]
    if valid_dirs:
        m0 = meta(valid_dirs[0])
        L.append(f"   via={m0.get('via', 'gnb (not recorded)')} generators={m0.get('generators', '1')} "
                 f"amf_sack_timeout_ms={m0.get('amf_sack_timeout_ms', 'not recorded')}")
    for k, v in mixes.items():
        L.append(f"[WARN] valid rounds mix {k}: {v}")
    dirty = sorted({r["round"] for r in valid if str(r.get("a2_dirty") or "0") != "0"})
    if dirty:
        L.append(f"[WARN] rounds ran on modified scripts/a2 (a2_dirty > 0): {dirty}")
    for d in rdirs:
        st = (d / "status").read_text().strip() if (d / "status").exists() else "running"
        L.append(f"   {d.name}: {st}  (order {meta(d).get('order')}, boot {str(meta(d).get('boot_id'))[:8]}, "
                 f"idle ping {meta(d).get('idle_ping_median_ms')} ms)")
    L.append("")
    L.append("Times per cycle; a failed cycle counts as inf. reg = registration, "
             "reg+pdu = registration + PDU session, total = first log line -> TUN up.")
    L.append(f"{'round':6} {'block':6} {'offer':>6} {'AMF/s':>5} {'ranUE0':>6} {'ok':>5} "
             f"{'reg med':>7} {'reg p95':>7} {'r+p med':>7} {'tot med':>7} {'tot max':>7} {'slow':>4} "
             f"{'negctl':>6} {'ping':>5} {'rlf':>3} {'tmr':>3} {'dreg':>4}  failed")
    for r in rows:
        L.append(f"{r['round']:6} {r['block']:6} {r['offered_reg_s'] or '-':>6} "
                 f"{_f(r['amf_reginit_req_s']):>5} {_f(r['amf_ran_ue_at_start'], 0):>6} "
                 f"{r['cycles_ok']:>2}/{r['cycles']:<2} "
                 f"{_f(r['t_reg_median_ms']):>7} {_f(r['t_reg_p95_ms']):>7} "
                 f"{_f(r['t_reg_pdu_median_ms']):>7} {_f(r['t_total_median_ms'], 0):>7} "
                 f"{_f(r['t_total_max_ms'], 0):>7} {r['slow_cycles']:>4} "
                 f"{_f(r['negctl_dl_mbps'], 2):>6} {_f(r['negctl_ping_median_ms'], 2):>5} "
                 f"{r['victim_rlf_cycles']:>3} {r['victim_nas_timer_cycles']:>3} "
                 f"{r['victim_dereg_failed']:>4}  {r['cycles_failed'] or '-'}")
    L.append("")
    L.append("== ACROSS VALID ROUNDS (unit = round; n is small: indicative only)")
    per = {b: [r for r in valid if r["block"] == b] for b in BLOCKS}
    for metric, label in (("t_reg_median_ms", "t_reg median"), ("t_reg_p95_ms", "t_reg p95"),
                          ("t_reg_pdu_median_ms", "reg+pdu median"),
                          ("t_total_median_ms", "t_total median"), ("t_total_p95_ms", "t_total p95"),
                          ("t_pdu_median_ms", "t_pdu median"), ("fail_rate", "fail rate"),
                          ("negctl_dl_mbps", "negctl DL Mbps"),
                          ("negctl_ping_median_ms", "negctl ping ms"),
                          ("amf_reginit_req_s", "AMF reg req/s")):
        xs = {b: [r[metric] for r in per[b] if r[metric] is not None] for b in BLOCKS}
        means = {b: (statistics.mean(v) if v else None) for b, v in xs.items()}
        nd = 2 if "Mbps" in label or "ping" in label or "rate" in label else 1
        L.append(f"{label:16} i0 {_f(means['i0'], nd):>8} (n={len(xs['i0'])})  "
                 f"storm {_f(means['storm'], nd):>8} (n={len(xs['storm'])})  "
                 f"A12(storm>i0) {_f(a12(xs['storm'], xs['i0']), 2)}  "
                 f"per-round i0 {[_f(v, 2) for v in xs['i0']]} storm {[_f(v, 2) for v in xs['storm']]}")
    L.append("")
    L.append("== POOLED CYCLES (not independent within a round; failed = inf)")
    for name in ("t_reg", "t_reg_pdu", "t_total", "t_pdu"):
        pool = {b: [x for r in per[b] for x in r["_t"][name]] for b in BLOCKS}
        L.append(f"{name:9}: i0 n={len(pool['i0'])} median {_f(median(pool['i0']))} "
                 f"p95 {_f(percentile(pool['i0'], 0.95))} | storm n={len(pool['storm'])} "
                 f"median {_f(median(pool['storm']))} p95 {_f(percentile(pool['storm'], 0.95))} | "
                 f"A12(storm>i0) {_f(a12(pool['storm'], pool['i0']), 2)}")
    slow = {b: sum(r["slow_cycles"] for r in per[b]) for b in BLOCKS}
    L.append(f"cycles slower than {SLOW_CYCLE_MS:.0f} ms end to end: i0 {slow['i0']}, "
             f"storm {slow['storm']}")
    return rows, "\n".join(L) + "\n"


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("campaign_dir", type=Path)
    p.add_argument("--out", type=Path, default=None, help="directory for rounds.csv and summary.txt")
    p.add_argument("--allow-mixed", action="store_true",
                   help="pool valid rounds that differ in intensity, protocol, commit or boot")
    args = p.parse_args(argv)
    if not args.campaign_dir.is_dir():
        p.error(f"{args.campaign_dir} is not a directory")
    try:
        rows, text = summarize(args.campaign_dir, args.allow_mixed)
    except MixedRoundsError as e:
        print(f"[ERROR] {e}", file=sys.stderr)
        return 2
    out = args.out or args.campaign_dir
    out.mkdir(parents=True, exist_ok=True)
    fields = [k for k in rows[0] if not k.startswith("_")] if rows else []
    with open(out / "rounds.csv", "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=fields, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
    (out / "summary.txt").write_text(text)
    print(text, end="")
    return 0


if __name__ == "__main__":
    sys.exit(main())
