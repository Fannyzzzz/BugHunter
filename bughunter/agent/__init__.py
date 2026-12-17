"""Agent scheduling, LLM client, baseline runner, state machine, and circuit-breaker modules."""
from __future__ import annotations

from .baseline import NaiveBaselineRunner
from .context_compact import micro_compact
from .llm_client import DEFAULT_MODEL, LLMResponse, OpenAIChatClient
from .prompts import (
    BUGHUNTER_SYSTEM_PROMPT,
    build_circuit_breaker_prompt,
    build_task_user_prompt,
)
from .runner import BugHunterRunner, SolveResult, SolveTask
from .state_machine import AgentState, AttemptRecord, Phase, RollbackRecord

__all__ = [
    "DEFAULT_MODEL",
    "LLMResponse",
    "OpenAIChatClient",
    "BUGHUNTER_SYSTEM_PROMPT",
    "build_circuit_breaker_prompt",
    "build_task_user_prompt",
    "micro_compact",
    "AgentState",
    "AttemptRecord",
    "Phase",
    "RollbackRecord",
    "BugHunterRunner",
    "NaiveBaselineRunner",
    "SolveResult",
    "SolveTask",
]
