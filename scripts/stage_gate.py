"""阶段验收闸门：用可执行检查代替"我觉得做完了"。

用法：
    python scripts/stage_gate.py --stage 0          # 阶段 0 全量验收（含离线核心集）
    python scripts/stage_gate.py --stage 0 --quick  # 迭代期：跳过核心集，只查产物/收集/红测/契约
    python scripts/stage_gate.py --stage 1          # 阶段 1 P0 零行为重构验收
    python scripts/stage_gate.py --stage 2          # 阶段 2–4 目前输出"规则已定义"，退出码 2

判定口径：
- PASS：所有已实现检查通过；FAIL：任一检查失败（退出码 1）；
- SKIP：--quick 跳过的检查，不参与通过性判定，但会明确打印"未验证"；
- 阶段 2–4 的规则已写在 STAGE_RULES 里（命令/阈值/失败含义），
  后续阶段只需把对应 check_* 函数补上并接入 runners。

设计约束：本脚本只读仓库、只写 `_tmp/reports/`，不改任何源码。
"""

from __future__ import annotations

import argparse
import ast
import json
import re
import subprocess
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REPORTS = ROOT / "_tmp" / "reports"

# 每个阶段允许改动的路径（防止"顺手重构"把验收范围扩大）
STAGE_SCOPE: dict[int, tuple[str, ...]] = {
    0: ("tests/", "scripts/", ".github/", "pyproject.toml"),
    1: ("nl2sql/", "apps/web/backend/", "apps/web/frontend/", "tests/",
        "scripts/", ".github/", "pyproject.toml"),
    2: ("nl2sql/", "apps/web/backend/", "tests/", "scripts/", ".github/"),
    3: ("nl2sql/", "apps/web/backend/", "apps/web/frontend/src/", "tests/",
        "scripts/", ".github/"),
    4: ("nl2sql/", "apps/web/backend/", "apps/web/frontend/src/", "tests/",
        "scripts/", ".github/", "pyproject.toml"),
}

# 阶段 1–4 的验收规则（先定义、后实现；每条都必须能用一条命令判定）
STAGE_RULES: dict[int, tuple[str, ...]] = {
    1: (
        "T1-1 `NL2SQL.execute_sql / run_task_sql / components / status` 存在，壳层可调用",
        "T1-2 全仓 `getattr(engine, \"_agent\")` 等私有穿透 = 0（AST 判定）",
        "T1-3 `scripts/contracts_report.py` 输出 typed ≥ 65/66（SSE 是唯一登记例外）",
        "T1-4 `scripts/gen_api_types.py --check` 无 diff，且 `npx tsc --noEmit` 通过（CI contracts job）",
        "T1-5 tasks.db 有 `PRAGMA user_version`（= TASKS_SCHEMA_VERSION），旧库可迁移",
    ),
    2: (
        "T2-1 两种 runtime 都经 `QueryExecutor` 协议调用，协议有独立单测",
        "T2-2 线性路径与 agent 路径的 QueryOutcome 同构（plan/plan_source 必填或显式 none）",
        "T2-3 错误分类统一为 `ErrorCode` 枚举，HTTP 映射集中一处",
        "T2-4 只保留一条 agent 执行路径（AgentGraph 或 LangGraph 二选一，另一条删除/降级明确）",
        "T2-5 `tests/test_guard_red.py` 4 条用例由 xfail 转为正常断言并通过（守卫按 AST 校验列引用）",
        "T2-6 `RunConfig` 三个从未读取的旋钮要么生效、要么删除；`query_attempted` 只在真执行查询时置真",
    ),
    3: (
        "T3-1 `JobStore` 接管 workflow/schedule/sync 的 running 状态（含 lease/heartbeat）",
        "T3-2 杀死进程后重启：stale running 被 reconcile 为 failed/abandoned，可重新触发（实测脚本）",
        "T3-3 sync 与受控写走同一套作业/审计路径，不再各自直连目标库",
        "T3-4 SSE 支持 id/心跳/取消与 POST 建流，前端只有一份 `useQueryStream`",
        "T3-5 前端 hash 路由 + ProjectContext：刷新/深链可用，localStorage 只存最近项目",
        "T3-6 `TasksPanel.tsx` 拆分后单文件 ≤ 800 行，无手写重置清单",
        "T3-7 typed 契约仍为 66/66，前端类型由 OpenAPI 生成且 CI 无 diff",
    ),
    4: (
        "T4-1 `TransactionalAdapter` 协议落地（begin_write/commit_write/rollback_write + WritePreview）",
        "T4-2 `write_runner.py / sync_runner.py` 不直接建连接，改调适配器协议",
        "T4-3 data/ 分层：catalog.db / audit.db / cache.db / app.db 归属清晰，跨项目查询可用",
        "T4-4 每个库单一迁移闸门（user_version + 启动检查，失败拒绝启动；有回滚测试）",
        "T4-5 `tasks.py` 拆包，任务类型走 kind 注册表，状态用枚举而非裸字符串",
        "T4-6 插件沙箱口径二选一：要么真隔离（子进程/受限 import），要么把文档改成'同进程可信插件'",
        "T4-7 `check_layers.py` 升级为 import-linter（子包方向/循环/私有穿透）并接入 CI",
        "T4-8 配置分层 L0 默认 < L1 全局 < L2 项目 < L3 env < L4 请求，/api/info 输出来源层",
    ),
}


