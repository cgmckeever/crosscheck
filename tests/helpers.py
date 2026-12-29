"""Shared test helpers for offline CrossCheck unit tests."""

from __future__ import annotations

import http.server
import json
import os
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent


def run_cli(
    args: list[str],
    *,
    root: Path | None = None,
    env: dict[str, str] | None = None,
    expect_ok: bool | None = None,
) -> tuple[int, str, str]:
    cmd = [sys.executable, "-m", "crosscheck"]
    if root is not None:
        cmd.extend(["--root", str(root)])
    cmd.extend(args)
    full_env = os.environ.copy()
    if env:
        full_env.update(env)
    proc = subprocess.run(
        cmd,
        cwd=str(REPO_ROOT),
        env=full_env,
        capture_output=True,
        text=True,
    )
    if expect_ok is True and proc.returncode != 0:
        raise AssertionError(
            f"Expected exit 0 for {cmd}, got {proc.returncode}.\nSTDOUT: {proc.stdout}\nSTDERR: {proc.stderr}"
        )
    if expect_ok is False and proc.returncode == 0:
        raise AssertionError(
            f"Expected non-zero exit for {cmd}, got 0.\nSTDOUT: {proc.stdout}\nSTDERR: {proc.stderr}"
        )
    return proc.returncode, proc.stdout, proc.stderr


def run_cli_json(
    args: list[str],
    *,
    root: Path | None = None,
    env: dict[str, str] | None = None,
) -> dict[str, Any]:
    rc, stdout, stderr = run_cli(["--json", *args], root=root, env=env, expect_ok=True)
    assert rc == 0
    try:
        data = json.loads(stdout)
    except json.JSONDecodeError as exc:
        raise AssertionError(f"Expected valid JSON on stdout, got: {stdout!r}\nstderr: {stderr!r}") from exc
    assert isinstance(data, dict)
    return data


def write_json(directory: Path, name: str, obj: Any) -> Path:
    path = directory / name
    path.write_text(json.dumps(obj, indent=2), encoding="utf-8")
    return path


class FixtureHTTPServer:
    """Local IPv4 127.0.0.1 HTTP server for offline fetch & redirect tests."""

    def __init__(self, routes: dict[str, tuple[int, dict[str, str], bytes]]) -> None:
        self.routes = routes
        self._server: http.server.ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.base_url: str = ""

    def __enter__(self) -> FixtureHTTPServer:
        routes = self.routes

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                entry = routes.get(self.path)
                if entry is None:
                    self.send_response(404)
                    self.end_headers()
                    self.wfile.write(b"not found")
                    return
                status, headers, body = entry
                self.send_response(status)
                for k, v in headers.items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args: Any) -> None:
                return

        self._server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        host, port = self._server.server_address
        self.base_url = f"http://{host}:{port}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *args: Any) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=2.0)


def make_temp_workspace() -> tuple[tempfile.TemporaryDirectory[str], Path, Path]:
    td = tempfile.TemporaryDirectory()
    base = Path(td.name)
    root = base / "data"
    return td, base, root
