"""OpenAI Function Calling tool schemas for BugHunter."""
from __future__ import annotations

from typing import Any, Dict, List


def build_tool_schemas() -> List[Dict[str, Any]]:
    return [
        {
            "type": "function",
            "function": {
                "name": "search_code",
                "description": (
                    "Search repository source and test files by regex or literal string. "
                    "Use this first to locate symbols, classes, functions, error messages, and relevant test files."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "pattern": {
                            "type": "string",
                            "description": "Regex or literal pattern to search for (e.g. 'def prepare_url' or 'class Request').",
                        },
                        "path": {
                            "type": "string",
                            "description": "Relative directory or file path inside workspace (default '.').",
                        },
                        "glob": {
                            "type": "string",
                            "description": "Optional filename/path glob filter such as '*.py' or '!tests/*'.",
                        },
                        "fixed_strings": {
                            "type": "boolean",
                            "description": "Set true to treat `pattern` as a literal string instead of regex.",
                        },
                        "max_matches": {
                            "type": "integer",
                            "description": "Maximum matches to return (1..50, default 30).",
                        },
                    },
                    "required": ["pattern"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "read_file",
                "description": (
                    "Read a specific line-number window of a file (hard limit 150 lines per call). "
                    "Always inspect surrounding lines before editing."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": {
                            "type": "string",
                            "description": "Relative file path inside workspace.",
                        },
                        "start_line": {
                            "type": "integer",
                            "description": "1-based starting line number (default 1).",
                        },
                        "end_line": {
                            "type": "integer",
                            "description": "1-based inclusive ending line number (max 150 lines from start_line).",
                        },
                    },
                    "required": ["path"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "edit_file",
                "description": (
                    "Apply a surgical Search-and-Replace block edit to an existing file. "
                    "`search_block` MUST uniquely match exact existing lines (include 2-3 surrounding context lines). "
                    "Python files are automatically checked with `ast.parse` before saving."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": {
                            "type": "string",
                            "description": "Relative file path inside workspace.",
                        },
                        "search_block": {
                            "type": "string",
                            "description": "Exact existing multi-line block to find (must match uniquely).",
                        },
                        "replace_block": {
                            "type": "string",
                            "description": "Replacement code block with exact indentation.",
                        },
                    },
                    "required": ["path", "search_block", "replace_block"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "run_test",
                "description": (
                    "Execute pytest inside the isolated sandbox on a specific test file or node ID "
                    "(e.g. 'tests/test_models.py::test_url') to reproduce the bug and verify your fix."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "target": {
                            "type": "string",
                            "description": "Test file path or pytest node ID inside workspace.",
                        },
                        "extra_args": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "Optional safe pytest flags such as ['-k', 'keyword', '-x'].",
                        },
                        "timeout_sec": {
                            "type": "integer",
                            "description": "Timeout in seconds (5..120, default 45).",
                        },
                    },
                    "required": ["target"],
                },
            },
        },
    ]
