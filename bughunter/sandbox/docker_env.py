"""Docker-isolated execution sandbox with strict resource quotas and dual-layer timeout kill."""
from __future__ import annotations

import atexit
import os
import shlex
import threading
import time
from pathlib import Path
from typing import Any, Dict, Optional

from .base import ExecResult, SandboxBackend, SandboxError


def is_docker_available() -> bool:
    """Return True if the Docker Python SDK and a live Docker daemon are reachable."""
    try:
        import docker  # type: ignore

        client = docker.from_env(timeout=3)
        client.ping()
        return True
    except Exception:
        return False


def _default_non_root_user() -> str:
    uid = getattr(os, "getuid", lambda: 1000)()
    gid = getattr(os, "getgid", lambda: 1000)()
    if uid == 0:
        return "1000:1000"
    return f"{uid}:{gid}"


class DockerSandbox(SandboxBackend):
    """Task-level isolated Docker container sandbox.

    Enforces:
    - Network isolation (`network_disabled=True`)
    - Memory (`mem_limit=memswap_limit`), CPU (`nano_cpus`), and PID (`pids_limit`) quotas
    - Dropped Linux capabilities (`cap_drop=['ALL']`), `no-new-privileges`, non-root UID:GID
    - Dual-layer timeout enforcement:
      1. In-container `timeout --signal=TERM --kill-after=5s` process-group termination
      2. Host watchdog thread forcing container reset if `exec_run` hangs
    """

    def __init__(
        self,
        workspace: Path,
        image: str = "bughunter-py310-base:latest",
        mem_limit: str = "2g",
        nano_cpus: int = 2_000_000_000,
        pids_limit: int = 128,
        network_disabled: bool = True,
        user: Optional[str] = None,
        docker_client: Optional[Any] = None,
        watchdog_grace_sec: float = 8.0,
    ) -> None:
        super().__init__(workspace)
        self.image = image
        self.mem_limit = mem_limit
        self.nano_cpus = nano_cpus
        self.pids_limit = pids_limit
        self.network_disabled = network_disabled
        self.user = user or _default_non_root_user()
        self._client = docker_client
        self._container: Optional[Any] = None
        self._watchdog_grace_sec = watchdog_grace_sec
        self._lock = threading.Lock()
        self._atexit_registered = False

    @property
    def backend_name(self) -> str:
        return "docker"

    def _get_client(self) -> Any:
        if self._client is not None:
            return self._client
        try:
            import docker  # type: ignore

            self._client = docker.from_env()
            return self._client
        except Exception as exc:
            raise SandboxError(f"Docker daemon unavailable: {exc}") from exc

    def start(self) -> None:
        with self._lock:
            if self._container is not None:
                return
            if not self.workspace.is_dir():
                raise SandboxError(f"Workspace directory does not exist: {self.workspace}")
            client = self._get_client()
            try:
                self._container = client.containers.run(  # docker run 拉起容器
                    image=self.image,
                    command="sleep infinity",
                    detach=True,
                    working_dir="/workspace",
                    volumes={str(self.workspace): {"bind": "/workspace", "mode": "rw"}},
                    network_disabled=self.network_disabled,
                    mem_limit=self.mem_limit,
                    memswap_limit=self.mem_limit,
                    nano_cpus=self.nano_cpus,
                    pids_limit=self.pids_limit,
                    cap_drop=["ALL"],
                    security_opt=["no-new-privileges:true"],
                    user=self.user,
                    tmpfs={"/tmp": "size=256m,noexec"},
                )
            except Exception as exc:
                raise SandboxError(f"Failed to start Docker container ({self.image}): {exc}") from exc

            if not self._atexit_registered:
                atexit.register(self.stop)
                self._atexit_registered = True

    def stop(self) -> None:
        with self._lock:
            container = self._container
            self._container = None
            if container is not None:
                try:   # 任务结束
                    container.remove(force=True)
                except Exception:
                    pass

    def _resolve_container_workdir(self, cwd: Optional[str]) -> str:
        if not cwd or cwd.strip() in (".", "/workspace"):
            return "/workspace"
        rel = cwd.strip().lstrip("/")
        if rel.startswith("workspace/"):
            rel = rel[len("workspace/") :]
        # Validate via workspace confinement on host
        from .base import resolve_safe_workspace_path

        resolved = resolve_safe_workspace_path(self.workspace, rel)
        sub = resolved.relative_to(self.workspace).as_posix()
        return "/workspace" if sub == "." else f"/workspace/{sub}"

    def exec_cmd(
        self,
        cmd: str,
        timeout_sec: int = 45,
        cwd: Optional[str] = None,
        env: Optional[Dict[str, str]] = None,
    ) -> ExecResult:
        if self._container is None:
            raise SandboxError("DockerSandbox is not started")

        timeout_sec = max(1, int(timeout_sec))
        workdir = self._resolve_container_workdir(cwd)
        wrapped_cmd = (
            f"timeout --signal=TERM --kill-after=5s {timeout_sec}s "
            f"bash -lc {shlex.quote(cmd)}"
        )   # bash命令运行测试，第一层超时
        py_path = "/workspace/src:/workspace" if (self.workspace / "src").is_dir() else "/workspace"
        exec_env = {
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONNOUSERSITE": "1",
            "PYTHONPATH": py_path,
        }
        if env:
            exec_env.update(env)

        holder: Dict[str, Any] = {}
        container = self._container
        t0 = time.monotonic()

        def _worker() -> None:
            try:
                exit_code, output = container.exec_run(  # bash命令运行测试，第二层，后台线程记录53秒
                    cmd=["bash", "-c", wrapped_cmd],
                    workdir=workdir,
                    environment=exec_env,
                    demux=True,
                )
                holder["exit_code"] = exit_code
                holder["output"] = output
            except Exception as exc:
                holder["error"] = exc

        worker = threading.Thread(target=_worker, daemon=True)
        worker.start()
        worker.join(timeout=timeout_sec + self._watchdog_grace_sec)
        elapsed_ms = round((time.monotonic() - t0) * 1000.0, 2)

        if worker.is_alive():
            # Layer 2 host watchdog triggered: restart container to guarantee orphan cleanup
            self.stop()
            self.start()
            return ExecResult(
                exit_code=124,
                stdout="",
                stderr=f"Command timed out after {timeout_sec}s (host watchdog reset container).",
                timed_out=True,
                duration_ms=elapsed_ms,
            )

        if "error" in holder:
            raise SandboxError(f"Container exec_run failed: {holder['error']}") from holder["error"]

        exit_code = int(holder.get("exit_code", 1))
        raw_out = holder.get("output")
        stdout_bytes, stderr_bytes = b"", b""
        if isinstance(raw_out, tuple) and len(raw_out) == 2:
            stdout_bytes = raw_out[0] or b""
            stderr_bytes = raw_out[1] or b""
        elif isinstance(raw_out, (bytes, bytearray)):
            stdout_bytes = bytes(raw_out)

        stdout = stdout_bytes.decode("utf-8", errors="replace")
        stderr = stderr_bytes.decode("utf-8", errors="replace")
        timed_out = exit_code in (124, 137)
        if timed_out and not stderr.strip():
            stderr = f"Command timed out after {timeout_sec}s."

        return ExecResult(
            exit_code=exit_code,
            stdout=stdout,
            stderr=stderr,
            timed_out=timed_out,
            duration_ms=elapsed_ms,
        )
