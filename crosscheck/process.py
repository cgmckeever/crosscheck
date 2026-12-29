"""Running operator-supplied commands: no shell, a hard timeout, no survivors."""

import contextlib
import os
import signal
import subprocess
from typing import NamedTuple


class Result(NamedTuple):
    status: str  # "ok", "failed" or "timeout"
    exit_code: int | None  # None if it never started or was killed
    stdout: bytes
    stderr: bytes


def run_command(argv: list[str], data: bytes, timeout: float, *, capture: bool) -> Result:
    """Pipe `data` to a command in its own process group, which is killed on timeout.

    Without `capture` its output is discarded, and children it leaves in the
    background do not count as still running.
    """
    output = subprocess.PIPE if capture else subprocess.DEVNULL
    try:
        process = subprocess.Popen(
            argv, stdin=subprocess.PIPE, stdout=output, stderr=output, start_new_session=True,
        )
    except (OSError, ValueError, IndexError) as exc:  # missing program, NUL byte, empty command
        return Result("failed", None, b"", str(exc).encode("utf-8", "replace"))
    with process:
        try:
            stdout, stderr = process.communicate(data, timeout=timeout)
        except BaseException as exc:  # Ctrl-C does not reach the new session by itself
            with contextlib.suppress(OSError):
                os.killpg(process.pid, signal.SIGKILL)
            if isinstance(exc, subprocess.TimeoutExpired):
                return Result("timeout", None, b"", b"")
            raise
    status = "ok" if process.returncode == 0 else "failed"
    return Result(status, process.returncode, stdout or b"", stderr or b"")