@dataclass
class Check:
    name: str
    ok: bool | None  # None = SKIP
    detail: str = ""


def _run(args: list[str], timeout: int = 1800) -> subprocess.CompletedProcess:
    return subprocess.run(
        args,
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )


def _last_line(text: str) -> str:
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    return lines[-1] if lines else ""


def check_artifacts() -> Check:
    required = [
        ".github/workflows/ci.yml",
        "tests/conftest.py",
        "tests/test_suite.py",
        "tests/test_guard_red.py",
        "scripts/contracts_report.py",
    ]
    missing = [p for p in required if not (ROOT / p).exists()]
    pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    if "external:" not in pyproject:
        missing.append("pyproject.toml 未注册 external marker")
    ok = not missing
    return Check("T0-1/2/3/4 产物齐全", ok, "缺失：" + ", ".join(missing) if missing else f"{len(required)} 个文件 + marker")


def check_version_layers() -> Check:
    version = _run([sys.executable, "scripts/check_version.py"])
    layers = _run([sys.executable, "scripts/check_layers.py"])
    ok = version.returncode == 0 and layers.returncode == 0
    detail = f"{_last_line(version.stdout)} | {_last_line(layers.stdout)}"
    return Check("版本号 / 分层检查", ok, detail)


def check_collect() -> Check:
    proc = _run([sys.executable, "-m", "pytest", "tests", "--co", "-q"])
    collected = 0
    match = re.search(r"(\d+)\s+tests?\s+collected", proc.stdout)
    if match:
        collected = int(match.group(1))
    else:
        collected = sum(
            int(n) for n in re.findall(r"^tests/[^:]+:\s*(\d+)$", proc.stdout, re.M)
        )
    ok = proc.returncode == 0 and collected >= 30
    return Check(
        "T0-1 pytest 可收集（脚本经子进程适配）",
        ok,
        f"rc={proc.returncode}, collected={collected}（阈值 ≥30）",
    )


def check_contracts(min_typed: int = 10, label: str = "T0-3 契约盘点可生成（ops=66，typed 基线不回归）") -> Check:
    out = REPORTS / "contracts.md"
    proc = _run([sys.executable, "scripts/contracts_report.py", "--out", str(out)])
    ops = typed = total = modeled = 0
    match = re.search(r"operations\s*:\s*(\d+)", proc.stdout)
    if match:
        ops = int(match.group(1))
    match = re.search(r"response_model\s*:\s*(\d+)/(\d+)", proc.stdout)
    if match:
        modeled = int(match.group(1))
    match = re.search(r"typed schema\s*:\s*(\d+)/(\d+)", proc.stdout)
    if match:
        typed, total = int(match.group(1)), int(match.group(2))
    ok = (
        proc.returncode == 0
        and ops == 66
        and total == 66
        and typed >= min_typed
    )
    return Check(
        label,
        ok,
        f"operations={ops}, response_model={modeled}/{total}, typed={typed}/{total}（阈值 ≥{min_typed}）",
    )


