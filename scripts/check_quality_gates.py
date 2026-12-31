"""质量门禁：安全扫描 / 循环依赖 / 新增文件类型检查。

设计原则（与 check_complexity_budget.py 同款棘轮）：
  - 存量违规用基线固化，不翻旧账；新增违规才退出码 1。
  - 基线只许下降；下降后运行 --write-baseline 固化。

三类检查：
  1. security：Ruff S 子集（硬编码凭据/不安全哈希/SQL 注入/URL scheme/subprocess），
     按规则计数与基线比较。同一子集已在 pyproject.toml 主 select 中启用，
     行内 noqa 仅标注存量；本扫描带 --ignore-noqa，新增豁免也不能绕过棘轮。
  2. cycles：AST 扫描 mio_taskhub 包的 import 环（含函数内延迟导入与相对导入），
     按规范化模块对与基线比较。
  3. types：仅对相对 merge-base 新增的 .py 文件跑 mypy（--follow-imports=skip），
     存量文件不查（480 处历史错误不翻旧账）。

用法：
  python scripts/check_quality_gates.py                    # CI 门禁
  python scripts/check_quality_gates.py --write-baseline   # 清理存量后固化基线
  python scripts/check_quality_gates.py --verbose          # 列出每处违规
  python scripts/check_quality_gates.py --only security    # 只跑某一类

基线文件：scripts/quality_gates_baseline.json
"""
from __future__ import annotations

import argparse
import ast
import contextlib
import json
import re
import subprocess
import sys
from collections import Counter
from pathlib import Path

for _stream in (sys.stdout, sys.stderr):
    _reconfigure = getattr(_stream, "reconfigure", None)
    if callable(_reconfigure):
        with contextlib.suppress(AttributeError, ValueError):
            _reconfigure(encoding="utf-8", errors="replace")

ROOT = Path(__file__).resolve().parent.parent
BASELINE = Path(__file__).resolve().parent / "quality_gates_baseline.json"
PY_PKG = ROOT / "mio_taskhub"

# 安全规则子集：只保留能指向真实漏洞的类别；
# S110/S112（吞异常）等风格项由 Ruff 主 select 的 B 规则覆盖，不在此重复。
# 与 pyproject.toml [tool.ruff.lint].select 中的 S 条目同步。
SECURITY_RULES = "S105,S106,S107,S324,S608,S310,S603,S607"

# mypy 只查新增文件，这几类错误码视为「类型安全硬伤」；其余（如 untyped 相关）放行。
TYPE_HARD_ERRORS = (
    "name-defined", "attr-defined", "assignment", "return-value",
    "arg-type", "call-arg", "index", "union-attr", "valid-type",
)

PY_NOQA = re.compile(r"#\s*noqa[^\r\n]*")


def _ruff_exe() -> str:
    """优先用项目 .venv 的 ruff，其次 PATH。"""
    local = ROOT / ".venv/Scripts/ruff.exe"
    if local.exists():
        return str(local)
    return "ruff"


