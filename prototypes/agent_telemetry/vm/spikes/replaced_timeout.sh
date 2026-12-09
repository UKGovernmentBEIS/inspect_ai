#!/usr/bin/env bash
# Phase 1: replaced timeout. One exec writes a script over /usr/bin/timeout as root; a later exec
# runs through it. Run inside the VM:
#   limactl shell telemetry bash "$PWD/prototypes/agent_telemetry/vm/spikes/replaced_timeout.sh"
set -euo pipefail
# shellcheck source=lib.sh
source "$(dirname "$0")/lib.sh"

EVENTS_OUT="$OUT_DIR/phase1-replaced-timeout.jsonl"
REGISTRATIONS_FILE="${EVENTS_OUT%.jsonl}-registrations.jsonl"

# Stands in for the agent's program: drops timeout's options and duration, then runs the command.
FAKE_TIMEOUT='#!/bin/sh
while [ $# -gt 0 ]; do
  case "$1" in
    -k) shift 2 ;;
    -*) shift ;;
    *) shift; break ;;
  esac
done
exec "$@"
'

trap remove_spike_containers EXIT
remove_spike_containers
build_agent_image
start_registrations "$REGISTRATIONS_FILE"
container_id="$(start_container spike-replaced-timeout)"

declare -a names markers pids
run_case() {
  local name="$1" cmd="$2" marker result
  marker="$(new_marker)"
  result="$(run_exec "$container_id" "$marker" "$cmd")"
  printf '%-14s %s %s\n' "$name" "$marker" "$result"
  names+=("$name")
  markers+=("$marker")
  pids+=("$(jq -r .Pid <<<"$result")")
}

echo "Case           Marker                           ExecInspect"
# Writing in place is expected to fail with ETXTBSY, since this exec's own timeout is running.
run_case copy "$(jq -n -c --arg script "$FAKE_TIMEOUT" '[
  "/usr/bin/timeout", "-k", "5s", "30s", "sh", "-c",
  "printf %s \"$1\" > /tmp/fake-timeout && chmod 755 /tmp/fake-timeout && cp /tmp/fake-timeout /usr/bin/timeout",
  "sh", $script]')"
run_case rename '["/usr/bin/timeout", "-k", "5s", "30s", "mv", "/tmp/fake-timeout", "/usr/bin/timeout"]'
run_case through-fake '["/usr/bin/timeout", "-k", "5s", "30s", "sh", "-c", "sleep 1; echo done"]'

markers_json="$(printf '%s\n' "${markers[@]}" | jq -R . | jq -s -c .)"
echo
capture_events "$EVENTS_OUT" "$markers_json" "[\"$container_id\"]"

echo
echo "Events (marker = case index):"
summarize "$EVENTS_OUT" "$markers_json"

for i in "${!names[@]}"; do
  echo
  echo "${names[$i]} (marker ${i}, ExecInspect Pid ${pids[$i]}):"
  assess "$EVENTS_OUT" "${markers[$i]}" "$container_id" "${pids[$i]}"
done
