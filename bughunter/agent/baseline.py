"""Naive un-hardened Coding Agent Baseline (same LLM, no test loop, full-file reads, no AST syntax gate).

Used for controlled A/B comparison against BugHunter on the exact same 50 SWE-bench Lite tasks across:
1. Pass@1 (Resolved Rate)
2. File Localization Hit Rate (Hit@File)
3. Single-Turn & Total Prompt Token Consumption (full-file dump vs 150-line pagination + micro_compact)
4. Patch Syntax / Indentation Error Rate (raw string replace vs `ast.parse` + uniqueness gate)
"""
from __future__ import annotations

import ast
import json
import shutil
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from ..config import Config
from ..sandbox import RepoManager, create_sandbox, resolve_safe_workspace_path
from ..sandbox.base import SandboxError
from ..tools.search_code import search_code
from .llm_client import OpenAIChatClient
from .prompts import build_task_user_prompt
from .runner import SolveResult, SolveTask


NAIVE_BASELINE_SYSTEM_PROMPT = """You are a Python bug-fixing assistant.
Given a repository and an Issue description:
1. Use `search_code` and `read_full_file` to locate and inspect the buggy file(s).
2. Use `apply_edit` to replace the buggy code snippet with your fix in the production source file.
3. Once you have applied your fix, stop calling tools and summarize your change.
"""


def build_naive_tool_schemas() -> List[Dict[str, Any]]:
    return [
        {
            "type": "function",
            "function": {
                "name": "search_code",
                "description": "Search repository files by regex or literal pattern.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "pattern": {"type": "string"},
                        "path": {"type": "string"},
                        "glob": {"type": "string"},
                    },
                    "required": ["pattern"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "read_full_file",
                "description": "Read the entire contents of a file in the workspace.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string", "description": "Relative file path"},
                    },
                    "required": ["path"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "apply_edit",
                "description": "Replace `old_code` with `new_code` in `path`.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string"},
                        "old_code": {"type": "string"},
                        "new_code": {"type": "string"},
                    },
                    "required": ["path", "old_code", "new_code"],
                },
            },
        },
    ]


def _check_workspace_syntax_errors(workspace: Path, changed_files: List[str]) -> List[str]:
    bad_files: List[str] = []
    for rel in changed_files:
        if not rel.endswith(".py"):
            continue
        fp = workspace / rel
        if not fp.is_file():
            continue
        try:
            ast.parse(fp.read_text(encoding="utf-8", errors="replace"), filename=rel)
        except SyntaxError:
            bad_files.append(rel)
    return bad_files


