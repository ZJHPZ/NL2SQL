"""同步二期 / 参数替换 / 补数 —— 真实 MySQL 端到端验收。

和 SQLite 版（test_sync_p2.py / test_params_backfill.py）的区别：
源表与目标表都在**真实 MySQL**（InnoDB）里，走 pymysql 适配器与 Web API，
不是 SQLite 文件；用于验证 MySQL 方言下的映射/过滤/脏数据/增量/参数/补数。

跑法（需要本机 MySQL 账号；脚本会建/删自己的实验库与表）::

    $env:NL2SQL_TEST_MYSQL_USER="root"
    $env:NL2SQL_TEST_MYSQL_PASSWORD="..."
    python tests/test_p2_mysql.py

可选：
  NL2SQL_TEST_MYSQL_HOST（默认 127.0.0.1）
  NL2SQL_TEST_MYSQL_PORT（默认 3306）
  NL2SQL_TEST_MYSQL_SRC_DB（默认 nl2sql_p2_src）
  NL2SQL_TEST_MYSQL_DST_DB（默认 nl2sql_p2_dst）

缺少账号环境变量时直接 SKIP（不算失败）；密码只从环境读，不写进仓库。
**不要把实验库指向业务库**：脚本会 DROP 自己的实验表。
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
os.chdir(ROOT)

MYSQL_HOST = os.environ.get("NL2SQL_TEST_MYSQL_HOST", "127.0.0.1")
MYSQL_PORT = int(os.environ.get("NL2SQL_TEST_MYSQL_PORT", "3306"))
MYSQL_USER = os.environ.get("NL2SQL_TEST_MYSQL_USER", "")
MYSQL_PASSWORD = os.environ.get("NL2SQL_TEST_MYSQL_PASSWORD", "")
SRC_DB = os.environ.get("NL2SQL_TEST_MYSQL_SRC_DB", "nl2sql_p2_src")
DST_DB = os.environ.get("NL2SQL_TEST_MYSQL_DST_DB", "nl2sql_p2_dst")
SYSTEM_DBS = {"mysql", "information_schema", "performance_schema", "sys"}

ENABLED = bool(MYSQL_USER and MYSQL_PASSWORD)
for _name in (SRC_DB, DST_DB):
    if ENABLED and _name.strip().lower() in SYSTEM_DBS:
        print(f"REFUSE: 不能把系统库 {_name} 当作实验库")
        raise SystemExit(2)

BASE = os.environ.get("NL2SQL_TEST_TMP") or os.path.join(
    ROOT, "data", "_test_p2_mysql")
WORK = os.path.join(BASE, "run")
shutil.rmtree(WORK, ignore_errors=True)
os.makedirs(WORK, exist_ok=True)

os.environ["NL2SQL_DB"] = os.path.join(ROOT, "golden_set", "ecommerce.db")
os.environ["NL2SQL_STATE_DIR"] = os.path.join(WORK, "state")
os.environ["NL2SQL_PROJECTS_DIR"] = os.path.join(WORK, "projects")
os.environ["NL2SQL_CONFIG"] = os.path.join(WORK, "config", "nl2sql.toml")
os.environ["NL2SQL_SKILLS"] = ""
os.environ.pop("NL2SQL_LLM_API_KEY", None)
os.environ.pop("NL2SQL_PLUGINS", None)
os.environ.pop("NL2SQL_TASKS_ENABLED", None)

FAIL: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    if cond:
        print(f"  PASS {name}")
    else:
        print(f"  FAIL {name}" + (f"  ← {detail}" if detail else ""))
        FAIL.append(name)


def section(title: str) -> None:
    print(f"\n[{title}]")


# ---------------------------------------------------------------- MySQL 辅助
def mysql_connect(database: str | None = None, *, autocommit: bool = True):
    import pymysql

    kwargs: dict = dict(
        host=MYSQL_HOST, port=MYSQL_PORT, user=MYSQL_USER,
        password=MYSQL_PASSWORD, charset="utf8mb4", autocommit=autocommit,
        connect_timeout=5.0,
    )
    if database:
        kwargs["database"] = database
    return pymysql.connect(**kwargs)


def ensure_databases() -> None:
    conn = mysql_connect()
    try:
        with conn.cursor() as cur:
            for name in (SRC_DB, DST_DB):
                cur.execute(
                    f"CREATE DATABASE IF NOT EXISTS `{name}` "
                    "DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci")
    finally:
        conn.close()


def src_exec(sql: str, params: tuple = ()) -> None:
    conn = mysql_connect(SRC_DB)
    try:
        with conn.cursor() as cur:
            cur.execute(sql, params)
    finally:
        conn.close()


def dst_query(sql: str, params: tuple = ()) -> list[dict]:
    conn = mysql_connect(DST_DB)
    try:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            cols = [item[0] for item in cur.description or []]
            return [dict(zip(cols, row)) for row in cur.fetchall()]
    finally:
        conn.close()


def dst_columns(table: str) -> list[str]:
    rows = dst_query(
        "SELECT COLUMN_NAME FROM information_schema.COLUMNS "
        "WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s ORDER BY ORDINAL_POSITION",
        (DST_DB, table))
    return [str(r["COLUMN_NAME"]) for r in rows]


def dst_rows(table: str) -> list[dict]:
    try:
        return dst_query(f"SELECT * FROM `{table}`")
    except Exception:  # noqa: BLE001 - 表还没建
        return []


def make_dbs() -> None:
    ensure_databases()
    conn = mysql_connect(SRC_DB)
    try:
        with conn.cursor() as cur:
            cur.execute("DROP TABLE IF EXISTS p2_order")
            cur.execute("DROP TABLE IF EXISTS p2_dirty")
            cur.execute("DROP TABLE IF EXISTS p2_dirty2")
            cur.execute(
                "CREATE TABLE p2_order ("
                " id INT PRIMARY KEY,"
                " order_id VARCHAR(32) NOT NULL,"
                " order_date DATE NOT NULL,"
                " status VARCHAR(16) NOT NULL,"
                " amount DECIMAL(10,2) NOT NULL"
                ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4")
            cur.execute(
                "INSERT INTO p2_order"
                " (id, order_id, order_date, status, amount) VALUES"
                " (1,'A001','2024-06-01','paid',100.00),"
                " (2,'A002','2024-06-02','paid',200.00),"
                " (3,'A003','2024-06-02','cancelled',50.00),"
                " (4,'A004','2024-06-03','paid',300.00),"
                " (5,'A005','2024-06-03','paid',400.00)")
            cur.execute(
                "CREATE TABLE p2_dirty ("
                " id INT PRIMARY KEY, order_id VARCHAR(32),"
                " note VARCHAR(64)) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4")
            cur.execute(
                "INSERT INTO p2_dirty (id, order_id, note) VALUES"
                " (1,'B001','ok'),(2,'B002',NULL),(3,'B003','ok')")
            cur.execute(
                "CREATE TABLE p2_dirty2 ("
                " id INT PRIMARY KEY, order_id VARCHAR(32),"
                " note VARCHAR(64)) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4")
            cur.execute(
                "INSERT INTO p2_dirty2 (id, order_id, note) VALUES"
                " (1,'C001','ok'),(2,'C002',NULL),(3,'C003',NULL)")
    finally:
        conn.close()

    dst = mysql_connect(DST_DB)
    try:
        with dst.cursor() as cur:
            for table in ("p2_order_clean", "p2_order_inc",
                          "p2_dirty_clean", "p2_dirty_clean2"):
                cur.execute(f"DROP TABLE IF EXISTS `{table}`")
            # 预置带 NOT NULL 约束的目标表：制造“单行写入失败”
            for table in ("p2_dirty_clean", "p2_dirty_clean2"):
                cur.execute(
                    f"CREATE TABLE `{table}` ("
                    " id INT PRIMARY KEY,"
                    " order_id VARCHAR(32) NOT NULL,"
                    " note VARCHAR(64) NOT NULL"
                    ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4")
    finally:
        dst.close()


# ---------------------------------------------------------------- API 辅助
from fastapi.testclient import TestClient  # noqa: E402

from apps.web.backend.main import create_app  # noqa: E402


def _wait_run(client: TestClient, pid: str, task_id: str, run_id: str,
              *, timeout_s: float = 30.0) -> dict:
    deadline = time.time() + timeout_s
    last: dict = {}
    while time.time() < deadline:
        r = client.get(f"/api/projects/{pid}/tasks/{task_id}/runs/{run_id}")
        assert r.status_code == 200, r.text
        last = r.json()["run"]
        if last.get("status") != "running":
            return last
        time.sleep(0.1)
    return last


def _create_task(client: TestClient, pid: str, name: str, sql: str,
                 kind: str = "sql", source_id: str | None = None) -> str:
    payload: dict = {"name": name, "sql": sql, "kind": kind, "folder": "ods"}
    if source_id:
        payload["source_id"] = source_id
    r = client.post(f"/api/projects/{pid}/tasks", json=payload)
    assert r.status_code == 200, r.text
    return r.json()["task"]["task_id"]


def _update_sync(client: TestClient, pid: str, tid: str, config: dict) -> None:
    r = client.put(f"/api/projects/{pid}/tasks/{tid}", json={
        "sql": json.dumps(config, ensure_ascii=False), "note": "MySQL 二期验收"})
    assert r.status_code == 200, r.text


def _preview(client: TestClient, pid: str, tid: str,
             body: dict | None = None) -> dict:
    r = client.post(f"/api/projects/{pid}/tasks/{tid}/sync/preview",
                    json=body if body is not None else None)
    assert r.status_code == 200, r.text
    return r.json()


def _commit(client: TestClient, pid: str, tid: str, preview_id: str,
            body: dict | None = None) -> dict:
    payload = {"preview_id": preview_id, "confirm": True}
    if body:
        payload.update(body)
    r = client.post(f"/api/projects/{pid}/tasks/{tid}/sync/commit", json=payload)
    assert r.status_code == 200, r.text
    return r.json()


def _setup(client: TestClient) -> tuple[str, str]:
    r = client.post("/api/projects", json={
        "name": "MySQL 二期验收", "semantic": "none"})
    assert r.status_code == 200, r.text
    pid = r.json()["id"]
    for source_id, db, ro, label in (
        ("src", SRC_DB, True, "MySQL 实验源库"),
        ("dst", DST_DB, False, "MySQL 实验目标库"),
    ):
        r = client.post(f"/api/projects/{pid}/sources", json={
            "source_id": source_id, "adapter": "mysql", "label": label,
            "host": MYSQL_HOST, "port": MYSQL_PORT, "user": MYSQL_USER,
            "database": db, "password": MYSQL_PASSWORD, "read_only": ro})
        assert r.status_code == 200, r.text
    r = client.put(f"/api/projects/{pid}", json={"data_write": {
        "enabled": True, "source_id": "dst", "max_affected": 50}})
    assert r.status_code == 200, r.text
    r = client.post(f"/api/projects/{pid}/tasks", json={
        "name": "同步任务", "sql": "{}", "kind": "sync", "folder": "ods"})
    assert r.status_code == 200, r.text
    return pid, r.json()["task"]["task_id"]


def main() -> int:
    if not ENABLED:
        print("SKIP: 未设置 NL2SQL_TEST_MYSQL_USER / NL2SQL_TEST_MYSQL_PASSWORD")
        return 0
    print(f"MySQL: {MYSQL_USER}@{MYSQL_HOST}:{MYSQL_PORT} "
          f"src={SRC_DB} dst={DST_DB}")
    make_dbs()
    with TestClient(create_app()) as client:
        pid, tid = _setup(client)

        # ============================================ A MySQL 映射/过滤/参数
        section("A MySQL 同步：字段映射 + 常量列 + 过滤 + ${bizdate} 参数")
        cfg = {
            "source_id": "src", "table": "p2_order",
            "target_table": "p2_order_clean", "mode": "full",
            "columns": [
                "order_id",
                {"source": "order_date", "target": "dt"},
                {"source": "amount", "target": "amount"},
                {"const": "accept-mysql", "target": "src_tag"},
            ],
            "filters": [
                {"column": "status", "op": "eq", "value": "paid"},
                {"column": "order_date", "op": "gte", "value": "${bizdate}"},
            ],
            "dirty_limit": 0,
        }
        _update_sync(client, pid, tid, cfg)
        pv = _preview(client, pid, tid, {"bizdate": "2024-06-02"})
        check("预演通过（MySQL 源 → MySQL 目标）",
              pv.get("status") == "preview" and pv.get("rows") == 3,
              str(pv)[:300])
        check("读取行数 / 脏数据上限 / 耗时",
              pv.get("read_rows") == 3 and pv.get("dirty_limit") == 0
              and isinstance(pv.get("elapsed_ms"), int), str(pv)[:300])
        mapping = pv.get("mapping") or []
        check("映射包含改名与常量列",
              [(m.get("target"), m.get("source") or m.get("const"))
               for m in mapping] == [
                  ("order_id", "order_id"), ("dt", "order_date"),
                  ("amount", "amount"), ("src_tag", "accept-mysql")],
              str(mapping))
        sample = pv.get("sample") or []
        check("样本按过滤条件只含 paid 且 dt>=2024-06-02（A002/A004/A005）",
              sorted(str(row.get("order_id")) for row in sample)
              == ["A002", "A004", "A005"], str(sample))
        check("样本列是目标列名（dt / src_tag）",
              sample and "dt" in sample[0] and sample[0].get("src_tag") == "accept-mysql",
              str(sample[:1]))
        done = _commit(client, pid, tid, pv["preview_id"],
                       {"bizdate": "2024-06-02"})
        check("提交成功：写入 3 行、无脏数据、自动建表",
              done.get("status") == "committed" and done.get("rows") == 3
              and done.get("read_rows") == 3 and done.get("dirty_rows") == 0
              and done.get("created_table") is True,
              str(done)[:300])
        cols = dst_columns("p2_order_clean")
        check("目标表结构 = 映射后的目标列",
              cols == ["order_id", "dt", "amount", "src_tag"], str(cols))
        rows = dst_rows("p2_order_clean")
        by_id = {str(r["order_id"]): r for r in rows}
        check("目标库落库值正确（含常量列）",
              len(rows) == 3 and str(by_id.get("A002", {}).get("dt")) == "2024-06-02"
              and str(by_id.get("A002", {}).get("src_tag")) == "accept-mysql"
              and float(by_id.get("A004", {}).get("amount") or 0) == 300.0
              and float(by_id.get("A005", {}).get("amount") or 0) == 400.0,
              str(rows))
        r = client.get(f"/api/projects/{pid}/tasks/{tid}/sync/info")
        events = r.json().get("events") or []
        latest = events[0] if events else {}
        check("审计记录 committed + 读取/脏数据/耗时指标",
              latest.get("status") == "committed"
              and latest.get("read_rows") == 3
              and latest.get("dirty_rows") == 0
              and isinstance(latest.get("elapsed_ms"), int),
              str(latest)[:300])

        # ============================================ B MySQL 脏数据容错
        section("B MySQL 同步：脏数据容错 / 严格失败 / 超限回滚")
        dirty_cfg = {
            "source_id": "src", "table": "p2_dirty",
            "target_table": "p2_dirty_clean", "mode": "full",
            "columns": ["id", "order_id", "note"], "dirty_limit": 1,
        }
        _update_sync(client, pid, tid, dirty_cfg)
        pv = _preview(client, pid, tid)
        check("脏数据任务预演读取 3 行", pv.get("status") == "preview"
              and pv.get("rows") == 3, str(pv)[:240])
        done = _commit(client, pid, tid, pv["preview_id"])
        check("dirty_limit=1：写入 2 行、跳过脏数据 1 行",
              done.get("status") == "committed" and done.get("rows") == 2
              and done.get("read_rows") == 3 and done.get("dirty_rows") == 1
              and len(done.get("dirty") or []) == 1, str(done)[:300])
        dirty_item = (done.get("dirty") or [{}])[0]
        check("脏数据带行数据与 MySQL 错误原因",
              str((dirty_item.get("row") or {}).get("order_id")) == "B002"
              and bool(dirty_item.get("error")), str(dirty_item))
        rows = dst_rows("p2_dirty_clean")
        check("目标表只有 2 行（B002 被跳过）",
              len(rows) == 2
              and sorted(str(r["order_id"]) for r in rows) == ["B001", "B003"],
              str(rows))
        r = client.get(f"/api/projects/{pid}/tasks/{tid}/sync/info")
        dirty_list = r.json().get("dirty") or []
        check("sync/info 可查脏数据记录（含行 JSON）",
              len(dirty_list) == 1
              and "B002" in str(dirty_list[0].get("row_json") or "")
              and bool(dirty_list[0].get("error")), str(dirty_list)[:300])

        # 严格模式：dirty_limit=0 → 整体失败回滚，目标表保持 2 行
        dirty_cfg["dirty_limit"] = 0
        _update_sync(client, pid, tid, dirty_cfg)
        pv = _preview(client, pid, tid)
        done = _commit(client, pid, tid, pv["preview_id"])
        check("dirty_limit=0 严格模式 → failed（规则 mysql_error）",
              done.get("status") == "failed"
              and done.get("rule") == "mysql_error", str(done)[:300])
        rows = dst_rows("p2_dirty_clean")
        check("严格失败整体回滚（目标仍为上次的 2 行）",
              len(rows) == 2, str(len(rows)))

        # 超限回滚：2 行脏数据 > dirty_limit=1
        over_cfg = {
            "source_id": "src", "table": "p2_dirty2",
            "target_table": "p2_dirty_clean2", "mode": "full",
            "columns": ["id", "order_id", "note"], "dirty_limit": 1,
        }
        _update_sync(client, pid, tid, over_cfg)
        pv = _preview(client, pid, tid)
        done = _commit(client, pid, tid, pv["preview_id"])
        check("脏数据 2 行超过上限 1 → dirty_limit_exceeded 回滚",
              done.get("status") == "failed"
              and done.get("rule") == "dirty_limit_exceeded",
              str(done)[:300])
        check("超限回滚后目标表 0 行",
              len(dst_rows("p2_dirty_clean2")) == 0,
              str(dst_rows("p2_dirty_clean2")))

        # ============================================ C MySQL 增量 + 映射
        section("C MySQL 增量同步：映射不含水位列，水位仍推进")
        inc_cfg = {
            "source_id": "src", "table": "p2_order",
            "target_table": "p2_order_inc", "mode": "incremental",
            "watermark": "id",
            "columns": ["order_id", {"source": "amount", "target": "amount"}],
            "dirty_limit": 0,
        }
        _update_sync(client, pid, tid, inc_cfg)
        pv = _preview(client, pid, tid)
        check("首跑增量：5 行，水位 空→5",
              pv.get("status") == "preview" and pv.get("rows") == 5
              and pv.get("watermark_before") == ""
              and pv.get("watermark_after") == "5", str(pv)[:300])
        check("映射不含水位列 id", [m.get("target") for m in pv.get("mapping") or []]
              == ["order_id", "amount"], str(pv.get("mapping")))
        done = _commit(client, pid, tid, pv["preview_id"])
        check("首跑提交 5 行、水位 5",
              done.get("status") == "committed" and done.get("rows") == 5
              and done.get("watermark_after") == "5"
              and done.get("target_rows") == 5, str(done)[:300])
        src_exec(
            "INSERT INTO p2_order (id, order_id, order_date, status, amount)"
            " VALUES (6,'A006','2024-06-04','paid',500.00)")
        pv = _preview(client, pid, tid)
        check("源表新增 1 行：水位 5→6",
              pv.get("status") == "preview" and pv.get("rows") == 1
              and pv.get("watermark_before") == "5"
              and pv.get("watermark_after") == "6", str(pv)[:300])
        done = _commit(client, pid, tid, pv["preview_id"])
        check("增量提交 1 行、目标累计 6 行",
              done.get("status") == "committed" and done.get("rows") == 1
              and done.get("target_rows") == 6, str(done)[:300])
        pv = _preview(client, pid, tid)
        check("无新行时预演 0 行且水位保持 6",
              pv.get("status") == "preview" and pv.get("rows") == 0
              and pv.get("watermark_after") == "6", str(pv)[:300])
        r = client.get(f"/api/projects/{pid}/tasks/{tid}/sync/info")
        state = r.json().get("state") or {}
        check("同步状态水位推进到 6（rows=最近一次提交 1 行）",
              str(state.get("watermark")) == "6"
              and int(state.get("rows") or 0) == 1,
              str(state))

        # ============================================ D MySQL SQL 任务参数
        section("D MySQL 源：SQL 任务参数替换")
        t_daily = _create_task(
            client, pid, "按日已支付统计",
            "SELECT '${bizdate}' AS d, COUNT(*) AS order_cnt,"
            " ROUND(SUM(amount), 2) AS total_amount"
            " FROM p2_order WHERE status = 'paid'"
            " AND order_date = '${bizdate}'",
            source_id="src")
        r = client.post(f"/api/projects/{pid}/tasks/{t_daily}/run",
                        json={"bizdate": "2024-06-02"})
        body = r.json()
        rows = ((body.get("result") or {}).get("rows") or [])
        check("bizdate=2024-06-02 → 1 单 200 元（MySQL 实时查询）",
              r.status_code == 200 and body.get("status") == "ok"
              and rows and str(rows[0][0]) == "2024-06-02"
              and int(rows[0][1]) == 1 and float(rows[0][2]) == 200.0,
              str(rows))
        check("返回 SQL 已替换占位符",
              "'2024-06-02'" in str(body.get("sql") or ""),
              str(body.get("sql")))

        t_status = _create_task(
            client, pid, "按状态计数",
            "SELECT COUNT(*) AS n FROM p2_order WHERE status = '${status}'",
            source_id="src")
        r = client.post(f"/api/projects/{pid}/tasks/{t_status}/run",
                        json={"params": {"status": "cancelled"}})
        rows = ((r.json().get("result") or {}).get("rows") or [])
        check("自定义参数 status=cancelled → 1",
              rows == [[1]], str(rows))

        t_bad = _create_task(
            client, pid, "未知参数",
            "SELECT * FROM p2_order WHERE order_date = '${nope}'",
            source_id="src")
        r = client.post(f"/api/projects/{pid}/tasks/{t_bad}/run", json={})
        body = r.json()
        check("未知占位符 → TASK_PARAM_ERROR",
              body.get("status") == "error"
              and body.get("error_code") == "TASK_PARAM_ERROR",
              str(body)[:240])
        r = client.post(f"/api/projects/{pid}/tasks/{t_status}/run", json={
            "params": {"status": "paid'; DROP TABLE p2_order; --"}})
        body = r.json()
        check("参数值注入被拒（TASK_PARAM_ERROR）",
              body.get("status") == "error"
              and body.get("error_code") == "TASK_PARAM_ERROR",
              str(body)[:240])
        check("源表未被破坏（仍 6 行）",
              int(src_query_count()) == 6, str(src_query_count()))

        # ============================================ E MySQL 工作流参数
        section("E MySQL 源：工作流参数 + 补数")
        t_step2 = _create_task(
            client, pid, "当日实收",
            "SELECT '${bizdate}' AS d, ROUND(SUM(amount), 2) AS net"
            " FROM p2_order WHERE status = 'paid'"
            " AND order_date = '${bizdate}'",
            source_id="src")
        wf_sql = json.dumps({"steps": [
            {"key": "s1", "task_id": t_daily, "depends_on": []},
            {"key": "s2", "task_id": t_step2, "depends_on": ["s1"]},
        ]}, ensure_ascii=False)
        t_wf = _create_task(client, pid, "日结工作流", wf_sql,
                            kind="workflow")
        r = client.post(
            f"/api/projects/{pid}/tasks/{t_wf}/workflow/run",
            json={"bizdate": "2024-06-03"})
        assert r.status_code == 200, r.text
        run = _wait_run(client, pid, t_wf, r.json()["run"]["run_id"])
        steps = run.get("steps") or []
        check("工作流带参数运行成功（两步各 1 行）",
              run.get("status") == "success" and len(steps) == 2
              and all(s.get("rows") == 1 for s in steps), str(run)[:300])
        check("实例留痕 params.bizdate",
              (run.get("params") or {}).get("bizdate") == "2024-06-03",
              str(run.get("params")))

        # ============================================ F 补数（MySQL）
        section("F MySQL 源：SQL 任务补数 + 工作流补数")
        r = client.post(f"/api/projects/{pid}/tasks/{t_daily}/backfill",
                        json={"start_date": "2024-06-01",
                              "end_date": "2024-06-03"})
        bf = r.json().get("backfill") or {}
        items = bf.get("items") or []
        check("SQL 补数 3 天全部成功（每日 1 行结果）",
              r.status_code == 200 and bf.get("status") == "success"
              and bf.get("total") == 3 and bf.get("succeeded") == 3
              and [i.get("rows") for i in items] == [1, 1, 1],
              str(bf)[:300])
        check("补数明细含逐日 bizdate 与耗时",
              [i.get("bizdate") for i in items]
              == ["2024-06-01", "2024-06-02", "2024-06-03"]
              and all(int(i.get("elapsed_ms") or 0) >= 0 for i in items),
              str(items)[:300])

        r = client.post(f"/api/projects/{pid}/tasks/{t_wf}/backfill",
                        json={"start_date": "2024-06-01",
                              "end_date": "2024-06-03"})
        bf = r.json().get("backfill") or {}
        items = bf.get("items") or []
        check("工作流补数 3 天成功，每天一个实例",
              r.status_code == 200 and bf.get("status") == "success"
              and bf.get("succeeded") == 3
              and all(str(i.get("run_id") or "").startswith("wf-")
                      for i in items), str(bf)[:300])
        check("工作流补数每日行数 = 2（两步各 1 行）",
              [i.get("rows") for i in items] == [2, 2, 2],
              str([(i.get("bizdate"), i.get("rows")) for i in items]))
        r = client.get(f"/api/projects/{pid}/tasks/{t_wf}/runs?limit=20")
        runs = r.json().get("runs") or []
        bf_runs = [x for x in runs if x.get("trigger") == "backfill"]
        check("运行实例列表含 3 条 trigger=backfill",
              len(bf_runs) == 3, str([x.get("trigger") for x in runs]))
        r = client.get(f"/api/projects/{pid}/tasks/{t_wf}/backfills")
        history = r.json().get("backfills") or []
        check("补数历史可查（含逐日明细）",
              len(history) == 1
              and len(history[0].get("items") or []) == 3,
              str(history)[:240])

        # 清理实验表（库保留，方便复跑）
        for table in ("p2_order_clean", "p2_order_inc",
                      "p2_dirty_clean", "p2_dirty_clean2"):
            try:
                dst_query(f"DROP TABLE IF EXISTS `{table}`")
            except Exception:  # noqa: BLE001
                pass
        for table in ("p2_order", "p2_dirty", "p2_dirty2"):
            try:
                src_exec(f"DROP TABLE IF EXISTS `{table}`")
            except Exception:  # noqa: BLE001
                pass

    print()
    if FAIL:
        print(f"FAILED: {len(FAIL)} 项 → {FAIL}")
        return 1
    print("ALL PASS（真实 MySQL 端到端）")
    return 0


def src_query_count() -> int:
    conn = mysql_connect(SRC_DB)
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM p2_order")
            return int(cur.fetchone()[0])
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
