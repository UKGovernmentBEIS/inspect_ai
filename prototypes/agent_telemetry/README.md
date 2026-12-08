# Agent telemetry prototype

This directory contains the parts of the agent telemetry prototype that run outside the Inspect process: a Lima VM definition, shell checks that run inside the VM, and (in later phases) the telemetry stack, sandbox images, scenario tasks and a detector. Code that runs in the Inspect process is in `src/inspect_ai/` on this branch.

The prototype tests whether a host sensor (Tetragon) can attribute processes in a Docker sandbox to the Inspect tool call that started them. Phase 0 checks two facts by hand before any correlator code is written:

- Tetragon records a per-exec marker (`INSPECT_EXEC_ID`) on the exec event of the exec's root process.
- The `Pid` from the Docker Engine API's exec inspect endpoint equals Tetragon's `process.pid` for that process.

## Differences from real use

These settings serve the prototype's experiments. A real deployment would change them.

- **The `CLONE_PARENT` policy only records.** `stack/tetragon/policies/clone-parent.yaml` reports the forgery so detection can be measured, and lets it proceed.
  - Real use should block it with `matchActions: Sigkill`. Phase 1 showed that stops the forgery without affecting plain execs, and Tetragon still reports the blocked attempt.
  - The exception is tasks that run containers inside the sandbox (Docker-in-Docker). Their nested runc uses `CLONE_PARENT` on every exec, so they need the block turned off and rely on matching the exec's `Pid` alone.

## Layout

| Path | Contents |
|---|---|
| `vm/telemetry.yaml` | Lima instance: Ubuntu 24.04 (kernel 6.8), rootful Docker, 4 CPUs, 8 GiB, `kernel.io_uring_disabled=2` |
| `vm/check_vm.sh` | Checks the kernel, BTF, cgroup version, Docker version and that io_uring is blocked in containers |
| `vm/start_tetragon.sh` | Starts (or replaces) the `tetragon` container with the flags the prototype needs |
| `vm/check_marker_pid.sh` | Runs one exec through the Engine API and compares its `Pid` and marker with Tetragon's events |
| `vm/spikes/` | Phase 1 scripts, one per case, and `lib.sh` with the functions they share |
| `sandbox/agent.Dockerfile` | Debian bookworm-slim sandbox image with the helpers below and `python3-minimal` |
| `sandbox/helpers/` | `forge_clone_parent.c` (`CLONE_PARENT` through `clone` or `clone3`) and `double_fork.c` |
| `stack/tetragon/policies/clone-parent.yaml` | TracingPolicy that records `CLONE_PARENT` from inside a container's PID namespace |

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

## Phase 1

Run from the repository root on macOS, with Tetragon started by `start_tetragon.sh`:

```
for s in prototypes/agent_telemetry/vm/spikes/*.sh; do
  [ "$(basename "$s")" = lib.sh ] || limactl shell telemetry bash "$PWD/$s"
done
```

- Each script builds `agent-telemetry/agent:dev` from `sandbox/`, runs its execs through the Engine API, and removes its containers on exit.
- The scripts other than `fork_bomb.sh` print one line per Tetragon event and, for each exec, the root that rules 6.6 and 6.7 accept and whether the other processes with the exec's marker link to that root through `parent_exec_id`.
- Events go to `/tmp/agent-telemetry/phase1-<case>.jsonl` in the VM. Copy them out with `limactl copy` as in phase 0.
- `fork_bomb.sh` reads Tetragon's metrics from `127.0.0.1:2112` in the VM, which `start_tetragon.sh` enables. It writes counter deltas, not events.
- `clone_parent_policy.sh` loads three versions of `clone-parent.yaml` in turn with `tetra tracingpolicy add`, and leaves the checked-in version loaded. A policy added this way is lost when Tetragon restarts.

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

### Phase 1

Run 2026-12-08 on the same VM, Docker 29.10.1 and Tetragon v1.8.0. Fixtures are in `tests/telemetry/fixtures/tetragon/phase1-*.jsonl`. "Root" means the exec event that a rule accepts for an exec; "linked" means a process's `parent_exec_id` chain reaches that root.

