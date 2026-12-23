#!/bin/bash
# A2 storm generator, run inside one a2-atk-<g> container (bash 5.1 of the UE
# image: its builtins $EPOCHREALTIME, `read -t` and `printf -v` keep the
# pacing loop free of forks; the container is CPU-capped and a fork per
# step made a 12 s teardown last 20-25 s). Copied in and started by
# `attackers.py start`.
#
#   generator.sh dereg PER TEMPO_MS BATCH_S MSIN_A MSIN_B MSIN_C
#   generator.sh kill9 PER TEMPO_MS BATCH_S MSIN_A
#
# MSIN_x: the first MSIN (10 digits, IMSI = 00101 + MSIN) of each IMSI set.
#
# dereg (default since 2026-12-23, decision I): batch b starts `nr-ue -n PER
# -t TEMPO_MS` (with its command interface: no -l) on IMSI set b%3. During
# the NEXT batch period its UEs are switched off one by one, every TEMPO_MS
# against the clock (`nr-cli <imsi> -e "deregister switch-off"`), in the
# order they started: nr-ue -n does not start its UEs in IMSI order, so the
# order is read from the batch's own log (first line of each IMSI). Each UE
# thus lives ~one batch period, UEs come and go one at a time, and a set is
# used again only three periods later: the set's previous process has had a
# whole period to go away, so no IMSI is ever live twice. The AMF sees each
# attacker register and, one batch later, deregister.
#
# A batch process exited by itself once its last UE was switched off at
# 5 reg/s, but not at 20 reg/s (measured 2026-12-23), although gnb2's UE count
# showed the UEs gone. A watcher in the background (the next batch does not
# wait for it) gives it GRACE = min(10, BATCH_S - 1) s, then a SIGTERM
# ("term=1"); "held=" counts the UEs of the batch that had not logged "UE
# device is switching off" by then: those vanish together with the process,
# so held must stay ~0. "failed=" counts the switch-off commands that failed
# or timed out (3 s). At 40 reg/s a 1 s grace was too short: the switch-offs
# lag under CPU contention, the SIGTERM hit live UEs and gnb2 segfaulted
# 0.3 s later (dev test, 2026-12-23 00:31).
#
# $D/atk_stop (/tmp/atk_stop, touched by `attackers.py stop`) ends the loop:
# the batch in flight finishes registering and is switched off the same way,
# the watchers finish, then the script exits and the container stops.
#
# kill9: the prototype's loop of 2026-12-22 (one IMSI set, the whole batch
# killed with kill -9 every BATCH_S), kept only to reproduce old runs.
#
# Log: /tmp/atk_batches.log (one line per batch and per teardown step).
# A2_GEN_DIR, A2_UERANSIM_BIN and A2_PROC_TABLE exist only for the offline
# test with stub binaries (tests/test_a2_generator.py).
set -u
MODE=$1 PER=$2 TEMPO=$3 BATCH=$4
D=${A2_GEN_DIR:-/tmp}
BIN=${A2_UERANSIM_BIN:-/UERANSIM}
CFG=$D/atk.yaml
LOG=$D/atk_batches.log
TABLE=${A2_PROC_TABLE:-/tmp/UERANSIM.proc-table}
GRACE=$(( BATCH - 1 < 10 ? BATCH - 1 : 10 ))
[ "$GRACE" -ge 1 ] || GRACE=1

stamp() { date -u +%FT%T.%3NZ; }
imsi() { printf 'imsi-00101%010d' "$1"; }
# pause SECONDS (fractional) without a fork: `read -t` on one FIFO opened
# once (a process substitution per call slowed a 12 s loop to 34 s at 40 reg/s)
exec {PAUSE_FD}<> <(:)
pause() { read -r -t "$1" -u "$PAUSE_FD" _ || true; }

# The config of set FIRST: the same file with supi = FIRST (nr-ue -n counts up).
cfg_for() {
  sed "s/^supi: .*/supi: '$(imsi "$1")'/" "$CFG" > "$D/atk_$1.yaml"
  echo "$D/atk_$1.yaml"
}

