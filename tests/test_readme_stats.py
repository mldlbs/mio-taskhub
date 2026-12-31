"""T3.4 gen_readme_stats.py 单测。"""
import re
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / "scripts" / "gen_readme_stats.py"


def _run(*args):
    return subprocess.run(  # noqa: S603
        [sys.executable, str(SCRIPT), *args],
        capture_output=True, text=True, encoding="utf-8", errors="replace", cwd=REPO,
    check=False,
    )


def test_license_tracked():
    """LICENSE 入库且为 MIT。"""
    r = subprocess.run(
        ["git", "ls-files", "LICENSE"],  # noqa: S607
        capture_output=True, text=True, cwd=REPO,
    check=False,
    )
    assert r.stdout.strip() == "LICENSE"
    content = (REPO / "LICENSE").read_text(encoding="utf-8")
    assert "MIT License" in content
    assert "2026" in content


def test_collect_stats_returns_dict():
    sys.path.insert(0, str(REPO / "scripts"))
    from gen_readme_stats import collect_stats
    stats = collect_stats()
    # 版本随发布递增，只校验格式
    assert re.match(r"^\d+\.\d+\.\d+$", stats["version"])
    assert stats["rest_endpoints"] > 0
    assert stats["mcp_tools"] > 0
    assert stats["test_functions"] > 0
    assert stats["loc"] > 0


def test_check_passes():
    """--check 应通过（README 与实际值一致）。"""
    r = _run("--check")
    assert r.returncode == 0, f"check failed: {r.stdout}"


def test_check_detects_drift():
    """人为制造漂移后校验应报告漂移，不改写仓库文件。"""
    sys.path.insert(0, str(REPO / "scripts"))
    from gen_readme_stats import check, collect_stats
    original = (REPO / "README.md").read_text(encoding="utf-8")
    m = re.search(r"v(\d+\.\d+\.\d+)", original)
    cur = m.group(0) if m else "v0.0.0"
    drifted = original.replace(cur, "v9.9.9", 1)
    assert any("版本" in line for line in check(drifted, collect_stats()))


def test_write_roundtrip():
    """--write 生成的文本应能通过 --check 校验，不改写仓库文件。"""
    sys.path.insert(0, str(REPO / "scripts"))
    from gen_readme_stats import check, collect_stats, write
    original = (REPO / "README.md").read_text(encoding="utf-8")
    stats = collect_stats()
    assert check(write(original, stats), stats) == []
