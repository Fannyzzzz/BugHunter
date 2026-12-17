"""Line-window paginated file reader capping single-turn token consumption."""
from __future__ import annotations

import difflib
import os
from pathlib import Path
from typing import List, Optional

from ..sandbox.base import SandboxError, resolve_safe_workspace_path


MAX_WINDOW_LINES = 150
MAX_LINE_CHARS = 500


def _is_binary_file(file_path: Path) -> bool:
    try:
        with file_path.open("rb") as fh:
            return b"\x00" in fh.read(2048)
    except OSError:
        return True


def _suggest_similar_paths(workspace: Path, missing_rel: str) -> List[str]:
    target_name = Path(missing_rel).name
    parent_rel = Path(missing_rel).parent
    candidates: List[str] = []

    # Check sibling files in parent directory first if parent exists
    try:
        parent_abs = resolve_safe_workspace_path(workspace, str(parent_rel))
        if parent_abs.is_dir():
            siblings = [
                (parent_abs / p.name).relative_to(workspace).as_posix()
                for p in sorted(parent_abs.iterdir())
                if p.is_file()
            ]
            if siblings:
                close = difflib.get_close_matches(missing_rel, siblings, n=5, cutoff=0.3)
                if close:
                    return close
                return siblings[:5]
    except SandboxError:
        pass

    # Fallback: scan repository filenames matching basename
    all_files: List[str] = []
    for root, dirs, files in os.walk(workspace):
        dirs[:] = [d for d in dirs if d not in {".git", "__pycache__", ".venv", ".pytest_cache"}]
        rp = Path(root)
        for f in files:
            all_files.append((rp / f).relative_to(workspace).as_posix())
            if len(all_files) >= 3000:
                break
        if len(all_files) >= 3000:
            break

    by_name = [p for p in all_files if Path(p).name == target_name]
    if by_name:
        return by_name[:5]
    return difflib.get_close_matches(missing_rel, all_files, n=5, cutoff=0.4)


def read_file(
    workspace: Path,
    path: str,
    start_line: int = 1,
    end_line: Optional[int] = None,
    max_lines: int = MAX_WINDOW_LINES,
) -> str:
    """Read a 1-based inclusive line window (capped at `max_lines`, default 150) with line numbers."""
    if not path or not str(path).strip():
        return "Error: `path` is required."

    try:
        target = resolve_safe_workspace_path(workspace, path)
    except SandboxError as exc:
        return f"Error: {exc}"

    rel_posix = target.relative_to(workspace.resolve()).as_posix()

    if not target.exists():
        suggestions = _suggest_similar_paths(workspace.resolve(), rel_posix)
        hint = f" Did you mean: {', '.join(suggestions)}?" if suggestions else ""
        return f"Error: File not found: {rel_posix!r}.{hint}"

    if target.is_dir():
        entries = sorted(p.name + ("/" if p.is_dir() else "") for p in target.iterdir() if p.name != ".git")
        preview = ", ".join(entries[:30])
        return f"Error: {rel_posix!r} is a directory (entries: {preview}). Pass a file path to read_file."

    if _is_binary_file(target):
        return f"Error: {rel_posix!r} appears to be a binary file and cannot be read as text."

    raw_text = target.read_text(encoding="utf-8", errors="replace")
    lines = raw_text.splitlines()
    total = len(lines)
    if total == 0:
        return f"File: {rel_posix} (Empty file, 0 lines)"

    s_line = max(1, int(start_line or 1))
    if s_line > total:
        return (
            f"Error: start_line={s_line} exceeds file length ({total} lines) for {rel_posix!r}. "
            f"Use start_line between 1 and {total}."
        )

    cap = max(1, int(max_lines))
    requested_end = int(end_line) if end_line is not None else (s_line + cap - 1)
    if requested_end < s_line:
        requested_end = s_line

    window_truncated = (requested_end - s_line + 1) > cap
    actual_end = min(total, s_line + cap - 1, requested_end)

    out_lines: List[str] = [f"File: {rel_posix} (Lines {s_line}-{actual_end} of {total})"]
    for idx in range(s_line, actual_end + 1):
        text = lines[idx - 1]
        if len(text) > MAX_LINE_CHARS:
            text = text[:MAX_LINE_CHARS] + " ... [line truncated]"
        out_lines.append(f"{idx:4d}| {text}")

    remaining = total - actual_end
    if window_truncated:
        out_lines.append(
            f"[Note: Window capped at {cap} lines per read_file call.]"
        )
    if remaining > 0:
        next_start = actual_end + 1
        next_end = min(total, next_start + cap - 1)
        out_lines.append(
            f"[Footer: {remaining} lines remaining. Call read_file(path={rel_posix!r}, "
            f"start_line={next_start}, end_line={next_end}) to continue.]"
        )
    return "\n".join(out_lines)
