"""文件命名与目录结构门禁（FILE-001~010 / DIR-001~010）。

策略与 check_quality_gates.py 一致：
- 能机械判定的规则（FILE-003/004/009、DIR-001）直接硬拦；
- 存量较多的规则（FILE-001/002/006/010、DIR-003/007/008）固化基线，只拦新增；
- 主观规则（FILE-005/007/008、DIR-002/005/006/009/010）不自动判定，只在此注明。
- DIR-007（测试目录映射）不自动判定：本仓 tests/ 是平铺的概念/集成测试，
  156 个文件无法一一映射到源码 basename，硬映射只会产生无意义红灯。
- DIR-008（空目录）不自动判定：git 不跟踪空目录，CI 干净 checkout 下不存在；
  本地残留空目录属工作区产物，由 .gitignore / 清理流程处理。

用法：
  python scripts/check_file_dir_rules.py              # 校验
  python scripts/check_file_dir_rules.py --write-baseline
"""
from __future__ import annotations

import argparse
import ast
import contextlib
import json
import os
import re
import sys
from collections import defaultdict
from pathlib import Path

# CI（Windows cp1252）打印中文摘要会 UnicodeEncodeError，和 gen_readme_stats.py 同款处理。
for _stream in (sys.stdout, sys.stderr):
    with contextlib.suppress(Exception):
        _stream.reconfigure(encoding="utf-8")

ROOT = Path(__file__).resolve().parent.parent
BASELINE = ROOT / 'scripts' / 'file_dir_baseline.json'

SKIP = {
    '.git', '.venv', 'node_modules', '__pycache__', '.pytest_cache',
    '.mypy_cache', '.ruff_cache', '.local', '.worktrees', '.playwright-cli',
    'logs', 'runs', 'web',  # web 整体跳过，单独扫 web/src；experiments/runs 是产物
}
SCAN_ROOTS = ('mio_taskhub', 'tests', 'scripts', 'web/src', 'packaging', 'experiments')
ENTRYPOINTS = {'main.py', 'mcp_server.py', 'run.py', 'run_hub.py', 'run_widget.py',
               '__init__.py', 'conftest.py'}
ALLOWED_TOP_DIRS = {
    '.git', '.github', '.local', '.mypy_cache', '.playwright-cli', '.ruff_cache',
    '.venv', '.worktrees',
    'docs', 'experiments', 'logs', 'mio_taskhub', 'mio_taskhub.egg-info',
    'packaging', 'scripts', 'tests', 'web', 'dist', 'build',
}

SNAKE = re.compile(r'^_?[a-z0-9]+(?:_[a-z0-9]+)*$')
KEBAB = re.compile(r'^[a-z0-9]+(?:-[a-z0-9]+)*$')
COMPONENT = re.compile(r'^[A-Z][A-Za-z0-9]*$')
VERSION_STYLE = re.compile(r'^(?:new|final)\d*(?:[-_].*)?$|(?:^|[-_])(?:new|final)\d*$', re.I)
FORBIDDEN = {'common', 'misc', 'temp'}
CODE_SUFFIXES = {'.py', '.js', '.jsx', '.ts', '.tsx'}
# 这些是跨层通用名：api（HTTP 客户端/路由）、constants（域常量）、
# events（事件总线/REST）、extract（域提取器）、insights（引擎/REST）、
# mio_runtime（适配器/REST）、models（分域 ORM）、noise（已文档化的前后端口径镜像）、
# seed（分域播种）。同名不等于重复职责，按层豁免；新出现的其他同名仍拦。
# 另外，mio_taskhub/api/<stem>.py 与 mio_taskhub/<stem>.py 的路由层/核心层配对按规则豁免，
# 无需逐个加入本集合。
LAYERED_STEMS = {
    'api', 'constants', 'events', 'extract', 'insights',
    'mio_runtime', 'models', 'noise', 'seed',
}

BASELINE_RULES = ('FILE-001', 'FILE-002', 'FILE-006', 'FILE-010', 'DIR-003')
HARD_RULES = ('FILE-003', 'FILE-004', 'FILE-009', 'DIR-001')


def _rel(p: Path) -> str:
    return p.relative_to(ROOT).as_posix()


def _iter_paths() -> list[Path]:
    out = []
    for rel_root in SCAN_ROOTS:
        base = ROOT / rel_root
        if not base.exists():
            continue
        for current, dirs, files in os.walk(base):
            dirs[:] = [d for d in dirs
                       if d not in SKIP and not d.startswith(('dist_', 'build_', '_pytest_'))]
            out.extend(Path(current) / f for f in files)
    return out


def _name_rules(paths: list[Path], found: dict[str, list[str]]) -> None:
    for p in paths:
        if p.suffix not in CODE_SUFFIXES:
            continue
        stem = p.stem
        rel = _rel(p)
        if p.suffix == '.py':
            if p.name in ENTRYPOINTS:
                continue
            if not SNAKE.match(stem):
                found['FILE-001'].append(rel)
        elif rel.startswith('web/src/'):
            is_component = p.suffix in {'.jsx', '.tsx'} and stem[:1].isupper()
            if not (COMPONENT.match(stem) if is_component else KEBAB.match(stem)):
                found['FILE-001'].append(rel)
        if stem.lower() in FORBIDDEN:
            found['FILE-002'].append(rel)
        if VERSION_STYLE.match(stem):
            found['FILE-003'].append(rel)


