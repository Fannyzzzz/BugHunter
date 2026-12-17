"""Unified tool dispatcher with safe JSON parsing, duplicate read-only call guard, and output bounds."""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Dict, Optional, Set, Tuple

from ..config import Config
from ..sandbox.base import SandboxBackend
from .edit_file import edit_file
from .read_file import read_file
from .run_test import run_test
from .search_code import search_code


@dataclass
class DispatchOutcome:
    tool_name: str
    args: Dict[str, Any]
    serialized_output: str
    structured: Dict[str, Any]


class ToolDispatcher:
    """Routes OpenAI tool calls to sandbox-confined handlers and converts all errors to text."""

    def __init__(self, sandbox: SandboxBackend, config: Optional[Config] = None) -> None:
        self.sandbox = sandbox
        self.config = config or Config()
        self.total_calls = 0
        # Cache of read-only signatures since last edit/reset to prevent repetitive spinning
        self._seen_readonly_calls: Set[str] = set()

    def clear_seen_cache(self) -> None:
        self._seen_readonly_calls.clear()

    def dispatch(self, tool_name: str, raw_arguments: str) -> DispatchOutcome:
        self.total_calls += 1
        try:
            args = json.loads(raw_arguments) if raw_arguments else {}
            if not isinstance(args, dict):
                raise ValueError("Tool arguments must decode to a JSON object.")
        except Exception as exc:
            err_payload = {
                "status": "error",
                "error": f"Invalid JSON arguments for {tool_name!r}: {exc}",
            }
            return DispatchOutcome(
                tool_name=tool_name,
                args={},
                serialized_output=json.dumps(err_payload, ensure_ascii=False),
                structured=err_payload,
            )

        sig = f"{tool_name}::{json.dumps(args, sort_keys=True, ensure_ascii=False)}"
        if tool_name in ("search_code", "read_file") and sig in self._seen_readonly_calls:
            dup_payload = {
                "status": "duplicate_action",
                "hint": (
                    f"You already called {tool_name} with the exact same arguments and no files changed since. "
                    "Refer to the earlier result in context or inspect a different range/symbol."
                ),
            }
            return DispatchOutcome(
                tool_name=tool_name,
                args=args,
                serialized_output=json.dumps(dup_payload, ensure_ascii=False),
                structured=dup_payload,
            )

        try:
            structured, serialized = self._execute(tool_name, args)
        except Exception as exc:
            structured = {"status": "error", "error": f"Unexpected tool error in {tool_name}: {exc}"}
            serialized = json.dumps(structured, ensure_ascii=False)

        if tool_name in ("search_code", "read_file") and structured.get("status") == "ok":
            self._seen_readonly_calls.add(sig)
        elif tool_name == "edit_file" and structured.get("status") == "ok":
            # Code changed; invalidate read-only duplicate cache so modified files can be re-read
            self._seen_readonly_calls.clear()

        max_chars = self.config.max_tool_output_chars
        if len(serialized) > max_chars:
            serialized = serialized[:max_chars] + "\n... [tool output truncated at 8000 chars]"

        return DispatchOutcome(
            tool_name=tool_name,
            args=args,
            serialized_output=serialized,
            structured=structured,
        )

    def _execute(self, tool_name: str, args: Dict[str, Any]) -> Tuple[Dict[str, Any], str]:
        if tool_name == "search_code":
            res = search_code(
                sandbox=self.sandbox,
                pattern=str(args.get("pattern", "")),
                path=str(args.get("path", ".") or "."),
                glob=args.get("glob"),
                fixed_strings=bool(args.get("fixed_strings", False)),
                max_matches=int(args.get("max_matches", 30) or 30),
            )
            return res, json.dumps(res, ensure_ascii=False)

        if tool_name == "read_file":
            text = read_file(
                workspace=self.sandbox.workspace,
                path=str(args.get("path", "")),
                start_line=int(args.get("start_line", 1) or 1),
                end_line=int(args["end_line"]) if args.get("end_line") is not None else None,
                max_lines=self.config.max_read_lines,
            )
            status = "error" if text.startswith("Error:") else "ok"
            return {"status": status, "path": args.get("path", "")}, text

        if tool_name == "edit_file":
            res = edit_file(
                workspace=self.sandbox.workspace,
                path=str(args.get("path", "")),
                search_block=str(args.get("search_block", "")),
                replace_block=str(args.get("replace_block", "")),
            )
            return res, json.dumps(res, ensure_ascii=False)

        if tool_name == "run_test":
            res = run_test(
                sandbox=self.sandbox,
                target=str(args.get("target", "")),
                extra_args=args.get("extra_args") if isinstance(args.get("extra_args"), list) else None,
                timeout_sec=int(args.get("timeout_sec", self.config.default_cmd_timeout_sec) or 45),
            )
            return res, json.dumps(res, ensure_ascii=False)

        unknown = {
            "status": "error",
            "error": f"Unknown tool {tool_name!r}. Available tools: search_code, read_file, edit_file, run_test.",
        }
        return unknown, json.dumps(unknown, ensure_ascii=False)