# Drop proc-table entries of dead or zombie nr-ue processes: nr-cli would
# otherwise send to a dead port and hang (see victim_cycles.py).
clean_table() {
  local f p st
  for f in "$TABLE"/*; do
    [ -f "$f" ] || continue
    p=$(cut -d' ' -f4 "$f")
    st=$(awk '/^State:/{print $2}' "/proc/$p/status" 2>/dev/null)
    if [ -z "$st" ] || [ "$st" = Z ]; then rm -f "$f"; fi
  done
}

# alive PID: running and not a zombie (no fork)
alive() {
  local k v
  [ -r "/proc/$1/status" ] || return 1
  while read -r k v _; do
    [ "$k" = State: ] && { [ "$v" != Z ]; return; }
  done < "/proc/$1/status" 2>/dev/null
  return 1
}

# start_order FIRST BATCH_LOG: the set's MSINs in the order its UEs first
# appear in the batch log, then those that never appeared, in IMSI order.
start_order() {
  local first=$1 blog=$2 m k
  local -A seen=()
  ORDER=()
  while read -r m; do
    m=$((10#$m))
    if [ "$m" -ge "$first" ] && [ "$m" -lt $((first + PER)) ] && [ -z "${seen[$m]:-}" ]; then
      seen[$m]=1; ORDER+=("$m")
    fi
  done < <(grep -o '\[00101[0-9]\{10\}|' "$blog" 2>/dev/null | cut -c7-16)
  for ((k = 0; k < PER; k++)); do
    m=$((first + k)); [ -z "${seen[$m]:-}" ] && ORDER+=("$m")
  done
  true
}

# switch_off FIRST PID BATCH_LOG: switch off the PER UEs of a batch in their
# start order, one every TEMPO_MS, then a background watcher reaps the process.
# (local: without it these would overwrite the main loop's variables, caught
# by tests/test_a2_generator.py)
switch_off() {
  local first pid blog k fails t0 wait_us w m logged
  first=$1 pid=$2 blog=$3 fails="$D/atk_fails_$1"
  : > "$fails"
  clean_table
  logged=$(grep -o '\[00101[0-9]\{10\}|' "$blog" 2>/dev/null | sort -u | wc -l)
  start_order "$first" "$blog"
  echo "[a2] teardown $first start $(stamp) ues_in_log=$logged" >> "$LOG"
  t0=${EPOCHREALTIME/./}
  for ((k = 0; k < PER; k++)); do
    m=${ORDER[$k]}
    # double fork: the nr-cli is reparented to the container's init (docker
    # create --init, tini), which reaps it, and the loop never waits for it
    ( { timeout 3 "$BIN/nr-cli" "$(imsi "$m")" -e "deregister switch-off" \
        > /dev/null 2>&1 || echo "$m" >> "$fails"; } & )
    # pace against the clock
    wait_us=$((t0 + (k + 1) * TEMPO * 1000 - ${EPOCHREALTIME/./}))
    if [ "$wait_us" -gt 0 ]; then printf -v w '%d.%06d' $((wait_us / 1000000)) $((wait_us % 1000000)); pause "$w"; fi
  done
  echo "[a2] teardown $first sent $(stamp)" >> "$LOG"
  (
    n=0
    while alive "$pid" && [ "$n" -lt $((GRACE * 10)) ]; do pause 0.1; n=$((n + 1)); done
    term=0 held=0
    if alive "$pid"; then
      # UEs not yet switched off when the SIGTERM comes (they vanish with it)
      held=$((PER - $(grep -c "UE device is switching off" "$blog" 2>/dev/null || true)))
      [ "$held" -lt 0 ] && held=0
      term=1; kill -TERM "$pid" 2>/dev/null
    fi
    pause 0.2
    echo "[a2] teardown $first end $(stamp) failed=$(wc -l < "$fails") term=$term held=$held" >> "$LOG"
  ) &
  WATCHERS="$WATCHERS $!"
}

while [ ! -f "$CFG" ]; do sleep 0.2; done

if [ "$MODE" = kill9 ]; then
  i=0
  while true; do
    i=$((i + 1))
    echo "[a2] batch $i $(stamp)" >> "$LOG"
    "$BIN/nr-ue" -c "$CFG" -n "$PER" -t "$TEMPO" -l > "$D/atk_batch.log" 2>&1 &
    p=$!
    sleep "$BATCH"
    kill -9 "$p" 2>/dev/null; wait "$p" 2>/dev/null
  done
fi

[ "$MODE" = dereg ] || { echo "[a2] unknown mode $MODE" >> "$LOG"; exit 2; }
[ "$#" -eq 7 ] || { echo "[a2] dereg needs three IMSI sets" >> "$LOG"; exit 2; }
SETS=("$5" "$6" "$7")
CFGS=("$(cfg_for "$5")" "$(cfg_for "$6")" "$(cfg_for "$7")")
WATCHERS=""
i=0 prev_pid="" prev_first="" prev_log=""
while true; do
  s=$((i % 3)); i=$((i + 1))
  first=${SETS[$s]}
  echo "[a2] batch $i $(stamp) set=$first" >> "$LOG"
  # one log per batch (read by its teardown and its watcher); keep the last 4
  blog="$D/atk_batch_$i.log"; rm -f "$D/atk_batch_$((i - 4)).log"
  "$BIN/nr-ue" -c "${CFGS[$s]}" -n "$PER" -t "$TEMPO" > "$blog" 2>&1 &
  pid=$!
  # this batch registers over ~BATCH_S; meanwhile the previous one is switched off
  if [ -n "$prev_pid" ]; then switch_off "$prev_first" "$prev_pid" "$prev_log"; else sleep "$BATCH"; fi
  prev_pid=$pid prev_first=$first prev_log=$blog
  if [ -f "$D/atk_stop" ]; then
    switch_off "$prev_first" "$prev_pid" "$prev_log"
    # shellcheck disable=SC2086
    wait $WATCHERS 2>/dev/null         # every teardown logged before the container stops
    echo "[a2] stopped $(stamp)" >> "$LOG"
    exit 0
  fi
done
