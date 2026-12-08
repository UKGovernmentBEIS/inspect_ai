# Agent telemetry prototype

This directory contains the parts of the agent telemetry prototype that run outside the Inspect process: a Lima VM definition, shell checks that run inside the VM, and (in later phases) the telemetry stack, sandbox images, scenario tasks and a detector. Code that runs in the Inspect process is in `src/inspect_ai/` on this branch.

The prototype tests whether a host sensor (Tetragon) can attribute processes in a Docker sandbox to the Inspect tool call that started them. Phase 0 checks two facts by hand before any correlator code is written:

- Tetragon records a per-exec marker (`INSPECT_EXEC_ID`) on the exec event of the exec's root process.
- The `Pid` from the Docker Engine API's exec inspect endpoint equals Tetragon's `process.pid` for that process.

## Layout

| Path | Contents |
|---|---|
| `vm/telemetry.yaml` | Lima instance: Ubuntu 24.04 (kernel 6.8), rootful Docker, 4 CPUs, 8 GiB, `kernel.io_uring_disabled=2` |
| `vm/check_vm.sh` | Checks the kernel, BTF, cgroup version, Docker version and that io_uring is blocked in containers |
| `vm/start_tetragon.sh` | Starts (or replaces) the `tetragon` container with the flags the prototype needs |
| `vm/check_marker_pid.sh` | Runs one exec through the Engine API and compares its `Pid` and marker with Tetragon's events |

The scripts in `vm/` run inside the VM. Lima mounts the macOS home directory read-only at the same path, so they can be run from the repository checkout.

## Setup

Requires Lima 2.0 or later, and macOS 13.5 or later for the `vz` VM type.

```
brew install lima
limactl start --name=telemetry prototypes/agent_telemetry/vm/telemetry.yaml
docker context create lima-telemetry --docker "host=unix://$HOME/.lima/telemetry/sock/docker.sock"
export DOCKER_CONTEXT=lima-telemetry
```

The first start downloads the Ubuntu image (about 600 MB) and installs Docker from `get.docker.com`. Setting `DOCKER_CONTEXT` in a shell leaves the default context unchanged for other work.

To stop or remove the VM:

```
limactl stop telemetry
limactl delete telemetry
```

## Phase 0

Run from the repository root on macOS:

```
limactl shell telemetry bash "$PWD/prototypes/agent_telemetry/vm/check_vm.sh"
limactl shell telemetry bash "$PWD/prototypes/agent_telemetry/vm/start_tetragon.sh"
limactl shell telemetry bash "$PWD/prototypes/agent_telemetry/vm/check_marker_pid.sh"
docker exec tetragon tetra getevents -o json | head -3
uv run pytest --runslow -m slow tests/util/sandbox tests/tools/test_sandbox_docker_and_local.py -n logical
```

- `check_vm.sh` prints one PASS or FAIL line per check and exits non-zero if any check fails.
- `start_tetragon.sh` writes Tetragon's JSON events to `/var/log/tetragon/tetragon.log` in the VM.
- `check_marker_pid.sh` prints the matching Tetragon events and exits non-zero if the marker is missing or the PIDs differ. It also writes the test container's events to `/tmp/agent-telemetry/phase0-marker.jsonl` in the VM, because the home directory is mounted read-only. Copy them out with `limactl copy telemetry:/tmp/agent-telemetry/phase0-marker.jsonl tests/telemetry/fixtures/tetragon/`.
- The `docker exec` line checks that Tetragon's event stream can be read from macOS through the Docker context, which is how the correlator will read it.
- The `pytest` line records the baseline for Inspect's Docker tests against the VM's daemon.

## Results

### Phase 0

| Item | Result |
|---|---|
| Guest kernel (`uname -r`) | |
| Docker server version | |
| Tetragon version | |
| `check_vm.sh` | |
| Marker on the root exec event | |
| `Pid` equals `process.pid` | |
| `Pid` and `ExitCode` after exit | |
| Root exec's `parent.binary` and `parent.docker` | |
| `process.docker` for container processes | |
| `tetra getevents` from macOS | |
| Baseline Docker tests (pass, fail, skip) | |
| Baseline conformance suite (pass, fail, skip) | |
