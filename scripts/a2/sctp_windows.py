#!/usr/bin/env python3
"""List the NGAP SCTP packets inside the victim's slow windows (A2 diagnostic).

    python3 scripts/a2/sctp_windows.py runs/a2sctp_2212 [--min-gap-ms 50]

A stall is a silence of at least --min-gap-ms (default 50) ended by a SACK
and answered within 1 ms by held DATA. With a reduced AMF sack_timeout
(up --a2-amf-sack-ms N) use a threshold below N, or short stalls count as 0.

Captures: ngap_<gnb>.pcap, one per gNB (diag_sctp.sh since the second gNB),
or ngap.pcap (the victim's gNB, 2026-12-22). For EACH capture it prints the
stalls ended by a late SACK per block (i0, storm): that is the count per gNB.
The per-cycle windows below use only the victim's gNB (gnb).

Reads `tcpdump -r <pcap> -tt -n -v` (run here) and the victim cycle logs
(victim_{i0,storm}/ue2_2.a2cycleNN.log). For each cycle prints the SCTP
packets between two UE log events (default window: PDU session request ->
Configuration Update Command received, and Initial Registration ->
Authentication Request received), with their DATA/SACK chunks, so a gap that
ends right after a SACK shows up. UE log times are UTC; tcpdump -tt is epoch.
"""

import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

# tcpdump -tt -v: "<epoch> <if> In|Out IP (tos ...)" then "    <src>.<port> > <dst>.<port>: sctp (1) [DATA] ..."
HDR_RE = re.compile(r"^(\d+\.\d+) ")
ADDR_RE = re.compile(r"^\s+([\d.]+)\.\d+ > ([\d.]+)\.\d+: sctp")
WINDOWS = [("reg", "Sending Initial Registration", "Authentication Request received"),
           ("pdu", "Sending PDU Session Establishment Request", "Configuration Update Command received")]
LOG_RE = re.compile(r"^\[(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\.\d{3})\] \[[^\]]+\] \[\w+\] (.*)$")


def packets(pcap: Path) -> list:
    out = subprocess.run(["tcpdump", "-r", str(pcap), "-tt", "-n", "-v"],
                         capture_output=True, text=True).stdout
    pkts, cur, t = [], None, None
    for line in out.splitlines():
        h = HDR_RE.match(line)
        if h:
            t, cur = float(h.group(1)), None
            continue
        m = ADDR_RE.match(line)
        if m and t is not None:
            cur = {"t": t, "src": m.group(1), "dst": m.group(2), "chunks": []}
            pkts.append(cur)
        if cur is not None:
            for c in re.findall(r"\[(DATA|SACK|HB REQ|HB ACK|INIT|ABORT)\]", line):
                cur["chunks"].append(c)
    return pkts


def _mmm(v: list) -> str:
    if not v:
        return "-"
    v = sorted(v)
    return f"{v[0]:.0f}/{v[len(v) // 2]:.0f}/{v[-1]:.0f}"


def events(log: Path) -> dict:
    ev = {}
    for line in log.read_text(errors="replace").splitlines():
        m = LOG_RE.match(line.strip())
        if not m:
            continue
        t = datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S.%f").replace(tzinfo=timezone.utc).timestamp()
        for _, a, b in WINDOWS:
            for key in (a, b):
                if m.group(2).startswith(key) and key not in ev:
                    ev[key] = t
    return ev


def held_releases(pkts: list, min_gap: float = 0.05) -> list:
    """Stalls of the association: a SACK-only packet after >= min_gap of silence,
    answered within 1 ms by DATA from the other side (data held until that SACK).
    Returns (time, gap s, sacker, sender)."""
    out = []
    for i in range(1, len(pkts) - 1):
        p, q = pkts[i], pkts[i + 1]
        gap = p["t"] - pkts[i - 1]["t"]
        if (p["chunks"] == ["SACK"] and gap >= min_gap and q["src"] == p["dst"]
                and "DATA" in q["chunks"] and q["t"] - p["t"] < 0.001):
            out.append((p["t"], gap, p["src"], q["src"]))
    return out


def captures(d: Path) -> list:
    """[(gnb name, pcap)]: ngap_<gnb>.pcap, else the single ngap.pcap (= gnb)."""
    per_gnb = sorted(d.glob("ngap_*.pcap"))
    if per_gnb:
        return [(p.stem[len("ngap_"):], p) for p in per_gnb]
    return [("gnb", d / "ngap.pcap")] if (d / "ngap.pcap").exists() else []


