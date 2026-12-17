"""In-sandbox pytest runner with concise traceback distillation and normalized error fingerprinting."""
from __future__ import annotations

import hashlib
import re
import shlex
from typing import Any, Dict, List, Optional

from ..sandbox.base import SandboxBackend, SandboxError, resolve_safe_workspace_path


MAX_TRACEBACK_CHARS = 3500
ALLOWED_PYTEST_PREFIXES = ("-k", "-x", "-m", "-v", "-vv", "-s", "--maxfail=")


def _sanitize_extra_args(extra_args: Optional[List[str]]) -> List[str]:
    if not extra_args:
        return []
    safe: List[str] = []
    i = 0
    items = [str(x).strip() for x in extra_args if str(x).strip()]
    while i < len(items):
        tok = items[i]
        if tok in ("-k", "-m") and i + 1 < len(items):
            safe.extend([tok, items[i + 1]])
            i += 2
            continue
        if tok in ("-x", "-v", "-vv", "-s") or tok.startswith("--maxfail="):
            safe.append(tok)
        i += 1
    return safe


def _validate_test_target(sandbox: SandboxBackend, target: str) -> Optional[str]:
    """Validate file component of pytest node id (e.g. 'tests/test_a.py::TestCls::test_fn')."""
    raw = (target or "").strip()
    if not raw:
        return "`target` is required (e.g. 'tests/test_mod.py::test_case')."
    if raw.startswith("-"):
        return "`target` must be a test file/directory or pytest node id, not a CLI flag."
    file_part = raw.split("::", 1)[0]
    try:
        resolved = resolve_safe_workspace_path(sandbox.workspace, file_part)
    except SandboxError as exc:
        return str(exc)
    if not resolved.exists():
        return f"Test target path does not exist: {file_part!r}"
    return None


