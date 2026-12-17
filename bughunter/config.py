"""Global configuration for BugHunter."""
from __future__ import annotations

from dataclasses import dataclass, field
import os
from pathlib import Path


PACKAGE_ROOT = Path(__file__).resolve().parent
PROJECT_ROOT = PACKAGE_ROOT.parent


@dataclass
class Config:
    # Directory paths (strictly contained inside BugHunter/)
    cache_dir: Path = PROJECT_ROOT / ".cache"
    repo_cache_dir: Path = PROJECT_ROOT / ".cache" / "repos"
    repo_venv_dir: Path = PROJECT_ROOT / ".cache" / "repo_venvs"
    runs_dir: Path = PROJECT_ROOT / "runs"
    workspaces_dir: Path = PROJECT_ROOT / "runs" / "workspaces"
    trajectories_dir: Path = PROJECT_ROOT / "runs" / "trajectories"
    predictions_dir: Path = PROJECT_ROOT / "runs" / "predictions"
    eval_reports_dir: Path = PROJECT_ROOT / "runs" / "eval_reports"
    dataset_path: Path = PROJECT_ROOT / "data" / "swebench_lite_50.jsonl"

    # Sandbox configuration ("auto" | "docker" | "local")
    sandbox_backend: str = "auto"
    docker_image: str = "bughunter-py310-base:latest"
    docker_mem_limit: str = "2g"
    docker_nano_cpus: int = 2_000_000_000
    docker_pids_limit: int = 128
    docker_network_disabled: bool = True
    default_cmd_timeout_sec: int = 45
    max_cmd_timeout_sec: int = 120
    max_tool_output_chars: int = 8000
    max_read_lines: int = 250

    # Agent loop & circuit-breaker guardrails
    max_steps: int = 25
    circuit_breaker_streak: int = 3
    max_rollbacks: int = 2
    keep_recent_tool_outputs: int = 4
    llm_timeout_sec: float = 120.0

    # Platform Service Infrastructure (PostgreSQL + Redis/RQ + FastAPI)
    database_url: str = field(
        default_factory=lambda: os.environ.get(
            "BUGHUNTER_DATABASE_URL",
            "postgresql+psycopg://bughunter:bughunter@localhost:5432/bughunter",
        )
    )
    redis_url: str = field(
        default_factory=lambda: os.environ.get(
            "BUGHUNTER_REDIS_URL",
            "redis://localhost:6379/0",
        )
    )
    rq_job_timeout_sec: int = 300
    dedup_ttl_sec: int = 3600
    github_webhook_secret: str = field(
        default_factory=lambda: os.environ.get("BUGHUNTER_GITHUB_WEBHOOK_SECRET", "")
    )

    def __post_init__(self) -> None:
        if self.sandbox_backend not in ("auto", "docker", "local"):
            raise ValueError("sandbox_backend must be 'auto', 'docker', or 'local'")
        if self.max_steps < 1 or self.circuit_breaker_streak < 2:
            raise ValueError("max_steps >= 1 and circuit_breaker_streak >= 2 required")
        if self.default_cmd_timeout_sec < 1 or self.max_cmd_timeout_sec < self.default_cmd_timeout_sec:
            raise ValueError("invalid timeout configuration")

    def ensure_dirs(self) -> None:
        for path in (
            self.repo_cache_dir,
            self.repo_venv_dir,
            self.workspaces_dir,
            self.trajectories_dir,
            self.predictions_dir,
            self.eval_reports_dir,
        ):
            path.mkdir(parents=True, exist_ok=True)
