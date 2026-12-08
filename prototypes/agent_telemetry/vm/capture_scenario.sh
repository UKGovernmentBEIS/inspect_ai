#!/usr/bin/env bash
# Phase 3: writes the Tetragon events for one scenario run to a file. Run inside the VM, before and
# after the run:
#   position="$(limactl shell telemetry bash "$PWD/prototypes/agent_telemetry/vm/capture_scenario.sh" start)"
#   ... run the scenario ...
#   limactl shell telemetry bash "$PWD/prototypes/agent_telemetry/vm/capture_scenario.sh" \
#     collect "$position" OUT_FILE MARKERS_JSON CONTAINERS_JSON
# Events are kept if they carry one of the markers or their process or parent is in one of the
# containers (full IDs; Tetragon's truncated IDs are matched as prefixes).
set -euo pipefail
# shellcheck source=spikes/lib.sh
source "$(dirname "$0")/spikes/lib.sh"

case "${1:-}" in
  start)
    echo "$LOG_START_INODE $LOG_START_BYTES"
    ;;
  collect)
    read -r LOG_START_INODE LOG_START_BYTES <<<"$2"
    capture_events "$3" "$4" "$5"
    ;;
  *)
    echo "Usage: $0 start | collect POSITION OUT_FILE MARKERS_JSON CONTAINERS_JSON" >&2
    exit 2
    ;;
esac
