"""Comprehensive unit tests for Stage 2 low-context-overhead tools."""
from __future__ import annotations

import json
import sys
from pathlib import Path

from bughunter.sandbox import LocalSubprocessSandbox
from bughunter.tools import (
    ToolDispatcher,
    build_tool_schemas,
    compute_error_fingerprint,
    edit_file,
    read_file,
    run_test,
    search_code,
)


VENV_ROOT = Path(sys.prefix)


def test_search_code_regex_literal_glob_and_binary_skip(tmp_path: Path) -> None:
    ws = tmp_path / "ws_search"
    (ws / "pkg").mkdir(parents=True)
    (ws / "tests").mkdir(parents=True)
    (ws / ".git").mkdir(parents=True)

    (ws / "pkg" / "url.py").write_text(
        "def prepare_url(url, params=None):\n    return url.strip()\n",
        encoding="utf-8",
    )
    (ws / "tests" / "test_url.py").write_text(
        "from pkg.url import prepare_url\ndef test_prepare_url():\n    assert prepare_url(' a ') == 'a'\n",
        encoding="utf-8",
    )
    (ws / ".git" / "config").write_text("prepare_url = ignored\n", encoding="utf-8")
    (ws / "pkg" / "blob.bin").write_bytes(b"\x00\x01prepare_url\x00")

    with LocalSubprocessSandbox(ws, repo_venv=VENV_ROOT) as sb:
        res_all = search_code(sb, pattern=r"def prepare_url")
        assert res_all["status"] == "ok"
        assert res_all["total_shown"] == 1
        assert res_all["matches"][0]["file"] == "pkg/url.py"
        assert res_all["matches"][0]["line"] == 1

        # Negation glob excludes tests/*
        res_no_tests = search_code(sb, pattern="prepare_url", glob="!tests/*")
        files = {m["file"] for m in res_no_tests["matches"]}
        assert files == {"pkg/url.py"}

        # Invalid regex returns clear fixed_strings hint
        bad_regex = search_code(sb, pattern="prepare_url(")
        assert bad_regex["status"] == "error"
        assert "fixed_strings" in bad_regex["hint"]

        # Literal fixed_strings=True succeeds on unbalanced parens
        lit = search_code(sb, pattern="prepare_url(", fixed_strings=True)
        assert lit["status"] == "ok"
        assert lit["total_shown"] >= 2

        # Path traversal blocked
        esc = search_code(sb, pattern="x", path="../outside")
        assert esc["status"] == "error"


def test_read_file_150_line_cap_and_missing_file_suggestions(tmp_path: Path) -> None:
    ws = tmp_path / "ws_read"
    (ws / "requests").mkdir(parents=True)
    big_file = ws / "requests" / "models.py"
    big_file.write_text(
        "\n".join(f"line_{i} = {i}" for i in range(1, 321)) + "\n",
        encoding="utf-8",
    )

    out = read_file(ws, "requests/models.py", start_line=10, end_line=300)
    assert "File: requests/models.py (Lines 10-159 of 320)" in out
    assert "  10| line_10 = 10" in out
    assert " 159| line_159 = 159" in out
    assert " 160|" not in out
    assert "Window capped at 150 lines" in out
    assert "start_line=160, end_line=309" in out

    # Missing file suggests close match in directory
    missing = read_file(ws, "requests/model.py")
    assert missing.startswith("Error: File not found")
    assert "requests/models.py" in missing

    # Escape blocked
    esc = read_file(ws, "../../etc/passwd")
    assert esc.startswith("Error:")


def test_edit_file_uniqueness_and_ast_syntax_gate(tmp_path: Path) -> None:
    ws = tmp_path / "ws_edit"
    ws.mkdir()
    target = ws / "calc.py"
    original = (
        "def add(a, b):\n"
        "    res = a - b\n"
        "    return res\n\n"
        "def sub(a, b):\n"
        "    res = a - b\n"
        "    return res\n"
    )
    target.write_text(original, encoding="utf-8")

    # 1) Ambiguous search_block (>1 matches) must be rejected without touching file
    dup = edit_file(ws, "calc.py", search_block="    res = a - b\n    return res", replace_block="    return 0")
    assert dup["status"] == "error"
    assert dup["match_count"] == 2
    assert target.read_text(encoding="utf-8") == original

    # 2) Syntax / Indentation error must be rejected by ast.parse without touching file
    bad_syntax = edit_file(
        ws,
        "calc.py",
        search_block="def add(a, b):\n    res = a - b",
        replace_block="def add(a, b)\n    res = a + b",
    )
    assert bad_syntax["status"] == "error"
    assert bad_syntax["syntax_check"] == "failed"
    assert target.read_text(encoding="utf-8") == original

    # 3) Missing block returns closest_lines snippet hint
    miss = edit_file(ws, "calc.py", search_block="def add(x, y):\n    res = x - y", replace_block="pass")
    assert miss["status"] == "error"
    assert "closest_lines" in miss
    assert "actual_snippet" in miss

    # 4) Valid unique edit passes ast.parse and returns unified diff
    ok = edit_file(
        ws,
        "calc.py",
        search_block="def add(a, b):\n    res = a - b",
        replace_block="def add(a, b):\n    res = a + b",
    )
    assert ok["status"] == "ok"
    assert ok["syntax_check"] == "passed"
    assert "-    res = a - b" in ok["diff"]
    assert "+    res = a + b" in ok["diff"]
    assert "res = a + b" in target.read_text(encoding="utf-8")


