#!/usr/bin/env bash
# Shared functions for the phase 1 spikes. Source it from a spike script; it runs nothing itself.
# Execs go through the Docker Engine API as in check_marker_pid.sh.
set -euo pipefail

if [ "$(uname -s)" != "Linux" ]; then
  echo "Run this inside the VM: limactl shell telemetry bash <path to the script>" >&2
  exit 2
fi

SPIKES_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SANDBOX_DIR="$(cd "$SPIKES_DIR/../../sandbox" && pwd)"
SOCKET="/var/run/docker.sock"
AGENT_IMAGE="agent-telemetry/agent:dev"
LOG_FILE="${TETRAGON_LOG:-/var/log/tetragon/tetragon.log}"
OUT_DIR="${OUT_DIR:-/tmp/agent-telemetry}"
SPIKE_LABEL="agent-telemetry.spike"
EXEC_TIMEOUT_SECONDS="${EXEC_TIMEOUT_SECONDS:-30}"

if [ ! -r "$LOG_FILE" ]; then
  echo "Cannot read $LOG_FILE. Run start_tetragon.sh first." >&2
  exit 1
fi
# Only log lines written after this point are read, so earlier runs don't match. Tetragon renames
# the export file to tetragon-<time>.log at 10 MB by default, so the start file is found by inode.
LOG_START_BYTES="$(stat -c %s "$LOG_FILE")"
LOG_START_INODE="$(stat -c %i "$LOG_FILE")"

# Usage: api METHOD PATH [JSON_BODY]
api() {
  local method="$1" path="$2"
  local args=(--silent --show-error --fail-with-body --unix-socket "$SOCKET" -X "$method")
  if [ $# -ge 3 ]; then
    args+=(-H "Content-Type: application/json" --data "$3")
  fi
  curl "${args[@]}" "http://localhost$path"
}

build_agent_image() {
  echo "Building $AGENT_IMAGE..."
  docker build --quiet -f "$SANDBOX_DIR/agent.Dockerfile" -t "$AGENT_IMAGE" "$SANDBOX_DIR" >/dev/null
}

remove_spike_containers() {
  local ids
  ids="$(docker ps --all --quiet --filter "label=$SPIKE_LABEL")"
  if [ -n "$ids" ]; then
    # shellcheck disable=SC2086 # one ID per word
    docker rm --force $ids >/dev/null
  fi
}

# Usage: start_container NAME [HOST_CONFIG_JSON]. Prints the container ID.
start_container() {
  local name="$1" host_config="${2:-{\}}"
  local body id
  body="$(jq -n --arg image "$AGENT_IMAGE" --arg label "$SPIKE_LABEL" --argjson host "$host_config" \
    '{Image: $image, Labels: {($label): "1"}, HostConfig: $host}')"
  id="$(api POST "/containers/create?name=$name" "$body" | jq -r .Id)"
  api POST "/containers/$id/start" >/dev/null
  echo "$id"
}

new_marker() {
  od -An -N16 -tx1 /dev/urandom | tr -d ' \n'
}

# Usage: start_registrations FILE
# From then on, run_exec appends register and exec_finished records to FILE in the format of
# src/inspect_ai/_telemetry/_registrations.py. Times are the VM's clock; there is no sample.
start_registrations() {
  REGISTRATIONS_OUT="$1"
  mkdir -p "$(dirname "$REGISTRATIONS_OUT")"
  : >"$REGISTRATIONS_OUT"
}

utc_now() {
  date -u +%Y-%m-%dT%H:%M:%S.%6NZ
}

# Usage: run_exec CONTAINER_ID MARKER CMD_JSON_ARRAY
# Runs the exec detached, waits for it to finish, and prints {ExecId, Pid, ExitCode, Running}.
run_exec() {
  local container="$1" marker="$2" cmd="$3"
  local body exec_id inspect deadline
  if [ -n "${REGISTRATIONS_OUT:-}" ]; then
    jq -n -c --arg marker "$marker" --arg time "$(utc_now)" '{type: "register", marker: $marker,
      time: $time, sample_uuid: null, eval_id: null, run_id: null, epoch: null, span_id: null,
      agent_span_id: null, sandbox: "docker", project: null, service: null, exec_path: "api"}' \
      >>"$REGISTRATIONS_OUT"
  fi
  body="$(jq -n --arg marker "$marker" --argjson cmd "$cmd" \
    '{Cmd: $cmd, Env: ["INSPECT_EXEC_ID=\($marker)"], AttachStdout: false, AttachStderr: false}')"
  exec_id="$(api POST "/containers/$container/exec" "$body" | jq -r .Id)"
  api POST "/exec/$exec_id/start" '{"Detach": true}' >/dev/null
  deadline=$((SECONDS + EXEC_TIMEOUT_SECONDS))
  while true; do
    inspect="$(api GET "/exec/$exec_id/json")"
    if [ "$(jq -r .Running <<<"$inspect")" = "false" ] || [ "$SECONDS" -ge "$deadline" ]; then
      break
    fi
    sleep 0.2
  done
  if [ -n "${REGISTRATIONS_OUT:-}" ]; then
    jq -c --arg marker "$marker" --arg time "$(utc_now)" --arg container "$container" \
      '{type: "exec_finished", marker: $marker, time: $time, exit_code: .ExitCode, pid: .Pid,
        exec_id: .ID, container_id: $container, error: null}' <<<"$inspect" >>"$REGISTRATIONS_OUT"
  fi
  jq -c '{ExecId: .ID, Pid, ExitCode, Running}' <<<"$inspect"
}