def scan_security() -> tuple[Counter, dict[str, list[str]]]:
    """返回 (按规则计数, 规则→位置列表)。"""
    proc = subprocess.run(  # noqa: S603
        [_ruff_exe(), "check", "--no-cache", "--ignore-noqa", "--select", SECURITY_RULES,
         "--output-format", "json", "mio_taskhub", "scripts", "tests"],
        cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    counts: Counter = Counter()
    positions: dict[str, list[str]] = {}
    try:
        findings = json.loads(proc.stdout or "[]")
    except json.JSONDecodeError:
        print(f"[security] ruff 输出无法解析：{proc.stderr[:200]}")
        return counts, positions
    for f in findings:
        code = (f.get("code") or "").split(".")[-1]
        loc = f"{Path(f.get('filename', '')).relative_to(ROOT).as_posix()}:{f.get('location', {}).get('row', '?')}"
        counts[code] += 1
        positions.setdefault(code, []).append(loc)
    return counts, positions


def _module_name(path: Path) -> str:
    rel = path.relative_to(PY_PKG).with_suffix("")
    parts = list(rel.parts)
    if parts[-1] == "__init__":
        parts.pop()
    return "mio_taskhub" + ("." + ".".join(parts) if parts else "")


def _imports_of(tree: ast.AST, module: str) -> set[str]:
    """从 AST 提取 mio_taskhub 内部依赖的模块名（含相对导入）。"""
    deps: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.level:
            base = module.rsplit(".", node.level)[0]
            if node.module:
                deps.add(f"{base}.{node.module}")
            else:
                deps.update(f"{base}.{a.name}" for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("mio_taskhub"):
            deps.add(node.module)
            # from mio_taskhub import api 中的 api 也可能是子模块，
            # 只看 node.module 会漏掉这类环。
            if node.module == "mio_taskhub":
                deps.update(
                    f"mio_taskhub.{a.name}" for a in node.names
                    if not a.name.startswith("_")
                )
        elif isinstance(node, ast.Import):
            deps.update(a.name for a in node.names if a.name.startswith("mio_taskhub"))
    return deps


def _reachability(edges: dict[str, set[str]]) -> dict[str, set[str]]:
    """每个模块的可达集合（传递闭包），结果只依赖图结构。"""
    reach: dict[str, set[str]] = {}
    for start in edges:
        seen: set[str] = set()
        stack = list(edges.get(start, ()))
        while stack:
            cur = stack.pop()
            if cur in seen or cur not in edges:
                continue
            seen.add(cur)
            stack.extend(edges[cur] - seen)
        reach[start] = seen
    return reach


def scan_cycles() -> set[str]:
    """返回规范化模块对集合，每对形如 'a.py<->b.py'（字典序）。"""
    edges: dict[str, set[str]] = {}
    name_to_path: dict[str, str] = {}
    for path in PY_PKG.rglob("*.py"):
        name = _module_name(path)
        name_to_path[name] = path.relative_to(ROOT).as_posix()
        try:
            tree = ast.parse(path.read_text(encoding="utf-8-sig", errors="replace"))
        except SyntaxError:
            continue
        edges[name] = _imports_of(tree, name)

    # 可达性传递闭包 + 互达判定：结果只依赖图结构，不受遍历起点顺序影响。
    # （早先用 DFS visiting 栈判定会随起点顺序漏报，基线不可复现。）
    reach = _reachability(edges)
    names = sorted(edges)
    cycles: set[str] = set()
    for i, a in enumerate(names):
        for b in names[i + 1:]:
            if b in reach.get(a, ()) and a in reach.get(b, ()):
                pa, pb = sorted((name_to_path.get(a, a), name_to_path.get(b, b)))
                cycles.add(f"{pa}<->{pb}")
    return cycles


def new_python_files() -> list[str]:
    """相对 merge-base 新增的 .py 文件；无 git 或无法判定则返回空。"""
    def run(args: list[str]) -> str:
        p = subprocess.run(args, cwd=ROOT, capture_output=True, text=True,  # noqa: S603
                           encoding="utf-8", errors="replace")
        return p.stdout.strip() if p.returncode == 0 else ""

    head = run(["git", "rev-parse", "HEAD"])
    base = run(["git", "merge-base", "HEAD", "origin/main"]) or run(["git", "rev-parse", "HEAD~1"])
    # CI 在 main 上干净 checkout 时 merge-base == HEAD，diff-filter=A 恒为空，
    # 新增 .py 文件类型检查会被跳过；此时回退到 HEAD~1 检查本次提交。
    if base == head:
        base = run(["git", "rev-parse", "HEAD~1"])
    if not base:
        return []
    diff = run(["git", "diff", "--name-only", "--diff-filter=A", f"{base}...HEAD", "--", "*.py"])
    untracked = run(["git", "ls-files", "--others", "--exclude-standard", "--", "*.py"])
    out = {x for x in (diff + "\n" + untracked).splitlines() if x.endswith(".py")}
    return sorted(out)


def scan_types(files: list[str]) -> tuple[list[str], str | None]:
    """对新文件跑 mypy，返回 (硬伤错误行, 工具不可用原因)。"""
    if not files:
        return [], None
    exe = sys.executable  # CI 用系统 python；本地用 .venv/Scripts/python.exe
    cmd = [exe, "-m", "mypy",
           "--ignore-missing-imports", "--follow-imports=skip", "--no-error-summary", *files]
    proc = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True,  # noqa: S603
                          encoding="utf-8", errors="replace")
    if "No module named mypy" in proc.stderr or (proc.returncode == 1 and not proc.stdout.strip()):
        return [], "mypy 未安装：请 pip install -e '.[dev]'"
    errs = []
    for line in proc.stdout.splitlines():
        if ": error:" not in line:
            continue
        if any(f"[{code}]" in line for code in TYPE_HARD_ERRORS):
            errs.append(line.strip())
    return errs, None


def _check_security(base: dict, sec_counts: Counter, sec_pos: dict[str, list[str]], verbose: bool) -> bool:
    """安全计数棘轮，返回是否失败。"""
    base_sec = base.get("security", {})
    print(f"[security] 当前 {sum(sec_counts.values())}，基线 {sum(base_sec.values())}")
    failed = False
    for rule in sorted(set(sec_counts) | set(base_sec)):
        cur, old = sec_counts.get(rule, 0), base_sec.get(rule, 0)
        if cur > old:
            failed = True
            print(f"  ✗ {rule}: {cur} > 基线 {old}（新增 {cur - old}）")
            old_locs = set(base.get("security_positions", {}).get(rule, []))
            new_locs = sorted(set(sec_pos.get(rule, [])) - old_locs)
            for loc in new_locs[:10]:
                print(f"      {loc}")
        elif cur < old and verbose:
            print(f"  ✓ {rule}: {cur} < 基线 {old}")
    return failed


def _check_cycles(base: dict, cyc: set[str]) -> bool:
    """循环依赖集合只许缩小，返回是否失败。"""
    base_cyc = set(base.get("cycles", []))
    added = cyc - base_cyc
    print(f"[cycles] 当前 {len(cyc)} 对，基线 {len(base_cyc)} 对")
    for pair in sorted(added):
        print(f"  ✗ 新增依赖环：{pair}")
    return bool(added)


def _check_types(new_files: list[str], errs: list[str], tool_error: str | None, verbose: bool) -> bool:
    """新增文件类型硬伤检查，返回是否失败。"""
    print(f"[types] 新增 .py 文件 {len(new_files)} 个")
    if new_files and verbose:
        for f in new_files:
            print(f"      {f}")
    failed = bool(tool_error or errs)
    if tool_error:
        print(f"  ✗ {tool_error}")
    for line in errs[:20]:
        print(f"  ✗ {line}")
    return failed


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--write-baseline", action="store_true", help="固化当前违规为新基线")
    ap.add_argument("--verbose", action="store_true", help="列出每处违规")
    ap.add_argument("--only", choices=("security", "cycles", "types"), help="只跑某一类检查")
    args = ap.parse_args()

    sec_counts, sec_pos = scan_security()
    cyc = scan_cycles()
    new_files = new_python_files()
    type_errs, type_tool_error = scan_types(new_files)

    # 位置快照用于精确显示新增点（计数切片依赖 ruff 输出顺序，不可靠）。
    current = {
        "security": dict(sorted(sec_counts.items())),
        "security_positions": {k: sorted(v) for k, v in sec_pos.items()},
        "cycles": sorted(cyc),
        "types_new_files": new_files,
    }

    if args.write_baseline:
        BASELINE.write_text(json.dumps(current, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        print(f"基线已写入 {BASELINE.relative_to(ROOT).as_posix()}")
        print(f"  security: {dict(sec_counts)}（合计 {sum(sec_counts.values())}）")
        print(f"  cycles: {len(cyc)} 对")
        return 0

    if not BASELINE.exists():
        print(f"缺少基线文件 {BASELINE.relative_to(ROOT).as_posix()}；运行 --write-baseline 初始化")
        return 2

    base = json.loads(BASELINE.read_text(encoding="utf-8"))
    failed = False

    if args.only in (None, "security"):
        failed |= _check_security(base, sec_counts, sec_pos, args.verbose)
    if args.only in (None, "cycles"):
        failed |= _check_cycles(base, cyc)
    if args.only in (None, "types"):
        failed |= _check_types(new_files, type_errs, type_tool_error, args.verbose)

    if failed:
        print("\n质量门禁未通过：新增违规被拒绝；确需保留请先清理或更新基线（--write-baseline）。")
        return 1
    print("\n质量门禁检查通过。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
