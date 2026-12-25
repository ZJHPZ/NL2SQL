"""L1 SQL 语法校验验收（`nl2sql/sqlcheck.py` + 三处入口的方言传递）。

验收重点（都是"容易被绕过或误杀"的地方）：
1. **语法解析按方言**：`USE INDEX` 这类 MySQL 写法在 mysql 源通过、在 sqlite/postgres 源被拒；
   未知方言（jdbc）不猜语法、不误杀（checked=False）。
2. **可行动的错误**：`FORM` 拼写错、括号未闭合、未闭合引号、多语句都被拒，带方言与行列；
   占位符 `${bizdate}` / `${id}` 等长掩码后不误报为语法错误。
3. **三处入口同门**：Web 任务创建/更新/回滚、运行前语法闸（含工作流步骤）、
   智能体 task.create / task.update 都走同一 L1 解析；非法更新不产生新版本。
4. **旧任务逃生**：库里已存的坏 SQL 仍能打开（读取），运行时被运行前语法闸拦下并给出原因。

运行:
    python tests/test_sql_gate.py
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import time
from types import SimpleNamespace

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
os.chdir(ROOT)
if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

BASE = os.environ.get("NL2SQL_TEST_TMP") or os.path.join(
    ROOT, "data", "_test_sql_gate")
WORK = os.path.join(BASE, "run")
shutil.rmtree(WORK, ignore_errors=True)
os.makedirs(WORK, exist_ok=True)

GOLDEN = os.path.join(ROOT, "golden_set", "ecommerce.db")
os.environ["NL2SQL_DB"] = GOLDEN
os.environ["NL2SQL_STATE_DIR"] = os.path.join(WORK, "state")
os.environ["NL2SQL_PROJECTS_DIR"] = os.path.join(WORK, "projects")
os.environ["NL2SQL_CONFIG"] = os.path.join(WORK, "config", "nl2sql.toml")
os.environ["NL2SQL_SKILLS"] = ""
os.environ.pop("NL2SQL_LLM_API_KEY", None)
os.environ.pop("NL2SQL_PLUGINS", None)
os.environ.pop("NL2SQL_TASKS_ENABLED", None)

FAIL: list[str] = []


def check(cond: bool, label: str, detail: str = "") -> None:
    if cond:
        print(f"  PASS {label}")
    else:
        print(f"  FAIL {label}" + (f"  ← {detail}" if detail else ""))
        FAIL.append(label)


def section(title: str) -> None:
    print(f"\n[{title}]")


# 能区分方言的样例：MySQL 的 USE INDEX 在 sqlite/postgres 语法里不成立
MYSQL_ONLY = "SELECT * FROM t USE INDEX (idx_a) WHERE a = 1"
BAD_FORM = "SELECT id FORM fact_order WHERE id = 1"


# ===================================================================== A
def test_l1_unit() -> None:
    section("A L1 sqlcheck 单元：方言 / 行列 / 占位符 / 降级")
    from nl2sql.sqlcheck import (check_sql_syntax, dialect_for_adapter,
                                 SUPPORTED_DIALECTS)

    check(SUPPORTED_DIALECTS == frozenset({"sqlite", "mysql", "postgres"}),
          "支持的方言集合", str(SUPPORTED_DIALECTS))
    check(dialect_for_adapter("sqlite") == "sqlite"
          and dialect_for_adapter("MySQL") == "mysql"
          and dialect_for_adapter("postgresql") == "postgres"
          and dialect_for_adapter("jdbc") == "jdbc"
          and dialect_for_adapter(None) == "",
          "适配器 → 方言映射（含大小写 / jdbc / 空）")

    ok = check_sql_syntax("SELECT id, name FROM t WHERE id = 1", dialect="sqlite")
    check(ok.ok and ok.checked and ok.dialect == "sqlite", "合法 SQL 通过", str(ok))

    bad = check_sql_syntax(BAD_FORM, dialect="sqlite")
    msg = bad.describe()
    check(not bad.ok and bad.checked and "SQL 语法错误（sqlite）" in msg,
          "★ FORM 拼写错被拒（带方言）", msg)
    check("第 1 行" in msg and "列" in msg, "错误带行列位置", msg)
    check(bad.issues and bad.issues[0].line == 1 and bad.issues[0].col,
          "结构化 issues 含 line/col", str(bad.issues[:1]))

    multi_line = check_sql_syntax("SELECT * FROM t\nWHERE (id = 1", dialect="mysql")
    check(not multi_line.ok and multi_line.issues
          and multi_line.issues[0].line == 2
          and "第 2 行" in multi_line.describe(),
          "多行 SQL 的行号定位正确（mysql）", multi_line.describe())

    quote = check_sql_syntax("SELECT * FROM t WHERE name = 'abc", dialect="sqlite")
    check(not quote.ok and quote.checked
          and "未闭合" in quote.describe()
          and "SQL 语法错误（sqlite）" in quote.describe(),
          "未闭合引号 → 词法错误（不抛异常）", quote.describe())

    many = check_sql_syntax("SELECT 1; SELECT 2", dialect="sqlite")
    check(not many.ok and "2 条语句" in many.describe(),
          "多语句被拒（解析层兜底）", many.describe())

    # 占位符：字符串内 / LIMIT / 表名 / IN 列表 都应通过（等长掩码）
    for sql, label in [
        ("SELECT * FROM fact_order WHERE order_date = '${bizdate}'", "字符串内占位符"),
        ("SELECT '${yyyyMMdd}' AS d, COUNT(*) FROM t", "内置变量"),
        ("SELECT * FROM t WHERE id = ${id} LIMIT ${n}", "数值位置占位符"),
        ("SELECT * FROM t WHERE id IN (${ids})", "IN 列表占位符"),
        ("SELECT * FROM ${tbl} WHERE a = 1", "表名位置占位符"),
    ]:
        r = check_sql_syntax(sql, dialect="sqlite")
        check(r.ok, f"占位符不误报：{label}", r.describe())

    # 占位符掩码等长：报错列号仍是原文位置
    with_ph = check_sql_syntax(
        "SELECT '${bizdate}' AS d FROM t WHERE (id = 1", dialect="sqlite")
    check(not with_ph.ok and with_ph.issues and with_ph.issues[0].line == 1,
          "占位符前后仍能定位语法错误", with_ph.describe())

    # 方言差异
    check(check_sql_syntax(MYSQL_ONLY, dialect="mysql").ok,
          "MySQL 写法在 mysql 方言通过")
    r_sqlite = check_sql_syntax(MYSQL_ONLY, dialect="sqlite")
    r_pg = check_sql_syntax(MYSQL_ONLY, dialect="postgres")
    check(not r_sqlite.ok and not r_pg.ok,
          "★ 同一 SQL 在 sqlite / postgres 方言被拒（不混用方言）",
          f"{r_sqlite.describe()} | {r_pg.describe()}")
    check(check_sql_syntax("WITH x AS (SELECT 1 AS a) SELECT a FROM x",
                           dialect="postgres").ok, "CTE 通过")

    # 未知方言：不猜、不误杀
    jdbc = check_sql_syntax(BAD_FORM, dialect="jdbc")
    check(jdbc.ok and not jdbc.checked and "jdbc" in jdbc.note,
          "jdbc 方言跳过解析且不误杀（checked=False）", str(jdbc))
    # 未指定方言 → 通用语法，仍能抓明显拼写错
    generic = check_sql_syntax(BAD_FORM, dialect=None)
    check(not generic.ok and generic.dialect == "generic"
          and "generic" in generic.describe(),
          "未指定方言按通用语法解析", generic.describe())
    # 未被要求时 describe 为空
    check(check_sql_syntax("SELECT 1", dialect=None).describe() == "",
          "通过的 SQL 描述为空")


# ===================================================================== B
def test_store_gate() -> None:
    section("B TaskStore 保存校验：方言透传 / 非法更新不产生版本")
    from nl2sql.errors import TaskError
    from nl2sql.tasks import TaskStore

    store = TaskStore(os.path.join(WORK, "tasks_b.db"), project_id="proj-b")

    # 直接建任务不传方言 → 通用语法
    try:
        store.create("坏语法", BAD_FORM)
        check(False, "create 默认通用语法应拒绝 FORM 拼写错")
    except TaskError as exc:
        check("SQL 语法错误（generic）" in str(exc), "create 默认通用语法拒绝坏 SQL",
              str(exc))

    # sqlite / mysql 方言
    try:
        store.create("sqlite 拒 mysql 语法", MYSQL_ONLY, dialect="sqlite")
        check(False, "sqlite 方言应拒绝 MySQL USE INDEX")
    except TaskError as exc:
        check("SQL 语法错误（sqlite）" in str(exc), "★ sqlite 方言拒绝 MySQL 写法",
              str(exc))
    t_mysql = store.create("mysql 源任务", MYSQL_ONLY, dialect="mysql")
    check(t_mysql.sql == MYSQL_ONLY, "★ mysql 方言接受 MySQL 写法")

    # 占位符任务可保存（sqlite）
    t_ph = store.create(
        "参数任务",
        "SELECT * FROM fact_order WHERE order_date = '${bizdate}' "
        "AND id = ${id} LIMIT ${n}",
        dialect="sqlite",
    )
    check("${bizdate}" in t_ph.sql, "带占位符的任务可保存")

    # 未知方言（jdbc）放行但不解析
    t_jdbc = store.create("jdbc 旧任务", BAD_FORM, dialect="jdbc")
    check(t_jdbc.sql == BAD_FORM, "jdbc 方言保存放行（不猜语法）")

    # 更新：坏 SQL 被拒且版本不变
    before = store.get(t_mysql.task_id)
    try:
        store.update(t_mysql.task_id, sql=BAD_FORM, dialect="sqlite")
        check(False, "update 坏 SQL 应被拒")
    except TaskError as exc:
        check("SQL 语法错误（sqlite）" in str(exc), "update 坏 SQL 被拒", str(exc))
    after = store.get(t_mysql.task_id)
    check(after.revision == before.revision and after.sql == before.sql,
          "★ 非法更新不产生新版本、不改正文")

    # 更新：方言随目标源变化（mysql 源接受、sqlite 源拒绝）
    try:
        store.update(t_mysql.task_id, sql=MYSQL_ONLY, dialect="sqlite")
        check(False, "切到 sqlite 方言后原 MySQL SQL 应被拒")
    except TaskError:
        check(True, "切到 sqlite 方言后原 MySQL SQL 被拒（更新按新方言校验）")
    updated = store.update(t_mysql.task_id, sql=MYSQL_ONLY + " ORDER BY a",
                           dialect="mysql")
    check(updated.revision == before.revision + 1
          and updated.sql.endswith("ORDER BY a"),
          "mysql 方言下更新成功并生成新版本")

    # 写入任务同样做语法解析
    try:
        store.create("写任务坏语法", "UPDATE fact_order SET amount = 1 WHERE (id = 1",
                     kind="write", dialect="sqlite")
        check(False, "写入任务坏语法应被拒")
    except TaskError as exc:
        check("SQL 语法错误" in str(exc), "写入任务坏语法被拒", str(exc))
    w_ok = store.create("写任务合法", "UPDATE fact_order SET amount = 1 WHERE id = 1",
                        kind="write", dialect="sqlite")
    check(w_ok.kind == "write" and w_ok.sql.startswith("UPDATE"),
          "写入任务合法语法通过")


# ===================================================================== C
def test_agent_tools_gate() -> None:
    section("C 智能体 task.create / task.update 同门（source_dialects 资源）")
    from nl2sql.agent.tool_tasks import TaskCreateTool, TaskUpdateTool
    from nl2sql.contracts.tool import Capability, ToolContext
    from nl2sql.tasks import TaskStore

    store = TaskStore(os.path.join(WORK, "tasks_c.db"), project_id="proj-c")

    def make_ctx(source_id: str, *, with_dialects: bool = True) -> ToolContext:
        ctx = ToolContext(
            capabilities=(
                Capability(name="task.read"), Capability(name="task.write"),
            ),
            session_id="s-c", source_id=source_id, now="2026-12-25",
            question="帮我建个任务",
        )
        ctx.provide("task_store", store)
        if with_dialects:
            ctx.provide("source_dialects", {
                "": "sqlite", "shop": "sqlite", "mysql_lab": "mysql",
            })
        return ctx

    create = TaskCreateTool(deps=None)
    update = TaskUpdateTool(deps=None)

    # mysql 会话：MySQL 写法通过
    r = create.run({"name": "AI mysql 任务", "sql": MYSQL_ONLY},
                   make_ctx("mysql_lab"))
    check(r.ok, "★ task.create 在 mysql 源接受 MySQL 写法", str(r.error))
    tid = str((r.data or {}).get("task_id") or "")

    # sqlite 会话：MySQL 写法被拒（方言来自会话绑定的源）
    r = create.run({"name": "AI sqlite 任务", "sql": MYSQL_ONLY},
                   make_ctx("shop"))
    check(not r.ok and "SQL 语法错误（sqlite）" in (r.error or ""),
          "★ task.create 在 sqlite 源拒绝 MySQL 写法", str(r.error))

    # FORM 拼写错：创建被拒，带行列
    r = create.run({"name": "AI 坏语法", "sql": BAD_FORM}, make_ctx("shop"))
    check(not r.ok and "SQL 语法错误（sqlite）" in (r.error or "")
          and "第 1 行" in (r.error or ""),
          "★ task.create 拒绝 FORM 拼写错（带行列）", str(r.error))

    # 没有 source_dialects 资源（旧装配 / 测试装配）→ 回退通用语法，仍能抓 FORM
    r = create.run({"name": "AI 无方言", "sql": BAD_FORM},
                   make_ctx("shop", with_dialects=False))
    check(not r.ok and "SQL 语法错误（generic）" in (r.error or ""),
          "缺少 source_dialects 资源时回退通用语法", str(r.error))

    # task.update：改坏 SQL 被拒且版本不变；改好 SQL 成功
    task = store.get(tid)
    r = update.run({"task_id": tid, "sql": BAD_FORM}, make_ctx("mysql_lab"))
    check(not r.ok and "SQL 语法错误（mysql）" in (r.error or ""),
          "★ task.update 改坏 SQL 被拒（按任务源方言）", str(r.error))
    check(store.get(tid).revision == task.revision,
          "被拒的 AI 更新不产生新版本")
    r = update.run({"task_id": tid, "sql": MYSQL_ONLY + " ORDER BY a"},
                   make_ctx("mysql_lab"))
    check(r.ok and store.get(tid).revision == task.revision + 1,
          "AI 合法更新生成新版本", str(r.error))


# ===================================================================== D
def test_runtime_gate() -> None:
    section("D 运行前语法闸（task_exec.run_sql_task）")
    from apps.web.backend.task_exec import (run_sql_task, task_source_dialect,
                                            task_sql_syntax_error)

    class FakeEngine:
        config = SimpleNamespace(
            resolve_source=lambda sid=None: SimpleNamespace(
                adapter="sqlite", source_id=sid or "shop"),
        )

        def __init__(self) -> None:
            self.called = 0

        def run_task_sql(self, sql, *, source_id="", question=""):
            self.called += 1
            return {"status": "ok", "rows": 1, "error": "", "elapsed_ms": 1}

    eng = FakeEngine()
    check(task_source_dialect(eng, "") == "sqlite", "按源解析方言")
    err = task_sql_syntax_error(eng, BAD_FORM, "")
    check(bool(err) and "SQL 语法错误（sqlite）" in (err or ""),
          "★ 运行前语法闸识别 FORM 拼写错", str(err))

    bad = run_sql_task(eng, BAD_FORM, source_id="")
    check(bad["status"] == "error" and bad["rows"] == 0
          and "SQL 语法错误（sqlite）" in bad["error"]
          and eng.called == 0,
          "★ 语法错误不进入适配器执行，直接作为步骤失败原因", str(bad))
    good = run_sql_task(eng, "SELECT 1 AS a", source_id="")
    check(good["status"] == "ok" and eng.called == 1, "合法 SQL 正常进入执行",
          str(good))

    # 拿不到配置/源时返回 None → 通用语法解析（不抛异常）
    class NoConfigEngine:
        pass
    check(task_source_dialect(NoConfigEngine(), "") is None,
          "无配置引擎 → 方言 None（不抛异常）")


# ===================================================================== E
def test_web_api() -> None:
    section("E Web API：创建/更新/回滚/运行/工作流步骤同门")
    from fastapi.testclient import TestClient
    from apps.web.backend.main import create_app

    app = create_app()
    with TestClient(app) as client:
        r = client.post("/api/projects", json={
            "name": "语法门验收", "description": "L1 语法解析", "semantic": "none"})
        assert r.status_code == 200, r.text
        pid = r.json()["id"]

        r = client.post(f"/api/projects/{pid}/sources", json={
            "source_id": "shop", "adapter": "sqlite", "label": "电商演示库",
            "path": GOLDEN})
        assert r.status_code == 200, r.text
        r = client.post(f"/api/projects/{pid}/sources", json={
            "source_id": "mysql_lab", "adapter": "mysql", "label": "MySQL 方言源",
            "host": "127.0.0.1", "port": 3306, "user": "demo",
            "password": "demo", "database": "demo_db", "read_only": True})
        check(r.status_code == 200, "挂载 MySQL 源（仅用于方言，不连库）", r.text[:200])

        # ---- 创建：默认 sqlite 源拒绝 FORM
        r = client.post(f"/api/projects/{pid}/tasks", json={
            "name": "坏语法", "sql": BAD_FORM, "folder": "ads"})
        check(r.status_code == 400 and "SQL 语法错误（sqlite）" in r.text
              and "第 1 行" in r.text,
              "★ API 创建坏语法 SQL → 400 + 方言 + 行列", r.text[:200])

        # ---- 创建：MySQL 写法在 sqlite 源被拒、在 mysql 源通过
        r = client.post(f"/api/projects/{pid}/tasks", json={
            "name": "MySQL 写法（sqlite 源）", "sql": MYSQL_ONLY, "folder": "ads"})
        check(r.status_code == 400 and "SQL 语法错误（sqlite）" in r.text,
              "★ 同一 SQL 挂 sqlite 源被拒", r.text[:200])
        r = client.post(f"/api/projects/{pid}/tasks", json={
            "name": "MySQL 写法（mysql 源）", "sql": MYSQL_ONLY,
            "source_id": "mysql_lab", "folder": "ads"})
        check(r.status_code == 200, "★ 同一 SQL 挂 mysql 源创建成功", r.text[:200])

        # ---- 创建合法 sqlite 任务 + 带占位符任务
        r = client.post(f"/api/projects/{pid}/tasks", json={
            "name": "合法查询", "source_id": "shop", "folder": "ads",
            "sql": "SELECT COUNT(*) AS n FROM fact_order"})
        assert r.status_code == 200, r.text
        tid = r.json()["task"]["task_id"]
        r = client.post(f"/api/projects/{pid}/tasks", json={
            "name": "按日参数", "source_id": "shop", "folder": "ads",
            "sql": "SELECT COUNT(*) AS n FROM fact_order "
                   "WHERE order_date = '${bizdate}' AND order_id = ${id}"})
        check(r.status_code == 200, "带占位符任务可保存", r.text[:200])

        # ---- 更新：改坏被拒，版本/正文不变
        r = client.put(f"/api/projects/{pid}/tasks/{tid}", json={
            "sql": BAD_FORM, "note": "故意改坏"})
        check(r.status_code == 400 and "SQL 语法错误（sqlite）" in r.text,
              "★ API 更新坏语法 → 400", r.text[:200])
        r = client.get(f"/api/projects/{pid}/tasks/{tid}")
        data = r.json()
        check(data["task"]["revision"] == 1
              and data["task"]["sql"] == "SELECT COUNT(*) AS n FROM fact_order",
              "非法更新不产生新版本、不改正文", str(data["task"])[:200])

        # ---- 更新：把任务改挂到 mysql 源（先切源 + MySQL 写法 一起成功）
        r = client.put(f"/api/projects/{pid}/tasks/{tid}", json={
            "source_id": "mysql_lab", "sql": MYSQL_ONLY, "note": "切到 mysql 源"})
        check(r.status_code == 200 and r.json()["revision"] == 2,
              "更新按「新源方言」校验：切 mysql 源 + MySQL 写法通过", r.text[:200])
        # 再改回 sqlite 源但保留 MySQL 写法 → 按新源(re)拒绝
        r = client.put(f"/api/projects/{pid}/tasks/{tid}", json={
            "source_id": "shop", "note": "切回 sqlite 源"})
        check(r.status_code == 400 and "SQL 语法错误（sqlite）" in r.text,
              "切回 sqlite 源时按新方言重新校验已有正文", r.text[:200])

        # ---- 运行时闸：库里已有坏 SQL（jdbc 方言放行绕过保存校验）→ 运行时 200 + error
        hub = app.state.project_hub
        engine = hub.entry(pid).engine
        store = engine.task_store
        legacy = store.create("旧坏 SQL 任务", "SELECT COUNT(*) AS n FROM t",
                              source_id="shop", folder="ads", dialect="sqlite")
        store.update(legacy.task_id, sql=BAD_FORM, dialect="jdbc")
        r = client.post(f"/api/projects/{pid}/tasks/{legacy.task_id}/run", json={})
        payload = r.json()
        check(r.status_code == 200 and payload.get("status") == "error"
              and "SQL 语法错误（sqlite）" in str(payload.get("message") or ""),
              "★ 旧坏 SQL 运行被语法闸拦下（不连库，返回原因）",
              str({k: payload.get(k) for k in ("status", "message")})[:300])

        # ---- 工作流步骤：引用坏 SQL 任务 → 该步失败，错误带语法原因，后续步骤跳过

        def mk(name: str, sql: str, kind: str = "sql") -> str:
            rr = client.post(f"/api/projects/{pid}/tasks", json={
                "name": name, "sql": sql, "kind": kind, "source_id": "shop",
                "folder": "ads"})
            assert rr.status_code == 200, rr.text
            return rr.json()["task"]["task_id"]

        step_good = mk("步骤-正常", "SELECT COUNT(*) AS n FROM fact_order")
        wf_body = json.dumps({"steps": [
            {"key": "s1", "task_id": legacy.task_id, "depends_on": []},
            {"key": "s2", "task_id": step_good, "depends_on": ["s1"]},
        ]})
        wf_id = mk("语法闸工作流", wf_body, kind="workflow")
        r = client.post(f"/api/projects/{pid}/tasks/{wf_id}/workflow/run", json={})
        check(r.status_code == 200, "触发工作流", r.text[:200])
        run_id = (r.json().get("run") or {}).get("run_id", "")
        run: dict = {}
        deadline = time.time() + 15
        while time.time() < deadline:
            rr = client.get(f"/api/projects/{pid}/tasks/{wf_id}/runs/{run_id}")
            run = rr.json().get("run") or {}
            if run.get("status") != "running":
                break
            time.sleep(0.15)
        steps = run.get("steps") or []
        s1 = next((s for s in steps if s.get("step_key") == "s1"), {})
        s2 = next((s for s in steps if s.get("step_key") == "s2"), {})
        check(run.get("status") == "failed"
              and "SQL 语法错误（sqlite）" in str(s1.get("error") or ""),
              "★ 工作流坏 SQL 步骤失败且原因是语法错误",
              str({"run": run.get("status"), "s1": s1.get("error"),
                   "keys": [s.get("step_key") for s in steps]})[:300])
        check(s2.get("status") == "skipped",
              "后续步骤因前序失败被跳过", str(s2)[:200])


def main() -> int:
    test_l1_unit()
    test_store_gate()
    test_agent_tools_gate()
    test_runtime_gate()
    test_web_api()
    print("\n" + "=" * 68)
    if FAIL:
        print(f"FAILED ({len(FAIL)}): {FAIL}")
        return 1
    print("SQL 语法校验（L1）验收全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