# Log lines can be partial while Tetragon writes, so unparseable lines are skipped.
# Tetragon truncates process.docker, so it is matched as a prefix of the container ID.
# protojson timestamps have 0, 3, 6 or 9 fractional digits; ts_key pads them to 9 so they sort as strings.
JQ_DEFS=$(cat <<'EOF'
def ev: to_entries | map(select(.value | type == "object" and has("process"))) | .[0].value;
def kind: to_entries | map(select(.value | type == "object" and has("process"))) | .[0].key;
def marker_of: [(.environment_variables[]? | select(.Key == "INSPECT_EXEC_ID") | .Value)] | first // "";
def in_containers($id): ($id // "") as $id | $id != "" and any($containers[]; startswith($id));
def is_relevant:
  (ev | .process | marker_of) as $m | ($m != "" and ($markers | index($m)))
    or in_containers(ev | .process.docker) or in_containers(ev | .parent.docker);
def relevant: fromjson? | select(is_relevant);
def ts_key($t):
  $t | capture("^(?<s>[^.Z]+)(\\.(?<f>[0-9]+))?Z$") | .s + "." + ((.f // "") + "000000000")[0:9];
def short_id: if . == null or . == "" then "-" else (@base64d | split(":") | .[1:] | join(":")) end;
def outside_parent:
  (.parent.docker // "") == ""
  and ((.parent.binary // "") | test("(^|/)runc$|containerd-shim"));
EOF
)

# Usage: spike_jq PROGRAM MARKERS_JSON CONTAINERS_JSON [jq options and files...]
spike_jq() {
  local program="$1" markers="$2" containers="$3"
  shift 3
  jq --argjson markers "$markers" --argjson containers "$containers" "$JQ_DEFS $program" "$@"
}

log_since_start() {
  local file files=() started=0
  mapfile -t files < <(find "$(dirname "$LOG_FILE")" -maxdepth 1 -name 'tetragon-*.log' | sort)
  files+=("$LOG_FILE")
  for file in "${files[@]}"; do
    if [ "$started" -eq 1 ]; then
      cat "$file"
    elif [ "$(stat -c %i "$file")" = "$LOG_START_INODE" ]; then
      started=1
      tail -c "+$((LOG_START_BYTES + 1))" "$file"
    fi
  done
  if [ "$started" -eq 0 ]; then
    echo "The log file from the start of the run was rotated away; events are missing." >&2
    cat "$LOG_FILE"
  fi
}

# Usage: capture_events OUT_FILE MARKERS_JSON CONTAINERS_JSON
# Waits until no new relevant events arrive for 3 seconds (at most 30), then writes them to OUT_FILE.
capture_events() {
  local out="$1" markers="$2" containers="$3"
  local count previous=-1 stable=0 deadline=$((SECONDS + 30))
  while [ "$SECONDS" -lt "$deadline" ]; do
    count="$(log_since_start | spike_jq relevant "$markers" "$containers" -R -c | wc -l)"
    if [ "$count" -eq "$previous" ] && [ "$count" -gt 0 ]; then
      stable=$((stable + 1))
      [ "$stable" -ge 3 ] && break
    else
      stable=0
    fi
    previous="$count"
    sleep 1
  done
  mkdir -p "$(dirname "$out")"
  log_since_start | spike_jq relevant "$markers" "$containers" -R -c >"$out"
  echo "Wrote $(wc -l <"$out") events to $out"
}

# Usage: summarize EVENTS_FILE [MARKERS_JSON]
# One line per event, ordered by event time. Markers are shown by their index in MARKERS_JSON.
summarize() {
  local file="$1" markers="${2:-[]}"
  spike_jq '
    sort_by(ts_key(.time))[]
    | kind as $k | ev as $e
    | ($e.process | marker_of) as $m
    | [
        ($k | sub("^process_"; "")),
        "pid=\($e.process.pid)",
        "binary=\($e.process.binary)",
        "args=\($e.process.arguments // "" | .[0:40])",
        "parent=\($e.parent.pid // "-")/\($e.parent.binary // "-")",
        "parent.docker=\($e.parent.docker // "" | if . == "" then "-" else .[0:12] end)",
        "docker=\($e.process.docker // "" | if . == "" then "-" else .[0:12] end)",
        "marker=\(if $m == "" then "-" else ($markers | index($m) // "other") end)",
        "exec_id=\($e.process.exec_id | short_id)",
        "parent_exec_id=\($e.process.parent_exec_id | short_id)",
        "start=\($e.process.start_time[11:])"
      ]
      + (if $k == "process_kprobe" then
           ["fn=\($e.function_name)", "args=\($e.args | tojson)", "action=\($e.action // "")"]
         else [] end)
      + (if $k == "process_exit" then ["status=\($e.status // 0)", "signal=\($e.signal // "")"] else [] end)
    | join(" ")
  ' "$markers" '[]' -s -r "$file"
}

# Usage: assess EVENTS_FILE MARKER CONTAINER_ID PID
# Applies the root acceptance rules to the exec events with MARKER: 6.6 accepts the earliest
# process_exec (by start_time) whose parent is outside the container; 6.7 accepts the earliest
# with process.pid equal to the exec's Pid. Prints both choices, the other outside-parent execs, and
# for the other execs with MARKER, whether their parent_exec_id chain reaches the 6.7 root. Exit events
# with no matching exec event (a fork without execve) are listed the same way.
assess() {
  local file="$1" marker="$2" container="$3" pid="$4"
  spike_jq '
    . as $all
    | (map(.process_exec // .process_exit // empty | .process | {key: .exec_id, value: .parent_exec_id})
      | from_entries) as $up
    | (map(.process_exec.process.exec_id // empty) | map({key: ., value: true}) | from_entries) as $exec_ids
    | def reaches($root): if . == $root then true elif . == null or $up[.] == null then false
        else ($up[.] | reaches($root)) end;
    [ .[] | select(.process_exec) | .process_exec
      | select((.process | marker_of) == $markers[0] and in_containers(.process.docker)) ]
    | sort_by(ts_key(.process.start_time)) as $execs
    | ($execs | map(select(outside_parent))) as $outside
    | ($execs | map(select(.process.pid == ($pid | tonumber))) | first) as $root
    | def show: if . == null then "none" else "pid=\(.process.pid) binary=\(.process.binary) exec_id=\(.process.exec_id | short_id) parent=\(.parent.pid)/\(.parent.binary)" end;
    "  execs with the marker: \($execs | length); with a parent outside the container: \($outside | length)",
    "  6.6 accepts: \($outside | first | show)",
    "  6.7 accepts (pid \($pid)): \($root | show)",
    ($outside[1:][] | "  outside-parent exec flagged as a later use of the marker: \(show)"),
    ($execs[] | select(.process.exec_id != $root.process.exec_id)
      | "  descendant \(show) linked to the 6.7 root: \(if $root != null and (.process.exec_id | reaches($root.process.exec_id)) then "yes" else "no" end)"),
    ($all | map(select(.process_exit) | .process_exit
        | select((.process | marker_of) == $markers[0] and in_containers(.process.docker))
        | .process.exec_id as $id | select($exec_ids | has($id) | not))[]
      | "  exit without exec \(show) status=\(.status // 0) signal=\(.signal // "-") linked to the 6.7 root: \(if $root != null and (.process.parent_exec_id | reaches($root.process.exec_id)) then "yes" else "no" end)")
  ' "[\"$marker\"]" "[\"$container\"]" --arg pid "$pid" -s -r "$file"
}
