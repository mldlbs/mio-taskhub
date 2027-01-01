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
  3. types：对 mio_taskhub 全包跑 mypy（默认导入跟踪，--ignore-missing-imports），
     仅统计 9 类类型安全硬伤；存量按「文件+错误码+消息」指纹固化为基线，只拦新增。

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
    check=False,
    )
    counts: Counter = Counter()
    positions: dict[str, list[str]] = {}

    # Ruff: 0 = clean, 1 = findings; >1 means invocation/configuration failure.
    # Never turn a scanner failure or malformed output into an empty (passing) result.
    if proc.returncode not in (0, 1):
        detail = (proc.stderr or proc.stdout or "").strip()[:500]
        raise RuntimeError(
            f"ruff 安全扫描执行失败（exit={proc.returncode}）：{detail or '无错误详情'}"
        )
    try:
        findings = json.loads(proc.stdout)
    except (json.JSONDecodeError, TypeError) as exc:
        detail = (proc.stderr or proc.stdout or "").strip()[:300]
        raise RuntimeError(f"ruff 安全扫描输出无法解析：{detail or str(exc)}") from exc
    if not isinstance(findings, list):
        raise RuntimeError("ruff 安全扫描输出格式错误：顶层必须是 JSON 数组")

    for finding in findings:
        if not isinstance(finding, dict):
            raise RuntimeError("ruff 安全扫描输出格式错误：finding 必须是对象")
        raw_code = finding.get("code")
        filename = finding.get("filename")
        location = finding.get("location")
        if not isinstance(raw_code, str) or not raw_code or not isinstance(filename, str) or not isinstance(location, dict):
            raise RuntimeError("ruff 安全扫描输出格式错误：finding 缺少有效的 code/filename/location")
        code = raw_code.split(".")[-1]
        loc = f"{Path(filename).relative_to(ROOT).as_posix()}:{location.get('row', '?')}"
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


def _mypy_python() -> str:
    """优先用项目 .venv 的 python，其次当前解释器。"""
    local = ROOT / ".venv/Scripts/python.exe"
    return str(local) if local.exists() else sys.executable


def scan_types() -> tuple[Counter, str | None]:
    """对 mio_taskhub 全包跑 mypy，返回 (硬伤指纹计数, 工具不可用原因)。

    使用默认导入跟踪：--follow-imports=skip 会让 SQLModel 的 table=True
    全部报成 unexpected keyword argument。指纹去掉行号，避免插删行误判。
    """
    exe = _mypy_python()
    cmd = [exe, "-m", "mypy", "--ignore-missing-imports", "--no-error-summary", "mio_taskhub"]
    proc = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True,  # noqa: S603
                          encoding="utf-8", errors="replace", check=False)
    if "No module named mypy" in proc.stderr or (proc.returncode == 1 and not proc.stdout.strip()):
        return Counter(), "mypy 未安装：请 pip install -e '.[dev]'"
    counts: Counter = Counter()
    for line in proc.stdout.splitlines():
        if ": error:" not in line:
            continue
        code = next((c for c in TYPE_HARD_ERRORS if f"[{c}]" in line), None)
        if code is None:
            continue
        path, _, rest = line.partition(": error:")
        file_part = path.split(":")[0].replace("\\", "/")
        msg = rest.strip()
        if msg.endswith(f"[{code}]"):
            msg = msg[: -len(f"[{code}]")].strip()
        counts[f"{file_part}|{code}|{msg}"] += 1
    return counts, None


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


def _check_types(base: dict, counts: Counter, tool_error: str | None, verbose: bool) -> bool:
    """类型硬伤指纹棘轮，返回是否失败。"""
    base_counts = Counter(base.get("types_baseline", []))
    added = counts - base_counts
    print(f"[types] 硬伤 {sum(counts.values())} 处，基线 {sum(base_counts.values())} 处")
    failed = bool(tool_error or added)
    if tool_error:
        print(f"  ✗ {tool_error}")
    for key, n in sorted(added.items()):
        file_part, code, msg = key.split("|", 2)
        print(f"  ✗ 新增 {n} 处 {file_part} [{code}] {msg}")
    if verbose:
        for key, n in sorted((base_counts - counts).items()):
            print(f"  ✓ 减少 {n} 处 {key}")
    return failed


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--write-baseline", action="store_true", help="固化当前违规为新基线")
    ap.add_argument("--verbose", action="store_true", help="列出每处违规")
    ap.add_argument("--only", choices=("security", "cycles", "types"), help="只跑某一类检查")
    args = ap.parse_args()

    try:
        sec_counts, sec_pos = scan_security()
    except (OSError, RuntimeError) as exc:
        print(f"[security] ✗ 扫描不可用，质量门禁按失败处理：{exc}")
        return 2

    cyc = scan_cycles()
    type_counts, type_tool_error = scan_types()

    # 位置快照用于精确显示新增点（计数切片依赖 ruff 输出顺序，不可靠）。
    current = {
        "security": dict(sorted(sec_counts.items())),
        "security_positions": {k: sorted(v) for k, v in sec_pos.items()},
        "cycles": sorted(cyc),
        "types_baseline": sorted(type_counts.elements()),
    }

    if args.write_baseline:
        BASELINE.write_text(json.dumps(current, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        print(f"基线已写入 {BASELINE.relative_to(ROOT).as_posix()}")
        print(f"  security: {dict(sec_counts)}（合计 {sum(sec_counts.values())}）")
        print(f"  cycles: {len(cyc)} 对")
        print(f"  types: {sum(type_counts.values())} 处")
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
        failed |= _check_types(base, type_counts, type_tool_error, args.verbose)

    if failed:
        print("\n质量门禁未通过：新增违规被拒绝；确需保留请先清理或更新基线（--write-baseline）。")
        return 1
    print("\n质量门禁检查通过。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
