# Sourced by the A2 scripts (prelim_round.sh, calibrate.sh, diag_sctp.sh).
#
# Environment:
#   A2_VIA          gnb2 (default): generators behind A2's second gNB (`up --a2-gnb2`)
#                   gnb: generators on the victim's gNB (the shared-gNB prototype)
#   A2_GENERATORS   generator containers (default 1); the attacker count is split
#   A2_GEN_CPUS     docker --cpus of each generator (default 1.0)
#   A2_AMF_SACK_MS  empty (default): the kernel's delayed-SACK timer in the AMF
#                   (200 ms); a number: `up --a2-amf-sack-ms N`, the comparison
#                   run of decision C/E (reverted by the next up without it)
A2_VIA=${A2_VIA:-gnb2}
A2_GENERATORS=${A2_GENERATORS:-1}
A2_GEN_CPUS=${A2_GEN_CPUS:-1.0}
A2_AMF_SACK_MS=${A2_AMF_SACK_MS:-}
case "$A2_VIA" in gnb|gnb2) ;; *) echo "A2_VIA must be gnb or gnb2"; exit 2;; esac
case "$A2_GENERATORS" in [1-4]) ;; *) echo "A2_GENERATORS must be 1..4"; exit 2;; esac
awk -v c="$A2_GEN_CPUS" 'BEGIN{exit !(c ~ /^[0-9]+(\.[0-9]+)?$/ && c > 0)}' \
  || { echo "A2_GEN_CPUS must be a number > 0"; exit 2; }
# The environment is built by $REPO's up/down: it must be a tree with A2's gnb2
# (feat/a2-second-gnb), or `--a2-gnb2` fails and A2_VIA=gnb silently runs an
# older tree whose down does not remove the generators.
[ -f "$REPO/compose-files/network-slicing/docker-compose.a2-gnb2.yaml" ] \
  || { echo "FAIR5G_REPO=$REPO has no docker-compose.a2-gnb2.yaml: use the feat/a2-second-gnb tree"; exit 2; }

# a2_check_count N...: every attacker count must split evenly among the generators
a2_check_count() {
  local n
  for n in "$@"; do
    [ "$n" -ge 1 ] 2>/dev/null && [ $((n % A2_GENERATORS)) -eq 0 ] \
      || { echo "count $n is not a positive multiple of A2_GENERATORS=$A2_GENERATORS"; exit 2; }
  done
}
UP_ARGS=(--detach --ues-per-slice 1,2)
[ "$A2_VIA" = gnb2 ] && UP_ARGS+=(--a2-gnb2)
[ -n "$A2_AMF_SACK_MS" ] && UP_ARGS+=(--a2-amf-sack-ms "$A2_AMF_SACK_MS")
START_ARGS=(--via "$A2_VIA" --generators "$A2_GENERATORS" --cpus "$A2_GEN_CPUS")
# the gNBs whose N2 association is captured / logged
GNBS="gnb"; [ "$A2_VIA" = gnb2 ] && GNBS="gnb gnb2"

a2_meta() {
  echo "via=$A2_VIA generators=$A2_GENERATORS gen_cpus=$A2_GEN_CPUS amf_sack_ms=${A2_AMF_SACK_MS:-default}"
  # the whole tree that builds the environment, not only scripts/a2
  echo "repo=$REPO repo_commit=$(git -C "$REPO" rev-parse --short HEAD) repo_dirty=$(git -C "$REPO" status --porcelain | wc -l) repo_diff_sha1=$(git -C "$REPO" diff HEAD | sha1sum | cut -c1-12)"
}

# After `up`: the AMF's sack_timeout and the gNBs are what was asked for.
# Appends to $1 (meta file); returns 1 with a reason on stdout otherwise.
a2_check_env() {
  local meta=$1 pid v want g n
  pid=$(docker inspect -f '{{.State.Pid}}' amf 2>/dev/null)
  v=$(sudo nsenter -t "$pid" -n cat /proc/sys/net/sctp/sack_timeout 2>/dev/null)
  echo "amf_sack_timeout_ms=${v:-unknown}" >> "$meta"
  want=${A2_AMF_SACK_MS:-200}
  [ "$v" = "$want" ] || { echo "amf_sack_mismatch:${v:-unknown}"; return 1; }
  # Open5GS's own per-socket delayed SACK (the one that matters, see amf.yaml.j2)
  v=$(docker exec amf sh -c "grep -o 'spp_sackdelay: [0-9]*' /etc/open5gs/custom/amf.yaml" 2>/dev/null | awk '{print $2}')
  echo "amf_spp_sackdelay_ms=${v:-default}" >> "$meta"
  [ "${v:-}" = "${A2_AMF_SACK_MS:-}" ] || { echo "amf_spp_sackdelay_mismatch:${v:-default}"; return 1; }
  for g in $GNBS; do
    n=0
    until docker logs "$g" 2>&1 | grep -q "NG Setup procedure is successful"; do
      n=$((n+1)); [ $n -gt 30 ] && { echo "no_ng_setup:$g"; return 1; }; sleep 1
    done
  done
  if [ "$A2_VIA" = gnb ] && docker inspect gnb2 >/dev/null 2>&1; then
    echo "gnb2_unexpected"; return 1
  fi
  echo "gnbs=${GNBS// /,}" >> "$meta"
  date -Iseconds > "$(dirname "$meta")/.a2_env_up_at"
  return 0
}

# The gNBs are still up. UERANSIM v3.2.7's nr-gnb segfaults under storms
# (nr::gnb::RlsUdpTask::send, broadcast over its UE map; 6 times on
# 2026-12-22): a storm through a dead gnb2 reaches nobody. Prints the dead
# ones; returns 1 if any.
a2_gnbs_alive() {
  local g dead=
  for g in $GNBS; do
    [ "$(docker inspect -f '{{.State.Running}}' "$g" 2>/dev/null)" = true ] || dead="$dead $g"
  done
  [ -z "$dead" ] && return 0
  echo "${dead# }"; return 1
}

# Kernel log lines about nr-gnb / open5gs crashes since the environment came up -> $1
# (journalctl does not parse ISO 8601 with "T" and an offset: "Failed to parse
# timestamp", nothing written. Until 2026-12-23 every kernel_crashes.txt of
# prelim_round/calibrate/diag_sctp was empty for that reason.) Writes a line
# "journalctl failed" instead of an empty file when the query itself fails.
# The first line says where the window starts; "(fallback)" = no readable
# .a2_env_up_at, so the last 30 min (may include a previous environment).
a2_crash_log() {
  local up since how= lines
  up=$(cat "$(dirname "$1")/.a2_env_up_at" 2>/dev/null)
  # UTC with the zone written out: no dependence on the TZ sudo passes on
  since=$(date -u -d "$up" '+%F %T UTC' 2>/dev/null)
  [ -n "$up" ] && [ -n "$since" ] || { since=$(date -u -d '30 min ago' '+%F %T UTC'); how=" (fallback)"; }
  if ! lines=$(sudo journalctl -k --since "$since" -o short-iso 2>&1); then
    echo "# journalctl failed (--since $since$how): $lines" > "$1"; return 0
  fi
  { echo "# since $since$how"
    echo "$lines" | grep -E "nr-gnb|open5gs|segfault|general protection"; } > "$1"
  return 0
}