def served_rate(d: Path):
    """reg/s the AMF received over the storm block (diag_sctp.sh's counters), or None."""
    import json
    try:
        f = lambda k: sum(v for n, v in json.loads((d / f"amf_storm_{k}.json").read_text()).items()
                          if n.split("{")[0] == "fivegs_amffunction_rm_reginitreq")
        t = lambda k: float((d / f"amf_storm_{k}.t").read_text())
        return (f("end") - f("start")) / (t("end") - t("start"))
    except (OSError, ValueError, ZeroDivisionError):
        return None


def block_stats(rel: list, t0: float, t1: float) -> dict:
    x = [r for r in rel if t0 <= r[0] <= t1]
    stalled = sum(g for _, g, _, _ in x)
    return {"seconds": t1 - t0, "stalls": len(x), "stalled_s": stalled,
            "stalled_pct": 100 * stalled / (t1 - t0) if t1 > t0 else 0.0,
            "per_s": len(x) / (t1 - t0) if t1 > t0 else 0.0,
            "gaps_ms": [1000 * g for _, g, _, _ in x],
            "who": sorted({f"{s} SACKs late, {q} was holding DATA" for _, _, s, q in x})}


def main(argv) -> int:
    import argparse
    ap = argparse.ArgumentParser(description="SCTP stalls of the N2 association(s), per gNB")
    ap.add_argument("dir", type=Path)
    ap.add_argument("--min-gap-ms", type=float, default=50.0)
    args = ap.parse_args(argv[1:])
    d, min_gap = args.dir, args.min_gap_ms / 1000.0
    caps = captures(d)
    if not caps:
        print(f"no ngap*.pcap under {d}")
        return 2
    pkts = []
    rate = served_rate(d)
    print(f"stall = silence >= {args.min_gap_ms:g} ms ended by a late SACK; AMF served "
          + (f"{rate:.2f} reg/s in the storm block" if rate is not None else "rate not recorded"))
    print(f"{'gnb':5} {'block':6} {'s':>5} {'packets':>7} {'stalls':>6} {'per_s':>6} "
          f"{'stalled%':>8}  gaps ms min/median/max")
    for gnb, pcap in caps:
        ps = packets(pcap)
        rel = held_releases(ps, min_gap)
        if gnb == "gnb":
            pkts = ps
        for block in ("i0", "storm"):
            try:
                t0 = float((d / f"{block}_start.t").read_text())
                t1 = float((d / f"{block}_end.t").read_text())
            except (OSError, ValueError):
                continue
            st = block_stats(rel, t0, t1)
            n_in = sum(1 for p in ps if t0 <= p["t"] <= t1)
            print(f"{gnb:5} {block:6} {st['seconds']:5.1f} {n_in:7d} {st['stalls']:6d} "
                  f"{st['per_s']:6.2f} {st['stalled_pct']:7.0f}%  {_mmm(st['gaps_ms'])}"
                  + (f"  ({'; '.join(st['who'])})" if st["who"] else ""))
    for block in ("i0", "storm"):
        for log in sorted((d / f"victim_{block}").glob("*.log")):
            ev = events(log)
            for name, a, b in WINDOWS:
                if a not in ev or b not in ev:
                    continue
                t0, t1 = ev[a], ev[b]
                inside = [p for p in pkts if t0 - 0.002 <= p["t"] <= t1 + 0.002]
                print(f"\n== {block} {log.name} {name}: {1000 * (t1 - t0):.0f} ms, "
                      f"{len(inside)} SCTP packets")
                if len(inside) > 30:
                    gaps = sorted(((inside[i]["t"] - inside[i - 1]["t"], i) for i in range(1, len(inside))),
                                  reverse=True)[:3]
                    print("   largest gaps between consecutive packets (ms): "
                          + ", ".join(f"{1000 * g:.0f}" for g, _ in gaps))
                    continue
                prev = t0
                for p in inside:
                    print(f"   +{1000 * (p['t'] - t0):7.1f} ms (gap {1000 * (p['t'] - prev):6.1f}) "
                          f"{p['src']:>12} > {p['dst']:<12} {' '.join(p['chunks'])}")
                    prev = p["t"]
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