def _normalize_for_fingerprint(text: str) -> str:
    """Strip volatile addresses, temp paths, timings, and line numbers for stable fingerprinting."""
    s = text
    s = re.sub(r"0x[0-9a-fA-F]+", "0xADDR", s)
    s = re.sub(r"/(?:tmp|private/var/folders|var/folders)/\S+", "/TMP", s)
    s = re.sub(r"\bin \d+\.\d+s\b", "", s)
    # Remove line numbers in file:123: patterns so shifting lines doesn't alter error identity
    s = re.sub(r":\d+:", ":LINE:", s)
    s = re.sub(r"line \d+", "line LINE", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def compute_error_fingerprint(raw_output: str) -> str:
    """Compute a 16-hex-char normalized SHA-256 fingerprint for a failing test run."""
    if not raw_output or not raw_output.strip():
        return ""

    e_lines: List[str] = []
    frames: List[str] = []

    for line in raw_output.splitlines():
        stripped = line.strip()
        if stripped.startswith("E   ") or stripped.startswith("E\t"):
            e_lines.append(_normalize_for_fingerprint(stripped))
        else:
            # Match pytest short tb frame: `pkg/mod.py:42: in func_name`
            m = re.match(r"^([^\s:]+\.py):\d+:\s+in\s+([A-Za-z0-9_<>.]+)", stripped)
            if m and "site-packages/_pytest" not in m.group(1) and "site-packages/pluggy" not in m.group(1):
                frames.append(f"{m.group(1)}::{m.group(2)}")

    deepest_frame = frames[-1] if frames else ""
    core_errors = "\n".join(e_lines[:6])
    if not core_errors and not deepest_frame:
        # Fallback to last non-empty summary/error lines
        tail = [_normalize_for_fingerprint(ln) for ln in raw_output.splitlines() if ln.strip()][-5:]
        signature = "\n".join(tail)
    else:
        signature = f"frame={deepest_frame}\nerrors={core_errors}"

    return hashlib.sha256(signature.encode("utf-8")).hexdigest()[:16]


def distill_pytest_output(raw_output: str) -> Dict[str, Any]:
    """Extract summary line, failed test IDs, and concise internal-frame-free traceback."""
    lines = raw_output.splitlines()
    failed_tests: List[str] = []
    summary = ""

    for ln in lines:
        s = ln.strip()
        m_fail = re.match(r"^(?:FAILED|ERROR)\s+(\S+)", s)
        if m_fail:
            node_id = m_fail.group(1)
            if node_id not in failed_tests:
                failed_tests.append(node_id)
        else:
            m_vfail = re.match(r"^(\S+::\S+)\s+(?:FAILED|ERROR)\b", s)
            if m_vfail and m_vfail.group(1) not in failed_tests:
                failed_tests.append(m_vfail.group(1))
        if re.search(r"\b(?:passed|failed|error|errors|skipped|xfailed|no tests ran)\b.*\bin\s+\d+\.\d+s", s):
            summary = s.strip("= ")

    if not summary and lines:
        summary = lines[-1].strip("= ")[:200]

    # Filter internal _pytest / pluggy noise and warnings spam
    cleaned: List[str] = []
    in_warnings_section = False
    skip_internal_followup = False
    for ln in lines:
        if "=== warnings summary ===" in ln:
            in_warnings_section = True
            continue
        if in_warnings_section:
            if ln.startswith("===") and "warnings summary" not in ln:
                in_warnings_section = False
            else:
                continue

        if "site-packages/_pytest/" in ln or "site-packages/pluggy/" in ln:
            skip_internal_followup = True
            continue
        if skip_internal_followup and ln.startswith("    ") and not ln.lstrip().startswith("E "):
            continue
        skip_internal_followup = False
        cleaned.append(ln)

    concise = "\n".join(cleaned).strip()
    if len(concise) > MAX_TRACEBACK_CHARS:
        head = concise[: int(MAX_TRACEBACK_CHARS * 0.45)]
        tail = concise[-int(MAX_TRACEBACK_CHARS * 0.50) :]
        concise = f"{head}\n... [middle of test log truncated] ...\n{tail}"

    return {
        "summary": summary,
        "failed_tests": failed_tests[:20],
        "concise_traceback": concise,
    }


def run_test(
    sandbox: SandboxBackend,
    target: str,
    extra_args: Optional[List[str]] = None,
    timeout_sec: int = 45,
) -> Dict[str, Any]:
    """Run pytest inside the sandbox and return structured status, concise traceback, and fingerprint."""
    err = _validate_test_target(sandbox, target)
    if err:
        return {
            "status": "error",
            "exit_code": 2,
            "summary": err,
            "failed_tests": [],
            "concise_traceback": err,
            "error_fingerprint": "",
        }

    clamped_timeout = max(5, min(120, int(timeout_sec or 45)))
    safe_extra = _sanitize_extra_args(extra_args)

    cmd_parts = [
        "python3",
        "-m",
        "pytest",
        "--rootdir=.",
    ]
    if not (sandbox.workspace / "src" / "_pytest").is_dir():
        cmd_parts.extend(["-o", "addopts="])
    cmd_parts.extend(
        [
            "-v",
            "--tb=short",
            "--disable-warnings",
            "-rfE",
            *safe_extra,
            target.strip(),
        ]
    )
    cmd = " ".join(shlex.quote(p) for p in cmd_parts)
    res = sandbox.exec_cmd(cmd, timeout_sec=clamped_timeout)
    combined = res.output

    if res.timed_out:
        fp = hashlib.sha256(f"TIMEOUT::{target.strip()}".encode("utf-8")).hexdigest()[:16]
        return {
            "status": "timeout",
            "exit_code": res.exit_code,
            "summary": f"Timed out after {clamped_timeout}s running {target!r}",
            "failed_tests": [target.strip()],
            "concise_traceback": combined[-MAX_TRACEBACK_CHARS:],
            "error_fingerprint": fp,
            "duration_ms": res.duration_ms,
        }

    distilled = distill_pytest_output(combined)

    if res.exit_code == 0:
        return {
            "status": "passed",
            "exit_code": 0,
            "summary": distilled["summary"] or "passed",
            "failed_tests": [],
            "concise_traceback": distilled["concise_traceback"][:1000],
            "error_fingerprint": "",
            "duration_ms": res.duration_ms,
        }

    if res.exit_code == 5:
        return {
            "status": "error",
            "exit_code": 5,
            "summary": "No tests collected (check test node name with search_code / read_file).",
            "failed_tests": [],
            "concise_traceback": distilled["concise_traceback"],
            "error_fingerprint": "",
            "duration_ms": res.duration_ms,
        }

    status = "failed" if res.exit_code == 1 else "error"
    fp = compute_error_fingerprint(combined)
    return {
        "status": status,
        "exit_code": res.exit_code,
        "summary": distilled["summary"],
        "failed_tests": distilled["failed_tests"],
        "concise_traceback": distilled["concise_traceback"],
        "error_fingerprint": fp,
        "duration_ms": res.duration_ms,
    }
