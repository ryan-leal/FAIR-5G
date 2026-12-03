#!/usr/bin/env bash
# One manual A2 prototype pass (I0 then a low intensity). Run AFTER check45.
# Output: runs/a2proto_2026-12-03/ (log + CSVs). Always tears down and unseeds.
set -u
MAIN=~/dev/fair5g-dev
A2=~/dev/fair5g-a2
OUT=$MAIN/runs/a2proto_2026-12-03${RUN_SUFFIX:-}
mkdir -p "$OUT"
exec > >(tee -a "$OUT/run.log") 2>&1 </dev/null
say() { echo "$(date -Iseconds) $*"; }
cleanup() {
  say "cleanup"
  python3 $A2/scripts/a2/attackers.py stop
  python3 $A2/scripts/a2/attackers.py unseed
  pkill -f "iperf3 -c 10.46.0.1" 2>/dev/null
  (cd $MAIN && sudo ./fair5g down >"$OUT/down.log" 2>&1)
  sudo chown -R "$(id -u):$(id -g)" "$OUT"
  say "done"
}
trap cleanup EXIT

cd $MAIN
sudo ./fair5g down >/dev/null 2>&1
say "up --ues-per-slice 1,2"
sudo ./fair5g up --detach --ues-per-slice 1,2 >"$OUT/up.log" 2>&1 || { say "up failed"; exit 1; }
for c in ue1 ue2_1 ue2_2; do
  until docker exec mn.$c ip -4 -o addr show uesimtun0 2>/dev/null | grep -q inet; do sleep 2; done
done
say "all UEs have tunnels; settle 30 s"; sleep 30
docker exec mn.ue2_2 ip -4 -o addr show uesimtun0 | tee "$OUT/ue2_2_tun_before.txt"

say "== I0: victim cycles without attack"
python3 $A2/scripts/a2/attackers.py amf-counters > "$OUT/amf_i0_before.json"
python3 $A2/scripts/a2/victim_cycles.py --ue ue2_2 --cycles 8 --interval 8 --out "$OUT/victim_i0.csv"
python3 $A2/scripts/a2/attackers.py amf-counters > "$OUT/amf_i0_after.json"

say "== I-low: 50 attackers, batches of 10 s (~5 reg/s)"
python3 $A2/scripts/a2/attackers.py seed --count 50
python3 $A2/scripts/a2/attackers.py amf-counters > "$OUT/amf_low_before.json"
python3 $A2/scripts/a2/attackers.py start --count 50 --batch-seconds 10
sleep 20
# negative control: established slice 2 session (ue2_1), downlink, during the cycles
T21=$(docker exec mn.ue2_1 ip -4 -o addr show uesimtun0 | awk '{print $4}' | cut -d/ -f1)
docker exec upf2 sh -c 'iperf3 -s -D -p 5301' ; sleep 1
timeout 120 docker exec mn.ue2_1 iperf3 -c 10.46.0.1 -B "$T21" -p 5301 -t 70 -O 2 -R -J > "$OUT/negctl_low.json" 2>&1 &
IPERF=$!
docker stats --no-stream --format '{{json .}}' > "$OUT/docker_stats_low.jsonl"
python3 $A2/scripts/a2/victim_cycles.py --ue ue2_2 --cycles 8 --interval 8 --out "$OUT/victim_low.csv"
wait $IPERF   # a bare `wait` also waits for the >(tee) process substitution: deadlock
python3 $A2/scripts/a2/attackers.py amf-counters > "$OUT/amf_low_after.json"
docker exec a2-atk sh -c 'cat /tmp/atk_batches.log; tail -40 /tmp/atk_batch.log' > "$OUT/atk_tail.txt" 2>&1
docker exec mn.ue2_2 cat /tmp/a2_nrcli.log > "$OUT/nrcli.log" 2>&1
docker logs --tail 300 amf > "$OUT/amf_log_tail.txt" 2>&1
python3 - "$OUT/negctl_low.json" <<'EOF'
import json, sys
try:
    d = json.load(open(sys.argv[1]))
    print("negative control (ue2_1 DL during attack): %.2f Mbps" % (d["end"]["sum_received"]["bits_per_second"] / 1e6))
except Exception as e:
    print("negative control: no result", e)
EOF
docker exec mn.ue2_2 ip -4 -o addr show uesimtun0 | tee "$OUT/ue2_2_tun_after.txt"
