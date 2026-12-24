import re

from inspect_ai.util import sandbox as sandbox_env
from inspect_ai.util._sandbox.identity import (
    sandbox_identity_cwd,
    sandbox_identity_user,
    sandbox_identity_vars,
)

from .._tool import Tool, ToolError, tool

# awk reads an operand as a variable assignment when `=` follows an identifier, or a
# namespaced `identifier::identifier` (gawk 5). A keyword name such as `BEGIN=1` is
# refused instead, with a fatal error rather than a read, so the rule covers that too.
_AWK_ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(::[A-Za-z_][A-Za-z0-9_]*)?=")


def _awk_path_operand(file_path: str) -> str:
    r"""Return a path that awk reads as a file operand rather than as an assignment.

    awk reads an operand shaped like `name=value` as a variable assignment and then
    reads no file, so a file named `report=2026.txt` came back empty and a missing one
    looked like a successful empty read. The value may contain a slash
    (`year=2026/report.txt` is still an assignment), and gawk 5 also accepts a
    namespaced name. So the rule is the assignment shapes awk recognises: `=` after an
    identifier, or after `identifier::identifier`. It also covers the keyword names:
    awk reads no file for `BEGIN=1` either, it exits with a fatal error, so those names
    could not be read at all before.

    A Windows path is left alone. A share (`\\server\share\year=2026\a.txt`), a rooted
    (`\year=2026\a.txt`) and a device (`\\?\C:\year=2026\a.txt`) path start with a
    separator, so the rule does not apply at the first character. A drive path
    (`C:\year=2026\a.txt`) and a drive-relative one (`C:year=2026\a.txt`) start with a
    letter but the next character is a colon, not an equals sign. Adding `./` can change
    how Windows resolves any of them: the first three would resolve against the working
    directory instead of staying absolute, and `C:year=2026\a.txt` is already relative
    to the current directory on drive C, so `./` would move it to the current directory
    on whichever drive is current instead. That is why the test pins the decision rather
    than the effect; a POSIX box cannot show the effect.

    A leading `-` keeps the prefix this tool has always applied. A lone `-` is the case
    that needs it: awk reads it as standard input, which is empty in a sandbox.
    """
    if file_path.startswith("-") or _AWK_ASSIGNMENT.match(file_path):
        return f"./{file_path}"
    return file_path


@tool(parallel=True)
def read_file(
    timeout: int | None = None,
    user: str | None = None,
    sandbox: str | None = None,
) -> Tool:
    """Read-only file reading tool.

    Read file contents from a sandbox environment with optional
    pagination for large files.

    Args:
        timeout: Timeout (in seconds) for read operation.
        user: User to execute as.
        sandbox: Optional sandbox environment name.
    """

    async def execute(
        file_path: str,
        offset: int = 0,
        limit: int | None = None,
    ) -> str:
        """Read the contents of a file.

        Returns the file contents with line numbers prepended. Use
        offset and limit for pagination of large files.

        Args:
            file_path: Path to the file to read.
            offset: Line number to start reading from (0-indexed).
            limit: Maximum number of lines to read. Reads to end
                of file if not specified.
        """
        start = max(0, offset) + 1
        if limit is not None:
            end = start + limit - 1
            awk_prog = (
                f"NR >= {start} && NR <= {end} "
                f'{{ printf "%d\\t%s\\n", NR, $0 }} '
                f"NR > {end} {{ exit }}"
            )
        else:
            awk_prog = f'NR >= {start} {{ printf "%d\\t%s\\n", NR, $0 }}'

        # Pure argv — no shell interpolation of file_path.
        safe_path = _awk_path_operand(file_path)
        sbox = sandbox_env(sandbox)
        result = await sbox.exec(
            cmd=["awk", awk_prog, safe_path],
            cwd=sandbox_identity_cwd(sbox, None),
            timeout=timeout,
            user=sandbox_identity_user(sbox, user, strict=True),
            env=await sandbox_identity_vars(sbox, timeout),
        )

        if not result.success:
            stderr = result.stderr.strip().lower() if result.stderr else ""
            if "no such file" in stderr or "not found" in stderr:
                raise ToolError(f"File not found: {file_path}")
            elif "permission denied" in stderr:
                raise ToolError(f"Permission denied: {file_path}")
            elif "is a directory" in stderr:
                raise ToolError(f"Path is a directory, not a file: {file_path}")
            else:
                raise ToolError(
                    result.stderr.strip()
                    if result.stderr
                    else f"Error reading: {file_path}"
                )

        return result.stdout.rstrip("\n")

    return execute