def _test_rules(paths: list[Path], found: dict[str, list[str]]) -> None:
    for p in paths:
        rel = _rel(p)
        if rel.startswith('tests/') and p.suffix == '.py':
            if p.name not in ENTRYPOINTS and not p.name.startswith('test_'):
                found['FILE-004'].append(rel)
            continue
        if (rel.startswith('web/src/') and re.search(r'[._](test|spec)\.[jt]sx?$', p.name)
                and not re.search(r'\.(test|spec)\.[jt]sx?$', p.name)):
            found['FILE-004'].append(rel)


def _case_rules(paths: list[Path], found: dict[str, list[str]]) -> None:
    seen: dict[tuple[str, str], str] = {}
    for p in paths:
        key = (p.parent.as_posix(), p.name.lower())
        previous = seen.get(key)
        if previous is not None and previous != p.name:
            found['FILE-009'].append(_rel(p))
        else:
            seen[key] = p.name


def _layered_pair(rels: list[str]) -> bool:
    """路由层 mio_taskhub/api/<stem>.py 与核心层 mio_taskhub/<stem>.py 的配对同名。"""
    dirs = {Path(r).parent.as_posix() for r in rels}
    return 'mio_taskhub/api' in dirs and 'mio_taskhub' in dirs


def _duplicate_names(paths: list[Path], found: dict[str, list[str]]) -> None:
    by_stem: dict[str, list[str]] = defaultdict(list)
    for p in paths:
        if p.suffix in CODE_SUFFIXES and p.name not in ENTRYPOINTS:
            by_stem[p.stem].append(_rel(p))
    for stem, rels in by_stem.items():
        uniq = sorted(set(rels))
        if len(uniq) > 1 and stem not in LAYERED_STEMS and not _layered_pair(uniq):
            found['FILE-006'].extend(uniq)
            found['DIR-003'].extend(uniq)


def _imported_names(paths: list[Path]) -> set[str]:
    names = set()
    for p in paths:
        if p.suffix != '.py':
            continue
        try:
            tree = ast.parse(p.read_text(encoding='utf-8', errors='replace'), filename=str(p))
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names.update(a.name for a in node.names if a.name.startswith('mio_taskhub'))
            elif isinstance(node, ast.ImportFrom) and node.module and node.module.startswith('mio_taskhub'):
                names.add(node.module)
                names.update(f'{node.module}.{a.name}' for a in node.names)
    return names


def _dotted(path: Path) -> str:
    rel = _rel(path).removesuffix('.py')
    return rel.replace('/', '.')


def _isolated_modules(paths: list[Path], found: dict[str, list[str]]) -> None:
    py = [p for p in paths if p.suffix == '.py' and _rel(p).startswith('mio_taskhub/')]
    imported = _imported_names(py)
    for p in py:
        if p.name in ENTRYPOINTS:
            continue
        dotted = _dotted(p)
        used = any(name.startswith(dotted) or dotted.startswith(name) for name in imported)
        if not used:
            found['FILE-010'].append(_rel(p))


def _top_dirs(found: dict[str, list[str]]) -> None:
    for p in ROOT.iterdir():
        if not p.is_dir() or p.name in ALLOWED_TOP_DIRS:
            continue
        if p.name.startswith(('dist_', 'build_', '.pytest')):
            continue
        # DIR-008：空目录不自动判定；git 不跟踪空目录，本地残留属工作区产物
        if not any(p.iterdir()):
            continue
        found['DIR-001'].append(p.name)


def collect() -> dict[str, list[str]]:
    found = {rule: [] for rule in (*BASELINE_RULES, *HARD_RULES)}
    paths = _iter_paths()
    _name_rules(paths, found)
    _test_rules(paths, found)
    _case_rules(paths, found)
    _duplicate_names(paths, found)
    _isolated_modules(paths, found)
    _top_dirs(found)
    return {rule: sorted(set(items)) for rule, items in found.items() if items}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument('--write-baseline', action='store_true')
    args = parser.parse_args()
    found = collect()
    if args.write_baseline:
        baseline = {rule: found.get(rule, []) for rule in BASELINE_RULES}
        BASELINE.write_text(json.dumps(baseline, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
        print(f'基线已写入 {BASELINE.relative_to(ROOT).as_posix()}')
        return 0
    baseline = json.loads(BASELINE.read_text(encoding='utf-8')) if BASELINE.exists() else {}
    hard = {rule: found.get(rule, []) for rule in HARD_RULES if found.get(rule)}
    added = {rule: [x for x in found.get(rule, []) if x not in set(baseline.get(rule, []))]
             for rule in BASELINE_RULES}
    added = {rule: items for rule, items in added.items() if items}
    print(f'[file/dir] 硬规则违规 {sum(len(v) for v in hard.values())}，基线新增 {sum(len(v) for v in added.values())}')
    for rule, items in {**hard, **added}.items():
        print(f'  {rule} ({len(items)}): {", ".join(items[:5])}'
              + (' ...' if len(items) > 5 else ''))
    if hard or added:
        print('文件/目录规则检查失败。')
        return 1
    print('文件/目录规则检查通过。')
    return 0


if __name__ == '__main__':
    sys.exit(main())
