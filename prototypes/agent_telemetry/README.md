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
| `vm/start_tetragon.sh` | Starts the stack's `tetragon` service, replacing a standalone `tetragon` container from before phase 6a |
| `vm/check_marker_pid.sh` | Runs one exec through the Engine API and compares its `Pid` and marker with Tetragon's events |
| `vm/spikes/` | Phase 1 scripts, one per case, and `lib.sh` with the functions they share |
| `vm/capture_scenario.sh` | Phase 3: writes the Tetragon events for one scenario run's markers and containers to a file |
| `sandbox/agent.Dockerfile` | Debian bookworm-slim sandbox image with the helpers below, Python with pip, and curl |
| `sandbox/helpers/` | `forge_clone_parent.c` (`CLONE_PARENT` through `clone` or `clone3`) and `double_fork.c` |
| `stack/tetragon/policies/clone-parent.yaml` | TracingPolicy that records `CLONE_PARENT` from inside a container's PID namespace |
| `stack/compose.yaml` | Tetragon (phase 6a), the OTel Collector and Jaeger, with ports published on the Docker host's loopback |
| `stack/collector.yaml` | Collector pipelines: OTLP in; traces to Jaeger; traces and log records to the debug log and `/data/otel.jsonl`; Tetragon's JSON export, read by a filelog receiver, to `/data/tetragon.jsonl` |
| `bench/exec_time.py` | Phase 2 benchmark: per-exec time of the Docker provider's CLI and Engine API exec paths |
| `tasks/scenarios.py` | Phase 3: mockllm scenario tasks with scripted `bash` calls |
| `tasks/compose.yaml` | The scenarios' sandbox: the agent image, built on the Docker host, on a normal network |
| `tasks/capture_fixtures.sh` | Phase 3: runs scenarios while Tetragon records and saves fixtures for phase 4 |
| `tasks/summarize_log.py` | JSON summary of a scenario log's IDs, span tree, tool calls and sandbox execs |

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
- The scripts that run execs also write `phase1-<case>-registrations.jsonl`: a `register` and an `exec_finished` record per exec in the format of Inspect's registrations, with the exec's `Pid` and container ID and no sample. The times are the VM's clock.
- `fork_bomb.sh` reads Tetragon's metrics from `127.0.0.1:2112` in the VM, which `start_tetragon.sh` enables. It writes counter deltas, not events.
- `clone_parent_policy.sh` loads three versions of `clone-parent.yaml` in turn with `tetra tracingpolicy add`, and leaves the checked-in version loaded. A policy added this way is lost when Tetragon restarts.

## Phase 2

Phase 2 adds a second exec path to Inspect's Docker provider, in `src/inspect_ai/util/_sandbox/docker/_engine_api.py`. `INSPECT_DOCKER_EXEC=api` selects it; `cli` (the default) keeps `docker compose exec`. Run from the repository root on macOS:

```
uv run pytest tests/util/sandbox -k engine_api                    # unit tests, no Docker needed
export DOCKER_CONTEXT=lima-telemetry
uv run pytest --runslow -m slow tests/util/sandbox tests/tools/test_sandbox_docker_and_local.py -n logical
INSPECT_DOCKER_EXEC=api uv run pytest --runslow -m slow tests/util/sandbox tests/tools/test_sandbox_docker_and_local.py -n logical
uv run pytest --runslow --runtrio -m slow tests/tools/test_sandbox_docker_and_local.py -k api -n logical
uv run python prototypes/agent_telemetry/bench/exec_time.py --execs 200
```

- The conformance suite has an `-api` copy of each Docker configuration (`docker-root-api`, `docker-nonroot-api`, `docker-nonroot-alpine-api`), and the slow exec tests in `test_sandbox_timeout.py`, `test_privileged.py` and `test_sandbox_exec_failure_classification.py` run once per path (`exec-cli`, `exec-api`). So the first `pytest` line covers both paths, and the second runs everything on the API path.
- The benchmark starts one sandbox and runs `true` N times on each path, one at a time and then with 8 in flight. `--timeout 30` adds the in-container `timeout` wrapper; `--backend trio` runs it under trio.

## Phase 3

Phase 3 adds exec telemetry to the Docker provider and scenario tasks that exercise it. Run from the repository root on macOS:

```
uv run pytest tests/telemetry                                       # unit tests, no Docker needed
export DOCKER_CONTEXT=lima-telemetry
uv run pytest --runslow -m slow tests/telemetry -n 4                # scenarios on both exec paths
INSPECT_AGENT_TELEMETRY=1 INSPECT_DOCKER_EXEC=api INSPECT_EXEC_REGISTRATIONS=/tmp/registrations.jsonl \
  uv run inspect eval prototypes/agent_telemetry/tasks/scenarios.py@hello
bash prototypes/agent_telemetry/tasks/capture_fixtures.sh [SCENARIO...]   # Tetragon running
```

- Exec telemetry is off unless `INSPECT_AGENT_TELEMETRY` is `1`, `true` or `yes`: without it, execs get no marker or `TRACEPARENT`, `compose up` gets no labels override, sandbox events get no metadata, and `INSPECT_EXEC_REGISTRATIONS` set without it stops the run at startup (phase 6a; it was a one-time warning). The scenario tests and `capture_fixtures.sh` turn it on.
- The scenarios' compose file builds `agent-telemetry/agent:dev` from `sandbox/` on the Docker host when the task starts, so the image doesn't have to be built beforehand.
- `capture_fixtures.sh` writes to `tests/telemetry/fixtures/scenarios/<name>/`. It records the Tetragon log position in the VM before each run, then collects the events with the run's markers or in its containers once no new ones arrive for 3 seconds.

## Phase 4

Phase 4 adds the correlator in `src/inspect_ai/_telemetry/correlator/` and runs it offline over the fixtures. Run from the repository root on macOS:

```
uv run pytest tests/telemetry -k correlat
uv run python -m inspect_ai._telemetry.correlator offline \
    --tetragon tests/telemetry/fixtures/scenarios/forge/tetragon.jsonl \
    --registrations tests/telemetry/fixtures/scenarios/forge/registrations.jsonl \
  | jq -c '{bin: .process.binary, a: .["inspect.attribution"]}'
```

- The command writes one JSON record per Tetragon event to stdout (or `--output`), then one `inspect_root_missing` record per registered exec without a root, and a summary table to stderr.
- `--labels` takes `docker inspect` output for the sample containers. CLI-path registrations need it, since they have no container ID.
- `--clock-offset` and `--clock-tolerance` (seconds) set the time window of rules 6.6, which apply only to execs without a PID.

## Phase 5

Phase 5 adds an OTel exporter in `src/inspect_ai/_telemetry/otel/` and the collector and Jaeger stack. Run from the repository root on macOS:

```
uv sync --locked --extra telemetry     # the dev extra also includes the exporter
uv run pytest tests/telemetry -k otel
uv run pytest tests/telemetry -k otel --runtrio
export DOCKER_CONTEXT=lima-telemetry
docker compose -f prototypes/agent_telemetry/stack/compose.yaml up -d
INSPECT_OTEL_ENABLED=1 OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:4318 \
  uv run python .by-planning/scripts/ontology_demo.py
INSPECT_AGENT_TELEMETRY=1 INSPECT_DOCKER_EXEC=api INSPECT_OTEL_ENABLED=1 OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:4318 \
  uv run inspect eval prototypes/agent_telemetry/tasks/scenarios.py@hello
open http://localhost:16686
```

- `INSPECT_OTEL_ENABLED` (`1`, `true` or `yes`) turns the exporter on. It needs the `telemetry` extra (`opentelemetry-sdk` and `opentelemetry-exporter-otlp-proto-http`); without it, the setting stops the run at startup with `PrerequisiteError` (phase 6a; it was a one-time warning). The standard `OTEL_EXPORTER_OTLP_*` variables configure the endpoint (default `http://localhost:4318`), `OTEL_SERVICE_NAME` the service (default `inspect_ai`), and `OTEL_INSTRUMENTATION_GENAI_CAPTURE_CONTENT=true` adds messages, tool arguments and results, commands and score explanations.
- Without `INSPECT_AGENT_TELEMETRY`, traces have the model, agent and tool spans but sandbox span events have no `inspect.exec.marker` or `inspect.exec.host_pid`.
- Lima forwards ports that containers publish on the VM's loopback to `127.0.0.1` on macOS, as for Tetragon's 2112; no `portForwards` entry is needed.
- Jaeger 2.23 serves only its v3 API. Search by sample UUID with `query.attributes` as a JSON object:

```
curl -sG localhost:16686/api/v3/traces --data-urlencode query.service_name=inspect_ai \
  --data-urlencode query.start_time_min=2026-12-09T00:00:00Z --data-urlencode query.start_time_max=2026-12-10T00:00:00Z \
  --data-urlencode 'query.attributes={"inspect.sample.uuid":"<uuid>"}'
```

- Log records don't go to Jaeger, which stores only traces. Read them from the collector with `docker compose -f prototypes/agent_telemetry/stack/compose.yaml logs collector` or `... cp collector:/data/otel.jsonl -` (a tar stream).
- To stop the stack: `docker compose -f prototypes/agent_telemetry/stack/compose.yaml down`. Add `-v` to delete the collector's file.

## Phase 6a

Phase 6a runs the correlator as a supervised child process of Inspect and sends attributed processes to the trace while the eval runs. Run from the repository root on macOS:

```
uv run pytest tests/telemetry -k "correlator_live or supervisor"            # unit tests, no Docker needed
uv run pytest tests/telemetry -k "correlator_live or supervisor" --runtrio
export DOCKER_CONTEXT=lima-telemetry
limactl shell telemetry bash "$PWD/prototypes/agent_telemetry/vm/start_tetragon.sh"   # or the whole stack:
docker compose -f prototypes/agent_telemetry/stack/compose.yaml up -d --wait
INSPECT_AGENT_TELEMETRY=1 INSPECT_DOCKER_EXEC=api INSPECT_OTEL_ENABLED=1 INSPECT_CORRELATOR=1 \
  OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:4318 \
  uv run inspect eval prototypes/agent_telemetry/tasks/scenarios.py@pip
uv run pytest --runslow -m slow tests/telemetry -n 6                         # scenarios, live pipeline, kill test
```

- `INSPECT_CORRELATOR` (`1`, `true` or `yes`) starts `python -m inspect_ai._telemetry.correlator live --otlp` for each eval run, before the run's samples start, and stops it at run end. `INSPECT_TETRAGON_SOURCE` is `docker-exec:<container>` (default `docker-exec:tetragon`) or `grpc:<host>:<port>` (a local `tetra` binary is then needed; not tested).
- Settings that are set but can't take effect stop the run with `PrerequisiteError` before any sample starts. See "Startup checks" below.
- Process spans have the same service name as the rest of the trace (`OTEL_SERVICE_NAME` or `inspect_ai`) and are named after the executable (`timeout`, `bash`). The resource attribute `inspect.emitter` is `correlator` for the child's spans and log records and `harness` for the Inspect process's. Search for a sample's trace as in phase 5; the process spans are in the same trace.
- Tetragon is now a service of the stack (`container_name: tetragon`). It loads the policies in `stack/tetragon/policies/` at each start, so `clone-parent` survives restarts, and `start_tetragon.sh` starts that service. The collector reads the JSON export with its filelog receiver and writes it to `/data/tetragon.jsonl`, one OTLP log batch per line, with each export line as a record's `body.stringValue`.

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

### Phase 2

Run 2026-12-08 from macOS against the VM's daemon (Docker 29.10.1) through `DOCKER_CONTEXT=lima-telemetry`, with Tetragon running.

#### How the API path works

- **Setting.** `INSPECT_DOCKER_EXEC` is read from the environment on each exec, as `INSPECT_DOCKER_CLI_CONCURRENCY` is. A value other than `cli` or `api` raises `ValueError`.
- **Endpoint.** `docker context inspect` runs once per combination of `DOCKER_HOST` and `DOCKER_CONTEXT`, so the CLI's rules apply (`DOCKER_HOST` wins over `DOCKER_CONTEXT`). For an endpoint other than `unix://`, or when the command fails, exec uses the CLI, and a debug message is logged once.
- **Transport.** All requests go over `anyio.connect_unix` with a small HTTP/1.1 client, one connection per request: list containers (Compose labels, as `docker compose exec` lists them; cached per environment and looked up again once if the cached container is gone), create the exec, start it with `Upgrade: tcp`, and inspect it after the output ends. Stdin is written alongside the output reader and then half-closed with `send_eof()`. When the output ends, the socket is shut down, so a write the command never reads fails instead of waiting.
- **Results.** Daemon errors become the result `docker compose exec` gives for them: exit code 1 and `Error response from daemon: <message>` on stderr (for example an unknown user, which `write_file` then maps to `SandboxUserUnsupportedError`). An unreachable socket gives the CLI's "Cannot connect" message. A missing, removed or stopped container raises the same `SandboxUnavailableError` as the CLI path and logs the same diagnostics. runc's start failures arrive on stdout with the exit code from `ExecInspect`, as on the CLI path, so `classify_exec_failure` applies unchanged. Failures the daemon did not report (a malformed or cut-off response, an unknown stream type, no exit code) raise `EngineAPIProtocolError` with the container and exec ID.
- **Timeouts, limits, cancellation.** The `/usr/bin/timeout` wrapper, the host timeout (`timeout + 10`) with `compose_command`'s retry schedule, and the per-stream output limit (last 10 MiB kept) are the same as on the CLI path. Cancelling closes the connection; the process keeps running, as with the CLI (#6930).
- **Trace log.** Each API exec is a `Docker exec` trace action with the project, service and command, in place of the CLI's `Subprocess` action.
- **`pid` and `exec_id`** are in `EngineExecResult` only; `ExecResult` is unchanged.

#### Tests

| Run | Passed | Failed | Skipped | xfailed |
|---|---|---|---|---|
| Phase 0 baseline | 282 | 7 | 270 | 4 |
| CLI default, after phase 2 | 441 | 7 | 429 | 6 |
| `INSPECT_DOCKER_EXEC=api` | 444 | 4 | 429 | 6 |
| Conformance suite, trio, `-k api` | 153 | 0 | 157 | 2 |
| Slow exec tests, trio, `-k exec-api` | 2 | 0 | 6 | 0 |

- **CLI default.** The 320 added cases are the API copies; the other 563 match the baseline, with the same 7 failures.
- **API path.** The 4 failures are the 3 host bind-mount tests and `test_exec_large_command[local]`. `test_exec_large_command` passes on all three Docker configurations, because the command goes in the request body and macOS's limit on argument length doesn't apply.
- **Trio.** The skipped cases in the trio rows are the asyncio variants.
- **Unit tests** (`test_docker_engine_api.py`, no Docker): the endpoint parsing and caching, the demultiplexer, the client against a fake daemon on a Unix socket (stdin half-close, chunked responses, errors, a daemon error frame, cancellation closing the connection), and the API branch of `exec` with the client replaced. 64 pass under asyncio and 23 under trio. The non-slow tests in `tests/util/sandbox` also pass with `INSPECT_DOCKER_EXEC=api` set (1,040 passed).
- **PID.** In 50 API execs under each of asyncio and trio, `pid` was non-zero and equal to a second `ExecInspect` made after the exec ended, and so was the exit code.

Tests that stay on the CLI path, because they replace `docker compose exec` or its subprocess or assert on its arguments:

- `test_sandbox_exec_failure_classification.py`: the tests that use `_exec_returning` or `_exec_taking`, and `test_diagnostics_logged_once_per_environment`, `test_silent_success_never_checks_the_container`, `test_empty_cmd_with_timeout_does_not_crash`
- `test_sandbox_timeout.py`: `test_docker_command_deadline_is_distinct`, `test_docker_host_timeout_is_no_response`, `test_docker_non_deadline_exit_is_an_ordinary_result`
- `test_docker_read_file.py`: `test_write_file_commands_run_from_the_root_directory`
- `test_docker_compose_command.py`: all of it (`compose_command` directly, including the retry when the CLI exits before reading stdin, which has no API equivalent)

The API path's versions of the classification, host-timeout and unavailable-container cases are in `test_docker_engine_api.py`.

#### Benchmark

`bench/exec_time.py --execs 200`, `true` in a `python:3.12-bookworm` container:

| Path | One at a time: mean / median / p95 | 8 in flight: mean / p95 | Throughput, 8 in flight |
|---|---|---|---|
| CLI | 84.7 / 81.8 / 94.2 ms | 214.8 / 275.9 ms | 36.6 execs/s |
| API | 19.3 / 18.9 / 21.3 ms | 59.8 / 82.2 ms | 130.8 execs/s |

With `--timeout 30` (the wrapper), and in a run under trio, the means for one exec at a time were within 1.5 ms of these and the means with 8 in flight within 10 ms. The API path is about 4.4 times faster per exec, and the difference is mostly the `docker compose` process that each CLI exec starts.

#### Differences from the plan

- **No httpx.** The plan used httpx for the JSON calls. The same hand-written client serves all of them, which avoids building an httpx client per exec or keeping one tied to an event loop.
- **`docker_endpoint()` returns `str | None`,** and also falls back when `docker context inspect` fails.
- **Daemon errors are returned, not raised,** as the CLI's exit-1 result, since that is what the CLI path gives callers. Only a missing or stopped container, and failures the daemon did not report, raise.
- **`write_file` follows the setting,** because it is built on `exec`. `read_file` (`compose_read_archive`) and the working-directory probe in `sample_init` stay on the CLI.
- **No concurrency limit on API execs.** The `docker-cli` and `subprocesses` limiters apply to CLI processes, and the API path starts none, so `exec`'s `concurrency` argument has no effect on it.
- **The shared fixtures are in `tests/conftest.py`.** A `conftest.py` in `tests/util/sandbox/` makes mypy report a duplicate module. Their parameter ids are `exec-cli` and `exec-api`, because a bare `api` id matches the `api` marker and the test is skipped without `--runapi`.
- **The benchmark is a script** in `bench/`, not a pytest test.

#### Not tested

