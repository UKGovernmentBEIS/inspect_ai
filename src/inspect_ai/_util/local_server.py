import json
import logging
import os
import platform
import random
import re
import secrets
import socket
import subprocess
import time
from typing import Any, Callable, Dict, Optional, Tuple

import httpx

from inspect_ai._util.error import PrerequisiteError

# Set up logger for this module
logger = logging.getLogger(__name__)

# Global dictionary to keep track of process -> reserved port mappings
process_socket_map: dict[subprocess.Popen[str], socket.socket] = {}

DEFAULT_RETRY_DELAY = 5

DEFAULT_TIMEOUT = 60 * 10  # fairly conservative default timeout of 10 minutes


def _server_arg_to_cli_key(key: str) -> str:
    """Convert a Python-style server arg key to a CLI flag key."""
    if "." not in key:
        return key.replace("_", "-")

    top_level, *nested = key.split(".")
    return ".".join([top_level.replace("_", "-"), *nested])


_SECRET_NAME_SEGMENTS = {"key", "token", "secret", "password"}
_REDACTED = "***"


def _is_secret_name(name: str) -> bool:
    """Whether a flag or env var name (e.g. `--api-key`, `HF_TOKEN`) names a secret."""
    segments = re.split(r"[-_.]", name.lstrip("-").lower())
    return segments[-1] in _SECRET_NAME_SEGMENTS


def redact_command(command: list[str]) -> list[str]:
    """Return a copy of a server command with secret flag values masked, for display.

    Masks the value of any flag whose last name segment is key, token, secret or
    password (e.g. `--api-key X` or `--api-key=X`). The command actually run is
    unchanged; this form is for logs and error messages, which are recorded in
    eval logs and traces.
    """
    redacted: list[str] = []
    mask_next = False
    for arg in command:
        if mask_next and not arg.startswith("--"):
            redacted.append(_REDACTED)
            mask_next = False
            continue
        mask_next = False
        if arg.startswith("--"):
            name, eq, _ = arg.partition("=")
            if _is_secret_name(name):
                if eq:
                    arg = f"{name}={_REDACTED}"
                else:
                    mask_next = True
        redacted.append(arg)
    return redacted


def _redact_env(env: dict[str, str]) -> dict[str, str]:
    return {k: _REDACTED if _is_secret_name(k) else v for k, v in env.items()}


def _redact_server_args(args: Any) -> Any:
    """Copy of (possibly nested) server args with secret-named keys' values masked."""
    if isinstance(args, dict):
        return {
            k: _REDACTED
            if isinstance(k, str) and _is_secret_name(k)
            else _redact_server_args(v)
            for k, v in args.items()
        }
    if isinstance(args, list):
        return [_redact_server_args(v) for v in args]
    return args


_MIN_SUBSTRING_SECRET_LEN = 8


def _secret_forms(secret: str) -> list[str]:
    """A secret as written raw and as escaped when servers print it.

    vLLM and SGLang log their args as a Python dict (repr) or JSON, which
    escapes backslashes and quotes, so the raw value may not appear.
    """
    return [
        secret,
        repr(secret)[1:-1],
        repr(secret + '"')[1:-2],  # repr in single quotes, escaping '
        json.dumps(secret)[1:-1],
    ]


def _output_redactor(secrets: list[str]) -> Callable[[str], str]:
    """Build a function that masks secret values in server output lines.

    Secrets of at least `_MIN_SUBSTRING_SECRET_LEN` chars are masked wherever
    they appear. Shorter ones (e.g. "test") are masked only as quoted values,
    as servers echo their args, so they don't blank unrelated output. Escaped
    forms of each secret (see `_secret_forms()`) are masked too.
    """

    def forms(short: bool) -> list[str]:
        # deduplicated, longest first, so a form that contains another is masked whole
        found = {
            form
            for s in secrets
            if s and (len(s) < _MIN_SUBSTRING_SECRET_LEN) == short
            for form in _secret_forms(s)
        }
        return sorted(found, key=len, reverse=True)

    long_forms = forms(short=False)
    short_forms = forms(short=True)

    def redact(line: str) -> str:
        for form in long_forms:
            line = line.replace(form, _REDACTED)
        for form in short_forms:
            for quote in ("'", '"'):
                line = line.replace(
                    f"{quote}{form}{quote}", f"{quote}{_REDACTED}{quote}"
                )
        return line

    return redact


