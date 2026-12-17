"""Pydantic v2 API request and response schemas."""
from __future__ import annotations

from typing import Any, Dict, List, Literal, Optional
from pydantic import BaseModel, Field


class CreateTaskRequest(BaseModel):
    repo: str = Field(..., min_length=1, description="GitHub slug ('psf/requests') or cached repo path")
    base_commit: str = Field(..., min_length=6, description="Target commit SHA before bug fix")
    problem_statement: str = Field(..., min_length=5, description="Issue description and traceback")
    instance_id: Optional[str] = Field(default=None, description="Optional human-readable task identifier")
    hints_text: str = Field(default="")
    max_steps: int = Field(default=25, ge=1, le=50)
    priority: Literal["interactive", "batch"] = Field(default="interactive")
    sandbox_backend: Literal["auto", "docker", "local"] = Field(default="auto")
    simulate_mode: Optional[Literal["circuit_breaker", "quick_fix"]] = Field(
        default=None,
        description="Optional teaching simulation mode running real sandbox tools without external LLM API cost",
    )


class TaskSubmitResponse(BaseModel):
    task_id: str
    instance_id: str
    status: str
    rq_job_id: Optional[str] = None
    deduplicated: bool = False


class HealthResponse(BaseModel):
    status: str
    postgres_ok: bool
    redis_ok: bool
    queue_depths: Dict[str, int]
