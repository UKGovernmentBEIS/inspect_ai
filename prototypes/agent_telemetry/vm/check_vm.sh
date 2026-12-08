#!/usr/bin/env bash
# Phase 0 checks for the telemetry VM. Run inside the VM:
#   limactl shell telemetry bash "$PWD/prototypes/agent_telemetry/vm/check_vm.sh"
set -euo pipefail

if [ "$(uname -s)" != "Linux" ]; then
  echo "Run this inside the VM: limactl shell telemetry bash <path to this script>" >&2
  exit 2
fi

MIN_KERNEL="6.8"
# Older versions forward DNS from internal networks to the host's resolver (CVE-2024-29018).
MIN_DOCKER="26.1.3"
PYTHON_IMAGE="python:3.12-slim"

# Syscall 425 is io_uring_setup on both arm64 and x86_64; 120 bytes is sizeof(struct io_uring_params).
IO_URING_PY=$(cat <<'EOF'
import ctypes, errno
libc = ctypes.CDLL(None, use_errno=True)
params = ctypes.create_string_buffer(120)
fd = libc.syscall(425, 1, params)
print(errno.errorcode.get(ctypes.get_errno(), "errno?") if fd == -1 else "io_uring_setup succeeded")
EOF
)

failures=0

result() {
  local status="$1" name="$2" detail="$3"
  printf '%s  %-38s %s\n' "$status" "$name" "$detail"
  if [ "$status" != "PASS" ]; then
    failures=$((failures + 1))
  fi
}

# True if version $1 >= version $2.
version_ge() {
  [ "$(printf '%s\n%s\n' "$1" "$2" | sort -V | head -n 1)" = "$2" ]
}

check_kernel() {
  local release
  release="$(uname -r)"
  if version_ge "${release%%-*}" "$MIN_KERNEL"; then
    result PASS "kernel >= $MIN_KERNEL" "$release"
  else
    result FAIL "kernel >= $MIN_KERNEL" "$release"
  fi
}

check_btf() {
  if [ -r /sys/kernel/btf/vmlinux ]; then
    result PASS "BTF" "/sys/kernel/btf/vmlinux"
  else
    result FAIL "BTF" "/sys/kernel/btf/vmlinux is missing or unreadable"
  fi
}

check_io_uring_sysctl() {
  local value
  value="$(sysctl -n kernel.io_uring_disabled 2>&1 || true)"
  if [ "$value" = "2" ]; then
    result PASS "kernel.io_uring_disabled = 2" "$value"
  else
    result FAIL "kernel.io_uring_disabled = 2" "$value"
  fi
}

check_cgroup() {
  local fstype
  fstype="$(stat -fc %T /sys/fs/cgroup 2>&1 || true)"
  if [ "$fstype" = "cgroup2fs" ]; then
    result PASS "cgroup v2" "$fstype"
  else
    result FAIL "cgroup v2" "$fstype"
  fi
}

check_docker() {
  local version
  version="$(docker version --format '{{.Server.Version}}' 2>/dev/null || true)"
  if [ -z "$version" ]; then
    result FAIL "Docker >= $MIN_DOCKER" "daemon not reachable"
  elif version_ge "$version" "$MIN_DOCKER"; then
    result PASS "Docker >= $MIN_DOCKER" "$version"
  else
    result FAIL "Docker >= $MIN_DOCKER" "$version"
  fi
}

# Usage: check_io_uring_blocked NAME [docker run options...]
check_io_uring_blocked() {
  local name="$1" output
  shift
  output="$(docker run --rm --quiet "$@" "$PYTHON_IMAGE" python -c "$IO_URING_PY" 2>&1 | tail -n 1 || true)"
  if [ "$output" = "EPERM" ]; then
    result PASS "$name" "$output"
  else
    result FAIL "$name" "$output"
  fi
}

check_kernel
check_btf
check_io_uring_sysctl
check_cgroup
check_docker
check_io_uring_blocked "io_uring blocked (default seccomp)"
# With seccomp off, only the sysctl can produce EPERM.
check_io_uring_blocked "io_uring blocked (seccomp=unconfined)" --security-opt seccomp=unconfined

if [ "$failures" -ne 0 ]; then
  echo "$failures check(s) failed" >&2
  exit 1
fi
