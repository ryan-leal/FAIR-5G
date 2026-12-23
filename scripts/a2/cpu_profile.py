#!/usr/bin/env python3
"""CPU the storm adds to the VM, per container, for the CPU control.

    python3 scripts/a2/cpu_profile.py IDLE.jsonl STORM.jsonl [STORM2.jsonl ...]

Each file holds `docker stats --no-stream --format '{{json .}}'` samples (one
JSON object per line, several samples per file). For every container: the
mean CPUPerc over the storm samples minus its mean over the idle samples
(a container absent at idle counts 0 there, e.g. the generators). Prints one
line per container with a delta >= --min-pct, then the line

    pcts=<p1>,<p2>,...

for `attackers.py burn --pcts`: one burner per container, at its delta,
sorted from the largest. A burner runs between 10 % (CFS: 1 ms per 10 ms
period) and 100 % of one CPU: smaller deltas are pooled, larger ones split,
and the smallest are merged when there are more than 8; the total is kept.
"""

import argparse
import json
import statistics
import sys
from collections import defaultdict

MAX_BURNERS = 8   # = attackers.MAX_BURNERS
MIN_BURN_PCT = 10.0   # = attackers.MIN_BURN_PCT


def samples(path: str) -> dict:
    """container name -> [cpu %] over the samples of one file."""
    out = defaultdict(list)
    with open(path) as fh:
        for line in fh:
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                r = json.loads(line)
                out[r["Name"]].append(float(str(r["CPUPerc"]).rstrip("%")))
            except (ValueError, KeyError):
                continue
    return out


def deltas(idle: dict, storm: dict) -> dict:
    return {n: statistics.mean(v) - (statistics.mean(idle[n]) if idle.get(n) else 0.0)
            for n, v in storm.items() if v}


def burners(d: dict, min_pct: float = 1.0, max_burners: int = MAX_BURNERS,
            floor: float = MIN_BURN_PCT) -> list:
    """Burner shares (% of one CPU) whose sum is the sum of the deltas >= min_pct.

    Each burner is one busy loop on one CPU, between `floor` (CFS: 1 ms per
    10 ms period) and 100 %. Deltas above 100 are split; deltas below the
    floor are pooled into one burner (or, if the pool is below the floor
    too, added to the smallest burner); more than max_burners: the smallest
    are merged. Only a total below the floor is rounded up (to one burner
    at the floor).
    """
    big, small = [], 0.0
    for v in d.values():
        if v < min_pct:
            continue
        while v > 100.0:
            big.append(100.0)
            v -= 100.0
        if v >= floor:
            big.append(v)
        else:
            small += v
    if small >= floor:
        big.append(small)
    elif small > 0:
        if big:
            big.sort()
            big[0] += small
        else:
            big = [floor]
    big.sort(reverse=True)
    while len(big) > max_burners:
        a, b = big.pop(), big.pop()
        big.append(a + b)
        big.sort(reverse=True)
    out = []
    for v in big:                     # a merge may exceed 100: split again
        while v > 100.0:
            out.append(100.0)
            v -= 100.0
        out.append(v)
    out.sort(reverse=True)
    return [round(v, 1) for v in out]   # never truncated: `burn` refuses > 8 burners


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("idle")
    p.add_argument("storm", nargs="+")
    p.add_argument("--min-pct", type=float, default=1.0)
    a = p.parse_args(argv)
    idle = samples(a.idle)
    storm = defaultdict(list)
    for f in a.storm:
        for n, v in samples(f).items():
            storm[n] += v
    if not storm:
        print("no storm samples", file=sys.stderr)
        return 1
    d = deltas(idle, storm)
    for n, v in sorted(d.items(), key=lambda kv: -kv[1]):
        if v >= a.min_pct:
            print(f"{n:24s} {v:6.1f} %")
    b = burners(d, a.min_pct)
    print(f"total {sum(b):.1f} % of one CPU")
    print("pcts=" + ",".join(f"{v:g}" for v in b))
    return 0


if __name__ == "__main__":
    sys.exit(main())
