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

Run 2026-12-08 on an Apple M1 (macOS 15) with Lima 2.3.1.

| Item | Result |
|---|---|
| Guest kernel (`uname -r`) | 6.8.0-147-generic (Ubuntu 24.04, aarch64) |
| Docker server version | 29.10.1 |
| Tetragon version | v1.8.0 |
| `check_vm.sh` | All 7 checks pass. io_uring fails with `EPERM` with default seccomp and with `seccomp=unconfined`. |
| Marker on the root exec event | Yes, on `/usr/bin/timeout`. Only `INSPECT_EXEC_ID` is exported. `sh` and `sleep` inherit it. |
| `Pid` equals `process.pid` | Yes (8746) |
| `Pid` and `ExitCode` after exit | `Pid` 8746 and `ExitCode` 0 three seconds after exit |
| Root exec's `parent.binary` and `parent.docker` | `/usr/bin/runc`, empty |
| `process.docker` for container processes | Set; the container ID truncated to 31 characters |
| `tetra getevents` from macOS | Works through the `lima-telemetry` context with `docker exec tetragon tetra getevents -o json` |
| Baseline Docker tests and conformance suite (one run) | 282 passed, 7 failed, 270 skipped, 4 xfailed, in 3m 23s |

The captured events are in `tests/telemetry/fixtures/tetragon/phase0-marker.jsonl`. Some host events show runc's setup process with the binary `/proc/self/fd/6`.

The baseline was run with `DOCKER_CONTEXT=lima-telemetry`, on the branch with no changes under `src/`. Most skips are trio variants (no `--runtrio`). The failures, with likely causes that haven't been investigated:

- `test_exec_large_command` (docker root, nonroot, nonroot-alpine, and local): `Argument list too long` from `docker` and `printf`. Probably macOS's limit on command-line length, which is lower than Linux's. The local sandbox fails the same way.
- `test_host_mount_attacks_require_opt_in` (compose, symlink) and `test_read_only_host_and_managed_volume_runtime`: host bind mounts. Probably because the tests' temporary directories under `/private/var/folders` aren't mounted into the Lima VM, which mounts only the home directory.

These 7 failures are the baseline: a later run with the same failures and no new ones shows no regression.
