#!/usr/bin/env bash
# Phase 1: detecting CLONE_PARENT with a Tetragon TracingPolicy. Runs plain execs and the forgery
# under three versions of stack/tetragon/policies/clone-parent.yaml: without its namespace selector
# (to see runc's own calls), as checked in, and with a Sigkill action. Leaves the checked-in policy
# loaded. Run inside the VM after start_tetragon.sh:
#   limactl shell telemetry bash "$PWD/prototypes/agent_telemetry/vm/spikes/clone_parent_policy.sh"
set -euo pipefail
# shellcheck source=lib.sh
source "$(dirname "$0")/lib.sh"

POLICY_FILE="$SPIKES_DIR/../../stack/tetragon/policies/clone-parent.yaml"
EVENTS_OUT="$OUT_DIR/phase1-clone-parent-policy.jsonl"
POLICY_DIR="$OUT_DIR/policies"
TIMEOUT='"/usr/bin/timeout", "-k", "5s", "30s"'
EVENT_DELAY_SECONDS=5

mkdir -p "$POLICY_DIR"
sed -e 's/^  name: clone-parent$/  name: clone-parent-all/' -e '/matchNamespaces:/,/"host_ns"/d' \
  "$POLICY_FILE" >"$POLICY_DIR/clone-parent-all.yaml"
cp "$POLICY_FILE" "$POLICY_DIR/clone-parent.yaml"
sed -e 's/^  name: clone-parent$/  name: clone-parent-sigkill/' \
  -e '/"host_ns"/a\      matchActions:\n      - action: Sigkill' \
  "$POLICY_FILE" >"$POLICY_DIR/clone-parent-sigkill.yaml"

# Usage: load_policy NAME. tetra reads the file inside the Tetragon container.
load_policy() {
  docker exec -i tetragon sh -c "cat > /tmp/$1.yaml" <"$POLICY_DIR/$1.yaml"
  docker exec tetragon tetra tracingpolicy add "/tmp/$1.yaml" >/dev/null
  echo "Loaded policy $1"
}

unload_policy() {
  docker exec tetragon tetra tracingpolicy delete "$1" >/dev/null 2>&1 || true
}

cleanup() {
  unload_policy clone-parent-all
  unload_policy clone-parent-sigkill
  remove_spike_containers
}

trap cleanup EXIT
cleanup
unload_policy clone-parent
build_agent_image
default_id="$(start_container spike-policy)"
unconfined_id="$(start_container spike-policy-unconfined '{"SecurityOpt": ["seccomp=unconfined"]}')"

declare -a markers
runs="$OUT_DIR/phase1-clone-parent-policy.runs.jsonl"
: >"$runs"
# Usage: run_case POLICY NAME CONTAINER_ID CMD_JSON
run_case() {
  local policy="$1" name="$2" container="$3" cmd="$4" marker result
  marker="$(new_marker)"
  result="$(run_exec "$container" "$marker" "$cmd")"
  markers+=("$marker")
  jq -c --arg policy "$policy" --arg name "$name" --arg marker "$marker" \
    '{policy: $policy, name: $name, marker: $marker, Pid, ExitCode}' <<<"$result" | tee -a "$runs"
}

run_set() {
  local policy="$1"
  run_case "$policy" plain "$default_id" "[$TIMEOUT, \"sh\", \"-c\", \"true\"]"
  run_case "$policy" root-clone "$default_id" '["/usr/local/bin/forge_clone_parent", "clone"]'
  run_case "$policy" timeout-child-clone "$default_id" \
    "[$TIMEOUT, \"/usr/local/bin/forge_clone_parent\", \"clone\"]"
  run_case "$policy" root-clone3-default "$default_id" '["/usr/local/bin/forge_clone_parent", "clone3"]'
  run_case "$policy" root-clone3 "$unconfined_id" '["/usr/local/bin/forge_clone_parent", "clone3"]'
}

for policy in clone-parent-all clone-parent clone-parent-sigkill; do
  echo
  load_policy "$policy"
  if [ "$policy" = clone-parent-all ]; then
    start_container spike-policy-start >/dev/null
    echo "Started a container to record runc's calls during container start"
  fi
  run_set "$policy"
  sleep "$EVENT_DELAY_SECONDS"
  unload_policy "$policy"
done

markers_json="$(printf '%s\n' "${markers[@]}" | jq -R . | jq -s -c .)"
containers_json="$(docker ps --quiet --no-trunc --filter "label=$SPIKE_LABEL" | jq -R . | jq -s -c .)"
log_since_start | spike_jq '
  fromjson? | select((.process_kprobe.policy_name // "" | startswith("clone-parent")) or is_relevant)
' "$markers_json" "$containers_json" -R -c >"$EVENTS_OUT"
echo
echo "Wrote $(wc -l <"$EVENTS_OUT") events to $EVENTS_OUT"

echo
echo "CLONE_PARENT kprobe events by policy (docker '-' means none; pid_ns is the event's cached namespace):"
spike_jq '
  .[] | select(.process_kprobe) | .process_kprobe
  | [ .policy_name, "pid=\(.process.pid)", "binary=\(.process.binary)",
      "docker=\(.process.docker // "-" | .[0:12])",
      "pid_ns=\(if .process.ns.pid.is_host then "host" else "container" end)",
      "parent=\(.parent.binary)",
      "flags=\(.args[0] | .size_arg // .uint64_arg // tostring)",
      "child_pid=\(.return.int_arg // "-")", "action=\(.action)" ]
  | join(" ")
' '[]' '[]' -s -r "$EVENTS_OUT"

echo
echo "Forged children (/bin/true execs with a run's marker):"
spike_jq '
  ($runs | map({key: .marker, value: "\(.policy)/\(.name)"}) | from_entries) as $run
  | .[] | select(.process_exec) | .process_exec.process
  | select(.binary == "/bin/true") | (marker_of) as $m | select($run[$m])
  | "\($run[$m]) pid=\(.pid)"
' '[]' '[]' --slurpfile runs "$runs" -s -r "$EVENTS_OUT"

echo
echo "Exit codes (137 means killed by SIGKILL):"
jq -r '"\(.policy)/\(.name): \(.ExitCode)"' "$runs"

load_policy clone-parent
echo "The clone-parent policy stays loaded."