def _command_secrets(command: list[str]) -> list[str]:
    """Secret values in a command, i.e. the args that `redact_command()` masks."""
    return [
        arg.partition("=")[2] if arg.startswith("--") else arg
        for arg, shown in zip(command, redact_command(command))
        if arg != shown
    ]


def generate_api_key() -> str:
    """Generate a random API key for a server Inspect starts.

    The key never begins with "-", so the server's argument parser reads it
    as the value of `--api-key` rather than as another flag.
    """
    while True:
        key = secrets.token_urlsafe(32)
        if not key.startswith("-"):
            return key


_API_KEY_SERVER_ARGS = ("api_key", "api-key")


def split_api_key_server_arg(
    server_args: dict[str, Any],
) -> tuple[dict[str, Any], str | None]:
    """Take the API key out of a server's args, whichever way it is spelled.

    A provider chooses one key for a server it starts and hands it to the
    server once. Left in the args, a key would become a second `--api-key`
    on the command line, where other users of the machine can read it and
    where it can disagree with the key Inspect sends.

    Returns:
        The args without `api_key` / `api-key`, and the key they held (None
        if they held none or an empty one).
    """
    remaining = {k: v for k, v in server_args.items() if k not in _API_KEY_SERVER_ARGS}
    for name in _API_KEY_SERVER_ARGS:
        value = server_args.get(name)
        if value:
            return remaining, str(value)
    return remaining, None


def resolve_launch_api_key(env_var: str, configured: str | None) -> str | None:
    """The key configured for a server Inspect starts, as hooks resolve it.

    `configured` is the key given to the provider; without one, `env_var` is
    read now, so a value loaded after the model was created still counts.
    `override_api_key` hooks (and the `INSPECT_API_KEY_OVERRIDE` callback) see
    that value, or an empty one when there is none. Only None from them keeps
    the original: an empty answer means no key, so a reference a hook declined
    to resolve never becomes the server's key. The environment is not changed.

    Returns:
        The key, or None or an empty string when the caller should use a
        server-args key or generate one.
    """
    from inspect_ai.hooks._hooks import override_api_key
    from inspect_ai.model._model_info import MODEL_INFO_LOOKUP_API_KEY

    # the model info lookup's placeholder is public, so it is never a key
    if configured == MODEL_INFO_LOOKUP_API_KEY:
        configured = None
    key = configured if configured is not None else os.environ.get(env_var)
    override = override_api_key(env_var, key or "")
    return key if override is None else override


def load_server_config_file(path: str, server_type: str) -> Any:
    """Load a server's YAML config file, without quoting it in errors.

    A config file can hold an API key, and a YAML parse error quotes the text
    it failed on. The error raised here names the file and the position only,
    and does not chain the parser's error.
    """
    import yaml

    position = ""
    try:
        with open(path, "r") as f:
            return yaml.safe_load(f)
    except yaml.YAMLError as ex:
        mark = getattr(ex, "problem_mark", None)
        if mark is not None:
            position = f" (line {mark.line + 1}, column {mark.column + 1})"
    raise PrerequisiteError(
        f"The {server_type} config file {path} is not valid YAML{position}."
    )


def local_server_url_host(host: str) -> str:
    """The host Inspect connects to for a server bound to `host`.

    A server bound to one address is reached at that address, as it was
    given: `localhost` can resolve to another address family than the one the
    server listens on, where a different program may hold the same port. A
    server bound to every interface is reached at the loopback address of the
    same family.
    """
    if host in ("", "0.0.0.0"):
        return "127.0.0.1"
    if host == "::":
        return "[::1]"
    return f"[{host}]" if ":" in host and not host.startswith("[") else host