def test_run_test_and_fingerprint_invariance_across_line_shifts(tmp_path: Path) -> None:
    ws = tmp_path / "ws_pytest"
    ws.mkdir()
    (ws / "math_mod.py").write_text(
        "class Box:\n    pass\n\ndef divide(a, b):\n    if b == 0:\n        return None\n    return a / b\n",
        encoding="utf-8",
    )
    (ws / "test_math.py").write_text(
        "import pytest\nfrom math_mod import divide\n\n"
        "def test_zero_raises():\n"
        "    with pytest.raises(ValueError):\n"
        "        divide(10, 0)\n",
        encoding="utf-8",
    )

    with LocalSubprocessSandbox(ws, repo_venv=VENV_ROOT) as sb:
        fail_1 = run_test(sb, "test_math.py::test_zero_raises")
        assert fail_1["status"] == "failed"
        assert "test_math.py::test_zero_raises" in fail_1["failed_tests"]
        fp_1 = fail_1["error_fingerprint"]
        assert len(fp_1) == 16

        # Shift line numbers in math_mod.py without fixing the root cause -> fingerprint MUST match!
        (ws / "math_mod.py").write_text(
            "# comment 1\n# comment 2\n# comment 3\n"
            "class Box:\n    pass\n\ndef divide(a, b):\n    if b == 0:\n        return None\n    return a / b\n",
            encoding="utf-8",
        )
        fail_2 = run_test(sb, "test_math.py::test_zero_raises")
        assert fail_2["status"] == "failed"
        assert fail_2["error_fingerprint"] == fp_1

        # Fix the bug -> test passes with empty error_fingerprint
        edit_file(
            ws,
            "math_mod.py",
            search_block="    if b == 0:\n        return None",
            replace_block="    if b == 0:\n        raise ValueError('division by zero')",
        )
        passed = run_test(sb, "test_math.py::test_zero_raises")
        assert passed["status"] == "passed"
        assert passed["error_fingerprint"] == ""

    # Memory address normalization check
    fp_a = compute_error_fingerprint("pkg/a.py:10: in foo\nE   AssertionError: <Obj at 0x104a8c910> != None")
    fp_b = compute_error_fingerprint("pkg/a.py:48: in foo\nE   AssertionError: <Obj at 0x7ff91b220> != None")
    assert fp_a == fp_b


def test_dispatcher_duplicate_readonly_guard_and_edit_invalidation(tmp_path: Path) -> None:
    schemas = build_tool_schemas()
    assert [s["function"]["name"] for s in schemas] == [
        "search_code",
        "read_file",
        "edit_file",
        "run_test",
    ]

    ws = tmp_path / "ws_disp"
    ws.mkdir()
    (ws / "app.py").write_text("x = 1\n", encoding="utf-8")

    with LocalSubprocessSandbox(ws, repo_venv=VENV_ROOT) as sb:
        disp = ToolDispatcher(sb)
        r1 = disp.dispatch("read_file", json.dumps({"path": "app.py", "start_line": 1, "end_line": 10}))
        assert r1.structured["status"] == "ok"

        # Immediate identical read_file returns duplicate_action
        r2 = disp.dispatch("read_file", json.dumps({"path": "app.py", "start_line": 1, "end_line": 10}))
        assert r2.structured["status"] == "duplicate_action"

        # Editing invalidates read cache so re-reading modified file works
        ed = disp.dispatch(
            "edit_file",
            json.dumps({"path": "app.py", "search_block": "x = 1", "replace_block": "x = 2"}),
        )
        assert ed.structured["status"] == "ok"

        r3 = disp.dispatch("read_file", json.dumps({"path": "app.py", "start_line": 1, "end_line": 10}))
        assert r3.structured["status"] == "ok"
        assert "x = 2" in r3.serialized_output
