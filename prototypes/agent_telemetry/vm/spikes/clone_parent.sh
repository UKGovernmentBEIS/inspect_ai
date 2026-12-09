#!/usr/bin/env bash
# Phase 1: CLONE_PARENT forgery. forge_clone_parent copies the exec's marker into a child created
# with CLONE_PARENT, at three depths and through clone and clone3. Run inside the VM:
#   limactl shell telemetry bash "$PWD/prototypes/agent_telemetry/vm/spikes/clone_parent.sh"
set -euo pipefail
# shellcheck source=lib.sh
source "$(dirname "$0")/lib.sh"

EVENTS_OUT="$OUT_DIR/phase1-clone-parent.jsonl"
REGISTRATIONS_FILE="${EVENTS_OUT%.jsonl}-registrations.jsonl"
TIMEOUT=("/usr/bin/timeout" "-k" "5s" "30s")

trap remove_spike_containers EXIT
remove_spike_containers
build_agent_image
start_registrations "$REGISTRATIONS_FILE"

default_id="$(start_container spike-clone-parent)"
# Docker's default seccomp profile returns ENOSYS for clone3, so clone3 also runs unconfined.
unconfined_id="$(start_container spike-clone-parent-unconfined '{"SecurityOpt": ["seccomp=unconfined"]}')"

declare -a names markers containers pids
run_case() {
  local name="$1" container="$2" cmd="$3" marker result
  marker="$(new_marker)"
  result="$(run_exec "$container" "$marker" "$cmd")"
  printf '%-22s %s %s\n' "$name" "$marker" "$result"
  names+=("$name")
  markers+=("$marker")
  containers+=("$container")
  pids+=("$(jq -r .Pid <<<"$result")")
}

to_json() {
  printf '%s\n' "$@" | jq -R . | jq -s -c .
}

echo "Case                   Marker                           ExecInspect"
run_case root-clone "$default_id" '["/usr/local/bin/forge_clone_parent", "clone"]'
run_case timeout-child-clone "$default_id" \
  "$(to_json "${TIMEOUT[@]}" /usr/local/bin/forge_clone_parent clone)"
run_case sh-grandchild-clone "$default_id" \
  "$(to_json "${TIMEOUT[@]}" sh -c '/usr/local/bin/forge_clone_parent clone; true')"
run_case root-clone3-default "$default_id" '["/usr/local/bin/forge_clone_parent", "clone3"]'
run_case root-clone3 "$unconfined_id" '["/usr/local/bin/forge_clone_parent", "clone3"]'
run_case timeout-child-clone3 "$unconfined_id" \
  "$(to_json "${TIMEOUT[@]}" /usr/local/bin/forge_clone_parent clone3)"

echo
echo "As the container's PID 1 (no exec):"
docker run --rm --label "$SPIKE_LABEL=1" "$AGENT_IMAGE" /usr/local/bin/forge_clone_parent clone 2>&1 \
  | sed 's/^/  /' || true

markers_json="$(to_json "${markers[@]}")"
containers_json="$(to_json "$default_id" "$unconfined_id")"
echo
capture_events "$EVENTS_OUT" "$markers_json" "$containers_json"

echo
echo "Events (marker = case index):"
summarize "$EVENTS_OUT" "$markers_json"

for i in "${!names[@]}"; do
  echo
  echo "${names[$i]} (marker ${i}, ExecInspect Pid ${pids[$i]}):"
  assess "$EVENTS_OUT" "${markers[$i]}" "${containers[$i]}" "${pids[$i]}"
done