def reserve_port(
    host: str, start: int = 30000, end: int = 40000
) -> Tuple[int, socket.socket]:
    """
    Reserve an available port by trying to bind a socket.

    Args:
        host: Host to bind to
        start: Minimum port number to try
        end: Maximum port number to try

    Returns:
        A tuple (port, lock_socket) where `lock_socket` is kept open to hold the lock.
    """
    is_macos = platform.system() == "Darwin"

    if is_macos:
        logger.info(
            "MacOS system detected. A free binding port will be identified, but not reserved until the server binds to it."
        )
        # On macOS, let the OS pick a free port but not open it
        # It leads to a small racode condition window until the port
        # is actually opened by the llm server
        with socket.socket(_socket_family(host), socket.SOCK_STREAM) as s:
            s.bind((host, 0))  # Bind to any free port
            port = s.getsockname()[1]
        return port, s

    # Non-macOS behavior: try ports in range
    candidates = list(range(start, end))
    random.shuffle(candidates)

    for port in candidates:
        sock = socket.socket(_socket_family(host), socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            # Attempt to bind to the port on localhost
            sock.bind((host, port))
            return port, sock
        except socket.error:
            sock.close()  # Failed to bind, try next port
            continue
    raise RuntimeError("No free port available.")


def _socket_family(host: str) -> socket.AddressFamily:
    """The address family of a bind address: IPv6 for a literal such as `::1`."""
    return socket.AF_INET6 if ":" in host else socket.AF_INET


def check_api_key_header_value(api_key: str | None, server_type: str) -> None:
    """Stop if an API key cannot be sent in an HTTP Authorization header.

    A key read from a file often ends in a newline. HTTP clients reject such
    a header, and their errors and debug logs quote it, key included, so the
    key is refused before any request is made. The error omits the value.
    """
    if api_key and (
        api_key != api_key.strip()
        or any(ord(c) < 0x20 or ord(c) >= 0x7F for c in api_key)
    ):
        raise PrerequisiteError(
            f"The API key for the {server_type} server cannot be sent in an HTTP "
            "header: it has leading or trailing whitespace (for example a "
            "newline read from a file), a control character or a non-ASCII "
            "character. Remove those characters from the key."
        )


def release_port(lock_socket: socket.socket) -> None:
    """
    Release the reserved port by closing the lock socket.

    Args:
        lock_socket: The socket to close
    """
    try:
        lock_socket.close()
    except Exception as e:
        logger.error(f"Error closing socket: {e}")


def execute_shell_command(
    command: list[str],
    env: Optional[dict[str, str]] = None,
    secrets: Optional[list[str]] = None,
) -> subprocess.Popen[str]:
    """
    Execute a command and return its process handle.

    Args:
        command: List of command arguments
        env: Optional environment variables to pass to the subprocess
        secrets: Secret values that reach the process some other way than
            the command (e.g. in its environment), to mask in its logged output

    Returns:
        A subprocess.Popen object representing the running process
    """
    # Create a process environment by copying current environment and updating with new values
    process_env = os.environ.copy()
    if env:
        process_env.update(env)

    # Create a process that redirects output to pipes so we can capture it
    process = subprocess.Popen(
        command,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        bufsize=1,  # Line buffered
        env=process_env,  # Pass the environment variables
    )

    redact_line = _output_redactor(_command_secrets(command) + (secrets or []))

    # Set up background thread to read and log stdout
    def log_output() -> None:
        if process.stdout is None:
            return
        for line in iter(process.stdout.readline, ""):
            if line:
                logger.debug(redact_line(line.strip()))
        process.stdout.close()

    # Set up background thread to read and log stderr
    def log_error() -> None:
        if process.stderr is None:
            return
        for line in iter(process.stderr.readline, ""):
            if line:
                logger.info(redact_line(line.strip()))
        process.stderr.close()

    # Start background threads to handle output
    import threading

    threading.Thread(target=log_output, daemon=True).start()
    threading.Thread(target=log_error, daemon=True).start()

    logger.info(f"Started server with command: {' '.join(redact_command(command))}")
    return process


def kill_process_tree(pid: int) -> None:
    """
    Kill a process and all its children.

    Args:
        pid: Process ID to kill
    """
    try:
        # Send SIGTERM
        subprocess.run(["pkill", "-TERM", "-P", str(pid)], check=False)
        subprocess.run(["kill", "-TERM", str(pid)], check=False)
        time.sleep(1)

        # If process still exists, send SIGKILL
        try:
            os.kill(pid, 0)  # Check if process exists
            subprocess.run(["pkill", "-KILL", "-P", str(pid)], check=False)
            subprocess.run(["kill", "-KILL", str(pid)], check=False)
        except OSError:
            pass  # Process already terminated
    except Exception as e:
        logger.error(f"Error killing process tree: {e}")


def launch_server_cmd(
    command: list[str],
    host: str = "127.0.0.1",
    port: Optional[int] = None,
    env: Optional[dict[str, str]] = None,
    secrets: Optional[list[str]] = None,
) -> Tuple[subprocess.Popen[str], int, list[str]]:
    """
    Launch a server process with the given base command and return the process, port, and full command.

    Args:
        command: Base command to execute
        host: Host to bind to
        port: Port to bind to. If None, a free port is reserved.
        env: Optional environment variables to pass to the subprocess
        secrets: Secret values to mask in the process's logged output

    Returns:
        Tuple of (process, port, full_command)
    """
    if port is None:
        port, lock_socket = reserve_port(host)
    else:
        lock_socket = None

    full_command = command + ["--port", str(port)]
    logger.info(f"Launching server on port {port}")

    process = execute_shell_command(full_command, env=env, secrets=secrets)

    if lock_socket is not None:
        process_socket_map[process] = lock_socket

    return process, port, full_command


def terminate_process(process: subprocess.Popen[str]) -> None:
    """
    Terminate the process and automatically release the reserved port.

    Args:
        process: The process to terminate
    """
    kill_process_tree(process.pid)

    lock_socket = process_socket_map.pop(process, None)
    if lock_socket is not None:
        release_port(lock_socket)


def wait_for_server(
    base_url: str,
    process: subprocess.Popen[str],
    full_command: Optional[list[str]] = None,
    env: Optional[dict[str, str]] = None,
    timeout: Optional[int] = None,
    api_key: Optional[str] = None,
) -> None:
    """
    Wait for the server to be ready by polling the /v1/models endpoint.

    The server is one this process started, so requests go straight to it:
    proxies set in the environment (e.g. `HTTP_PROXY`) are not used, and so
    never receive the API key.

    Args:
        base_url: The base URL of the server
        process: The subprocess running the server
        full_command: The full command used to launch the server
        env: The environment variables to use for the request
        timeout: Maximum time to wait in seconds. None means wait forever.
        api_key: The API key to use for the request
    """
    check_api_key_header_value(api_key, "local")
    logger.info(f"Waiting for server at {base_url} to become ready...")
    start_time = time.time()
    debug_advice = "Try rerunning with '--log-level debug' to see the full traceback."
    if full_command:
        debug_advice += " Alternatively, you can run the following launch command manually to see the full traceback:\n\n"
        shown_env = _redact_env(env or {})
        if shown_env:
            debug_advice += " ".join([f"{k}={v}" for k, v in shown_env.items()]) + " "
        shown_command = redact_command(full_command)
        debug_advice += " ".join(shown_command) + "\n\n"
        if shown_command != full_command or shown_env != (env or {}):
            debug_advice += (
                f"(Secret values are shown as {_REDACTED}; substitute your own.)\n\n"
            )

    while True:
        # Check for timeout first
        if timeout and time.time() - start_time > timeout:
            error_msg = f"Server did not become ready within timeout period ({timeout} seconds). Try increasing the timeout with '-M timeout=...'. {debug_advice}"
            logger.error(error_msg)
            raise TimeoutError(error_msg)

        # Check if the process is still alive
        if process.poll() is not None:
            exit_code = process.poll()
            error_msg = f"Server process exited unexpectedly with code {exit_code}. {debug_advice}"
            logger.error(error_msg)
            raise RuntimeError(error_msg)

        try:
            response = httpx.get(
                f"{base_url}/v1/models",
                headers={"Authorization": f"Bearer {api_key or 'None'}"},
                timeout=5.0,  # Short timeout for individual requests
                trust_env=False,
            )
            if response.status_code == 200:
                logger.info("Server is ready.")
                break

            # Log non-200 status but don't treat as hard error yet
            logger.debug(
                f"Server check returned status {response.status_code}, retrying..."
            )
        except httpx.RequestError as e:
            # Log connection errors but don't treat as hard error yet
            # the type only: the message can carry the Authorization header
            logger.debug(f"Server check failed: {type(e).__name__}, retrying...")
            pass  # Request failed (e.g., connection refused), will retry

        # Wait before the next poll attempt
        time.sleep(1)


def start_local_server(
    base_cmd: list[str],
    host: str,
    port: Optional[int] = None,
    api_key: Optional[str] = None,
    server_type: str = "server",
    timeout: Optional[int] = DEFAULT_TIMEOUT,
    server_args: Optional[dict[str, Any]] = None,
    env: Optional[dict[str, str]] = None,
) -> Tuple[str, subprocess.Popen[str], int]:
    """
    Start a server with the given command and handle potential errors.

    Args:
        base_cmd: List of base command arguments
        host: Host to bind to
        port: Port to bind to. If None, a free port is reserved.
        api_key: API key the server was given, used to check that it is
            ready. The caller hands the key to the server (in `base_cmd` or
            `env`); it is masked in the server's logged output either way.
        server_type: Type of server being started (for error messages)
        timeout: Maximum time to wait for server to become ready
        server_args: Additional server arguments to pass to the command
        env: Optional environment variables to pass to the subprocess
    Returns:
        Tuple of (base_url, process, port)

    Raises:
        RuntimeError: If server fails to start
    """
    # before anything is started: see check_api_key_header_value()
    check_api_key_header_value(api_key, server_type)

    full_command = base_cmd
    server_process = None

    # Initialize environment variables if not provided
    process_env = {} if env is None else env.copy()

    if server_args:
        for key, value in server_args.items():
            # Convert Python style args (underscore) to CLI style (dash)
            cli_key = _server_arg_to_cli_key(key)
            if isinstance(value, bool):
                if value:
                    full_command.append(f"--{cli_key}")
                else:
                    logger.info(f"Skipping --{cli_key} (set to False)")
            elif value is None:
                full_command.append(f"--{cli_key}")
            else:
                full_command.extend([f"--{cli_key}", str(value)])

    try:
        server_process, found_port, full_command = launch_server_cmd(
            full_command,
            host=host,
            port=port,
            env=process_env,
            secrets=[api_key] if api_key else None,
        )
        url_host = local_server_url_host(host)
        base_url = f"http://{url_host}:{found_port}/v1"
        wait_for_server(
            f"http://{url_host}:{found_port}",
            server_process,
            api_key=api_key,
            timeout=timeout,
            full_command=full_command,
            env=process_env,
        )
        return base_url, server_process, found_port
    except Exception as e:
        # Cleanup any partially started server
        if server_process:
            terminate_process(server_process)

        # Re-raise with more context
        raise RuntimeError(f"Failed to start {server_type} server: {str(e)}") from e


def merge_env_server_args(
    env_var_name: str,
    provided_args: Dict[str, Any],
    logger: logging.Logger,
) -> Dict[str, Any]:
    """
    Load server arguments from an environment variable and merge them with provided arguments.

    Args:
        env_var_name: Name of the environment variable containing JSON server args
        provided_args: Dictionary of server arguments provided by the user
        logger: Logger instance to log messages

    Returns:
        Dictionary of merged server arguments, with provided args taking precedence
    """
    env_server_args = {}
    server_args_json = os.environ.get(env_var_name)

    if server_args_json:
        try:
            env_server_args = json.loads(server_args_json)
            logger.info(
                f"Loaded server args from environment {env_var_name}: "
                f"{_redact_server_args(env_server_args)}"
            )
        except json.JSONDecodeError as ex:
            # the raw value may hold secrets, so report only the parse error
            logger.warning(f"Failed to parse {env_var_name} as JSON: {ex}")

    # Merge environment args with provided args (provided args take precedence)
    return {**env_server_args, **provided_args}


def configure_devices(
    server_args: dict[str, Any], parallel_size_param: str = "tensor_parallel_size"
) -> tuple[dict[str, Any], dict[str, str]]:
    """Configure device settings and return updated server args and environment variables.

    Args:
        server_args: Dictionary of server arguments
        parallel_size_param: Name of parameter to set with device count if not specified

    Returns:
        Tuple of (updated server arguments dict, environment variables dict)
    """
    result = server_args.copy()
    env_vars = {}

    devices = None
    if "device" in result and "devices" in result:
        raise ValueError("Cannot specify both device and devices in server args")
    elif "devices" in result:
        devices = result.pop("devices")
    elif "device" in result:
        devices = result.pop("device")

    if devices is not None:
        # Convert device list to comma-separated string if needed
        if isinstance(devices, list):
            device_str = ",".join(map(str, devices))
        else:
            device_str = str(devices)

        # Add to env_vars instead of setting os.environ directly
        env_vars["CUDA_VISIBLE_DEVICES"] = device_str

        device_count = len(device_str.split(","))

        # Set parallel size parameter if not explicitly provided
        if parallel_size_param not in result:
            result[parallel_size_param] = device_count

    return result, env_vars


def get_machine_ip() -> str | None:
    try:
        # Create a socket to determine the primary network interface IP
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.settimeout(0)
        # Connect to an external address (doesn't actually send data)
        s.connect(("8.8.8.8", 80))
        ip = str(s.getsockname()[0])
        s.close()
        return ip
    except Exception:
        return None