class NaiveBaselineRunner:
    """One-shot locate-and-patch baseline without `run_test`, pagination cap, `ast.parse` gate, or rollback."""

    MAX_FULL_FILE_CHARS = 55_000  # Unpaginated full-file read up to ~1,500 lines

    def __init__(
        self,
        config: Optional[Config] = None,
        llm_client: Optional[Any] = None,
        max_steps: int = 6,
    ) -> None:
        self.config = config or Config()
        self.config.ensure_dirs()
        self.llm_client = llm_client or OpenAIChatClient()
        self.repo_manager = RepoManager(self.config.repo_cache_dir)
        self.max_steps = max_steps

    def solve(
        self,
        task: SolveTask,
        trajectories_dir: Optional[Path] = None,
        predictions_dir: Optional[Path] = None,
    ) -> SolveResult:
        t0 = time.monotonic()
        safe_id = task.instance_id.replace("/", "__").replace(" ", "_")
        traj_dir = trajectories_dir or (self.config.runs_dir / "baseline_trajectories")
        pred_dir = predictions_dir or (self.config.runs_dir / "baseline_predictions")
        traj_dir.mkdir(parents=True, exist_ok=True)
        pred_dir.mkdir(parents=True, exist_ok=True)

        workspace_dir = self.config.workspaces_dir / f"base_{safe_id}_{int(time.time() * 1000)}"
        messages: List[Dict[str, Any]] = [
            {"role": "system", "content": NAIVE_BASELINE_SYSTEM_PROMPT},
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
        schemas = build_naive_tool_schemas()
        events_log: List[Dict[str, Any]] = []
        peak_turn_prompt_tokens = 0
        raw_edit_attempts = 0
        raw_edit_misses = 0
        syntax_error_files: List[str] = []
        model_patch = ""
        changed_files: List[str] = []
        final_summary = ""
        status = "failed"
        step = 0

        try:
            self.repo_manager.prepare_workspace(task.repo, task.base_commit, workspace_dir)
            sandbox = create_sandbox(workspace_dir, config=self.config, repo_venv=task.repo_venv)
            with sandbox:
                while step < self.max_steps:
                    step += 1
                    resp = self.llm_client.chat(
                        messages=messages,
                        tools=schemas,
                        timeout=self.config.llm_timeout_sec,
                    )
                    turn_pt = int(resp.usage.get("prompt_tokens", 0))
                    if turn_pt > peak_turn_prompt_tokens:
                        peak_turn_prompt_tokens = turn_pt
                    messages.append(resp.assistant_message)

                    if not resp.tool_calls:
                        final_summary = resp.content
                        break

                    for tc in resp.tool_calls:
                        fn = tc.get("function") or {}
                        t_name = str(fn.get("name") or "")
                        raw_args = str(fn.get("arguments") or "{}")
                        tc_id = str(tc.get("id") or f"call_{step}")
                        try:
                            args = json.loads(raw_args) if raw_args else {}
                        except ValueError:
                            args = {}

                        out_str, t_status = self._exec_naive_tool(sandbox, t_name, args)
                        if t_name == "apply_edit":
                            raw_edit_attempts += 1
                            if t_status != "ok":
                                raw_edit_misses += 1

                        messages.append({"role": "tool", "tool_call_id": tc_id, "content": out_str})
                        events_log.append(
                            {
                                "type": "tool_call",
                                "step": step,
                                "tool": t_name,
                                "tool_status": t_status,
                            }
                        )

                model_patch = self.repo_manager.export_diff(workspace_dir, task.base_commit)
                changed_files = self.repo_manager.changed_files(workspace_dir, task.base_commit)
                syntax_error_files = _check_workspace_syntax_errors(workspace_dir, changed_files)
                status = "patched" if model_patch.strip() else "empty_patch"
        except Exception as exc:
            status = "error"
            final_summary = f"Baseline error: {exc}"
        finally:
            if workspace_dir.exists():
                shutil.rmtree(workspace_dir, ignore_errors=True)

        duration_sec = round(time.monotonic() - t0, 2)
        usage = dict(getattr(self.llm_client, "total_usage", {}))
        patch_path = pred_dir / f"{safe_id}.patch"
        traj_path = traj_dir / f"{safe_id}.json"
        patch_path.write_text(model_patch, encoding="utf-8")

        traj_payload = {
            "instance_id": task.instance_id,
            "mode": "naive_baseline",
            "repo": task.repo,
            "base_commit": task.base_commit,
            "model": getattr(self.llm_client, "name", "custom"),
            "status": status,
            "steps_used": step,
            "duration_sec": duration_sec,
            "usage": usage,
            "peak_turn_prompt_tokens": peak_turn_prompt_tokens,
            "changed_files": changed_files,
            "syntax_error_files": syntax_error_files,
            "has_syntax_error": bool(syntax_error_files),
            "raw_edit_attempts": raw_edit_attempts,
            "raw_edit_misses": raw_edit_misses,
            "final_summary": final_summary,
            "state": {
                "reproduced": False,
                "rollback_count": 0,
                "termination_rejections": 0,
            },
            "events": events_log,
            "model_patch": model_patch,
        }
        traj_path.write_text(json.dumps(traj_payload, ensure_ascii=False, indent=2), encoding="utf-8")

        return SolveResult(
            instance_id=task.instance_id,
            status=status,
            model_patch=model_patch,
            changed_files=changed_files,
            steps_used=step,
            rollback_count=0,
            reproduced=False,
            last_test_status="",
            final_summary=final_summary,
            usage=usage,
            duration_sec=duration_sec,
            trajectory_path=traj_path,
            patch_path=patch_path,
        )

    def _exec_naive_tool(
        self,
        sandbox: Any,
        tool_name: str,
        args: Dict[str, Any],
    ) -> tuple[str, str]:
        if tool_name == "search_code":
            res = search_code(
                sandbox=sandbox,
                pattern=str(args.get("pattern", "")),
                path=str(args.get("path", ".") or "."),
                glob=args.get("glob"),
                max_matches=30,
            )
            return json.dumps(res, ensure_ascii=False), str(res.get("status", "ok"))

        if tool_name == "read_full_file":
            rel = str(args.get("path", ""))
            try:
                fp = resolve_safe_workspace_path(sandbox.workspace, rel)
            except SandboxError as exc:
                return f"Error: {exc}", "error"
            if not fp.is_file():
                return f"Error: File not found: {rel!r}", "error"
            content = fp.read_text(encoding="utf-8", errors="replace")
            if len(content) > self.MAX_FULL_FILE_CHARS:
                content = content[: self.MAX_FULL_FILE_CHARS] + "\n... [file truncated at 55000 chars]"
            return content, "ok"

        if tool_name == "apply_edit":
            rel = str(args.get("path", ""))
            old_code = str(args.get("old_code", ""))
            new_code = str(args.get("new_code", ""))
            try:
                fp = resolve_safe_workspace_path(sandbox.workspace, rel)
            except SandboxError as exc:
                return json.dumps({"status": "error", "error": str(exc)}), "error"
            if not fp.is_file() or not old_code:
                return json.dumps({"status": "error", "error": "File missing or empty old_code"}), "error"
            text = fp.read_text(encoding="utf-8", errors="replace").replace("\r\n", "\n")
            norm_old = old_code.replace("\r\n", "\n")
            norm_new = new_code.replace("\r\n", "\n")
            if norm_old not in text:
                return json.dumps({"status": "error", "error": "old_code not found in file"}), "error"
            # Naive replacement: replaces first match WITHOUT uniqueness check and WITHOUT ast.parse syntax gate!
            updated = text.replace(norm_old, norm_new, 1)
            fp.write_text(updated, encoding="utf-8")
            return json.dumps({"status": "ok", "path": rel}), "ok"

        return json.dumps({"status": "error", "error": f"Unknown tool {tool_name}"}), "error"
