"""Regression tests for fail-closed security scanning in quality gates."""
import json
import subprocess
from pathlib import Path

import pytest

from scripts import check_quality_gates as gates


def _completed(returncode: int, stdout: str, stderr: str = ""):
    return subprocess.CompletedProcess(args=["ruff"], returncode=returncode,
                                        stdout=stdout, stderr=stderr)


def test_scan_security_accepts_clean_ruff_result(monkeypatch):
    monkeypatch.setattr(gates.subprocess, "run", lambda *a, **k: _completed(0, "[]"))
    counts, positions = gates.scan_security()
    assert not counts
    assert not positions


def test_scan_security_accepts_findings_exit_code(monkeypatch):
    finding = {
        "code": "S603",
        "filename": str(gates.ROOT / "mio_taskhub" / "example.py"),
        "location": {"row": 12},
    }
    monkeypatch.setattr(
        gates.subprocess, "run",
        lambda *a, **k: _completed(1, json.dumps([finding])),
    )
    counts, positions = gates.scan_security()
    assert counts == {"S603": 1}
    assert positions == {"S603": ["mio_taskhub/example.py:12"]}


@pytest.mark.parametrize("returncode", [2, 127])
def test_scan_security_fails_on_ruff_execution_error(monkeypatch, returncode):
    monkeypatch.setattr(
        gates.subprocess, "run",
        lambda *a, **k: _completed(returncode, "", "ruff unavailable"),
    )
    with pytest.raises(RuntimeError, match="执行失败"):
        gates.scan_security()


@pytest.mark.parametrize("stdout", ["", "{broken", "{}", "null", '[1]'])
def test_scan_security_fails_on_invalid_output(monkeypatch, stdout):
    monkeypatch.setattr(gates.subprocess, "run", lambda *a, **k: _completed(0, stdout))
    with pytest.raises(RuntimeError):
        gates.scan_security()


def test_main_returns_failure_when_security_scan_is_unavailable(monkeypatch):
    monkeypatch.setattr(gates, "scan_security", lambda: (_ for _ in ()).throw(
        RuntimeError("ruff unavailable")
    ))
    monkeypatch.setattr(gates, "scan_cycles", lambda: set())
    monkeypatch.setattr(gates, "new_python_files", lambda: [])
    monkeypatch.setattr(gates, "scan_types", lambda files: ([], None))
    monkeypatch.setattr("sys.argv", ["check_quality_gates.py", "--only", "security"])
    assert gates.main() == 2
