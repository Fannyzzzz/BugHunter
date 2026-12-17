"""Code search tool backed by in-sandbox ripgrep (`rg`) with transparent Python fallback."""
from __future__ import annotations

import fnmatch
import os
import re
import shlex
from pathlib import Path
from typing import Any, Dict, List, Optional

from ..sandbox.base import SandboxBackend, SandboxError, resolve_safe_workspace_path


IGNORED_DIRS = {
    ".git",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".tox",
    ".venv",
    "venv",
    "node_modules",
    "build",
    "dist",
}

MAX_PER_FILE_MATCHES = 5
MAX_COLUMN_CHARS = 200


def _is_binary_file(file_path: Path) -> bool:
    try:
        with file_path.open("rb") as fh:
            chunk = fh.read(2048)
        return b"\x00" in chunk
    except OSError:
        return True


def _matches_glob(rel_posix: str, filename: str, glob_expr: Optional[str]) -> bool:
    if not glob_expr:
        return True
    expr = glob_expr.strip()
    if not expr:
        return True
    negate = expr.startswith("!")
    pat = expr[1:].strip() if negate else expr
    matched = fnmatch.fnmatch(rel_posix, pat) or fnmatch.fnmatch(filename, pat)
    if "/" not in pat and not matched:
        matched = fnmatch.fnmatch(filename, pat)
    elif "/" in pat and not matched:
        # Also allow e.g. 'tests/*' to match nested paths 'tests/unit/test_a.py'
        if pat.endswith("/*"):
            prefix = pat[:-1]
            matched = rel_posix.startswith(prefix)
    return (not matched) if negate else matched


def _check_rg_available(sandbox: SandboxBackend) -> bool:
    cached = getattr(sandbox, "_rg_available_cache", None)
    if isinstance(cached, bool):
        return cached
    res = sandbox.exec_cmd("command -v rg >/dev/null 2>&1", timeout_sec=5)
    avail = res.exit_code == 0
    setattr(sandbox, "_rg_available_cache", avail)
    return avail


def _search_with_rg(
    sandbox: SandboxBackend,
    pattern: str,
    rel_target: str,
    glob: Optional[str],
    fixed_strings: bool,
    max_matches: int,
) -> Dict[str, Any]:
    parts = [
        "rg",
        "-n",
        "--no-heading",
        "--color=never",
        f"--max-columns={MAX_COLUMN_CHARS}",
        "--max-columns-preview",
        f"--max-count={MAX_PER_FILE_MATCHES}",
    ]
    for d in sorted(IGNORED_DIRS):
        parts.extend(["-g", f"!{d}/**"])
    if fixed_strings:
        parts.append("-F")
    if glob and glob.strip():
        parts.extend(["-g", glob.strip()])
    parts.extend(["--", pattern, rel_target])
    cmd = " ".join(shlex.quote(p) for p in parts)

    res = sandbox.exec_cmd(cmd, timeout_sec=15)
    if res.timed_out:
        return {"status": "error", "error": "search_code timed out; please narrow `path` or `glob`."}
    if res.exit_code == 2:
        return {
            "status": "error",
            "error": (res.stderr or res.stdout).strip()[:400],
            "hint": "Invalid regex pattern; set fixed_strings=true for literal code symbols.",
        }
    if res.exit_code == 1 or not res.stdout.strip():
        return {"status": "no_matches", "total_shown": 0, "truncated": False, "matches": []}

    raw_lines = [ln for ln in res.stdout.splitlines() if ln.strip()]
    truncated = len(raw_lines) > max_matches
    matches: List[Dict[str, Any]] = []
    for ln in raw_lines[:max_matches]:
        # Format: path:line:text (when searching single file rg may omit filename unless multiple, handle both)
        m = re.match(r"^(.*?):(\d+):(.*)$", ln)
        if m:
            f_path, line_s, text = m.group(1), m.group(2), m.group(3)
            if f_path.startswith("./"):
                f_path = f_path[2:]
            matches.append({"file": f_path, "line": int(line_s), "text": text.strip()[:MAX_COLUMN_CHARS]})
        else:
            m_single = re.match(r"^(\d+):(.*)$", ln)
            if m_single:
                matches.append(
                    {
                        "file": rel_target,
                        "line": int(m_single.group(1)),
                        "text": m_single.group(2).strip()[:MAX_COLUMN_CHARS],
                    }
                )

    result: Dict[str, Any] = {
        "status": "ok" if matches else "no_matches",
        "total_shown": len(matches),
        "truncated": truncated,
        "matches": matches,
    }
    if truncated:
        result["hint"] = f"Showing first {max_matches} matches; narrow `path` or `glob` for more specific hits."
    return result