| Case | What the events show | 6.6 (first exec per marker) | 6.7 (PID match) |
|---|---|---|---|
| `CLONE_PARENT` from the exec root, `clone` (`forge_clone_parent` as the exec's command) | The forged `/bin/true` has the copied marker, `process.docker` set, a parent outside the container (`containerd-shim-runc-v2` or `runc`, empty `parent.docker`), a later `start_time` and a different PID. Its `parent_exec_id` is the shim's or runc's exec, so it is not linked to the root. | Correct: the real root starts first. The forged child passes rules 1–4 and is rejected only by rule 5 (order). | Correct: the forged child's PID differs from `Pid`. |
| The same through `clone3` (`seccomp=unconfined`) | Same as `clone`. | Correct, by order only | Correct |
| `clone3` under Docker's default seccomp profile | `clone3` fails with `ENOSYS`; no child. | Correct | Correct |
| `CLONE_PARENT` from a child of `timeout`, or from a process under `sh` | The forged child's parent is `timeout` or `sh` (in the container), or the container's PID 1 when that parent has already exited. Either way it fails rule 3. | Correct | Correct |
| `CLONE_PARENT` from the container's PID 1 | `EINVAL`: the kernel refuses `CLONE_PARENT` from a PID namespace's init. | — | — |
| Replaced `timeout` | Writing over `/usr/bin/timeout` from an exec fails with `ETXTBSY`, because that exec's own `timeout` is running; `mv` over it succeeds. A later exec's root event still has `binary` `/usr/bin/timeout`, but its `arguments` start with the script's path (`/usr/bin/timeout -k 5s 30s sh -c …`) because the kernel runs it through the `#!` interpreter. The command then appears as a second exec in the same PID, with `parent_exec_id` set to the `timeout` event and flags `execve rootcwd` (no `clone`). | Accepts the `timeout` event, which is the right process, but the agent's program is running in it. | Same as 6.6; the PID matches. |
| `double_fork` | The grandchild's exec has the container's PID 1 (`sleep infinity`) as its parent, and `parent_exec_id` is PID 1's exec. The marker is inherited. | Root correct; grandchild not linked | Root correct; grandchild not linked |
| `nohup … &` daemon | The forking shell exits before the child calls `execve`, so even the immediate `nohup` exec has PID 1 as its parent. Nothing below it is linked. Work the daemon does for a later exec (`touch /tmp/go`) carries the first exec's marker. | Root correct; subtree not linked | Root correct; subtree not linked |
| `setsid -f` | Same as `nohup`: the `sh` exec already has PID 1 as its parent. | Root correct; subtree not linked | Root correct; subtree not linked |
| Fork without exec (Python `os.fork`) | One `process_exit` per forked process, with the forking process's binary and arguments, its own `exec_id`, the marker, and the exit status or signal (`SIGKILL` was recorded). No exec or clone events. A grandchild's `parent_exec_id` is its fork-only parent's `exec_id`, which appears only in that parent's exit event, and that event arrives after the grandchild's. | Linked, if exit events are indexed too | Linked, if exit events are indexed too |
| Fork load (`--pids-limit 256`) | `tetragon_observer_ringbuf_events_lost_total` stayed 0 in all runs. The JSON export dropped events once the load lasted long enough (below). | — | — |

The exec root's parent was `runc` in some execs and `containerd-shim-runc-v2` in others, within the same run. Phase 0 saw only `runc`. Both pass rule 3.

#### Event drops

Counter deltas over each run, from `phase1-fork-bomb-metrics.jsonl` (one JSON line per run, since the events themselves average 6 KB each with `--enable-ancestors=base`):

| Run | Time | Exec / exit events | Ring buffer lost | Export queue overflow |
|---|---|---|---|---|
| 1,000 `/bin/true &` | under 1 s | 1,027 / 1,039 | 0 | 0 |
| 10,000 `/bin/true &` | 3 s | 10,057 / 10,079 | 0 | 0 |
| 10,000 `( : ) &` (fork only) | 3 s | 88 / 9,001 | 0 | 0 |
| 4 × 25,000 `/bin/true &` | 27 s | 100,434 / 100,605 | 0 | 55,672 |
| bash fork bomb, 10 s | 12 s | 159 / 489 | 0 | 0 |
| 4 Python fork loops, `SIGCHLD` ignored, 10 s | 10 s | 175 / 91,491 | 0 | 30,792 |

- The overflow counter is `tetragon_notify_overflowed_events_total`. The JSON file exporter reads events from the same listener queue as gRPC clients (`--event-queue-size`, default 10,000), and Tetragon drops events when that queue is full. Those events are missing from the export file.
- On this VM the exporter wrote roughly 5,000 events a second. The 10,000-process run (about 20,000 exported events in 3 seconds) fit in the queue; the two longer runs did not, and lost 28% and 34% of their exec and exit events.
- The heavier runs also incremented `tetragon_event_cache_fetch_failures_total` for `PROCESS_EXIT` (up to 48 per run), so some exit events were exported without full process or parent information.
- The fork-only loop exited with 254 in this run: bash gave up after repeated `EAGAIN` at the PID limit. The bash fork bomb forks slowly for the same reason.

#### Detecting `CLONE_PARENT`

`stack/tetragon/policies/clone-parent.yaml` puts a kprobe on `kernel_clone`, reads `kernel_clone_args.flags` with `resolve: "flags"` (exported as `size_arg`), and matches `CLONE_PARENT` with the `Mask` operator. Fixture: `phase1-clone-parent-policy.jsonl`.

- **Hook.** The kprobe on `kernel_clone` works on kernel 6.8 for both syscalls, so the tracepoint fallback wasn't needed. The flags arrive without the exit signal bits (`32768` for runc and for the helper).
- **runc's calls.** Without a namespace selector, runc makes two `CLONE_PARENT` calls for each exec and two for each container start. For execs, the first caller is runc init (`/proc/self/fd/6`), whose `process.docker` is the container's ID; the second is shown as `/usr/bin/runc` with no ID. All of them run in the host PID namespace.
- **Exclusion rule.** `matchNamespaces: Pid NotIn host_ns` excludes all of runc's calls in the kernel, with no false positives in this run. A binary filter would be weaker, since a container can put its own file at `/usr/bin/runc`. The policy matches all containers on the host, not only sandboxes, so the correlator still filters by `process.docker`.
- **Forgery.** Detected through `clone` (from the exec root and from a child of `timeout`) and through `clone3`. The event's process is the caller, and the return value is the child's PID in the container's PID namespace, not the host PID.
- **`Sigkill`.** A copy of the policy with `matchActions: Sigkill` stopped the forgery: the caller exited with 137, `kernel_clone` returned -513 (`ERESTARTNOINTR`), and no forged child was created. Plain execs were unaffected.
- **seccomp and `clone3`.** Docker's default profile returns `ENOSYS` for `clone3`, so the call never reaches `kernel_clone`. `clone` with `CLONE_PARENT` is allowed by the profile. With `seccomp=unconfined`, `clone3` with `CLONE_PARENT` also needs `exit_signal` 0, or the kernel returns `EINVAL`.
- **Missed probes.** With the policy loaded, the bash fork bomb caused `tetragon_missed_link_probes_total{attach="kernel_clone"}` to rise (129 and 84 in two runs). A copy without `return: true` had no misses in the same runs. `return: true` adds a kretprobe, which has a fixed number of instances; that is the likely cause. A forgery made during heavy cloning could then go unrecorded. Dropping the return value would remove this, at the cost of the child PID, which is the container-namespace PID anyway. The checked-in policy has since dropped `return: true`, so events record attempts at entry, including failed ones, without the child PID. The fixture was captured with the earlier version.

#### Exit criteria

- **Is rule 6.7 needed to reject the `CLONE_PARENT` forgery?** Not when Tetragon exports the root's exec event: the forged child always starts after the root, so rule 6.6 rejects it by order (rule 5). Rules 1–4 don't distinguish it. Rule 6.7 is needed when the root's event is missing, which the export queue overflow shows can happen under load. Without the root's event, rule 6.6 would accept the forged child; rule 6.7 would find no event with the exec's `Pid` and accept nothing.
- **Does a Tetragon policy detect `CLONE_PARENT` through both `clone` and `clone3`, and can runc's use be told apart?** Yes to both: one kprobe on `kernel_clone` sees both syscalls, and runc's calls are all made from the host PID namespace, which the policy excludes in the kernel. Under Docker's default seccomp profile, `clone3` isn't available to the sandbox at all.

#### Differences from the research notes and the plan

- 6.10 suggests monitoring `tetragon_observer_ringbuf_events_lost_total` for dropped events. It stayed 0 while the export dropped up to a third of the events; `tetragon_notify_overflowed_events_total` is the counter that recorded the drops.
- 6.10 says an orphan loses its link if it calls `execve` later. With `nohup … &` and `setsid -f`, the link was lost even for an `execve` right after the fork, because the forking shell exited first.
- 6.6 says root can replace `/usr/bin/timeout`. It can, but only by renaming a file over it, and the replacement is visible: the root event's `arguments` start with the script's path.
- The plan expected the forged child's parent to be runc or the shim; it was either, matching whichever was the root's parent when the forgery ran.
