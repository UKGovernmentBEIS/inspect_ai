#!/usr/bin/env bash
# Phase 1: fork without exec. A Python script forks children (one of which forks again) that exit
# without calling execve, normally or by a signal. Run inside the VM:
#   limactl shell telemetry bash "$PWD/prototypes/agent_telemetry/vm/spikes/fork_no_exec.sh"
set -euo pipefail
# shellcheck source=lib.sh
source "$(dirname "$0")/lib.sh"

EVENTS_OUT="$OUT_DIR/phase1-fork-no-exec.jsonl"
REGISTRATIONS_FILE="${EVENTS_OUT%.jsonl}-registrations.jsonl"

# Children exit with codes 0 and 3, a grandchild with 4, and one child kills itself with SIGKILL.
FORK_SCRIPT='
import os, signal, time

def child(code, nested=False):
    pid = os.fork()
    if pid == 0:
        if nested:
            os.waitpid(child(4), 0)
        time.sleep(0.2)
        if code is None:
            os.kill(os.getpid(), signal.SIGKILL)
        os._exit(code)
    return pid

for pid in [child(0), child(3, nested=True), child(None)]:
    os.waitpid(pid, 0)
'

trap remove_spike_containers EXIT
remove_spike_containers
build_agent_image
start_registrations "$REGISTRATIONS_FILE"
container_id="$(start_container spike-fork-no-exec)"

marker="$(new_marker)"
cmd="$(jq -n -c --arg script "$FORK_SCRIPT" '["/usr/bin/timeout", "-k", "5s", "30s", "python3", "-c", $script]')"
result="$(run_exec "$container_id" "$marker" "$cmd")"
echo "Marker $marker ExecInspect $result"
pid="$(jq -r .Pid <<<"$result")"

echo
capture_events "$EVENTS_OUT" "[\"$marker\"]" "[\"$container_id\"]"

echo
echo "Events:"
summarize "$EVENTS_OUT" "[\"$marker\"]"

echo
echo "fork-no-exec (ExecInspect Pid $pid):"
assess "$EVENTS_OUT" "$marker" "$container_id" "$pid"
