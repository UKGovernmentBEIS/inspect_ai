#!/usr/bin/env bash
# Phase 0: runs one exec through the Docker Engine API with an INSPECT_EXEC_ID marker and checks
# Tetragon's events for it. Run inside the VM after start_tetragon.sh:
#   limactl shell telemetry bash "$PWD/prototypes/agent_telemetry/vm/check_marker_pid.sh" [EVENTS_OUT]
# EVENTS_OUT defaults to /tmp/agent-telemetry/phase0-marker.jsonl in the VM. TETRAGON_LOG overrides the log path.
set -euo pipefail

if [ "$(uname -s)" != "Linux" ]; then
  echo "Run this inside the VM: limactl shell telemetry bash <path to this script>" >&2
  exit 2
fi

SOCKET="/var/run/docker.sock"
IMAGE_NAME="debian"
IMAGE_TAG="bookworm-slim"
CONTAINER_NAME="telemetry-marker-check"
LOG_FILE="${TETRAGON_LOG:-/var/log/tetragon/tetragon.log}"
EVENTS_OUT="${1:-/tmp/agent-telemetry/phase0-marker.jsonl}"
EVENT_TIMEOUT_SECONDS=15

# Usage: api METHOD PATH [JSON_BODY]
api() {
  local method="$1" path="$2"
  local args=(--silent --show-error --fail-with-body --unix-socket "$SOCKET" -X "$method")
  if [ $# -ge 3 ]; then
    args+=(-H "Content-Type: application/json" --data "$3")
  fi
  curl "${args[@]}" "http://localhost$path"
}

cleanup() {
  api DELETE "/containers/$CONTAINER_NAME?force=true" >/dev/null 2>&1 || true
}

if [ ! -r "$LOG_FILE" ]; then
  echo "Cannot read $LOG_FILE. Run start_tetragon.sh first." >&2
  exit 1
fi

cleanup
trap cleanup EXIT

echo "Pulling $IMAGE_NAME:$IMAGE_TAG..."
api POST "/images/create?fromImage=$IMAGE_NAME&tag=$IMAGE_TAG" >/dev/null
api GET "/images/$IMAGE_NAME:$IMAGE_TAG/json" >/dev/null

container_id="$(api POST "/containers/create?name=$CONTAINER_NAME" \
  "$(jq -n --arg image "$IMAGE_NAME:$IMAGE_TAG" '{Image: $image, Cmd: ["sleep", "infinity"]}')" \
  | jq -r .Id)"
api POST "/containers/$container_id/start" >/dev/null
echo "Container: $container_id"

marker="$(od -An -N16 -tx1 /dev/urandom | tr -d ' \n')"
echo "Marker:    $marker"

exec_body="$(jq -n --arg marker "$marker" '{
  Cmd: ["/usr/bin/timeout", "-k", "5s", "30s", "sh", "-c", "sleep 1; echo done"],
  Env: ["INSPECT_EXEC_ID=\($marker)"],
  AttachStdout: false,
  AttachStderr: false
}')"
exec_id="$(api POST "/containers/$container_id/exec" "$exec_body" | jq -r .Id)"
echo "Exec:      $exec_id"

api POST "/exec/$exec_id/start" '{"Detach": true}' >/dev/null
inspect_1="$(api GET "/exec/$exec_id/json" | jq -c '{Pid, Running, ExitCode}')"
sleep 3
inspect_2="$(api GET "/exec/$exec_id/json" | jq -c '{Pid, Running, ExitCode}')"
echo "ExecInspect at start: $inspect_1"
echo "ExecInspect after 3s: $inspect_2"

# Log lines can be partial while Tetragon writes, so unparseable lines are skipped.
# Tetragon truncates process.docker, so it is matched as a prefix of the container ID.
# protojson timestamps have 0, 3, 6 or 9 fractional digits; start_key pads them to 9 so they sort as strings.
JQ_DEFS=$(cat <<'EOF'
def ev: to_entries | map(select(.value | type == "object" and has("process"))) | .[0].value;
def has_marker: any((ev | .process.environment_variables[]?); .Key == "INSPECT_EXEC_ID" and .Value == $marker);
def in_container($id): ($id // "") as $id | $id != "" and ($container | startswith($id));
def container_events:
  fromjson? | select(has_marker or in_container(ev | .process.docker) or in_container(ev | .parent.docker));
def marker_execs: container_events | select(.process_exec and has_marker);
def start_key:
  .process_exec.process.start_time
  | capture("^(?<s>[^.Z]+)(\\.(?<f>[0-9]+))?Z$")
  | .s + "." + ((.f // "") + "000000000")[0:9];
EOF
)

# Usage: run_jq PROGRAM [jq options and files...]
run_jq() {
  local program="$1"
  shift
  jq --arg marker "$marker" --arg container "$container_id" "$JQ_DEFS $program" "$@"
}

deadline=$((SECONDS + EVENT_TIMEOUT_SECONDS))
while [ "$(run_jq marker_execs -R -c "$LOG_FILE" | wc -l)" -lt 2 ] && [ "$SECONDS" -lt "$deadline" ]; do
  sleep 1
done

mkdir -p "$(dirname "$EVENTS_OUT")"
run_jq container_events -R -c "$LOG_FILE" >"$EVENTS_OUT"
execs="$(run_jq marker_execs -R -c "$LOG_FILE" | run_jq 'sort_by(start_key)' -s -c)"

echo
echo "process_exec events with the marker, by process.start_time:"
jq -r '.[] | .process_exec | [
  "  pid=\(.process.pid)",
  "binary=\(.process.binary)",
  "docker=\(.process.docker // "")",
  "parent.binary=\(.parent.binary // "")",
  "parent.docker=\(.parent.docker // "")",
  "start_time=\(.process.start_time)",
  "exec_id=\(.process.exec_id)",
  "parent_exec_id=\(.process.parent_exec_id // "")"
] | join(" ")' <<<"$execs"
echo "Events for the test container written to $EVENTS_OUT"
echo

failures=0
result() {
  local status="$1" name="$2" detail="$3"
  printf '%s  %-38s %s\n' "$status" "$name" "$detail"
  if [ "$status" != "PASS" ]; then
    failures=$((failures + 1))
  fi
}

root="$(jq -c 'first // empty' <<<"$execs")"
pid_1="$(jq -r .Pid <<<"$inspect_1")"
pid_2="$(jq -r .Pid <<<"$inspect_2")"

if [ -n "$root" ]; then
  result PASS "marker on an exec event" "$(jq -r '.process_exec.process.binary' <<<"$root")"
  root_pid="$(jq -r '.process_exec.process.pid' <<<"$root")"
  if [ "$root_pid" = "$pid_1" ] && [ "$pid_1" != "0" ]; then
    result PASS "Pid equals process.pid" "$pid_1"
  else
    result FAIL "Pid equals process.pid" "ExecInspect $pid_1, Tetragon $root_pid"
  fi
else
  result FAIL "marker on an exec event" "no process_exec event with marker $marker"
fi

if [ "$pid_2" = "$pid_1" ]; then
  result PASS "Pid unchanged after exit" "$pid_2"
else
  result FAIL "Pid unchanged after exit" "$pid_1 then $pid_2"
fi

if [ "$(jq -r '"\(.Running) \(.ExitCode)"' <<<"$inspect_2")" = "false 0" ]; then
  result PASS "exited with ExitCode 0" "$inspect_2"
else
  result FAIL "exited with ExitCode 0" "$inspect_2"
fi

if [ "$failures" -ne 0 ]; then
  echo "$failures check(s) failed" >&2
  exit 1
fi