def check_guard_red() -> Check:
    # 注意不要叠加第二个 -q：pyproject 的 addopts 已有 -q，双 -q 会把
    # "4 xfailed" 的汇总行也吃掉，导致判定失效。
    proc = _run([sys.executable, "-m", "pytest", "tests/test_guard_red.py"], timeout=300)
    xfailed = 0
    match = re.search(r"(\d+)\s+xfailed", proc.stdout)
    if match:
        xfailed = int(match.group(1))
    ok = proc.returncode == 0 and xfailed >= 4
    return Check(
        "T0-4 守卫红测成立（4 条危险写为 xfail）",
        ok,
        f"rc={proc.returncode}, xfailed={xfailed}（阈值 ≥4）",
    )


def check_core_suite() -> Check:
    proc = _run(
        [sys.executable, "-m", "pytest", "tests", "-m", "not external"],
        timeout=2400,
    )
    ok = proc.returncode == 0
    return Check(
        "离线核心集全绿（-m 'not external'）",
        ok,
        f"rc={proc.returncode}, {_last_line(proc.stdout)}",
    )


BASELINE = REPORTS / "git-baseline.txt"


def _status_lines() -> list[str]:
    proc = _run(["git", "status", "--porcelain"])
    return [ln for ln in proc.stdout.splitlines() if ln.strip()]


def check_scope(stage: int, reset_baseline: bool = False) -> Check:
    """只判定"本阶段新产生的改动"，不追究工作区原有的无关文件。

    仓库在开工前就有一批未跟踪的答辩材料（开题报告/截图/docs18-19 等）。
    第一次运行闸门时把它们记为基线（_tmp/reports/git-baseline.txt），
    之后只检查基线之外的新条目——否则闸门会被历史噪声永久卡红。
    """
    REPORTS.mkdir(parents=True, exist_ok=True)
    current = _status_lines()
    if reset_baseline or not BASELINE.exists():
        BASELINE.write_text("\n".join(current) + "\n", encoding="utf-8")
        return Check(
            f"改动范围限于阶段 {stage} 允许路径",
            True,
            f"已建立基线（{len(current)} 条既有改动），本次不判定",
        )

    baseline = {
        ln for ln in BASELINE.read_text(encoding="utf-8").splitlines() if ln.strip()
    }
    allowed = STAGE_SCOPE[stage]
    bad: list[str] = []
    for line in current:
        if line in baseline:
            continue
        if len(line) < 4:
            continue
        entry = line[3:].strip().strip('"')
        if " -> " in entry:  # rename: 取新路径
            entry = entry.split(" -> ", 1)[1].strip().strip('"')
        if not any(entry.startswith(prefix) for prefix in allowed):
            bad.append(line)
    ok = not bad
    return Check(
        f"改动范围限于阶段 {stage} 允许路径",
        ok,
        "越界：" + "; ".join(bad) if bad else ", ".join(allowed),
    )


PRIVATE_ATTRS = {
    "_agent", "_guard", "_cache", "_adapters", "_catalog",
    "_knowledge", "_runtime", "_tools",
}


def check_artifacts_stage1() -> Check:
    required = [
        "nl2sql/contracts/components.py",
        "scripts/gen_api_types.py",
        "apps/web/frontend/openapi.json",
        "apps/web/frontend/src/api-types.ts",
        "tests/test_guard_red.py",
    ]
    missing = [p for p in required if not (ROOT / p).exists()]
    ci = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    if "contracts:" not in ci:
        missing.append(".github/workflows/ci.yml 缺 contracts job")
    return Check(
        "T1 产物齐全",
        not missing,
        "缺失：" + ", ".join(missing) if missing else f"{len(required)} 个文件 + contracts job",
    )


