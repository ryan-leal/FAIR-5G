#!/usr/bin/env python3
"""Re-judge recorded rounds with the new idle-ping thresholds (#45, 2026-12-09).

No network and no environment: reads runs/<campaign>/rNNN/manifest.json and
applies scripts/campaign.py's own evaluate_idle_ping() with PROTOCOL's
max_idle_ping_ms and max_idle_ping_loss_pct. The recorded validity is not
changed; this only shows what the current rule would have said.

A UE counts as radio-lost for the re-judgement only when the round's radio
check detected the failure right after the idle phase, as in the runner.

Usage, from the repository root:

    python3 measurements/2026-12-09_idle_threshold/rejudge.py \
        [--runs-dir runs] [campaign ...]

--max-idle-ping-ms / --max-idle-ping-loss-pct override the PROTOCOL values
(e.g. 5.0 to show what the old rule said); EXPECTED is then not checked.

Exit status 0 when every campaign matches EXPECTED, 1 otherwise.
"""

import argparse
import importlib.util
import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]

# What the calibration says the new rule must give: rounds with host_degraded,
# and also rounds with ANY idle reason (no other idle reason expected).
EXPECTED = {"baseline1": 8, "baseline2": 0, "check45": 0, "check45b": 0}


def load_campaign():
    spec = importlib.util.spec_from_file_location("campaign", REPO_ROOT / "scripts" / "campaign.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def fmt(v, digits=3):
    return "-" if v is None else f"{v:.{digits}f}".rstrip("0").rstrip(".") if digits else str(v)


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--runs-dir", default=str(REPO_ROOT / "runs"))
    p.add_argument("--max-idle-ping-ms", type=float, default=None)
    p.add_argument("--max-idle-ping-loss-pct", type=float, default=None)
    p.add_argument("campaigns", nargs="*", default=list(EXPECTED))
    args = p.parse_args()

    campaign = load_campaign()
    override = args.max_idle_ping_ms is not None or args.max_idle_ping_loss_pct is not None
    max_ms = (campaign.PROTOCOL["max_idle_ping_ms"] if args.max_idle_ping_ms is None
              else args.max_idle_ping_ms)
    max_loss = (campaign.PROTOCOL["max_idle_ping_loss_pct"] if args.max_idle_ping_loss_pct is None
                else args.max_idle_ping_loss_pct)
    print(f"rule: max_idle_ping_ms={max_ms}  max_idle_ping_loss_pct={max_loss}  "
          f"({'OVERRIDE, ' if override else ''}scripts/campaign.py, "
          f"schema {campaign.SCHEMA_VERSION})\n")

    ok_all = True
    for name in args.campaigns:
        manifests = sorted(Path(args.runs_dir, name).glob("r[0-9][0-9][0-9]/manifest.json"))
        print(f"## {name} ({len(manifests)} rounds)\n")
        print("| round | schema | recorded valid | recorded reasons | worst idle median (ms) "
              "| worst idle loss (%) | new reasons |")
        print("|---|---|---|---|---|---|---|")
        degraded = flagged = 0
        for path in manifests:
            m = json.loads(path.read_text())
            expected = [u["name"] for s in m["config"]["slice_specs"] for u in s["ues"]]
            events = (m.get("checks", {}).get("radio") or {}).get("events") or {}
            lost = [ue for ue, ev in events.items()
                    if isinstance(ev, dict) and ev.get("detected_after") == "idle"]
            r = campaign.evaluate_idle_ping(m["tests"], max_ms, expected, lost, max_loss)
            degraded += r["degraded"]
            flagged += bool(r["reasons"])
            v = m.get("validity") or {}
            print(f"| {path.parent.name} | {m.get('schema_version')} | {v.get('valid')} "
                  f"| {';'.join(v.get('reasons') or []) or '-'} "
                  f"| {fmt(r['worst_median_ms'])} | {fmt(r['worst_loss_pct'])} "
                  f"| {';'.join(r['reasons']) or '-'} |")
        want = None if override else EXPECTED.get(name)
        match = want is None or (degraded == want and flagged == want)
        ok_all &= match
        print(f"\nhost_degraded: {degraded}/{len(manifests)}; any idle reason: "
              f"{flagged}/{len(manifests)}; expected host_degraded = any idle reason: "
              f"{'-' if want is None else want} -> "
              f"{'not checked' if want is None else 'OK' if match else 'MISMATCH'}\n")
    return 0 if ok_all else 1


if __name__ == "__main__":
    sys.exit(main())
