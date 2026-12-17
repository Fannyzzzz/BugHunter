"""Sidecar phase state tracker, attempt history, circuit-breaker trigger, and verification guard."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from enum import Enum
from typing import Any, Dict, List, Optional


class Phase(str, Enum):
    LOCATE = "LOCATE"
    REPRODUCE = "REPRODUCE"
    PATCH = "PATCH"
    VERIFY = "VERIFY"
    SOLVED = "SOLVED"
    FAILED = "FAILED"


@dataclass
class AttemptRecord:
    step: int
    phase: str
    changed_files: List[str]
    git_diff_preview: str
    test_target: str
    test_status: str
    error_summary: str
    error_fingerprint: str


@dataclass
class RollbackRecord:
    step: int
    rollback_index: int
    error_fingerprint: str
    streak: int
    discarded_files: List[str]
    discarded_diff_preview: str


@dataclass
class AgentState:
    phase: Phase = Phase.LOCATE
    step: int = 0
    max_steps: int = 25
    reproduced: bool = False
    baseline_error_fingerprint: str = ""
    dirty_since_last_test: bool = False
    last_test_status: str = ""
    last_test_target: str = ""
    consecutive_same_error: int = 0
    last_error_fingerprint: str = ""
    last_streak_step: int = -1
    rollback_count: int = 0
    max_rollbacks: int = 2
    termination_rejections: int = 0
    max_termination_rejections: int = 1
    empty_patch_rejections: int = 0
    max_empty_patch_rejections: int = 2
    best_diff: str = ""
    attempts: List[AttemptRecord] = field(default_factory=list)
    rollbacks: List[RollbackRecord] = field(default_factory=list)

    def observe_tool_call(
        self,
        step: int,
        tool_name: str,
        args: Dict[str, Any],
        structured: Dict[str, Any],
        current_diff: str,
        changed_files: List[str],
    ) -> None:
        """Passively update phase and error-streak metrics after each tool execution."""
        status = str(structured.get("status", ""))

        if tool_name in ("search_code", "read_file"):
            if self.phase not in (Phase.PATCH, Phase.VERIFY):
                self.phase = Phase.LOCATE
            return

        if tool_name == "edit_file":
            if status == "ok":
                self.phase = Phase.PATCH
                self.dirty_since_last_test = True
            return

        if tool_name == "run_test":
            target = str(args.get("target", ""))
            exit_code = int(structured.get("exit_code", -1))
            fp = str(structured.get("error_fingerprint", "") or "")
            summary = str(structured.get("summary", "") or "")

            # Baseline reproduction run (workspace still clean, no prior patch attempts)
            if not current_diff.strip() and not self.dirty_since_last_test:
                self.phase = Phase.REPRODUCE
                self.last_test_status = status
                self.last_test_target = target
                if status in ("failed", "error", "timeout") and exit_code != 5:
                    self.reproduced = True
                    if fp and not self.baseline_error_fingerprint:
                        self.baseline_error_fingerprint = fp
                return

            # Patch verification run (workspace has modifications)
            self.phase = Phase.VERIFY
            self.dirty_since_last_test = False
            self.last_test_status = status
            self.last_test_target = target

            self.attempts.append(
                AttemptRecord(
                    step=step,
                    phase=self.phase.value,
                    changed_files=list(changed_files),
                    git_diff_preview=current_diff[:1200],
                    test_target=target,
                    test_status=status,
                    error_summary=summary[:300],
                    error_fingerprint=fp,
                )
            )

            if status == "passed":
                self.consecutive_same_error = 0
                self.last_error_fingerprint = ""
                self.last_streak_step = -1
                if current_diff.strip():
                    self.best_diff = current_diff
            elif status in ("failed", "error", "timeout") and exit_code != 5 and fp:
                # Count at most 1 streak increment per step so parallel `run_test` calls
                # in the same turn don't double-penalize a single patch attempt.
                if fp == self.last_error_fingerprint:
                    if self.last_streak_step != step:
                        self.consecutive_same_error += 1
                        self.last_streak_step = step
                else:
                    self.last_error_fingerprint = fp
                    self.consecutive_same_error = 1
                    self.last_streak_step = step
                if not self.best_diff and current_diff.strip():
                    self.best_diff = current_diff

    def should_trigger_circuit_breaker(self, streak_limit: int = 3) -> bool:
        return (
            self.consecutive_same_error >= streak_limit
            and self.rollback_count < self.max_rollbacks
        )

    def record_rollback(
        self,
        step: int,
        discarded_files: List[str],
        discarded_diff: str,
    ) -> RollbackRecord:
        self.rollback_count += 1
        rec = RollbackRecord(
            step=step,
            rollback_index=self.rollback_count,
            error_fingerprint=self.last_error_fingerprint,
            streak=self.consecutive_same_error,
            discarded_files=list(discarded_files),
            discarded_diff_preview=discarded_diff[:1200],
        )
        self.rollbacks.append(rec)
        self.phase = Phase.LOCATE
        self.dirty_since_last_test = False
        self.last_test_status = ""
        self.consecutive_same_error = 0
        self.last_error_fingerprint = ""
        self.last_streak_step = -1
        return rec

    def check_termination_guard(self, current_diff: str) -> Optional[str]:
        """Reject premature termination if no patch exists yet, or code edits are unverified / still failing pytest.

        Two independent rejection budgets:
        - ``empty_patch_rejections``: the model stopped without editing any file (e.g. it emitted
          plain-text reasoning that hit ``max_tokens`` and produced no ``tool_call``). This has its
          own budget so it never starves the unverified-edit guard below.
        - ``termination_rejections``: a patch exists but was not re-verified with ``run_test``.
        """
        has_diff = bool(current_diff.strip())
        if not has_diff:
            # Never-produced-a-patch: only nudge while there is still step budget left, so the
            # agent cannot spin forever on a task it genuinely cannot locate.
            if self.step < self.max_steps and self.empty_patch_rejections < self.max_empty_patch_rejections:
                self.empty_patch_rejections += 1
                return (
                    "<verification_guard reason=\"no_patch\">\n"
                    "You are trying to finish WITHOUT having edited any file, so no patch has been produced. "
                    "This task is NOT complete. Plain-text reasoning does not make progress—only tool calls do. "
                    "Continue now: use `search_code` / `read_file` to locate the faulty code, apply a minimal fix with "
                    "`edit_file`, then verify with `run_test`.\n"
                    "</verification_guard>"
                )
            return None

        if self.termination_rejections >= self.max_termination_rejections:
            return None

        if self.dirty_since_last_test:
            self.termination_rejections += 1
            return (
                "<verification_guard>\n"
                "You modified source files with `edit_file`, but have NOT run `run_test` since your latest edit. "
                "Please call `run_test` on the relevant test target to verify your patch before concluding.\n"
                "</verification_guard>"
            )

        if self.last_test_status in ("failed", "error", "timeout"):
            self.termination_rejections += 1
            return (
                "<verification_guard>\n"
                f"Your latest `run_test` on {self.last_test_target!r} ended with status={self.last_test_status!r}. "
                "Do not stop while tests are still failing—inspect the traceback, adjust your patch, and re-verify.\n"
                "</verification_guard>"
            )

        return None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "phase": self.phase.value,
            "step": self.step,
            "max_steps": self.max_steps,
            "reproduced": self.reproduced,
            "baseline_error_fingerprint": self.baseline_error_fingerprint,
            "dirty_since_last_test": self.dirty_since_last_test,
            "last_test_status": self.last_test_status,
            "last_test_target": self.last_test_target,
            "consecutive_same_error": self.consecutive_same_error,
            "last_error_fingerprint": self.last_error_fingerprint,
            "rollback_count": self.rollback_count,
            "termination_rejections": self.termination_rejections,
            "attempts": [asdict(a) for a in self.attempts],
            "rollbacks": [asdict(r) for r in self.rollbacks],
        }