def check_component_api() -> Check:
    """T1-1：响应 model 之外，门面必须真的暴露"执行"入口。"""
    code = (
        "import dataclasses, json\n"
        "from nl2sql.api import NL2SQL\n"
        "from nl2sql.contracts.components import EngineComponents\n"
        "names = ('execute_sql', 'run_task_sql', 'components', 'status')\n"
        "missing = [n for n in names if not callable(getattr(NL2SQL, n, None))]\n"
        "fields = [f.name for f in dataclasses.fields(EngineComponents)]\n"
        "print(json.dumps({'missing': missing, 'fields': fields}))\n"
    )
    proc = _run([sys.executable, "-c", code], timeout=180)
    detail = (proc.stdout or proc.stderr or "").strip().splitlines()
    missing: list[str] = []
    fields: list[str] = []
    try:
        payload = json.loads(detail[-1])
        missing = payload.get("missing") or []
        fields = payload.get("fields") or []
    except Exception:
        return Check("T1-1 门面执行入口存在", False, f"无法解析输出：{_last_line(proc.stderr)}")
    ok = not missing and {"guard", "cache", "adapters"} <= set(fields)
    return Check(
        "T1-1 门面执行入口存在（execute_sql/run_task_sql/components/status）",
        ok,
        f"missing={missing}, EngineComponents 字段={len(fields)} 个",
    )


def check_private_penetration() -> Check:
    """T1-2：壳层不得再摸引擎私有属性（AST 判定，注释/文档字符串不算）。"""
    violations: list[str] = []
    for path in sorted((ROOT / "apps" / "web").rglob("*.py")):
        if "node_modules" in path.parts:
            continue
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except SyntaxError as exc:  # pragma: no cover - 语法错误本身会让 CI 红
            violations.append(f"{path.relative_to(ROOT)}: 语法错误 {exc}")
            continue
        rel = path.relative_to(ROOT)
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and node.attr in PRIVATE_ATTRS:
                violations.append(f"{rel}:{node.lineno}: .{node.attr}")
            elif isinstance(node, ast.ImportFrom) and (node.module or "").endswith("task_exec"):
                violations.extend(
                    f"{rel}:{node.lineno}: from {node.module} import {alias.name}"
                    for alias in node.names
                    if alias.name.startswith("_")
                )
    return Check(
        "T1-2 壳层私有穿透 = 0（AST 判定）",
        not violations,
        "命中：" + "; ".join(violations) if violations else "apps/web 下无私有属性访问",
    )


def check_gen_types() -> Check:
    proc = _run([sys.executable, "scripts/gen_api_types.py", "--check"], timeout=600)
    return Check(
        "T1-4 OpenAPI → TS 生成物是最新的",
        proc.returncode == 0,
        _last_line(proc.stdout) or _last_line(proc.stderr),
    )


def check_tasks_migration() -> Check:
    code = (
        "import json, sqlite3, tempfile\n"
        "from pathlib import Path\n"
        "from nl2sql.tasks import TASKS_SCHEMA_VERSION, TaskStore\n"
        "with tempfile.TemporaryDirectory() as tmp:\n"
        "    db = Path(tmp) / 'tasks.db'\n"
        "    TaskStore(db, project_id='gate')\n"
        "    conn = sqlite3.connect(db)\n"
        "    try:\n"
        "        version = conn.execute('PRAGMA user_version').fetchone()[0]\n"
        "    finally:\n"
        "        conn.close()\n"
        "print(json.dumps({'expected': TASKS_SCHEMA_VERSION, 'actual': version}))\n"
    )
    proc = _run([sys.executable, "-c", code], timeout=180)
    try:
        payload = json.loads((proc.stdout or "").strip().splitlines()[-1])
    except Exception:
        return Check("T1-5 tasks.db 版本号", False, f"无法解析输出：{_last_line(proc.stderr)}")
    ok = proc.returncode == 0 and payload["actual"] == payload["expected"]
    return Check(
        "T1-5 tasks.db 有版本号（PRAGMA user_version）",
        ok,
        f"expected={payload['expected']}, actual={payload['actual']}",
    )


