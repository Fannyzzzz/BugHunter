"""Context window management (`micro_compact`) modeled after learn-claude-code s06."""
from __future__ import annotations

import json
from typing import Any, Dict, List


def micro_compact(
    messages: List[Dict[str, Any]],
    keep_recent: int = 4,
    aggressive: bool = False,
) -> int:
    """Compact older verbose tool outputs while keeping recent context and `read_file` code windows intact.

    When `aggressive=True` (triggered during a circuit-breaker rollback), stale failed `edit_file`
    diffs and verbose `run_test` tracebacks from rolled-back attempts are aggressively trimmed so
    failed noise does not pollute the fresh investigation path.
    """
    tool_indices = [idx for idx, msg in enumerate(messages) if msg.get("role") == "tool"]
    cutoff = max(0, len(tool_indices) - max(1, keep_recent))
    candidate_indices = tool_indices if aggressive else tool_indices[:cutoff]
    if aggressive and len(tool_indices) > 1:
        # Even in aggressive mode, leave the very last tool output readable if needed
        candidate_indices = tool_indices[:-1]

    compacted = 0
    for idx in candidate_indices:
        content = messages[idx].get("content", "")
        if not isinstance(content, str) or len(content) <= 350:
            continue

        # `read_file` returns plain text starting with `File: ...`; keep reference windows unless huge
        if content.startswith("File: "):
            if aggressive and len(content) > 2500:
                header = content.splitlines()[0]
                messages[idx]["content"] = (
                    f"{header}\n[Compacted earlier read_file output after rollback; call read_file again if needed.]"
                )
                compacted += 1
            continue

        try:
            payload = json.loads(content)
        except ValueError:
            continue
        if not isinstance(payload, dict):
            continue

        status = payload.get("status")
        # 1. Stale errors / duplicate actions
        if status in ("error", "duplicate_action", "no_matches") and "concise_traceback" not in payload:
            messages[idx]["content"] = json.dumps(
                {"status": status, "note": "[Earlier tool error/status compacted]"},
                ensure_ascii=False,
            )
            compacted += 1
            continue

        # 2. Verbose pytest outputs (`concise_traceback` present)
        if "concise_traceback" in payload and len(content) > 450:
            slim_test = {
                "status": status,
                "summary": payload.get("summary", ""),
                "failed_tests": payload.get("failed_tests", [])[:5],
                "error_fingerprint": payload.get("error_fingerprint", ""),
                "note": "[Earlier pytest traceback compacted]",
            }
            messages[idx]["content"] = json.dumps(slim_test, ensure_ascii=False)
            compacted += 1
            continue

        # 3. Verbose search_code hit lists
        if "matches" in payload and len(content) > 1200:
            matches = payload.get("matches", [])
            slim_search = {
                "status": status,
                "total_shown": payload.get("total_shown", len(matches)),
                "matches": matches[:8],
                "note": "[Earlier search_code list trimmed to top 8 hits]",
            }
            messages[idx]["content"] = json.dumps(slim_search, ensure_ascii=False)
            compacted += 1
            continue

        # 4. Rolled-back edit_file diffs in aggressive mode
        if aggressive and "diff" in payload and "syntax_check" in payload:
            messages[idx]["content"] = json.dumps(
                {
                    "status": status,
                    "path": payload.get("path"),
                    "note": "[Rolled-back edit diff compacted by circuit breaker]",
                },
                ensure_ascii=False,
            )
            compacted += 1

    return compacted
