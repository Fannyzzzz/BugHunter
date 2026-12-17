"""Search-and-Replace localized file editor with uniqueness check and `ast.parse` syntax gate."""
from __future__ import annotations

import ast
import difflib
from pathlib import Path
from typing import Any, Dict, List, Tuple

from ..sandbox.base import SandboxError, resolve_safe_workspace_path


def _find_occurrences_with_lines(haystack: str, needle: str) -> List[Tuple[int, int, int]]:
    """Return list of (char_offset, start_line_1based, end_line_1based) for all exact matches."""
    results: List[Tuple[int, int, int]] = []
    if not needle:
        return results
    needle_newlines = needle.count("\n")
    start = 0
    while True:
        idx = haystack.find(needle, start)
        if idx == -1:
            break
        s_line = haystack.count("\n", 0, idx) + 1
        e_line = s_line + needle_newlines
        results.append((idx, s_line, e_line))
        start = idx + max(1, len(needle))
    return results


def _closest_window_hint(file_lines: List[str], search_block: str) -> Dict[str, Any]:
    """Find the most similar line window in `file_lines` using difflib to guide self-correction."""
    needle_lines = search_block.splitlines()
    n = max(1, len(needle_lines))
    total = len(file_lines)
    if total == 0:
        return {"best_ratio": 0.0, "hint": "Target file is empty."}

    best_ratio = -1.0
    best_start = 0
    needle_norm = "\n".join(ln.strip() for ln in needle_lines)

    step = 1 if total <= 800 else max(1, n // 2)
    for i in range(0, max(1, total - n + 1), step):
        window_norm = "\n".join(ln.strip() for ln in file_lines[i : i + n])
        ratio = difflib.SequenceMatcher(None, needle_norm, window_norm).quick_ratio()
        if ratio > best_ratio:
            best_ratio = ratio
            best_start = i

    s_line = best_start + 1
    e_line = min(total, best_start + n)
    ctx_start = max(1, s_line - 2)
    ctx_end = min(total, e_line + 2)
    preview = "\n".join(f"{ln_no:4d}| {file_lines[ln_no - 1]}" for ln_no in range(ctx_start, ctx_end + 1))
    return {
        "best_ratio": round(best_ratio, 3),
        "closest_lines": f"{s_line}-{e_line}",
        "actual_snippet": preview,
    }


def _syntax_error_context(candidate_text: str, lineno: int) -> str:
    lines = candidate_text.splitlines()
    if not lines:
        return ""
    center = max(1, min(len(lines), lineno or 1))
    s = max(1, center - 4)
    e = min(len(lines), center + 4)
    out = []
    for idx in range(s, e + 1):
        marker = ">>" if idx == center else "  "
        out.append(f"{marker} {idx:4d}| {lines[idx - 1]}")
    return "\n".join(out)


def edit_file(
    workspace: Path,
    path: str,
    search_block: str,
    replace_block: str,
) -> Dict[str, Any]:
    """Perform an atomic Search/Replace block edit with uniqueness and Python AST syntax checks."""
    if not path or not str(path).strip():
        return {"status": "error", "error": "`path` is required."}
    if search_block is None or search_block == "":
        return {
            "status": "error",
            "error": "`search_block` must be non-empty and match existing lines in the file.",
        }
    if replace_block is None:
        replace_block = ""

    try:
        target = resolve_safe_workspace_path(workspace, path)
    except SandboxError as exc:
        return {"status": "error", "error": str(exc)}

    rel_posix = target.relative_to(workspace.resolve()).as_posix()
    if not target.is_file():
        return {
            "status": "error",
            "error": f"File does not exist: {rel_posix!r}. Use search_code or read_file to verify path.",
        }

    raw_bytes = target.read_bytes()
    uses_crlf = b"\r\n" in raw_bytes
    original_raw = raw_bytes.decode("utf-8", errors="replace")
    original = original_raw.replace("\r\n", "\n")

    norm_search = search_block.replace("\r\n", "\n")
    norm_replace = replace_block.replace("\r\n", "\n")

    if norm_search == norm_replace:
        return {
            "status": "error",
            "error": "`search_block` and `replace_block` are identical; no changes to apply.",
        }

    matches = _find_occurrences_with_lines(original, norm_search)

    # Fallback: check EOL trailing-whitespace-insensitive line block match (indentation preserved!)
    used_rstrip_fallback = False
    if len(matches) == 0:
        orig_lines = original.splitlines()
        search_lines = norm_search.splitlines()
        n = len(search_lines)
        if n > 0 and len(orig_lines) >= n:
            stripped_search = [ln.rstrip(" \t") for ln in search_lines]
            line_hits: List[Tuple[int, int]] = []
            for idx in range(len(orig_lines) - n + 1):
                if [ln.rstrip(" \t") for ln in orig_lines[idx : idx + n]] == stripped_search:
                    line_hits.append((idx + 1, idx + n))
            if len(line_hits) == 1:
                s_ln, e_ln = line_hits[0]
                exact_slice = "\n".join(orig_lines[s_ln - 1 : e_ln])
                exact_matches = _find_occurrences_with_lines(original, exact_slice)
                if len(exact_matches) == 1:
                    norm_search = exact_slice
                    matches = exact_matches
                    used_rstrip_fallback = True

    if len(matches) == 0:
        hint_info = _closest_window_hint(original.splitlines(), norm_search)
        return {
            "status": "error",
            "gate_blocked": "search_not_found",
            "error": f"`search_block` not found in {rel_posix!r}. Check exact indentation and context.",
            **hint_info,
        }

    if len(matches) > 1:
        ranges = [f"lines {s}-{e}" for _, s, e in matches[:10]]
        return {
            "status": "error",
            "gate_blocked": "non_unique_match",
            "error": (
                f"`search_block` matched {len(matches)} locations in {rel_posix!r} ({', '.join(ranges)}). "
                "Include 2-3 surrounding context lines to make `search_block` unique."
            ),
            "match_count": len(matches),
            "locations": ranges,
        }

    offset, s_line, e_line = matches[0]
    candidate = original[:offset] + norm_replace + original[offset + len(norm_search) :]

    syntax_status = "skipped"
    if target.suffix == ".py":
        try:
            ast.parse(candidate, filename=rel_posix)
            syntax_status = "passed"
        except SyntaxError as exc:
            err_line = exc.lineno or s_line
            context = _syntax_error_context(candidate, err_line)
            return {
                "status": "error",
                "syntax_check": "failed",
                "gate_blocked": "ast_syntax",
                "error": (
                    f"Edit rejected due to Python {exc.__class__.__name__} at line {err_line}: {exc.msg}. "
                    "File on disk was NOT modified."
                ),
                "error_line": err_line,
                "candidate_context": context,
            }

    # Atomic write preserving original line endings
    final_text = candidate.replace("\n", "\r\n") if uses_crlf else candidate
    tmp_path = target.with_name(f".{target.name}.bughunter_tmp")
    tmp_path.write_text(final_text, encoding="utf-8")
    tmp_path.replace(target)

    diff_lines = list(
        difflib.unified_diff(
            original.splitlines(keepends=True),
            candidate.splitlines(keepends=True),
            fromfile=f"a/{rel_posix}",
            tofile=f"b/{rel_posix}",
            n=3,
        )
    )
    diff_str = "".join(diff_lines)
    if len(diff_str) > 3000:
        diff_str = diff_str[:3000] + "\n... [diff preview truncated]"

    result: Dict[str, Any] = {
        "status": "ok",
        "path": rel_posix,
        "replaced_lines": f"{s_line}-{e_line}",
        "syntax_check": syntax_status,
        "diff": diff_str.strip(),
    }
    if used_rstrip_fallback:
        result["note"] = "Matched ignoring trailing end-of-line whitespace."
    return result
