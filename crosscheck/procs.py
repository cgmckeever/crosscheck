"""Run an adapter command: no shell, own process group, hard timeout."""

import os
import shlex
import signal
import subprocess
from dataclasses import dataclass


@dataclass
class Result:
    status: str  # ok | failed | timeout
    exit_code: int | None = None
    stdout: bytes = b""
    detail: str = ""


def split(command):
    """shlex.split that refuses an empty command (ValueError)."""
    argv = shlex.split(command)
    if not argv:
        raise ValueError("empty command")
    return argv


def _kill_group(process):
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        process.kill()


def run(command, data, timeout):
    try:
        process = subprocess.Popen(
            split(command), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            start_new_session=True)
    except (OSError, ValueError) as e:
        return Result("failed", detail=f"cannot start command: {e}")
    try:
        out, err = process.communicate(data, timeout=timeout)
    except subprocess.TimeoutExpired:
        _kill_group(process)
        try:
            process.communicate(timeout=1)
        except subprocess.TimeoutExpired:  # a detached grandchild still holds the pipes
            for pipe in (process.stdin, process.stdout, process.stderr):
                pipe.close()
        return Result("timeout", detail=f"timed out after {timeout:g}s")
    except BaseException:
        _kill_group(process)
        raise
    if process.returncode != 0:
        tail = err.decode("utf-8", "replace").strip()[-500:]
        return Result("failed", process.returncode, out,
                      f"exit code {process.returncode}" + (f": {tail}" if tail else ""))
    return Result("ok", 0, out)
