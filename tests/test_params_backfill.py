"""任务参数替换 + 补数验收（Taier 启发）。

覆盖：
  A 参数渲染单元：内置日期变量 / 自定义参数 / 未知占位符 / 非法参数值
  B SQL 任务运行参数：${bizdate}、自定义参数、参数错误与注入防护
  C 工作流参数：步骤 SQL 渲染、run.params 留痕、参数错误让步骤失败
  D 补数：SQL 任务按日期区间逐日执行、区间校验、部分失败、非 SQL/工作流拒绝
  E 补数：工作流按日期区间创建多个实例并记录 run_id
  F 补数历史查询

跑法：python tests/test_params_backfill.py
"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
os.chdir(ROOT)

BASE = os.environ.get("NL2SQL_TEST_TMP") or os.path.join(
    ROOT, "data", "_test_params_backfill")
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

from fastapi.testclient import TestClient  # noqa: E402

from apps.web.backend.main import create_app  # noqa: E402
from nl2sql.errors import TaskError  # noqa: E402
from nl2sql.params import builtin_params, render_params  # noqa: E402

PROBE_DB = os.path.join(WORK, "probe.db")
FAIL: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    if cond:
        print(f"  PASS {name}")
    else:
        print(f"  FAIL {name}" + (f"  ← {detail}" if detail else ""))
        FAIL.append(name)


def section(title: str) -> None:
    print(f"\n[{title}]")


def _make_db() -> None:
    conn = sqlite3.connect(PROBE_DB)
    conn.executescript(
        """
        CREATE TABLE probe_day (dt TEXT NOT NULL, amount REAL NOT NULL);
        INSERT INTO probe_day (dt, amount) VALUES
            ('2024-06-01', 10.0),
            ('2024-06-02', 20.0),
            ('2024-06-02', 30.0),
            ('2024-06-03', 40.0);
        """
    )
    conn.commit()
    conn.close()


def _db_count() -> int:
    conn = sqlite3.connect(PROBE_DB)
    try:
        return int(conn.execute("SELECT COUNT(*) FROM probe_day").fetchone()[0])
    finally:
        conn.close()


def _wait_run(client: TestClient, pid: str, task_id: str, run_id: str,
              *, timeout_s: float = 20.0) -> dict:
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
                 kind: str = "sql") -> str:
    r = client.post(f"/api/projects/{pid}/tasks", json={
        "name": name, "sql": sql, "kind": kind, "folder": "ods"})
    assert r.status_code == 200, r.text
    return r.json()["task"]["task_id"]


def main() -> int:
    # ======================================================== A 参数单元
    section("A 参数渲染单元")
    b = builtin_params("2024-06-02")
    check("内置日期变量齐全",
          b["bizdate"] == "2024-06-02" and b["yyyyMMdd"] == "20240602"
          and b["yyyyMM"] == "202406" and b["yyyy"] == "2024"
          and b["MM"] == "06" and b["dd"] == "02", str(b))
    check("无占位符原样返回", render_params("SELECT 1", None) == "SELECT 1")
    out = render_params(
        "WHERE dt='${bizdate}' AND n='${name}' AND m='${yyyyMM}'",
        {"name": "v1", "bizdate": "2024-01-01"}, bizdate="2024-06-02")
    check("自定义参数 + 内置参数（显式 bizdate 优先）",
          out == "WHERE dt='2024-06-02' AND n='v1' AND m='202406'", out)
    try:
        render_params("SELECT '${nope}'", {})
        check("未知占位符报错", False, "没有抛 TaskError")
    except TaskError as exc:
        check("未知占位符报错", "未知参数" in str(exc), str(exc))
    try:
        render_params("SELECT '${x}'", {"x": "a'; DROP TABLE t; --"})
        check("参数值含注入字符报错", False, "没有抛 TaskError")
    except TaskError as exc:
        check("参数值含注入字符报错", "不允许的字符" in str(exc), str(exc))

    _make_db()
    app = create_app()
    with TestClient(app) as client:
        r = client.post("/api/projects", json={"name": "参数补数验收",
                                               "semantic": "none"})
        assert r.status_code == 200, r.text
        pid = r.json()["id"]
        r = client.post(f"/api/projects/{pid}/sources", json={
            "source_id": "pdb", "adapter": "sqlite", "label": "pdb",
            "path": PROBE_DB})
        assert r.status_code == 200, r.text

        # ==================================================== B SQL 任务参数
        section("B SQL 任务运行参数")
        t_day = _create_task(
            client, pid, "按日明细",
            "SELECT dt, amount FROM probe_day WHERE dt = '${bizdate}' "
            "ORDER BY amount")
        r = client.post(f"/api/projects/{pid}/tasks/{t_day}/run",
                        json={"bizdate": "2024-06-02"})
        body = r.json()
        rows = ((body.get("result") or {}).get("rows") or [])
        check("bizdate=2024-06-02 返回当日 2 行",
              r.status_code == 200 and body.get("status") == "ok"
              and rows == [["2024-06-02", 20.0], ["2024-06-02", 30.0]],
              str(rows))
        check("返回的 SQL 是替换后的文本",
              "'2024-06-02'" in str(body.get("sql") or ""),
              str(body.get("sql")))

        r = client.post(f"/api/projects/{pid}/tasks/{t_day}/run", json={})
        body = r.json()
        check("不传 bizdate（今天）→ 0 行且不报错",
              body.get("status") in ("ok", "empty")
              and ((body.get("result") or {}).get("rows") or []) == [],
              str(body)[:200])

        t_range = _create_task(
            client, pid, "区间计数",
            "SELECT COUNT(*) AS n FROM probe_day "
            "WHERE dt >= '${start}' AND dt <= '${bizdate}'")
        r = client.post(f"/api/projects/{pid}/tasks/{t_range}/run", json={
            "bizdate": "2024-06-02", "params": {"start": "2024-06-01"}})
        rows = ((r.json().get("result") or {}).get("rows") or [])
        check("自定义参数 start + bizdate → 计数 3",
              rows == [[3]], str(rows))

        t_bad = _create_task(
            client, pid, "未知参数",
            "SELECT * FROM probe_day WHERE dt = '${nope}'")
        r = client.post(f"/api/projects/{pid}/tasks/{t_bad}/run", json={})
        body = r.json()
        check("未知占位符 → TASK_PARAM_ERROR",
              body.get("status") == "error"
              and body.get("error_code") == "TASK_PARAM_ERROR"
              and "未知参数" in str(body.get("message") or ""),
              str(body)[:240])

        r = client.post(f"/api/projects/{pid}/tasks/{t_range}/run", json={
            "bizdate": "2024-06-02",
            "params": {"start": "2024-06-01'; DROP TABLE probe_day; --"}})
        body = r.json()
        check("参数值注入被拒（TASK_PARAM_ERROR）",
              body.get("status") == "error"
              and body.get("error_code") == "TASK_PARAM_ERROR",
              str(body)[:240])
        check("表未被破坏（仍 4 行）", _db_count() == 4, str(_db_count()))

        # ==================================================== C 工作流参数
        section("C 工作流参数")
        wf_sql = json.dumps({"steps": [
            {"key": "s1", "task_id": t_day},
            {"key": "s2", "task_id": t_range, "depends_on": ["s1"]},
        ]}, ensure_ascii=False)
        t_wf = _create_task(client, pid, "每日参数工作流", wf_sql,
                            kind="workflow")
        r = client.post(
            f"/api/projects/{pid}/tasks/{t_wf}/workflow/run",
            json={"bizdate": "2024-06-02", "params": {"start": "2024-06-01"}})
        assert r.status_code == 200, r.text
        run_id = r.json()["run"]["run_id"]
        run = _wait_run(client, pid, t_wf, run_id)
        check("工作流带参数运行成功", run.get("status") == "success",
              str(run)[:300])
        steps = run.get("steps") or []
        check("步骤行数：s1=2 行、s2=1 行",
              len(steps) == 2 and steps[0].get("rows") == 2
              and steps[1].get("rows") == 1,
              str([(s.get("step_key"), s.get("rows")) for s in steps]))
        check("实例留痕 params",
              (run.get("params") or {}).get("bizdate") == "2024-06-02"
              and (run.get("params") or {}).get("start") == "2024-06-01",
              str(run.get("params")))

        wf_bad_sql = json.dumps({"steps": [
            {"key": "s1", "task_id": t_bad}]}, ensure_ascii=False)
        t_wf_bad = _create_task(client, pid, "坏参数工作流", wf_bad_sql,
                                kind="workflow")
        r = client.post(
            f"/api/projects/{pid}/tasks/{t_wf_bad}/workflow/run", json={})
        assert r.status_code == 200, r.text
        bad_run = _wait_run(client, pid, t_wf_bad,
                            r.json()["run"]["run_id"])
        check("步骤参数错误 → 工作流 failed",
              bad_run.get("status") == "failed"
              and any("参数替换失败" in str(s.get("error") or "")
                      for s in (bad_run.get("steps") or [])),
              str(bad_run)[:300])

        # ==================================================== D SQL 补数
        section("D SQL 任务补数")
        r = client.post(f"/api/projects/{pid}/tasks/{t_day}/backfill",
                        json={"start_date": "2024-06-01",
                              "end_date": "2024-06-03"})
        body = r.json()
        bf = body.get("backfill") or {}
        items = bf.get("items") or []
        check("补数 3 天全部成功",
              r.status_code == 200 and bf.get("status") == "success"
              and bf.get("total") == 3 and bf.get("succeeded") == 3
              and bf.get("failed") == 0, str(bf)[:300])
        check("逐日结果：06-01=1 行、06-02=2 行、06-03=1 行",
              [(i.get("bizdate"), i.get("rows"), i.get("status"))
               for i in items] == [
                  ("2024-06-01", 1, "success"),
                  ("2024-06-02", 2, "success"),
                  ("2024-06-03", 1, "success")],
              str([(i.get("bizdate"), i.get("rows")) for i in items]))
        check("明细含耗时", all(int(i.get("elapsed_ms") or 0) >= 0
                                for i in items), str(items))

        # 部分失败：06-02 的 json('bad') 触发 SQLite 报错
        t_partial = _create_task(
            client, pid, "部分失败",
            "SELECT json(CASE WHEN '${bizdate}' = '2024-06-02' "
            "THEN 'bad' ELSE '{}' END) AS ok")
        r = client.post(f"/api/projects/{pid}/tasks/{t_partial}/backfill",
                        json={"start_date": "2024-06-01",
                              "end_date": "2024-06-03"})
        bf = r.json().get("backfill") or {}
        items = bf.get("items") or []
        check("部分失败 → overall=partial（2 成 1 败）",
              bf.get("status") == "partial" and bf.get("succeeded") == 2
              and bf.get("failed") == 1, str(bf)[:300])
        bad_item = next((i for i in items
                         if i.get("bizdate") == "2024-06-02"), {})
        check("失败明细带 bizdate 与错误原因",
              bad_item.get("status") == "failed"
              and bool(bad_item.get("error")), str(bad_item))

        # 区间校验
        r = client.post(f"/api/projects/{pid}/tasks/{t_day}/backfill",
                        json={"start_date": "2024-06-03",
                              "end_date": "2024-06-01"})
        check("结束早于开始 → 400", r.status_code == 400, r.text[:160])
        r = client.post(f"/api/projects/{pid}/tasks/{t_day}/backfill",
                        json={"start_date": "2024-01-01",
                              "end_date": "2024-03-01"})
        check("区间超过 31 天 → 400", r.status_code == 400, r.text[:160])
        r = client.post(f"/api/projects/{pid}/tasks/{t_day}/backfill",
                        json={"start_date": "2024/06/01",
                              "end_date": "2024-06-02"})
        check("日期格式错误 → 400", r.status_code == 400, r.text[:160])

        t_write = _create_task(
            client, pid, "写任务",
            "UPDATE probe_day SET amount = 1 WHERE dt = '2024-06-01'",
            kind="write")
        r = client.post(f"/api/projects/{pid}/tasks/{t_write}/backfill",
                        json={"start_date": "2024-06-01",
                              "end_date": "2024-06-02"})
        check("写入任务不支持补数 → 400", r.status_code == 400, r.text[:160])

        # ==================================================== E 工作流补数
        section("E 工作流补数")
        r = client.post(f"/api/projects/{pid}/tasks/{t_wf}/backfill",
                        json={"start_date": "2024-06-01",
                              "end_date": "2024-06-02",
                              "params": {"start": "2024-06-01"}})
        body = r.json()
        bf = body.get("backfill") or {}
        items = bf.get("items") or []
        check("工作流补数 2 天成功",
              r.status_code == 200 and bf.get("status") == "success"
              and bf.get("total") == 2 and bf.get("succeeded") == 2,
              str(bf)[:300])
        check("每个日期生成一个工作流实例（run_id 非空）",
              all(str(i.get("run_id") or "").startswith("wf-")
                  for i in items), str([i.get("run_id") for i in items]))
        check("工作流补数逐日行数：06-01 s1=1/s2=1，06-02 s1=2/s2=1",
              [i.get("rows") for i in items] == [2, 3],
              str([(i.get("bizdate"), i.get("rows")) for i in items]))
        r = client.get(f"/api/projects/{pid}/tasks/{t_wf}/runs?limit=20")
        runs = r.json().get("runs") or []
        bf_runs = [x for x in runs if x.get("trigger") == "backfill"]
        check("运行实例列表含 trigger=backfill", len(bf_runs) >= 2,
              str([x.get("trigger") for x in runs]))

        # ==================================================== F 补数历史
        section("F 补数历史查询")
        r = client.get(f"/api/projects/{pid}/tasks/{t_day}/backfills")
        data = r.json()
        bfs = data.get("backfills") or []
        check("补数历史可查（含明细）",
              r.status_code == 200 and len(bfs) >= 1
              and len((bfs[0].get("items") or [])) == 3,
              str(data)[:300])

    if FAIL:
        print(f"\nFAILED_CHECKS {FAIL}")
        return 1
    print("\nALL PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
