"""Single-loop autonomous ReAct repair runner with circuit-breaker rollback and trajectory logging."""
from __future__ import annotations

import json
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from ..config import Config
from ..sandbox import RepoManager, create_sandbox
from ..tools import ToolDispatcher, build_tool_schemas
from .context_compact import micro_compact
from .llm_client import OpenAIChatClient
from .prompts import (
    build_circuit_breaker_prompt,
    build_system_prompt,
    build_task_user_prompt,
)
from .state_machine import AgentState, Phase


@dataclass
class SolveTask:
    instance_id: str
    repo: str
    base_commit: str
    problem_statement: str
    hints_text: str = ""
    repo_venv: Optional[Path] = None


@dataclass
class SolveResult:
    instance_id: str
    status: str  # "solved" | "failed" | "max_steps_exceeded" | "error"
    model_patch: str
    changed_files: List[str]
    steps_used: int
    rollback_count: int
    reproduced: bool
    last_test_status: str
    final_summary: str
    usage: Dict[str, int] = field(default_factory=dict)
    duration_sec: float = 0.0
    used_best_diff_fallback: bool = False
    trajectory_path: Optional[Path] = None
    patch_path: Optional[Path] = None


class BugHunterRunner:
    """Executes the autonomous repair loop over an isolated workspace and sandbox."""

    def __init__(
        self,
        config: Optional[Config] = None,
        llm_client: Optional[Any] = None,
        on_event: Optional[Callable[[Dict[str, Any]], None]] = None,
        cleanup_workspace: bool = True,
    ) -> None:
        self.config = config or Config()
        self.config.ensure_dirs()
        self.llm_client = llm_client or OpenAIChatClient()
        self.repo_manager = RepoManager(self.config.repo_cache_dir)
        self.on_event = on_event
        self.cleanup_workspace = cleanup_workspace

    def _emit(self, event: Dict[str, Any]) -> None:
        if self.on_event is not None:
            try:
                self.on_event(event)
            except Exception:
                pass

    def solve(self, task: SolveTask) -> SolveResult:
        t0 = time.monotonic()
        safe_id = task.instance_id.replace("/", "__").replace(" ", "_")
        workspace_dir = self.config.workspaces_dir / f"{safe_id}_{int(time.time() * 1000)}"

        state = AgentState(
            max_steps=self.config.max_steps,
            max_rollbacks=self.config.max_rollbacks,
        )
        events_log: List[Dict[str, Any]] = []
        messages: List[Dict[str, Any]] = [
            {"role": "system", "content": build_system_prompt(self.config.max_steps)},
            {
                "role": "user",
                "content": build_task_user_prompt(
                    instance_id=task.instance_id,
                    repo=task.repo,
                    problem_statement=task.problem_statement,
                    hints_text=task.hints_text,
                ),
            },
        ]
        tool_schemas = build_tool_schemas()
        final_summary = ""
        status = "failed"
        model_patch = ""
        changed_files: List[str] = []
        used_best_diff_fallback = False
        peak_turn_prompt_tokens = 0
        gate_saves: Dict[str, int] = {
            "ast_syntax": 0,
            "non_unique_match": 0,
            "search_not_found": 0,
        }
        syntax_error_files: List[str] = []

        try:
            self.repo_manager.prepare_workspace(
                repo_source=task.repo,
                base_commit=task.base_commit,
                workspace_dir=workspace_dir,
            )
            sandbox = create_sandbox(
                workspace=workspace_dir,
                config=self.config,
                repo_venv=task.repo_venv,
            )
            self._emit(
                {
                    "type": "init",
                    "instance_id": task.instance_id,
                    "backend": sandbox.backend_name,
                    "base_commit": task.base_commit,
                }
            )

            with sandbox:
                dispatcher = ToolDispatcher(sandbox=sandbox, config=self.config)

                while state.step < self.config.max_steps:
                    state.step += 1
                    step_no = state.step
                    micro_compact(
                        messages,
                        keep_recent=self.config.keep_recent_tool_outputs,
                        aggressive=False,
                    )

                    resp = self.llm_client.chat(
                        messages=messages,
                        tools=tool_schemas,
                        timeout=self.config.llm_timeout_sec,
                    )
                    turn_pt = int(resp.usage.get("prompt_tokens", 0))
                    if turn_pt > peak_turn_prompt_tokens:
                        peak_turn_prompt_tokens = turn_pt
                    messages.append(resp.assistant_message)

                    # Model chose to stop calling tools -> run post-verification guard!
                    if not resp.tool_calls:
                        current_diff = self.repo_manager.export_diff(workspace_dir, task.base_commit)
                        guard_msg = state.check_termination_guard(current_diff)
                        if guard_msg is not None:
                            messages.append({"role": "user", "content": guard_msg})
                            ev = {
                                "type": "verification_guard_rejected",
                                "reason": "no_patch" if not current_diff.strip() else "unverified",
                                "step": step_no,
                                "dirty_since_last_test": state.dirty_since_last_test,
                                "last_test_status": state.last_test_status,
                            }
                            events_log.append(ev)
                            self._emit(ev)
                            continue

                        final_summary = resp.content
                        if current_diff.strip() and state.last_test_status == "passed" and not state.dirty_since_last_test:
                            state.phase = Phase.SOLVED
                            status = "solved"
                        else:
                            state.phase = Phase.FAILED
                            status = "failed"
                        break

                    # Execute tool calls in order
                    circuit_broken_this_step = False
                    for tc in resp.tool_calls:
                        fn = tc.get("function") or {}
                        t_name = str(fn.get("name") or "")
                        raw_args = str(fn.get("arguments") or "{}")
                        tc_id = str(tc.get("id") or f"call_{step_no}")

                        outcome = dispatcher.dispatch(t_name, raw_args)
                        gate_tag = str(outcome.structured.get("gate_blocked") or "")
                        if gate_tag in gate_saves:
                            gate_saves[gate_tag] += 1
                        messages.append(
                            {
                                "role": "tool",
                                "tool_call_id": tc_id,
                                "content": outcome.serialized_output,
                            }
                        )

                        current_diff = self.repo_manager.export_diff(workspace_dir, task.base_commit)
                        curr_changed = self.repo_manager.changed_files(workspace_dir, task.base_commit)
                        state.observe_tool_call(
                            step=step_no,
                            tool_name=t_name,
                            args=outcome.args,
                            structured=outcome.structured,
                            current_diff=current_diff,
                            changed_files=curr_changed,
                        )

                        step_ev = {
                            "type": "tool_call",
                            "step": step_no,
                            "phase": state.phase.value,
                            "tool": t_name,
                            "args": outcome.args,
                            "tool_status": outcome.structured.get("status", ""),
                            "error_fingerprint": outcome.structured.get("error_fingerprint", ""),
                            "consecutive_same_error": state.consecutive_same_error,
                        }
                        events_log.append(step_ev)
                        self._emit(step_ev)

                        # Check 3-streak identical error fingerprint circuit breaker!
                        if state.should_trigger_circuit_breaker(self.config.circuit_breaker_streak):
                            last_err_summary = (
                                state.attempts[-1].error_summary if state.attempts else ""
                            )
                            rb_rec = state.record_rollback(
                                step=step_no,
                                discarded_files=curr_changed,
                                discarded_diff=current_diff,
                            )
                            self.repo_manager.reset_hard(workspace_dir, task.base_commit)
                            dispatcher.clear_seen_cache()
                            micro_compact(messages, keep_recent=2, aggressive=True)

                            cb_prompt = build_circuit_breaker_prompt(
                                rollback_index=rb_rec.rollback_index,
                                max_rollbacks=self.config.max_rollbacks,
                                error_fingerprint=rb_rec.error_fingerprint,
                                streak=rb_rec.streak,
                                discarded_files=rb_rec.discarded_files,
                                discarded_diff_preview=rb_rec.discarded_diff_preview,
                                last_error_summary=last_err_summary,
                            )
                            messages.append({"role": "user", "content": cb_prompt})
                            cb_ev = {
                                "type": "circuit_breaker",
                                "step": step_no,
                                "rollback_index": rb_rec.rollback_index,
                                "error_fingerprint": rb_rec.error_fingerprint,
                                "discarded_files": rb_rec.discarded_files,
                            }
                            events_log.append(cb_ev)
                            self._emit(cb_ev)
                            circuit_broken_this_step = True
                            break

                    if circuit_broken_this_step:
                        continue

                    # Step-budget pacing reminder (modeled on learn-claude-code s03 <reminder>)
                    remaining = self.config.max_steps - step_no
                    mid_step = max(5, self.config.max_steps // 2)
                    post_step_diff = self.repo_manager.export_diff(workspace_dir, task.base_commit)
                    post_changed = self.repo_manager.changed_files(workspace_dir, task.base_commit)
                    has_prod_edit = any("test" not in Path(p).name.lower() for p in post_changed)
                    if step_no == mid_step and not has_prod_edit:
                        messages.append(
                            {
                                "role": "user",
                                "content": (
                                    f"<step_budget_reminder step=\"{step_no}/{self.config.max_steps}\">\n"
                                    f"Half of your step budget is used ({remaining} steps left) and no production source file has been patched yet. "
                                    "Apply your minimal root-cause fix in the production source file with `edit_file` now, and verify with `run_test`.\n"
                                    "</step_budget_reminder>"
                                ),
                            }
                        )
                    elif remaining == 2 and (not post_step_diff.strip() or state.dirty_since_last_test or state.last_test_status != "passed"):
                        messages.append(
                            {
                                "role": "user",
                                "content": (
                                    f"<step_budget_reminder step=\"{step_no}/{self.config.max_steps}\">\n"
                                    f"Only 2 steps remain (out of {self.config.max_steps})! Finalize your production source `edit_file` and run `run_test` immediately so your fix is verified.\n"
                                    "</step_budget_reminder>"
                                ),
                            }
                        )

                else:
                    # Exhausted max_steps
                    current_diff = self.repo_manager.export_diff(workspace_dir, task.base_commit)
                    if current_diff.strip() and state.last_test_status == "passed" and not state.dirty_since_last_test:
                        state.phase = Phase.SOLVED
                        status = "solved"
                        final_summary = "Tests passed on final step."
                    else:
                        state.phase = Phase.FAILED
                        status = "max_steps_exceeded"
                        final_summary = f"Reached max_steps={self.config.max_steps} without verified green termination."

                model_patch = self.repo_manager.export_diff(workspace_dir, task.base_commit)
                changed_files = self.repo_manager.changed_files(workspace_dir, task.base_commit)
                from .baseline import _check_workspace_syntax_errors

                syntax_error_files = _check_workspace_syntax_errors(workspace_dir, changed_files)
                if not model_patch.strip() and state.best_diff.strip():
                    model_patch = state.best_diff
                    used_best_diff_fallback = True

        except Exception as exc:
            status = "error"
            state.phase = Phase.FAILED
            final_summary = f"Runner error: {exc}"
            events_log.append({"type": "error", "error": str(exc)})
            self._emit({"type": "error", "error": str(exc)})
        finally:
            if self.cleanup_workspace and workspace_dir.exists():
                shutil.rmtree(workspace_dir, ignore_errors=True)

        duration_sec = round(time.monotonic() - t0, 2)
        usage = dict(getattr(self.llm_client, "total_usage", {}))

        traj_path = self.config.trajectories_dir / f"{safe_id}.json"
        patch_path = self.config.predictions_dir / f"{safe_id}.patch"
        patch_path.write_text(model_patch, encoding="utf-8")

        traj_payload = {
            "instance_id": task.instance_id,
            "repo": task.repo,
            "base_commit": task.base_commit,
            "model": getattr(self.llm_client, "name", "custom"),
            "status": status,
            "steps_used": state.step,
            "duration_sec": duration_sec,
            "usage": usage,
            "peak_turn_prompt_tokens": peak_turn_prompt_tokens,
            "gate_saves": gate_saves,
            "syntax_error_files": syntax_error_files,
            "has_syntax_error": bool(syntax_error_files),
            "changed_files": changed_files,
            "used_best_diff_fallback": used_best_diff_fallback,
            "final_summary": final_summary,
            "state": state.to_dict(),
            "events": events_log,
            "model_patch": model_patch,
        }
        traj_path.write_text(
            json.dumps(traj_payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

        return SolveResult(
            instance_id=task.instance_id,
            status=status,
            model_patch=model_patch,
            changed_files=changed_files,
            steps_used=state.step,
            rollback_count=state.rollback_count,
            reproduced=state.reproduced,
            last_test_status=state.last_test_status,
            final_summary=final_summary,
            usage=usage,
            duration_sec=duration_sec,
            used_best_diff_fallback=used_best_diff_fallback,
            trajectory_path=traj_path,
            patch_path=patch_path,
        )