def run_stage1(quick: bool, reset_baseline: bool = False) -> list[Check]:
    checks = [
        check_artifacts_stage1(),
        check_version_layers(),
        check_collect(),
        check_contracts(
            min_typed=65,
            label="T1-3 契约机械化（typed ≥65/66，SSE 是登记例外）",
        ),
        check_component_api(),
        check_private_penetration(),
        check_gen_types(),
        check_tasks_migration(),
        check_guard_red(),
        check_scope(1, reset_baseline=reset_baseline),
    ]
    if quick:
        checks.append(Check("离线核心集全绿（-m 'not external'）", None, "--quick 跳过，未验证"))
    else:
        checks.append(check_core_suite())
    return checks


def run_stage0(quick: bool, reset_baseline: bool = False) -> list[Check]:
    checks = [
        check_artifacts(),
        check_version_layers(),
        check_collect(),
        check_contracts(),
        check_guard_red(),
        check_scope(0, reset_baseline=reset_baseline),
    ]
    if quick:
        checks.append(Check("离线核心集全绿（-m 'not external'）", None, "--quick 跳过，未验证"))
    else:
        checks.append(check_core_suite())
    return checks


def print_report(stage: int, checks: list[Check]) -> int:
    fails = [c for c in checks if c.ok is False]
    skips = [c for c in checks if c.ok is None]
    print(f"\n阶段 {stage} 验收闸门（{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}）")
    print("-" * 78)
    for check in checks:
        mark = "PASS" if check.ok else ("SKIP" if check.ok is None else "FAIL")
        print(f"[{mark:4}] {check.name}")
        if check.detail:
            print(f"       {check.detail}")
    print("-" * 78)
    if fails:
        print(f"结论：FAIL（{len(fails)} 项未通过，{len(skips)} 项跳过）")
        return 1
    if skips:
        print(f"结论：PASS（含 {len(skips)} 项跳过；正式验收请去掉 --quick）")
    else:
        print(f"结论：PASS（{len(checks)}/{len(checks)}）")
    return 0


def write_json(stage: int, checks: list[Check], path: Path) -> None:
    REPORTS.mkdir(parents=True, exist_ok=True)
    payload = {
        "stage": stage,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "passed": all(c.ok is not False for c in checks),
        "checks": [
            {"name": c.name, "status": "skip" if c.ok is None else ("pass" if c.ok else "fail"),
             "detail": c.detail}
            for c in checks
        ],
    }
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description="阶段验收闸门")
    parser.add_argument("--stage", type=int, choices=[0, 1, 2, 3, 4], default=0)
    parser.add_argument("--quick", action="store_true", help="跳过离线核心集（迭代期用）")
    parser.add_argument("--json", default=None, help="结果 JSON 路径")
    parser.add_argument(
        "--reset-scope-baseline",
        action="store_true",
        help="把当前 git status 重设为改动范围基线（会放过此刻的既有改动）",
    )
    args = parser.parse_args()

    runners = {
        0: run_stage0,
        1: run_stage1,
    }
    if args.stage not in runners:
        print(f"阶段 {args.stage} 的验收规则已定义，检查待实现：")
        for rule in STAGE_RULES[args.stage]:
            print(f"  - {rule}")
        return 2

    checks = runners[args.stage](quick=args.quick, reset_baseline=args.reset_scope_baseline)
    code = print_report(args.stage, checks)
    write_json(
        args.stage,
        checks,
        Path(args.json) if args.json else REPORTS / f"stage-{args.stage}-gate.json",
    )
    return code


if __name__ == "__main__":
    raise SystemExit(main())