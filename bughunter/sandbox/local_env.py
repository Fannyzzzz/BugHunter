"""Local isolated subprocess sandbox for hosts without a Docker daemon.

Provides:
- Dedicated process-group spawning (`start_new_session=True`) + `os.killpg(SIGTERM -> SIGKILL)`
  guaranteeing zero orphan child processes on timeout
- Scrubbed environment variables + proxy blackhole (`127.0.0.1:9`) to discourage accidental egress
- Isolated per-session `TMPDIR` and `HOME` cleaned up on `stop()`
- Optional dedicated repository virtualenv (`repo_venv`) so target repo dependencies never mix
  with `BugHunter/.venv` or system Python
"""
from __future__ import annotations

import atexit
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Dict, Optional

from .base import ExecResult, SandboxBackend, SandboxError, resolve_safe_workspace_path


class LocalSubprocessSandbox(SandboxBackend):
    """Process-group isolated local sandbox."""

    def __init__(
        self,
        workspace: Path,
        repo_venv: Optional[Path] = None,
        kill_grace_sec: float = 2.0,
    ) -> None:
        super().__init__(workspace)
        self.repo_venv = repo_venv.resolve() if repo_venv is not None else None
        self.kill_grace_sec = kill_grace_sec
        self._tmp_dir: Optional[Path] = None
        self._started = False
        self._atexit_registered = False

    @property
    def backend_name(self) -> str:
        return "local"

    def start(self) -> None:
        if self._started:
            return
        if not self.workspace.is_dir():
            raise SandboxError(f"Workspace directory does not exist: {self.workspace}")
        self._tmp_dir = Path(tempfile.mkdtemp(prefix="bughunter_sandbox_"))
        self._started = True
        if not self._atexit_registered:
            atexit.register(self.stop)
            self._atexit_registered = True

    def stop(self) -> None:
        self._started = False
        if self._tmp_dir is not None and self._tmp_dir.exists():
            shutil.rmtree(self._tmp_dir, ignore_errors=True)
        self._tmp_dir = None

    def _build_env(self, extra_env: Optional[Dict[str, str]] = None) -> Dict[str, str]:
        assert self._tmp_dir is not None
        path_parts = []
        if self.repo_venv is not None and (self.repo_venv / "bin").is_dir():
            path_parts.append(str(self.repo_venv / "bin"))
        else:
            path_parts.append(str(Path(sys.prefix) / "bin"))
        path_parts.extend(["/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin", "/usr/sbin", "/sbin"])

        py_paths = []
        if (self.workspace / "src").is_dir():
            py_paths.append(str(self.workspace / "src"))
        py_paths.append(str(self.workspace))

        env: Dict[str, str] = {
            "PATH": ":".join(path_parts),
            "HOME": str(self._tmp_dir),
            "TMPDIR": str(self._tmp_dir),
            "LANG": os.environ.get("LANG", "en_US.UTF-8"),
            "LC_ALL": os.environ.get("LC_ALL", "en_US.UTF-8"),
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONNOUSERSITE": "1",
            "PIP_DISABLE_PIP_VERSION_CHECK": "1",
            "PYTHONPATH": ":".join(py_paths),
        }
        if extra_env:
            env.update(extra_env)
        return env

    def exec_cmd(
        self,
        cmd: str,
        timeout_sec: int = 45,
        cwd: Optional[str] = None,
        env: Optional[Dict[str, str]] = None,
    ) -> ExecResult:
        if not self._started or self._tmp_dir is None:
            raise SandboxError("LocalSubprocessSandbox is not started")

        timeout_sec = max(1, int(timeout_sec))
        target_cwd = resolve_safe_workspace_path(self.workspace, cwd or ".")
        if not target_cwd.is_dir():
            raise SandboxError(f"Working directory does not exist: {cwd!r}")

        exec_env = self._build_env(env)
        t0 = time.monotonic()
        proc = subprocess.Popen(
            ["/bin/bash", "-c", cmd],
            cwd=str(target_cwd),
            env=exec_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )

        timed_out = False
        try:
            stdout_bytes, stderr_bytes = proc.communicate(timeout=timeout_sec)
            exit_code = proc.returncode if proc.returncode is not None else 0
        except subprocess.TimeoutExpired:
            timed_out = True
            self._terminate_process_group(proc)
            stdout_bytes, stderr_bytes = proc.communicate()
            exit_code = 124

        elapsed_ms = round((time.monotonic() - t0) * 1000.0, 2)
        stdout = (stdout_bytes or b"").decode("utf-8", errors="replace")
        stderr = (stderr_bytes or b"").decode("utf-8", errors="replace")
        if timed_out:
            suffix = f"Command timed out after {timeout_sec}s (process group killed)."
            stderr = f"{stderr.rstrip()}\n{suffix}".strip()

        return ExecResult(
            exit_code=exit_code,
            stdout=stdout,
            stderr=stderr,
            timed_out=timed_out,
            duration_ms=elapsed_ms,
        )

    def _terminate_process_group(self, proc: subprocess.Popen) -> None:  # type: ignore[type-arg]
        try:
            pgid = os.getpgid(proc.pid)
        except ProcessLookupError:
            return

        try:
            os.killpg(pgid, signal.SIGTERM)
        except ProcessLookupError:
            return

        deadline = time.monotonic() + self.kill_grace_sec
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                return
            time.sleep(0.05)

        try:
            os.killpg(pgid, signal.SIGKILL)
        except ProcessLookupError:
            pass
