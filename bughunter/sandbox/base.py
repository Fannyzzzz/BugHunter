"""Unified SandboxBackend interface and workspace path confinement helpers."""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Optional


class SandboxError(RuntimeError):
    """Raised on sandbox initialization, security violation, or execution failure."""


@dataclass
class ExecResult:
    exit_code: int
    stdout: str
    stderr: str
    timed_out: bool = False
    duration_ms: float = 0.0

    @property
    def output(self) -> str:
        out = self.stdout or ""
        err = self.stderr or ""
        if out and err:
            return f"{out.rstrip()}\n{err}"
        return out or err


def resolve_safe_workspace_path(workspace: Path, relative_path: str) -> Path:
    """Resolve `relative_path` inside `workspace` and block `..` or symlink traversal escapes."""
    ws_root = workspace.resolve()
    raw = (relative_path or ".").strip()
    candidate = (ws_root / raw).resolve()
    try:
        candidate.relative_to(ws_root)
    except ValueError:
        raise SandboxError(f"Path escapes workspace boundary: {relative_path!r}") from None
    return candidate


class SandboxBackend(ABC):
    """Abstract execution sandbox isolating repository commands and tests."""

    def __init__(self, workspace: Path) -> None:
        self.workspace = workspace.resolve()

    @property
    @abstractmethod
    def backend_name(self) -> str:
        """Identifier such as 'docker' or 'local'."""

    @abstractmethod
    def start(self) -> None:
        """Initialize sandbox resources."""

    @abstractmethod
    def stop(self) -> None:
        """Idempotently tear down sandbox resources."""

    @abstractmethod
    def exec_cmd(
        self,
        cmd: str,
        timeout_sec: int = 45,
        cwd: Optional[str] = None,
        env: Optional[Dict[str, str]] = None,
    ) -> ExecResult:
        """Execute a command inside the isolated workspace with hard timeout enforcement."""

    def __enter__(self) -> "SandboxBackend":
        self.start()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.stop()