def _search_with_python(
    workspace: Path,
    target_path: Path,
    pattern: str,
    glob: Optional[str],
    fixed_strings: bool,
    max_matches: int,
) -> Dict[str, Any]:
    if fixed_strings:
        compiled = None
    else:
        try:
            compiled = re.compile(pattern)
        except re.error as exc:
            return {
                "status": "error",
                "error": f"Regex compile error: {exc}",
                "hint": "Invalid regex pattern; set fixed_strings=true for literal code symbols.",
            }

    candidate_files: List[Path] = []
    if target_path.is_file():
        candidate_files.append(target_path)
    else:
        for root, dirs, files in os.walk(target_path):
            dirs[:] = sorted(
                d for d in dirs if d not in IGNORED_DIRS and not d.endswith(".egg-info")
            )
            root_p = Path(root)
            for fname in sorted(files):
                if fname.endswith((".pyc", ".pyo", ".so", ".dylib", ".dll", ".png", ".jpg", ".pdf", ".zip")):
                    continue
                fp = root_p / fname
                rel_posix = fp.relative_to(workspace).as_posix()
                if not _matches_glob(rel_posix, fname, glob):
                    continue
                candidate_files.append(fp)

    matches: List[Dict[str, Any]] = []
    truncated = False

    for fp in candidate_files:
        if _is_binary_file(fp):
            continue
        rel_posix = fp.relative_to(workspace).as_posix()
        per_file_hits = 0
        try:
            with fp.open("r", encoding="utf-8", errors="replace") as fh:
                for line_no, line in enumerate(fh, start=1):
                    hit = (pattern in line) if fixed_strings else bool(compiled and compiled.search(line))
                    if not hit:
                        continue
                    if len(matches) >= max_matches:
                        truncated = True
                        break
                    snippet = line.rstrip("\r\n").strip()
                    if len(snippet) > MAX_COLUMN_CHARS:
                        snippet = snippet[:MAX_COLUMN_CHARS] + "..."
                    matches.append({"file": rel_posix, "line": line_no, "text": snippet})
                    per_file_hits += 1
                    if per_file_hits >= MAX_PER_FILE_MATCHES:
                        break
        except OSError:
            continue
        if truncated:
            break

    result: Dict[str, Any] = {
        "status": "ok" if matches else "no_matches",
        "total_shown": len(matches),
        "truncated": truncated,
        "matches": matches,
    }
    if truncated:
        result["hint"] = f"Showing first {max_matches} matches; narrow `path` or `glob` for more specific hits."
    return result


def search_code(
    sandbox: SandboxBackend,
    pattern: str,
    path: str = ".",
    glob: Optional[str] = None,
    fixed_strings: bool = False,
    max_matches: int = 30,
) -> Dict[str, Any]:
    """Search repository code by regex or literal string with bounded context output."""
    if not pattern or not str(pattern).strip():
        return {"status": "error", "error": "`pattern` must be a non-empty string."}

    try:
        target = resolve_safe_workspace_path(sandbox.workspace, path or ".")
    except SandboxError as exc:
        return {"status": "error", "error": str(exc)}

    if not target.exists():
        return {"status": "error", "error": f"Search path does not exist: {path!r}"}

    clamped_max = max(1, min(50, int(max_matches or 30)))
    rel_target = target.relative_to(sandbox.workspace).as_posix()

    if _check_rg_available(sandbox):
        return _search_with_rg(
            sandbox=sandbox,
            pattern=pattern,
            rel_target=rel_target,
            glob=glob,
            fixed_strings=bool(fixed_strings),
            max_matches=clamped_max,
        )

    return _search_with_python(
        workspace=sandbox.workspace,
        target_path=target,
        pattern=pattern,
        glob=glob,
        fixed_strings=bool(fixed_strings),
        max_matches=clamped_max,
    )
