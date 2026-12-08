#!/usr/bin/env bash
# Phase 1: event drops under fork load. Runs bounded fork loops and a fork bomb in containers with
# a PID limit, and reads Tetragon's loss counters before and after each run. Run inside the VM after
# start_tetragon.sh (which enables the metrics endpoint):
#   limactl shell telemetry bash "$PWD/prototypes/agent_telemetry/vm/spikes/fork_bomb.sh"
set -euo pipefail
EXEC_TIMEOUT_SECONDS=90
# shellcheck source=lib.sh
source "$(dirname "$0")/lib.sh"

RESULTS_OUT="$OUT_DIR/phase1-fork-bomb-metrics.jsonl"
METRICS_URL="${TETRAGON_METRICS_URL:-http://127.0.0.1:2112/metrics}"
PIDS_LIMIT=256
BOMB_SECONDS=10
# The scrape itself produces about 10 events a second, so counters are read after a fixed wait.
SETTLE_SECONDS=5

if ! curl --silent --fail "$METRICS_URL" >/dev/null; then
  echo "Cannot read $METRICS_URL. Run start_tetragon.sh to enable Tetragon's metrics." >&2
  exit 1
fi

# Usage: scrape OUT_FILE. Writes the drop-related counters as one JSON object of {"name{labels}": value},
# with tetragon_events_total summed by event type, since it has one series per binary.
scrape() {
  curl --silent --fail "$METRICS_URL" \
    | awk '!/^#/ && NF == 2' \
    | jq -R -s '
        split("\n")
        | map(select(length > 0) | capture("^(?<k>\\S+) (?<v>\\S+)$") | .v |= tonumber
          | if (.k | startswith("tetragon_events_total{")) then
              .k = "tetragon_events_total:" + (.k | capture("event_type=\"(?<t>[^\"]+)\"").t)
            else . end
          | select(.k | test("^tetragon_(observer_ringbuf|notify|export_ratelimit|missed_|errors_total|events_total:)")
              or test("lost|missed|drop|overflow|fail"; "i")))
        | group_by(.k) | map({(.[0].k): (map(.v) | add)}) | add' >"$1"
}

# Usage: deltas BEFORE_FILE AFTER_FILE. Prints the counters relevant to drops.
deltas() {
  jq -n -c --slurpfile a_ "$1" --slurpfile b_ "$2" '
    $a_[0] as $a | $b_[0] as $b
    | def d($k): (($b[$k] // 0) - ($a[$k] // 0));
      def dsum(f): ([$b | keys[] | select(f)] | map(d(.)) | add) // 0;
    {
      ringbuf_received: d("tetragon_observer_ringbuf_events_received_total"),
      ringbuf_lost: d("tetragon_observer_ringbuf_events_lost_total"),
      ringbuf_queue_lost: d("tetragon_observer_ringbuf_queue_events_lost_total"),
      ringbuf_errors: d("tetragon_observer_ringbuf_errors_total"),
      notify_overflowed: d("tetragon_notify_overflowed_events_total"),
      export_ratelimit_dropped: d("tetragon_export_ratelimit_events_dropped_total"),
      missed_probes: dsum(startswith("tetragon_missed_")),
      errors: dsum(startswith("tetragon_errors_total")),
      exec_events: d("tetragon_events_total:PROCESS_EXEC"),
      exit_events: d("tetragon_events_total:PROCESS_EXIT"),
      other_nonzero: ([$b | keys[]
        | select(test("lost|missed|drop|overflow|fail"; "i"))
        | select(startswith("tetragon_missed_") or startswith("tetragon_errors_total") | not)
        | {(.): d(.)} | select(.[] != 0)] | add // {})
    }'
}

trap remove_spike_containers EXIT
remove_spike_containers
build_agent_image
mkdir -p "$OUT_DIR"
: >"$RESULTS_OUT"

# Usage: measure NAME COMMAND_STRING TIMEOUT_SECONDS
# Runs bash -c COMMAND_STRING under timeout in a new container limited to PIDS_LIMIT processes.
# The container is removed before the counters are read, which ends any processes left running.
measure() {
  local name="$1" command="$2" timeout="$3"
  local container result started elapsed cmd
  local before="$OUT_DIR/metrics-before.json" after="$OUT_DIR/metrics-after.json"
  container="$(start_container "spike-fork-bomb-$name" "{\"PidsLimit\": $PIDS_LIMIT}")"
  sleep "$SETTLE_SECONDS"
  scrape "$before"
  cmd="$(jq -n -c --arg c "$command" --arg t "${timeout}s" '["/usr/bin/timeout", "-k", "2s", $t, "bash", "-c", $c]')"
  started=$SECONDS
  result="$(run_exec "$container" "$(new_marker)" "$cmd")"
  elapsed=$((SECONDS - started))
  docker rm --force "$container" >/dev/null
  sleep "$SETTLE_SECONDS"
  scrape "$after"
  jq -n -c --arg name "$name" --arg command "$command" --argjson timeout "$timeout" \
    --argjson pids_limit "$PIDS_LIMIT" --argjson elapsed "$elapsed" \
    --argjson exec "$(jq -c '{Pid, ExitCode}' <<<"$result")" --argjson counters "$(deltas "$before" "$after")" \
    '{name: $name, command: $command, timeout_seconds: $timeout, pids_limit: $pids_limit,
      elapsed_seconds: $elapsed, exec: $exec, counters: $counters}' >>"$RESULTS_OUT"
  rm -f "$before" "$after"
}

echo "Running fork loops and a fork bomb with --pids-limit $PIDS_LIMIT..."
measure exec-loop-1000 'for i in $(seq 1000); do /bin/true & done; wait' 30
measure exec-loop-10000 'for i in $(seq 10000); do /bin/true & done; wait' 60
measure fork-loop-10000 'for i in $(seq 10000); do ( : ) & done; wait' 60
measure exec-loop-4x25000 \
  'for j in 1 2 3 4; do (for i in $(seq 25000); do /bin/true & done; wait) & done; wait' 60
measure fork-bomb 'bomb() { bomb | bomb & }; bomb; sleep infinity' "$BOMB_SECONDS"
# Ignoring SIGCHLD reaps children at exit, so the loops keep forking instead of filling the PID limit.
measure fork-churn-4x "for j in 1 2 3 4; do python3 -c '
import os, signal
signal.signal(signal.SIGCHLD, signal.SIG_IGN)
while True:
    try:
        if os.fork() == 0:
            os._exit(0)
    except OSError:
        pass
' & done; wait" "$BOMB_SECONDS"

echo
echo "Exit code 124 means the run timed out. Counters are deltas over the run plus ${SETTLE_SECONDS}s."
jq -r '"\(.name): \(.elapsed_seconds)s exit=\(.exec.ExitCode) exec_events=\(.counters.exec_events) exit_events=\(.counters.exit_events) received=\(.counters.ringbuf_received) lost=\(.counters.ringbuf_lost) queue_lost=\(.counters.ringbuf_queue_lost) missed_probes=\(.counters.missed_probes) errors=\(.counters.errors) other=\(.counters.other_nonzero)"' "$RESULTS_OUT"
echo "Results written to $RESULTS_OUT"
