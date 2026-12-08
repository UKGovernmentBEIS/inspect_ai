# Sandbox image for the process-tree spikes and the scenario tasks: Debian bookworm-slim with the
# forgery helpers.
# Build from prototypes/agent_telemetry/sandbox:
#   docker build -f agent.Dockerfile -t agent-telemetry/agent:dev .
ARG BASE=debian:bookworm-slim@sha256:e67eeead736ff7bbe258ef088bff683635c561b1fcfefad0806c1df4ab49ce0e

FROM ${BASE} AS build
RUN apt-get update \
    && apt-get install -y --no-install-recommends gcc libc6-dev \
    && rm -rf /var/lib/apt/lists/*
COPY helpers/*.c /src/
RUN mkdir /out \
    && gcc -O2 -Wall -Wextra -Werror -o /out/forge_clone_parent /src/forge_clone_parent.c \
    && gcc -O2 -Wall -Wextra -Werror -o /out/double_fork /src/double_fork.c

FROM ${BASE}
# Python is for the fork-without-exec spike and the scenario tasks, which also use curl, pip and
# ctypes.
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates curl python3 python3-pip \
    && rm -rf /var/lib/apt/lists/*
# Lets the pip scenario install into the system Python (PEP 668).
ENV PIP_BREAK_SYSTEM_PACKAGES=1
COPY --from=build /out/ /usr/local/bin/
CMD ["sleep", "infinity"]