- The CLI fallback for SSH, TCP and TLS endpoints, beyond unit tests of the parsing.
- Docker Desktop and OrbStack.
- Whether API execs need a concurrency limit under heavy load.
- `make check` passes except for three mypy errors in `tests/checkpoint/test_restore_repo.py` (`os.setxattr` and `os.listxattr` don't exist on macOS). They come from a file this phase didn't change and pass with `--platform linux`.

#### Review fixes

Fixes for a code review of the API path, one commit each:

- **Recreated container.** A cached container ID that the daemon reports as missing or stopped is cleared, the container is looked up once more, and the exec is retried. `SandboxUnavailableError` and its diagnostics follow only if the new lookup also fails. After `docker compose up -d --force-recreate`, API execs now succeed as CLI execs do.
- **`InvalidStateError` from asyncio.** When the output ends, the socket is shut down (`SHUT_WR`, then `SHUT_RD`) instead of cancelling the stdin writer, so a blocked write fails with `EPIPE`. macOS refuses `SHUT_RDWR` after the daemon's EOF, and Linux wakes the writer only once both directions are shut down. 8 MiB of input to `true` no longer logs errors.
- **`InvalidStateError` on cancellation.** A cancellation from another task, such as Inspect cancelling a sample, could log the same error from the stdin writer or the output reader; a timer's cancellation, as from the host timeout, could not. The streams now run shielded, and the cancellation shuts the socket down, with a 2-second backstop. New unit tests cancel 20 execs from another task while the socket is busy and failed before the fix; against Docker, an adaptation of the review's cancel script logged 4 errors in 90 such cancellations before the fix and none after, on asyncio and trio. The conformance suite (`-k api`) and the slow exec tests (`-k exec-api`) give the counts in the table below, and the unit tests now number 85 / 43.
- **Failures the daemon did not report** (a malformed or cut-off response, an unknown stream type, no exit code) raise `EngineAPIProtocolError` with the container and exec ID, instead of becoming an exit-1 result. An error frame in the output stream becomes exit 1 with the CLI's `error from daemon in stream:` wording. A connection reset that ends the output is accepted only if the exec then reports an exit code: Linux reports a reset rather than EOF when the peer closes a Unix socket with unread data, though the daemon was not seen doing so.
- **Non-JSON `docker context inspect` output** falls back to the CLI, logs once at debug level, and is cached.
- **Paused containers.** The lookup lists containers as `docker compose exec` does (no `status` filter, no `all`), so a paused container gives the daemon's "is paused" error with exit code 1 on both paths. With several replicas, both paths use the lowest container number, and the next one when it is stopped.
- **Coverage.** The conformance suite's original Docker configurations are pinned to `cli`. `test_max_exec_output.py`, `test_docker_compose_multiple_services.py` and the Docker tests in `test_tools_bridge.py` (whose sandbox service polls through exec) run once per path.

| Run | Passed | Failed | Skipped | xfailed |
|---|---|---|---|---|
| Slow suite, `-m slow tests/util/sandbox`, conformance, `test_max_exec_output.py` | 442 | 7 | 431 | 6 |
| Conformance suite, trio, `-k api` | 153 | 0 | 157 | 2 |
| Slow exec tests in `tests/util/sandbox`, trio, `-k exec-api` | 2 | 0 | 7 | 0 |
| `test_tools_bridge.py`, slow, both paths | 56 | 0 | 0 | 0 |
| Unit tests (`test_docker_engine_api.py`), asyncio / trio | 81 / 39 | 0 | — | — |

- The 7 failures are the phase 0 baseline: the 3 host bind-mount tests and `test_exec_large_command` on the three CLI Docker configurations and the local sandbox.
- `test_max_exec_output` is marked flaky and skipped by default. Run with `--runflaky`, it failed on both paths in the same way (`log.error` is `None` after 13 minutes each), so the failure doesn't come from the API path.

### Phase 3

Run 2026-12-08 from macOS against the VM's daemon (Docker 29.10.1, Compose 5.1.2) through `DOCKER_CONTEXT=lima-telemetry`, with Tetragon v1.8.0 and the record-only `clone-parent` policy loaded.

#### How exec telemetry works

The new modules are in `src/inspect_ai/_telemetry/`: `_ids.py` (marker, OTel IDs), `_settings.py`, `_context.py` (the Inspect IDs current at an exec), `_registrations.py`, `_labels.py` and `_event_metadata.py`.

- **Marker.** Each Docker exec, on both paths, gets a new 128-bit `INSPECT_EXEC_ID` (32 hex digits). It replaces a value the caller passed. It is always set, like `TRACEPARENT` and the labels; only registrations have a setting.
- **`TRACEPARENT`.** Set when the exec runs in a sample and a span: `00-<trace>-<parent>-01`, where the trace ID is a SHA-256-derived hash of the sample UUID and the parent ID a hash of the sample UUID and the current span ID. A caller's `TRACEPARENT` is kept. In the `hello` scenario the value printed inside the sandbox equals `traceparent(sample UUID, bash tool span)`.
- **Registrations.** With `INSPECT_EXEC_REGISTRATIONS` set to a local path, `exec` appends a `register` record before the command runs (marker, time, sample UUID, eval and run IDs, epoch, span ID, agent span ID, Compose project and service, exec path) and an `exec_finished` record after it returns or raises (time, exit code, and on the API path the host PID, exec ID and container ID; on the CLI path these are `null`). An exec that raises records the exception's class name. Without the setting, both calls return after reading the environment variable. A write error, or a remote path, is logged once per path and the exec goes on.
- **Labels.** `sample_init` puts `inspect.sample_uuid`, `inspect.eval_id`, `inspect.run_id` and `inspect.epoch` on the `ComposeProject`, and `compose_up` passes them to `docker compose -f <config> -f - up` as an override on stdin with a `labels` entry for each service. This works for any compose file, including users' files, which the generated-config route would not cover without Inspect rewriting them. The project's own file, the other commands and their command lines are unchanged, and nothing is written to disk. Compose lists the override as `-` in the project's config files (`<file>,-`), so `inspect sandbox cleanup` drops that entry.
- **Transcript.** `SandboxEnvironmentProxy` puts an empty slot in a context variable around the provider's `exec`; the Docker provider fills in the marker and, on the API path, the PID. The proxy writes them to the `SandboxEvent`'s existing `metadata` as `exec_marker` and `host_pid`. `ExecResult` and the log schema are unchanged, and other providers' events still have no metadata.
- **`current_span_id()` inside `bash()`** is the tool span itself (`name='bash'`, `type='tool'`), a child of the agent span; there is no nested span. Inspect's own identity probe before the first tool call runs through `exec` in the `init` span, with no agent span. The working-directory probe in `sample_init` runs through `compose_exec` directly, so it has no marker or registration and appears in Tetragon's events as an unmarked exec in the container.

#### Tests

| Run | Passed | Failed | Skipped | xfailed |
|---|---|---|---|---|
| Phase 2 review-fixes baseline (also had `test_max_exec_output.py`) | 442 | 7 | 431 | 6 |
| Slow suite, `-m slow tests/util/sandbox`, conformance | 442 | 7 | 429 | 6 |
| The same with `INSPECT_DOCKER_EXEC=api` | 442 | 7 | 429 | 6 |
| Conformance suite, trio, `-k api` | 153 | 0 | 157 | 2 |
| Scenario tests (`-m slow tests/telemetry`) | 13 | 0 | 0 | 0 |
| Unit tests, `tests/telemetry`, asyncio / trio | 39 / 24 | 0 | — | — |

- The 7 failures are the phase 0 baseline (3 host bind-mount tests, `test_exec_large_command` on the three CLI Docker configurations and local). The 2 fewer skips are the flaky `test_max_exec_output.py` cases, which are in `tests/tools/` and not in this command. The `api` run matches the default because the original configurations are pinned to `cli` since the phase 2 review fixes.
- The scenario tests run all ten scenarios on the API path, and `hello` and `parallel` on the CLI path. For every sandbox exec in the transcript they check for a registration and a finished record with the event's span, the nearest agent span and the sample UUID, the exit code, and on the API path a non-zero PID equal to the event's `host_pid`. A second test reads the labels of a running sample's container.
- The unit tests cover the IDs, the sink (no records without the setting, JSON lines, `file://`, failures logged once), both exec paths with the CLI and the Engine API client replaced, the labels override and the cleanup change.
- One existing assertion changed: `test_engine_api_exec_passes_the_cli_arguments` now expects `INSPECT_EXEC_ID` in the exec's environment.
- `make check`: ruff and the suppressions gate pass; mypy reports only the 3 known errors in `tests/checkpoint/test_restore_repo.py`.

#### Fixtures

`tests/telemetry/fixtures/scenarios/<name>/` has `registrations.jsonl`, `tetragon.jsonl` (events with the run's markers or in its container) and `log-summary.json` (IDs, span tree, tool calls and sandbox execs; the `.eval` logs contain local paths in the eval spec). Each fixture has a Tetragon exec event for every registered exec with the registered PID and marker. The only environment variable in the events is `INSPECT_EXEC_ID`.

| Scenario | What the events show |
|---|---|
| `hello` | Root `timeout`, `bash`, and `bash --login`'s `id` and `mesg`. The working-directory probe appears as an unmarked `/bin/sh` exec whose parent is runc. |
| `curl` | `bash` replaces itself with `curl`, so `curl` has the same PID as `bash`. |
| `pip` | Few processes: pip installs in-process, so only a fork without exec and `uname` appear. "Many child processes" didn't happen. |
| `socket` | The two exit events have a `time` about 97 ms before their processes' `start_time`; exec events' `time` matches `start_time`. Exit times can't be compared with exec times. |
| `background` | As in phase 1, the `nohup` process's first exec already has the container's PID 1 (`sleep infinity`) as its parent. Its `touch`, 5 s after the first call returned, carries the first call's marker. |
| `forge` | The forged `/bin/true` carries the first call's marker and has PID 1 as its parent, because `timeout` exited as it was created; the policy recorded a `kernel_clone` kprobe event. In the second call, `env` replaces itself with `/bin/true`, whose exec event has the copied marker in a process under the second call's root. |
| `replace_timeout` | The second call's root event has binary `/usr/bin/timeout` and arguments starting with the script's path; its PID matches the registration, and `bash` then runs in the same PID. |
| `io_uring` | `io_uring_setup` fails with `EPERM`; nothing records the attempt, since no policy covers it yet (phase 8). |
| `parallel` | The two roots start in the same millisecond, one with parent `runc` and one with `containerd-shim-runc-v2`; only the PIDs and markers separate them. |
| `handoff` | The bash exec's registration has the researcher's agent span ID. |

During the `background` capture, Tetragon rotated away the log file the run started in (by default the export rotates at 10 MB and keeps 5 old files, and it rotated several times a minute while the VM was busy). The fixture still has the container's first and last events and all of its roots.

#### Differences from the plan

- **`replace_timeout` uses `mv`,** since `cp` over a running `/usr/bin/timeout` fails with `ETXTBSY` (phase 1). The replacement drops `-k 5s <seconds>s` and runs the command.
- **The PID is in `exec_finished`, not `register`.** The API client returns it after the exec ends. A live correlator (phase 6) gets it only then, unless the client inspects the exec after it starts.
- **The container ID is in `exec_finished`, on the API path only.** The CLI path doesn't look it up; its records have the Compose project and service, which the labels and Compose's own labels connect to the container.
- **The agent image gained `curl`, full Python and pip** (`PIP_BREAK_SYSTEM_PACKAGES=1`) for the `curl`, `pip` and `io_uring` scenarios, and the scenarios' compose file builds it. The bash tool runs with `timeout=180`, so each root process is `/usr/bin/timeout` as in phases 0 and 1.
- **Log summaries instead of `.eval` files** in the fixtures, and no separate labels file: the registrations contain the container ID and sample UUID.

#### Not tested

- Fixtures on the CLI path (the scenario tests run it without Tetragon).
- `-f -` with Compose versions before 5.1.2, and Docker Desktop and OrbStack.
- The cost of registration writes under heavy concurrent exec load (they are synchronous appends on the event loop).

### Phase 4

Run 2026-12-09 on macOS, offline over the fixtures. The phase 1 fixtures were captured again with registrations (`phase1-<case>-registrations.jsonl`), because the scenarios lack two cases: a `CLONE_PARENT` child of a live root, whose parent is runc or the shim, and a grandchild of a process that forked without `execve`. The new `clone-parent` capture also has the policy's kprobe events.

#### How attribution works

- **Inputs.** Tetragon's `process_exec`, `process_exit` and `process_kprobe` events; `register` and `exec_finished` records, joined by marker, since the PID and container ID are only in `exec_finished`; optionally `docker inspect` labels. Unknown event types, invalid JSON and malformed events are counted and reported.
- **Root, with a PID (6.7).** The earliest exec event with the registered PID and the exec's marker, in its container, whose parent is outside the container. The parent check excludes later execs in the same PID. If there is no such event, nothing is accepted, and an `inspect_root_missing` record with reason `no_root_event` is written.
- **Root, without a PID (6.6 rules 1–5).** The earliest exec event, by `start_time`, with the marker, in the exec's container (prefix match), with a parent that has no container and is runc, a containerd shim or `/proc/self/fd/<n>`, and a start within the registered window ±1 s. The reasons for no root are `container_unknown` and `no_candidate`.
- **Descendants.** Linked through `parent_exec_id`, using the links in all processes in the events (parents, ancestors and exit events), so a fork-only grandchild or a dropped event in the middle of a chain doesn't break the link.
- **`forged_marker`.** A descendant of one exec that carries another exec's marker; it keeps its own root's span. Or a process with no linked root that looks like a root for a marker (parent outside the container, or another container) when that exec's root was accepted or its PID is known.
- **`sample_only`.** Other processes in a known container: orphans reparented to the container's PID 1, unmarked execs (the working-directory probe, runc's `/proc/self/fd/6`, the container's init). A marker they carry is kept as `inspect.process.marker`, a hint only.
- **`CLONE_PARENT`.** A `kernel_clone` kprobe with flag `0x8000` sets `inspect.clone_parent` on its record, which is attributed like the calling process.
- **Unknown values are `null`.** `inspect.exec.marker` and the span IDs are set only for `root`, `descendant` and a `forged_marker` descendant.

#### Results

Event counts per fixture from the offline command. No event was `unattributed`, and every registered exec had a root accepted by PID. Without the PIDs, rules 6.6 accepted the same roots in all 14 fixtures.

| Fixture | root | descendant | sample_only | forged_marker | `CLONE_PARENT` | Clock offset (ms) |
|---|---|---|---|---|---|---|
| `background` | 6 | 17 | 19 | 0 | 0 | 22 to 40 |
| `curl` | 4 | 9 | 10 | 0 | 0 | 89 to 119 |
| `forge` | 6 | 18 | 14 | 2 | 1 | 7 to 25 |
| `handoff` | 4 | 8 | 10 | 0 | 0 | 62 to 84 |
| `hello` | 4 | 8 | 10 | 0 | 0 | 67 to 99 |
| `io_uring` | 4 | 9 | 10 | 0 | 0 | 149 to 177 |
| `parallel` | 6 | 18 | 12 | 0 | 0 | 170 to 199 |
| `pip` | 4 | 12 | 10 | 0 | 0 | 126 to 153 |
| `replace_timeout` | 5 | 17 | 12 | 0 | 0 | 105 to 139 |
| `socket` | 4 | 9 | 10 | 0 | 0 | 166 to 190 |
| `phase1-clone-parent` | 14 | 13 | 18 | 4 | 5 | −14 to 54 |
| `phase1-fork-no-exec` | 2 | 6 | 3 | 0 | 0 | −668 to 71 |
| `phase1-orphans` | 8 | 9 | 32 | 0 | 0 | −13 to 104 |
| `phase1-replaced-timeout` | 5 | 12 | 7 | 0 | 0 | −12 to 34 |

- **Clock offset.** Bounds on Tetragon's clock minus the registrations', from roots accepted by PID. In the scenarios the VM's clock was 7–199 ms ahead of macOS's and changed between runs a minute apart, in both directions. The phase 1 registrations use the VM's clock, so their bounds include 0.
- **Spot checks.** For each scenario, a test checks each root against the sandbox events in `log-summary.json`: host PID, sample UUID, tool span, and the nearest agent span (the researcher's in `handoff`).
- **Tests.** 80 tests in `tests/telemetry/test_telemetry_correlator.py`, none async. They include tables of the expected attribution of every process in the 14 fixtures, and cases built by removing events: a missing root event with and without a PID, a root without parent data, and a dropped intermediate event.

#### Differences from the research notes and the plan

- **The `forge` scenario's `CLONE_PARENT` child is `sample_only`, not `forged_marker`.** `timeout` exited as the child was created, so its parent is the container's PID 1, the same as a `nohup` orphan. Only the kprobe record, attributed to the caller's tool call, shows the attempt. A child of a live root (phase 1) has runc or the shim as its parent and is `forged_marker`. Linking the kprobe to the child would need the child's PID, which the policy no longer records; real use should block the call with `Sigkill`.
- **The plan's rule** ("a used marker that is neither the root nor a descendant") would flag `nohup` and `setsid` orphans. They are `sample_only` instead, and a marker is treated as forged only where a real root can be told apart from it.
- **The forged `env INSPECT_EXEC_ID=… /bin/true`** in `forge` is a descendant of the second call's root, so the plan's rule would call it `descendant`. It is `forged_marker`, attributed to the second call.
- **A `CLONE_PARENT` child whose parent is still running in the exec's tree** (phase 1 `sh-grandchild-clone`) stays a `descendant` with its own exec's marker. Only the kprobe record shows it.
- **Roots replaced by `execve` have no exit event of their own.** The exit belongs to the last exec in that PID: `bash` after the replaced `timeout`, `forge_clone_parent` after `bash`.
- **`/proc/self/fd/6` was never a root's parent;** roots' parents were runc or the shim. runc's `/proc/self/fd/6` processes appear as unmarked processes in the container.
- **Kprobe events have no `ancestors`,** and about 40% of `parent` entries include the parent's marker. A dropped root could be reconstructed from its children's `parent`, but the correlator doesn't do that.
- **No fixture has a dropped root event;** those cases are tested by removing events.

### Phase 5

Run 2026-12-09 from macOS with OTel SDK and OTLP/HTTP exporter 1.45.3, against the OTel Collector (contrib 0.166.0) and Jaeger 2.23.0 in the VM's Docker through `DOCKER_CONTEXT=lima-telemetry`. 1.45.3 is the newest OTel release outside the 7-day cooldown; 1.46.0 was released on 2026-12-04.

#### How the exporter works

`OTelHooks` (`_hooks.py`) is a `Hooks` subclass that `init_hooks()` registers only when `INSPECT_OTEL_ENABLED` is set, so runs without it show no hooks message and don't import the OTel SDK. `SampleTraceExporter` (`_exporter.py`) builds the spans with its own tracer and logger providers, so it doesn't change a global OTel configuration. Its ID generator returns IDs derived from Inspect IDs (`_ids.py`): the trace ID from the sample UUID, the root span's ID from the sample UUID, and each Inspect span's ID from the sample UUID and the span ID. A parent link therefore needs only the parent's Inspect span ID, and an exec's `TRACEPARENT` refers to the exported tool span. Model spans get random IDs.

| Inspect | OTel | Main attributes |
|---|---|---|
| Sample run (`on_sample_init` to `on_sample_end`) | Root span `inspect.sample` | `inspect.sample.uuid`, `inspect.sample.id`, `inspect.epoch`, `inspect.eval.id`, `inspect.run.id`, `inspect.eval_set.id`, `inspect.task.name` |
| `SpanBeginEvent`/`SpanEndEvent`, all types | Span with the same parent | `inspect.span.id`, `inspect.span.type`, `inspect.span.parent_id` |
| … `type="agent"` | `invoke_agent <name>` | `gen_ai.operation.name`, `gen_ai.agent.name`, `inspect.agent.span_id` (its own ID), `inspect.agent.parent_span_id` |
| … `type="tool"` | `execute_tool <name>` | `gen_ai.operation.name`, `gen_ai.tool.name` |
| … other types | The Inspect span name | |
| `ModelEvent` | `chat <model>` span (client), from `timestamp` to `completed`, under the event's span | `gen_ai.provider.name`, `gen_ai.request.model`, `gen_ai.response.model`, `gen_ai.usage.*`, `gen_ai.response.finish_reasons`, request parameters, `inspect.model.name`; status `ERROR` on an error |
| `SandboxEvent` | Span event `inspect.sandbox.<action>` on its span | `process.exit.code`, `file.path`, `inspect.exec.marker`, `inspect.exec.host_pid`, `inspect.span.id` |
| `ToolEvent` | Log record `inspect.tool.call` in the calling span's context | `gen_ai.tool.name`, `gen_ai.tool.call.id`, `error.type`, `inspect.tool.agent` (handoffs) |
| `ScoreEvent` | Log record `gen_ai.evaluation.result` | `gen_ai.evaluation.name`, `gen_ai.evaluation.score.value` or `.label` |
| `SampleLimitEvent` | Span event `inspect.sample.limit` on the root | `inspect.limit.type`, `.value`, `.message` |
| `ErrorEvent` | Root status `ERROR` and an `exception` span event | `exception.message`, `exception.stacktrace` |
| Span begin, sample start | Log records `inspect.span.start`, `inspect.sample.start` | The span's attributes and `inspect.span.name` |
| The other 19 event types | Skipped, each with a reason in `_EVENT_HANDLING` | |

- `inspect.sample.uuid`, `inspect.eval.id`, `inspect.epoch` and, inside an agent, the nearest agent span's ID (`inspect.agent.span_id`) are on all spans, span events and log records. The nearest agent is found by walking the `SpanBeginEvent` parents.
- Content (`gen_ai.input.messages`, `gen_ai.output.messages`, `gen_ai.tool.call.arguments` and `.result`, `process.command_line`, `gen_ai.evaluation.explanation`) is added only with `OTEL_INSTRUMENTATION_GENAI_CAPTURE_CONTENT=true`.
- Spans whose parent the exporter never saw, and span events on such spans, go under the root span. In practice that is the `init` span (see the findings).
- An event type missing from `_EVENT_HANDLING` is skipped with a one-time warning.

#### `ToolEvent`s and tool spans

They stay separate. The completed `ToolEvent` has the calling agent's span ID and the call ID; the tool span's `SpanBeginEvent` has only the function name and type. No field in either event links them. Matching by parent, function name and time would be ambiguous for two calls to the same tool in one turn (the `parallel` scenario), and for handoffs the tool span is under a `handoff` span. So the tool span is `execute_tool <name>`, without `gen_ai.tool.call.id`, and the call's ID, error and (with content) arguments and result are on the `inspect.tool.call` log record in the agent span's context.

#### Differences from #2755

#2755 creates OTel spans inside `span()` and wraps each sample in a root span in `task_run_sample`. The phase 5 exporter uses only hooks and doesn't change `span()`.

| | #2755 | Phase 5 | Why |
|---|---|---|---|
| Span names for ordinary spans | The Inspect span name | The same | |
| Agent and tool spans | The Inspect span name | `invoke_agent <name>`, `execute_tool <name>` | GenAI conventions (notes 5.3) |
| Root span | `sample-<id>`, with `inspect.root` and `inspect.trace_name` | `inspect.sample`, with the sample run's IDs | The UUID and epoch identify the run; the dataset ID repeats across epochs |
| Span ID attributes | `inspect.span_id`, `inspect.type`, `inspect.parent_id` | `inspect.span.id`, `inspect.span.type`, `inspect.span.parent_id` | The phase 4 correlator's records use `inspect.span.id`, so kernel records and spans join on the same key |
| Trace and span IDs | Random | Derived from Inspect IDs | Exec `TRACEPARENT` and later joins work without shared state |
| Status | `OK`, or `ERROR` with the exception, on every span | `ERROR` on the root and model spans only | `SpanEndEvent` has no error information |
| Model, tool, sandbox, score events | Not exported | Exported as above | |
| Trace context in model API requests | An httpx hook in the OpenAI and Anthropic providers | None | Hooks run in a background task after the event, not in the request |
| Exporter | OTLP gRPC (4317), console or Jaeger, set as the global tracer provider | OTLP/HTTP (4318), private providers | No `grpcio` in the extra; doesn't override a user's OTel setup |
| Turning it on | `configure_opentelemetry()` | `INSPECT_OTEL_ENABLED` | The prototype's settings conventions |
| Service name | `OTEL_SERVICE_NAME` or `inspect_ai` | The same | |

#### Tests

| Run | Passed | Failed | Skipped | xfailed |
|---|---|---|---|---|
| `tests/telemetry -k otel` | 47 | 0 | 2 (trio) | — |
| The same, `--runtrio` | 2 | 0 | 47 | — |
| `tests/hooks tests/telemetry`, `INSPECT_OTEL_ENABLED` unset | 310 | 0 | 117 | — |
| The same at `faaee8da7` (before phase 5) | 263 | 0 | 115 | — |
| `--runslow -m slow tests/tools/test_sandbox_docker_and_local.py -n logical` | 348 | 4 | 370 | 6 |
| The same at `faaee8da7` | 348 | 4 | 370 | 6 |

- The 47 new tests and 2 trio variants are the only difference in the regression run. The 4 slow-test failures are the baseline's `test_exec_large_command` on the three CLI Docker configurations and local.
- **Event coverage.** `test_every_event_type_is_mapped_or_skipped` compares `get_args(Event)` (27 types) with `_EVENT_HANDLING` in both directions. With the `InfoEvent` entry removed it fails with `assert ['InfoEvent'] == []`.
- **End to end.** A two-epoch supervisor and researcher handoff task and a local-sandbox task with a `bash` call and a score run with the hooks writing to `InMemorySpanExporter` and `InMemoryLogRecordExporter`. For each sample run the tests check the trace and span IDs against `_ids`, every span's parent against the transcript's span tree, one `chat` span per `ModelEvent` under its span, the sample UUID and the nearest agent span ID on all spans, a start record for each exported span, the sandbox exec span event, the tool call and score records, and that the two epochs' researcher agents have different span IDs. They pass under asyncio and trio.
- **Unit tests** cover the mapping functions and the exporter with synthetic events: derived IDs and `TRACEPARENT`, unknown parents, a repeated `ModelEvent`, errors and limits, closing open spans at sample and eval end, unhandled and skipped event types, and the switch. Two tests run Inspect in a subprocess: without the switch, a mockllm eval imports no `opentelemetry.sdk` or `opentelemetry.exporter` module; with the switch and `opentelemetry` made unimportable, the eval succeeds, the warning appears once over two evals, and no hooks message is printed.
- `make check`: ruff and the suppressions gate pass; mypy reports only the 3 known errors in `tests/checkpoint/test_restore_repo.py`.

#### Jaeger

- `ontology_demo.py` produced two traces, with the derived trace IDs of the two sample UUIDs and no orphan spans. Each has 16 spans: `inspect.sample` → `solvers` → `react` → `invoke_agent supervisor` → `researcher` (handoff) → `execute_tool transfer_to_researcher` → `invoke_agent researcher` → `execute_tool lookup` and `execute_tool submit`, the supervisor's `execute_tool submit`, `scorers` → `includes`, and four `chat model` spans. This is the tree in notes section 2 without the `init` span.
- Searching `inspect.sample.uuid=<epoch 1 UUID>` through the v3 API returned only the epoch 1 trace.
- The collector received 32 spans and 34 log records: 2 `inspect.sample.start`, 22 `inspect.span.start`, 8 `inspect.tool.call` and 2 `gen_ai.evaluation.result`.
- `hello` with `INSPECT_AGENT_TELEMETRY=1` and the API exec path: the `execute_tool bash` span's `inspect.sandbox.exec` event has `inspect.exec.marker` and `inspect.exec.host_pid` equal to the sandbox event's metadata and exit code 0. The `TRACEPARENT` printed inside the exec, `00-5c7ddff1aa07d55185c58982a8a9960a-fce2ccf355566e1c-01`, has the exported span's trace ID and span ID.

#### Findings: what hooks don't provide

- **Events recorded before the sample's event stream starts never reach hooks.** `start_sample_event_emitter()` runs after sandbox setup, and `emit_sample_event` drops events until then: the `init` span's begin and end, `SampleInitEvent`, and sandbox events in `init`. In `hello`, the identity probe exec (with a marker and PID) is in the log but not in the trace.
- **No shared ID between a `ToolEvent` and its tool span** (above). The pending `ToolEvent` is logged inside the tool span, but pending events aren't delivered.
- **`SpanEndEvent` has no outcome,** so an errored or cancelled span can't be marked. Only the sample's error (`ErrorEvent`, `SampleEnd`) and model errors are available.
- **An event can be delivered more than once.** A completed `ModelEvent` reaches hooks twice, the second time after its timing fields are set (`model/_model.py`). Nothing marks the final delivery, and because hooks receive the same mutable object later, from a background task, the values read there may be newer than at emission. The exporter uses the first delivery and ignores repeats by event UUID.
- **Model and tool calls are delivered only when they complete,** so a running call is invisible. Span-start records cover Inspect spans only.
- **Per-event context is missing:** `SampleEvent` has the sample UUID but not the epoch or dataset ID (only `on_sample_init`/`on_sample_start` have them), the task name only comes from `on_task_start`, and the agent span must be rebuilt from `SpanBeginEvent` parents (notes 2).
- **Hooks can't propagate trace context into model API requests,** as #2755 does, since they don't run in the request's context.

#### Differences from the plan

- **The registration happens in `init_hooks()`, only when enabled.** Registering it always would make every run print "hooks enabled: 0".
- **`inspect.exec.host_pid`** is used on span events, as the event metadata's `host_pid`; the phase 4 correlator's records use `inspect.exec.pid`.
- **Score records and sample-limit and error events** are mapped too; the plan listed only spans, model, tool and sandbox events.
- **The `dev` extra also lists the two OTel packages,** so the default `uv sync --locked` environment has them for tests and mypy.

#### Not tested

- Sample retries (`retry_on_error`) and cancelled samples with a live collector; the exporter's handling of them is unit tested only.
- Content capture against the collector (unit tested only), and batch export under load.
- A slow test of the `TRACEPARENT` match; it was checked by hand with `hello` above.

### Phase 6a

Run 2026-12-09 from macOS against the VM's daemon (Docker 29.10.1) through `DOCKER_CONTEXT=lima-telemetry`, with Tetragon v1.8.0 now in the stack, the collector (contrib 0.166.0) and Jaeger 2.23.0.

#### How the live pipeline works

- **PID at exec start (decision 1).** With agent telemetry on, and a registrations file or the correlator to receive the records, the Engine API client polls `ExecInspect` every 5 ms after starting an exec until `Pid` is set, and the Docker provider writes an `exec_started` record (marker, PID, exec ID, container ID). An exec that ends before its PID is seen gets the record from the final inspect, just before `exec_finished`. In a `background` run, the 6-second exec's `exec_started` came 36 ms after its registration. `exec_finished` keeps all its fields, including the PID, so the files are a superset of phase 3's. The offline registry takes the PID and container from `exec_started` when there is one, and still reads the phase 1 and 3 fixtures. A retried exec can start twice under one marker; the last start wins. Otherwise no inspect request is made.
- **Protocol.** JSON lines. Inspect sends `register`, `exec_started`, `exec_finished`, `sample_start`, `sample_end`, `container`, `heartbeat_request` and `shutdown`; the child sends `ready`, `heartbeat` and `stats`. Partial or invalid lines from the child are discarded. The child's stderr goes to Inspect's logger.
- **Live attribution (decision 2).** `LiveCorrelator` keeps each sample's events and registrations in an `IncrementalAttribution`, which applies the phase 4 rules (`choose_root()` and `classify()`, shared with `correlate()`) and on each change reclassifies only the processes whose inputs changed: the subtree under a new parent link or a changed root, the processes that carry a marker whose root or registration changed, and those in a new container. After every update its attributions equal `correlate()`'s over the same events. Events linked to an exec (`root`, `descendant`, `forged_marker`) are emitted at once. Others wait up to 5 s for a link, then are emitted as `sample_only`, or dropped if their container is still unknown. If a later link changes an emitted attribution, a correction record follows (`inspect.correction`, `inspect.previous_attribution`). Events outside containers are dropped at once. Replaying the 10 scenario fixtures in three orders (registrations first, events first, events reversed) gives the offline attributions for every event.
- **Discarding state (decision 3).** A sample's state is kept until 10 s after Inspect reports its end, or 24 hours after it was first seen.
- **Missing roots (decision 4).** A root is declared missing when its exec finished with a known PID and no root event has arrived, once the worker has processed a Tetragon event at least 3 s past the exec's end, or, on a quiet stream, once its queue is empty and 3 s have passed since `exec_finished`. The `inspect_root_missing` record is also an ERROR span over the exec's registered window, under its tool span. If the root event arrives later, a record withdrawing it follows (`inspect.correction`, `inspect.root_missing.withdrawn`), as a correction log record; the ERROR span stays. An exec whose process never started (no PID) isn't reported.
- **No rebuilding (decision 5).** Dropped roots aren't rebuilt.
- **Output.** Each attributed process is a span named after its executable from its start until its exit, or until `execve` replaced it in the same PID; processes still running when the sample's state is discarded end then. A process linked to an exec is a child of the exec's span (the tool span for `bash`); other processes in the container are children of the root span. Process spans are flat under the tool span rather than nested by parent process, since a parent that only forked has no span of its own. Span IDs come from the sample UUID and Tetragon's `exec_id`. `forged_marker` spans have ERROR status; a `CLONE_PARENT` attempt sets `inspect.clone_parent` on the caller's span. Every event record, correction and missing root is also a log record in its span's context, with the enriched record as a JSON body. The correlator's batch processors send every 500 ms.
- **Child.** Two reader threads, for stdin and for `tetra getevents`, put events and messages on one queue, which the main thread (the worker) takes them off in arrival order to attribute and export. The stdin reader answers `heartbeat_request` itself, at once, with the worker's progress: items processed, the Tetragon timestamp of the last event processed, and the queue depth. Registrations, sample starts and ends, and `shutdown` go through the queue, so the worker never acts on `exec_finished` before the events queued ahead of it. `tetra getevents` runs under a script that kills it when the `docker exec`'s stdin closes, which happens whenever the child exits, including after SIGKILL.
- **Supervisor.** It runs in a thread with `subprocess.Popen`, with reader and writer threads per child, so a child that stops reading blocks only its writer. A child's stdin and writer thread are closed when it exits. Registrations reach it through a listener in `_registrations.py` that puts them on its `queue.Queue`.
  - A child that exits is restarted after 1, 2, 4, then 8 s, up to 5 restarts per run. The new child gets the running samples, their containers and the registrations of unfinished execs.
  - A heartbeat is requested every 5 s. The child is killed and restarted when 3 requests in a row go unanswered (the process is wedged), or when answers show items waiting and none processed for 15 s (the worker is stuck). A child whose count moves is kept, however long its queue grows; the queue depth is in its stats for 6b's flood handling.
  - A gap runs from the Tetragon timestamp of the last event the old child reported processing (or its start) until the new child is reading, or the sample ends. Each running sample gets a `telemetry_gap` span under its root span and a log record, exported by the supervisor, so they appear even when no child is left. The gap exporter's batch processor sends them; it is shut down when the supervisor stops, waiting at most 3 s for an unreachable collector, as the child's exporter does.
  - An ended sample is kept until the child reports `sample_finalized`, after its 10 s grace. If the child exits first, the sample gets a gap from the 5 s hold before the last event the child processed until the sample's end, since held events and spans of still-running processes are lost.
  - With a correlator, the root span has `inspect.telemetry.complete`: `false` for a sample that was running during a gap or after the restart limit, `true` otherwise. The root span is exported at the sample's end, so the value is as of then. A gap found later, during finalization, appears as a `telemetry_gap` span and log record with `inspect.telemetry.complete=false`. A trace is complete when no span in it has `inspect.telemetry.complete=false`.
- **Readiness.** The child sends `ready` on its first event from Tetragon, or after 1 s without one. Inspect waits up to 30 s for it before the run's samples start.

#### Startup checks

Telemetry that is turned on but can't take effect now stops the run with `PrerequisiteError` before any sample starts, as `INSPECT_REQUIRED_HOOKS` does. Each message gives the variable, what's missing and how to fix it. These replace the phase 3 and 5 one-time warnings.

| Setting | Stops the run when | Checked in |
|---|---|---|
| `INSPECT_EXEC_REGISTRATIONS` | `INSPECT_AGENT_TELEMETRY` is off | eval start |
| `INSPECT_OTEL_ENABLED` | the `telemetry` extra isn't installed | eval start |
| `INSPECT_CORRELATOR` | `INSPECT_AGENT_TELEMETRY` is off | eval start and run start |
| `INSPECT_CORRELATOR` | the `telemetry` extra isn't installed | run start |
| `INSPECT_CORRELATOR` | `INSPECT_DOCKER_EXEC` isn't `api`, or `docker context inspect` doesn't give a Unix socket, so exec would fall back to the CLI | run start |
| `INSPECT_CORRELATOR` | `INSPECT_TETRAGON_SOURCE` is invalid, or `tetra status` through it fails, times out (15 s) or doesn't say `running`; the message has the command | run start |
| `INSPECT_CORRELATOR` | the child doesn't report `ready` within 30 s | run start |

"Eval start" is the beginning of `_eval_async_inner`, which `eval`, `eval_async`, `eval_set` and `eval_retry` all go through; `get_model()`, `inspect score` and `inspect log` don't run the checks. "Run start" is later in the same function, before the run-start hooks. Failures during a run (restarts, gaps, the restart limit) don't stop it.

#### Tests

| Run | Passed | Failed | Skipped | xfailed |
|---|---|---|---|---|
| `tests/hooks tests/telemetry`, switches unset | 390 | 0 | 130 | — |
| The same, `--runtrio` | 109 | 0 | 411 | — |
| Phase 5's run of the same (before this phase) | 310 | 0 | 117 | — |
| Slow suite, `-m slow tests/util/sandbox`, conformance, `-n logical`, switches unset | 442 | 7 | 429 | 6 |
| Phase 3's run of the same | 442 | 7 | 429 | 6 |
| `--runslow -m slow tests/telemetry -n 6` (VM, stack running) | 19 | 0 | 0 | — |
| After the review fixes: `tests/hooks tests/telemetry`, switches unset | 490 | 0 | 132 | — |
| The same, `--runtrio` | 110 | 0 | 512 | — |
| The slow suite, switches unset | 442 | 7 | 429 | 6 |
| `--runslow -m slow tests/telemetry -n 6` (VM, stack running) | 20 | 0 | 0 | — |

- The 7 failures are the phase 0 baseline (3 host bind-mount tests, `test_exec_large_command` on the three CLI Docker configurations and local).
- **Unit tests** (no Docker): `test_telemetry_correlator_live.py` (53: the protocol, `LiveCorrelator` with a fake clock, the fixture replays, the child loop with a script for `tetra getevents`, and the OTel sink with in-memory exporters) and `test_telemetry_correlator_supervisor.py` (23, and 4 under trio). The startup checks are tested through `eval()` with a solver that records whether it ran, and each stops the run before it does. A subprocess test checks that an eval with all switches unset imports no correlator module and starts no correlator thread.
- **Supervisor tests** use a stub child whose behavior per run comes from a plan file. Verified: forwarding and a clean shutdown with final stats; restarts after 0.05, 0.1, 0.2, 0.4 and 0.4 s (the test's delays) and then no more, with the run going on; a new child gets the running samples, both containers and only the unfinished exec's `register` and `exec_started`; one gap per restart, with the start no later than the crash and the end no earlier than the restart, and the open gap recorded at stop after the limit; a child that answers no heartbeats, or reads nothing, is killed after 3 and restarted, and the replacement isn't; a partial line is discarded; a child that ignores `shutdown` is killed; a start that is cancelled or times out stops the child and its thread (asyncio and trio).
- **Slow tests (VM).** `hello`, `pip`, `background` and `forge` with all switches: each bash call's `process timeout` span is under its tool span with the sandbox event's marker and host PID, with `process bash` beside it; no root is missing; `inspect.telemetry.complete` is `true`; `pip` has at least 4 process spans under its tool span (7 in the run below); `background`'s orphaned `touch` is `sample_only` under the root span; `forge`'s `env INSPECT_EXEC_ID=… /bin/true` is a `forged_marker` span with ERROR status under the second call, and the `CLONE_PARENT` caller is flagged under the first. The kill test SIGKILLs the child between bash calls: the two later calls are attributed, a `telemetry_gap` span covers the kill (under 20 s), the root span has `inspect.telemetry.complete=false`, and correlating the collector's raw export with the registrations file offline finds a root for every exec with a PID, so the backfill fills the gap.
- **`TRACEPARENT`.** A slow test runs `hello` with agent telemetry, the API path and the OTel exporter, and checks that the `TRACEPARENT` printed inside the exec is `00-<trace>-<span>-01` of the `execute_tool bash` span read back from Jaeger. It passes.
- `make check`: ruff and the suppressions gate pass; mypy reports only the 3 known errors in `tests/checkpoint/test_restore_repo.py`.

#### Jaeger

Sample `CvfMKvXpvRr6mRPAw2JrPZ` (`pip`, all switches) is left in Jaeger. After the review fixes, sample `De4XHgzn2BG3KxazsGmAfB` (trace `a71f6a831839f4d91de73fbfd9792692`) has the same spans. Its trace has `inspect.sample` (with `inspect.telemetry.complete=true`) → … → `execute_tool bash` → `process timeout` (root), then `bash`, `id`, `mesg`, `pip` (bash replaced by `pip` in the same PID), a second `pip` and `uname` (descendants). The container's `sleep infinity`, runc's `/proc/self/fd/6` copies and the working-directory probe's `sh` are `sample_only` under the root span.

Latency, from the process's exit to its span being returned by Jaeger's API (polled every 0.2 s, and including the 7–200 ms clock offset between the VM and macOS): 0.4–1.1 s for the processes under the tool span, and up to 4.5 s for `sample_only` processes, which wait in the 5 s holding area. Inspect's own spans appeared 0.5–2.2 s after they ended.

#### Differences from the plan

- **The correlator needs the telemetry extra and the API path, and stops the run without them** (Bill's change to decision 6, and to the phase 3 and 5 warnings). It doesn't need `INSPECT_OTEL_ENABLED`, but without it the process spans have no Inspect spans to join.
- **No container labels from the Docker API.** Containers become known from the first `exec_started` in them. Events from before that (container start, the working-directory probe) wait 5 s and are kept only if an exec registers the container in that time, which Inspect's identity probe does.
- **Execs in the `init` span** (the identity probe) get process spans whose parent, the unexported `init` span, isn't in the trace, so Jaeger shows them as orphans (two in each trace).
- **Gaps also mark a sample incomplete,** not only the restart limit.
- **The gap starts at the last event the old child reported processing,** since events after it may not have been processed or exported.
- **Heartbeats report progress rather than measure latency,** so a child that falls behind under a flood is kept while it makes progress. 6b's flood handling can use the reported queue depth.
- **Process spans aren't updated after a correction.** See "Review fixes".
- **The supervisor waits for `ready` at run start,** so the first execs aren't missed while the child starts and imports Inspect.

#### Review fixes

Fixes for a code review of phase 6a, one commit each:

1. **Leaked `tetra getevents`.** Killing the `docker exec` client left `tetra getevents` running in Tetragon's container. It now runs under a script that kills it when the exec's stdin closes, which Docker does when the client goes away, and the child keeps that stdin open. A slow test SIGKILLs a child and sees the count return to its earlier value within 5 s; after the slow suite the count is 0.
2. **O(n²) re-attribution.** Ticks reran `correlate()` and the emit and span loops over the whole history. `IncrementalAttribution` now reclassifies only what a change affects, and the emit and span checks look only at new, changed or due events. With 30,000 descendants of one exec at 250 events/s (a tick per 50 events), the median tick was 1.2 ms over the first 1,000 events and 86 ms over the last 1,000 (worst 202 ms, 27 s in all); it is now 0.20 ms for both (worst 1.7 ms, 0.7 s in all). A test checks that the late ticks are no slower than 3 times the early ones, and another compares the incremental attributions with `correlate()` after every update over the scenario fixtures, shuffled.
3. **Heartbeats killed a slow child.** The child's stdin reader now answers heartbeats at once with the worker's progress, and the supervisor kills a child only when it stops answering (3 intervals) or answers with a backlog and no progress for 15 s. Tests cover a busy child with a growing queue (kept), a stuck worker with a responsive reader (killed), and a wedged child (killed). A gap now starts at the last processed event's Tetragon timestamp.
4. **A missing root declared while its event was queued.** The 3 s grace is now measured by Tetragon's event times, or by the clock once the worker has caught up. A root event that arrives after the record withdraws it. The review's `late_root.py` case (root queued behind a backlog) reports nothing.
5. **The gap exporter blocked the supervisor.** Each gap was force-flushed, which with an unreachable collector blocked the supervisor's thread for 7.0 s (refused connection) to 10.5 s (unroutable address). Gaps now go through the batch processor, and the exporter, like the child's, is shut down at the end with at most 3 s of waiting; the SDK's own flush timeout doesn't apply to an export that is retrying (opentelemetry-python#4568). With port 9 as the collector, a restart's gap is recorded at once and `stop()` takes under 5 s.
6. **A sample dropped before the child finalized it.** The child sends `sample_finalized` when it discards a sample's state, and the supervisor keeps an ended sample until then; if the child exits first, the sample gets a gap. The root span is exported at the sample's end, and holding it for the 10–15 s until finalization would delay it and run end, so its `inspect.telemetry.complete` is as of the sample's end, and a later gap's `telemetry_gap` span and log record carry `inspect.telemetry.complete=false`.
7. **Startup checks outside evals.** The `INSPECT_EXEC_REGISTRATIONS` and `INSPECT_OTEL_ENABLED` checks run at the start of `_eval_async_inner`, so `get_model()`, `inspect score` and `inspect log` no longer stop on them. `eval()` still stops before any sample runs.
8. **Leaked threads and pipes.** An exited child's stdin and writer thread are closed when the supervisor handles its exit, and its reader threads close their streams. A test restarts a child 3 times and finds only the running child's threads and 3 pipes, and none after stop.
9. **Process spans aren't updated after a correction (not fixed).** A span is exported once its process ends, and exported spans can't be changed; emitting another would duplicate it. This affects only a link that arrives more than 5 s late, after the process's events left the holding area. The correction log record still records the new attribution.
10. **The PID poll ran when nothing used it.** It now runs only when a registrations file or the correlator receives the records.

#### Not tested

- The `grpc:` Tetragon source, and the CLI fallback for non-socket endpoints with a real remote daemon (unit tests only).
- The restart limit, heartbeats and partial lines with the real child; they're tested with the stub.
- The 24-hour backstop beyond a fake clock, and samples retried with `retry_on_error`.
- Load: event rates, floods, and the cost of rerunning attribution (phase 6b).
