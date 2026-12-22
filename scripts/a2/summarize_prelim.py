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
    """Linear interpolation (numpy's default)."""
    v = sorted(values)
    if not v:
        return None
    k = (len(v) - 1) * q
    lo = int(k)
    hi = min(lo + 1, len(v) - 1)
    return v[lo] + (v[hi] - v[lo]) * (k - lo)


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


def round_rows(rdir: Path) -> list:
    status = (rdir / "status").read_text().strip() if (rdir / "status").exists() else "running"
    md = meta(rdir)
    rows = []
    for block in BLOCKS:
        cycles = read_cycles(rdir / f"victim_{block}.csv")
        ok = [c for c in cycles if c.get("status") == "ok"]
        reg = [x for x in (_num(c.get("t_reg_ms")) for c in ok) if x is not None]
        pdu = [x for x in (_num(c.get("t_pdu_ms")) for c in ok) if x is not None]
        req, succ = amf_rate(rdir, block)
        pmed, ploss = ping_median(rdir / f"ping_{block}.txt")
        ips = {c.get("tun_ip") for c in ok if c.get("tun_ip")}
        rows.append({
            "round": rdir.name, "status": status, "order": md.get("order"), "block": block,
            "offered_reg_s": md.get("offered_reg_s") if block == "storm" else "0",
            "cycles": len(cycles), "cycles_ok": len(ok),
            "cycles_failed": ";".join(f"{c.get('cycle')}:{c.get('status')}" for c in cycles
                                      if c.get("status") != "ok"),
            "t_reg_median_ms": median(reg), "t_reg_p95_ms": percentile(reg, 0.95),
            "t_reg_max_ms": max(reg) if reg else None,
            "t_pdu_median_ms": median(pdu), "t_pdu_p95_ms": percentile(pdu, 0.95),
            "amf_reginit_req_s": req, "amf_reginit_succ_s": succ,
            "negctl_dl_mbps": negctl(rdir, block),
            "negctl_ping_median_ms": pmed, "negctl_ping_loss_pct": ploss,
            "victim_distinct_ips": len(ips),
            "victim_rlf_cycles": sum(1 for c in cycles if str(c.get("rlf")) == "True"),
            "victim_dereg_failed": sum(1 for c in cycles if str(c.get("dereg_rc", "0")) not in ("0", "")),
            "victim_nas_timer_cycles": sum(1 for c in cycles
                                           if str(c.get("nas_timers_expired") or "[]") != "[]"),
            "idle_ping_median_ms": md.get("idle_ping_median_ms"),
            "boot_id": md.get("boot_id"),
            "_reg": reg, "_pdu": pdu,
        })
    return rows


def _f(v, nd=1):
    return "-" if v is None else f"{v:.{nd}f}"


def summarize(camp: Path) -> tuple:
    rdirs = sorted((d for d in camp.iterdir() if d.is_dir() and ROUND_RE.match(d.name)),
                   key=lambda d: int(d.name[1:]))
    rows = [r for d in rdirs for r in round_rows(d)]
    valid = [r for r in rows if r["status"] == "valid"]
    L = [f"== A2 preliminary: {camp.name}: {len(rdirs)} rounds, "
         f"{len({r['round'] for r in valid})} valid"]
    for d in rdirs:
        st = (d / "status").read_text().strip() if (d / "status").exists() else "running"
        L.append(f"   {d.name}: {st}  (order {meta(d).get('order')}, boot {str(meta(d).get('boot_id'))[:8]}, "
                 f"idle ping {meta(d).get('idle_ping_median_ms')} ms)")
    L.append("")
    L.append(f"{'round':6} {'block':6} {'offer':>6} {'AMF req/s':>9} {'ok':>5} "
             f"{'reg med':>7} {'reg p95':>7} {'reg max':>7} {'pdu med':>7} "
             f"{'negctl':>7} {'ping':>5} {'ips':>3} {'rlf':>3} {'tmr':>3}  failed")
    for r in rows:
        L.append(f"{r['round']:6} {r['block']:6} {r['offered_reg_s'] or '-':>6} "
                 f"{_f(r['amf_reginit_req_s']):>9} {r['cycles_ok']:>2}/{r['cycles']:<2} "
                 f"{_f(r['t_reg_median_ms']):>7} {_f(r['t_reg_p95_ms']):>7} {_f(r['t_reg_max_ms']):>7} "
                 f"{_f(r['t_pdu_median_ms']):>7} {_f(r['negctl_dl_mbps'], 2):>7} "
                 f"{_f(r['negctl_ping_median_ms'], 2):>5} {r['victim_distinct_ips']:>3} "
                 f"{r['victim_rlf_cycles']:>3} {r['victim_nas_timer_cycles']:>3}  "
                 f"{r['cycles_failed'] or '-'}")
    L.append("")
    L.append("== ACROSS VALID ROUNDS (unit = round; n is small: indicative only)")
    per = {b: [r for r in valid if r["block"] == b] for b in BLOCKS}
    for metric, label in (("t_reg_median_ms", "t_reg median"), ("t_reg_p95_ms", "t_reg p95"),
                          ("t_pdu_median_ms", "t_pdu median"), ("negctl_dl_mbps", "negctl DL Mbps"),
                          ("negctl_ping_median_ms", "negctl ping ms"),
                          ("amf_reginit_req_s", "AMF reg req/s")):
        xs = {b: [r[metric] for r in per[b] if r[metric] is not None] for b in BLOCKS}
        means = {b: (statistics.mean(v) if v else None) for b, v in xs.items()}
        nd = 2 if "Mbps" in label or "ping" in label else 1
        L.append(f"{label:16} i0 {_f(means['i0'], nd):>8} (n={len(xs['i0'])})  "
                 f"storm {_f(means['storm'], nd):>8} (n={len(xs['storm'])})  "
                 f"A12(storm>i0) {_f(a12(xs['storm'], xs['i0']), 2)}  "
                 f"per-round values i0 {[round(v, 2) for v in xs['i0']]} storm {[round(v, 2) for v in xs['storm']]}")
    pooled = {b: [x for r in per[b] for x in r["_reg"]] for b in BLOCKS}
    pooled_pdu = {b: [x for r in per[b] for x in r["_pdu"]] for b in BLOCKS}
    L.append("")
    L.append("== POOLED CYCLES (not independent within a round)")
    for name, pool in (("t_reg", pooled), ("t_pdu", pooled_pdu)):
        L.append(f"{name}: i0 n={len(pool['i0'])} median {_f(median(pool['i0']))} "
                 f"p95 {_f(percentile(pool['i0'], 0.95))} | storm n={len(pool['storm'])} "
                 f"median {_f(median(pool['storm']))} p95 {_f(percentile(pool['storm'], 0.95))} | "
                 f"A12(storm>i0) {_f(a12(pool['storm'], pool['i0']), 2)}")
    return rows, "\n".join(L) + "\n"


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("campaign_dir", type=Path)
    p.add_argument("--out", type=Path, default=None, help="directory for rounds.csv and summary.txt")
    args = p.parse_args(argv)
    if not args.campaign_dir.is_dir():
        p.error(f"{args.campaign_dir} is not a directory")
    rows, text = summarize(args.campaign_dir)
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
