"""Sandbox factory and public exports."""
from __future__ import annotations

from pathlib import Path
from typing import Optional

from ..config import Config
from .base import ExecResult, SandboxBackend, SandboxError, resolve_safe_workspace_path
from .docker_env import DockerSandbox, is_docker_available
from .local_env import LocalSubprocessSandbox
from .repo_manager import RepoManager, normalize_repo_key, resolve_git_url


def create_sandbox(
    workspace: Path,
    config: Optional[Config] = None,
    repo_venv: Optional[Path] = None,
) -> SandboxBackend:
    """Create the configured sandbox backend ('auto' prefers Docker when daemon is live)."""
    cfg = config or Config()
    mode = cfg.sandbox_backend
    if mode == "docker":
        return DockerSandbox(
            workspace=workspace,
            image=cfg.docker_image,
            mem_limit=cfg.docker_mem_limit,
            nano_cpus=cfg.docker_nano_cpus,
            pids_limit=cfg.docker_pids_limit,
            network_disabled=cfg.docker_network_disabled,
        )
    if mode == "auto" and is_docker_available():
        return DockerSandbox(
            workspace=workspace,
            image=cfg.docker_image,
            mem_limit=cfg.docker_mem_limit,
            nano_cpus=cfg.docker_nano_cpus,
            pids_limit=cfg.docker_pids_limit,
            network_disabled=cfg.docker_network_disabled,
        )
    return LocalSubprocessSandbox(workspace=workspace, repo_venv=repo_venv)


__all__ = [
    "ExecResult",
    "SandboxBackend",
    "SandboxError",
    "DockerSandbox",
    "LocalSubprocessSandbox",
    "is_docker_available",
    "resolve_safe_workspace_path",
    "create_sandbox",
    "RepoManager",
    "normalize_repo_key",
    "resolve_git_url",
]
