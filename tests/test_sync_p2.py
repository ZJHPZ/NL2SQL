"""原生同步二期验收（ChunJun 启发）：字段映射 / 行过滤 / 脏数据 / 运行指标。

覆盖：
  A 配置校验（columns / filters / dirty_limit）
  B 字段映射：裁剪、改名、常量列 + 结构化过滤 → 自动建表与落库值
  C 过滤条件里的参数：${bizdate} 预览/提交、未知参数报错
  D 脏数据：严格失败回滚；dirty_limit 内跳过并落 sync_dirty；超限整体回滚
  E 增量 + 列映射不含水位列：水位仍能推进
  F 指标：read_rows / dirty_rows / elapsed_ms 落审计

跑法：python tests/test_sync_p2.py
"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
os.chdir(ROOT)

BASE = os.environ.get("NL2SQL_TEST_TMP") or os.path.join(
    ROOT, "data", "_test_sync_p2")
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

SRC_DB = os.path.join(WORK, "src.db")
DST_DB = os.path.join(WORK, "dst.db")
FAIL: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    if cond:
        print(f"  PASS {name}")
    else:
        print(f"  FAIL {name}" + (f"  ← {detail}" if detail else ""))
        FAIL.append(name)


def section(title: str) -> None:
    print(f"\n[{title}]")


def _make_dbs() -> None:
    conn = sqlite3.connect(SRC_DB)
    conn.executescript(
        """
        CREATE TABLE probe_order (
            id INTEGER PRIMARY KEY,
            name TEXT,
            amount REAL,
            status TEXT,
            dt TEXT
        );
        INSERT INTO probe_order (id, name, amount, status, dt) VALUES
            (1, 'a', 10.0, 'paid', '2024-06-01'),
            (2, 'b', 20.0, 'paid', '2024-06-02'),
            (3, 'c', 30.0, 'cancelled', '2024-06-02'),
            (4, 'd', 40.0, 'paid', '2024-05-31'),
            (5, 'e', 50.0, 'paid', '2024-06-03');

        CREATE TABLE probe_dirty_src (
            id INTEGER PRIMARY KEY,
            name TEXT,
            amount REAL
        );
        INSERT INTO probe_dirty_src (id, name, amount) VALUES
            (1, 'ok', 1.0), (2, NULL, 2.0), (3, 'ok3', 3.0);

        CREATE TABLE probe_dirty_src2 (
            id INTEGER PRIMARY KEY,
            name TEXT,
            amount REAL
        );
        INSERT INTO probe_dirty_src2 (id, name, amount) VALUES
            (1, 'ok', 1.0), (2, NULL, 2.0), (3, NULL, 3.0);
        """
    )
    conn.commit()
    conn.close()
    # 目标库预置一张带 NOT NULL 约束的表：用来制造“单行写入失败”
    dst = sqlite3.connect(DST_DB)
    dst.executescript(
        """
        CREATE TABLE probe_dirty (
            id INTEGER PRIMARY KEY,
            name TEXT NOT NULL,
            amount REAL
        );
        CREATE TABLE probe_dirty2 (
            id INTEGER PRIMARY KEY,
            name TEXT NOT NULL,
            amount REAL
        );
        """
    )
    dst.commit()
    dst.close()


def _rows(table: str) -> list[dict]:
    conn = sqlite3.connect(DST_DB)
    conn.row_factory = sqlite3.Row
    try:
        cols = [r[1] for r in conn.execute(f'PRAGMA table_info("{table}")')]
        if not cols:
            return []
        order = f' ORDER BY "{cols[0]}"'
        rows = conn.execute(f'SELECT * FROM "{table}"{order}').fetchall()
        return [dict(row) for row in rows]
    except sqlite3.OperationalError:
        return []
    finally:
        conn.close()


def _columns(table: str) -> list[str]:
    conn = sqlite3.connect(DST_DB)
    try:
        return [r[1] for r in conn.execute(f'PRAGMA table_info("{table}")')]
    finally:
        conn.close()


def _src_exec(sql: str, params: tuple = ()) -> None:
    conn = sqlite3.connect(SRC_DB)
    conn.execute(sql, params)
    conn.commit()
    conn.close()


def _setup(client: TestClient) -> tuple[str, str]:
    r = client.post("/api/projects", json={"name": "同步二期验收",
                                           "semantic": "none"})
    assert r.status_code == 200, r.text
    pid = r.json()["id"]
    r = client.post(f"/api/projects/{pid}/sources", json={
        "source_id": "src", "adapter": "sqlite", "label": "src",
        "path": SRC_DB, "read_only": True})
    assert r.status_code == 200, r.text
    r = client.post(f"/api/projects/{pid}/sources", json={
        "source_id": "dst", "adapter": "sqlite", "label": "dst",
        "path": DST_DB, "read_only": False})
    assert r.status_code == 200, r.text
    r = client.put(f"/api/projects/{pid}", json={"data_write": {
        "enabled": True, "source_id": "dst", "max_affected": 50}})
    assert r.status_code == 200, r.text
    r = client.post(f"/api/projects/{pid}/tasks", json={
        "name": "同步任务", "sql": "{}", "kind": "sync", "folder": "ods"})
    assert r.status_code == 200, r.text
    return pid, r.json()["task"]["task_id"]


def _update(client: TestClient, pid: str, tid: str, config: dict) -> None:
    r = client.put(f"/api/projects/{pid}/tasks/{tid}", json={
        "sql": json.dumps(config, ensure_ascii=False), "note": "同步二期"})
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
    r = client.post(f"/api/projects/{pid}/tasks/{tid}/sync/commit",
                    json=payload)
    assert r.status_code == 200, r.text
    return r.json()


def main() -> int:
    _make_dbs()
    with TestClient(create_app()) as client:
        pid, tid = _setup(client)

        # ======================================================== A 配置校验
        section("A 配置校验（columns / filters / dirty_limit）")
        for label, config in (
            ("目标列重复映射", {"columns": [
                {"source": "id", "target": "x"},
                {"source": "name", "target": "x"}]}),
            ("过滤操作符非法", {"filters": [
                {"column": "status", "op": "drop", "value": "x"}]}),
            ("过滤列名非法", {"filters": [
                {"column": "status;drop", "op": "eq", "value": "x"}]}),
            ("dirty_limit 为负", {"dirty_limit": -1}),
            ("dirty_limit 超上限", {"dirty_limit": 99999}),
            ("columns 不是数组", {"columns": "id"}),
            ("常量列缺 target", {"columns": [{"const": "x"}]}),
        ):
            base = {"source_id": "src", "table": "probe_order"}
            base.update(config)
            r = client.post(f"/api/projects/{pid}/tasks", json={
                "name": label, "sql": json.dumps(base, ensure_ascii=False),
                "kind": "sync"})
            check(f"{label} → 400", r.status_code == 400, r.text[:160])

        # ======================================================== B 字段映射
        section("B 字段映射（裁剪/改名/常量列）+ 结构化过滤")
        _update(client, pid, tid, {
            "source_id": "src", "table": "probe_order",
            "target_table": "mapped_order", "mode": "full",
            "columns": [
                {"source": "id", "target": "order_id"},
                {"source": "name", "target": "customer"},
                {"const": "shop", "target": "src_tag"},
                {"source": "amount", "target": "amount"},
            ],
            "filters": [
                {"column": "status", "op": "eq", "value": "paid"},
                {"column": "dt", "op": "gte", "value": "2024-06-01"},
                {"column": "dt", "op": "lte", "value": "2024-06-30"},
            ],
        })
        pv = _preview(client, pid, tid)
        check("预演行数 3（过滤掉 cancelled 与 5 月）",
              pv.get("rows") == 3, str(pv.get("rows")))
        check("列为目标列名与顺序",
              pv.get("columns") == ["order_id", "customer", "src_tag", "amount"],
              str(pv.get("columns")))
        sample0 = (pv.get("sample") or [{}])[0]
        check("样本含映射/常量值",
              sample0.get("order_id") == 1 and sample0.get("customer") == "a"
              and sample0.get("src_tag") == "shop"
              and sample0.get("amount") == 10.0, str(sample0))
        check("预演回传 mapping 与 dirty_limit",
              len(pv.get("mapping") or []) == 4
              and pv.get("dirty_limit") == 0, str(pv.get("mapping")))
        check("预演不写目标库", _rows("mapped_order") == [], "")
        done = _commit(client, pid, tid, pv["preview_id"])
        check("提交 committed 且 3 行",
              done.get("status") == "committed" and done.get("rows") == 3,
              str(done))
        check("自动建表列 = 映射后的目标列",
              _columns("mapped_order") ==
              ["order_id", "customer", "src_tag", "amount"],
              str(_columns("mapped_order")))
        rows = _rows("mapped_order")
        check("目标库值正确（含常量列）",
              [r["order_id"] for r in rows] == [1,2,5]
              and all(r["src_tag"] == "shop" for r in rows)
              and rows[2]["amount"] == 50.0, str(rows))

        # 结构化过滤：in / gte / like
        _update(client, pid, tid, {
            "source_id": "src", "table": "probe_order",
            "target_table": "filter_order", "mode": "full",
            "filters": [
                {"column": "status", "op": "in", "value": ["paid", "cancelled"]},
                {"column": "amount", "op": "gte", "value": 20},
                {"column": "name", "op": "like", "value": "%b%"},
            ],
        })
        pv = _preview(client, pid, tid)
        check("in + gte + like 过滤命中 1 行（id=2）",
              pv.get("rows") == 1
              and (pv.get("sample") or [{}])[0].get("id") == 2,
              str(pv.get("sample")))

        # ======================================================== C 参数过滤
        section("C 过滤条件里的 ${bizdate} 参数")
        _update(client, pid, tid, {
            "source_id": "src", "table": "probe_order",
            "target_table": "param_order", "mode": "full",
            "filters": [
                {"column": "status", "op": "eq", "value": "paid"},
                {"column": "dt", "op": "eq", "value": "${bizdate}"},
            ],
        })
        pv = _preview(client, pid, tid, {"bizdate": "2024-06-02"})
        check("bizdate=2024-06-02 预演 1 行",
              pv.get("status") == "preview" and pv.get("rows") == 1,
              str(pv.get("rows")))
        pv_today = _preview(client, pid, tid)
        check("不传 bizdate（今天）预演 0 行",
              pv_today.get("status") == "preview" and pv_today.get("rows") == 0,
              str(pv_today.get("rows")))
        done = _commit(client, pid, tid, pv["preview_id"],
                       {"bizdate": "2024-06-02"})
        check("带参数提交 1 行且落库 id=2",
              done.get("status") == "committed" and done.get("rows") == 1
              and [r["id"] for r in _rows("param_order")] == [2],
              str(_rows("param_order")))

        r = client.post(f"/api/projects/{pid}/tasks/{tid}/sync/preview",
                        json={"params": {"bizdate": "x'; DROP TABLE"}})
        check("参数值含非法字符 → 400", r.status_code == 400, r.text[:160])

        _update(client, pid, tid, {
            "source_id": "src", "table": "probe_order",
            "target_table": "param_order", "mode": "full",
            "filters": [{"column": "dt", "op": "eq", "value": "${unknown}"}],
        })
        pv = _preview(client, pid, tid)
        check("未知占位符 → failed + param_invalid",
              pv.get("status") == "failed" and pv.get("rule") == "param_invalid",
              str(pv))

        # ======================================================== D 脏数据
        section("D 脏数据容错（dirty_limit）")
        _update(client, pid, tid, {
            "source_id": "src", "table": "probe_dirty_src",
            "target_table": "probe_dirty", "mode": "full", "dirty_limit": 0,
        })
        pv = _preview(client, pid, tid)
        check("严格模式预演 3 行", pv.get("rows") == 3, str(pv.get("rows")))
        done = _commit(client, pid, tid, pv["preview_id"])
        check("严格模式遇脏数据失败并回滚",
              done.get("status") == "failed" and _rows("probe_dirty") == [],
              str(done))

        _update(client, pid, tid, {
            "source_id": "src", "table": "probe_dirty_src",
            "target_table": "probe_dirty", "mode": "full", "dirty_limit": 1,
        })
        pv = _preview(client, pid, tid)
        done = _commit(client, pid, tid, pv["preview_id"])
        check("dirty_limit=1 提交成功：写 2 行、脏 1 行",
              done.get("status") == "committed" and done.get("rows") == 2
              and done.get("read_rows") == 3 and done.get("dirty_rows") == 1,
              str(done))
        dirty_items = done.get("dirty") or []
        check("脏数据带行内容与原因",
              len(dirty_items) == 1
              and (dirty_items[0].get("row") or {}).get("id") == 2
              and "NOT NULL" in str(dirty_items[0].get("error") or "").upper(),
              str(dirty_items))
        check("目标库只落 2 行好数据",
              [r["id"] for r in _rows("probe_dirty")] == [1, 3],
              str(_rows("probe_dirty")))

        info = client.get(f"/api/projects/{pid}/tasks/{tid}/sync/info").json()
        dirty_saved = info.get("dirty") or []
        check("sync/info 可查脏数据记录",
              len(dirty_saved) == 1
              and (dirty_saved[0].get("row") or {}).get("id") == 2,
              str(dirty_saved))
        ev = next((e for e in (info.get("events") or [])
                   if e.get("status") == "committed"), {})
        check("审计落指标：read_rows=3 dirty_rows=1 elapsed_ms>=0",
              ev.get("read_rows") == 3 and ev.get("dirty_rows") == 1
              and int(ev.get("elapsed_ms") or 0) >= 0, str(ev))

        # 超过 dirty_limit：2 行坏数据 vs 上限 1 → 整体回滚
        _update(client, pid, tid, {
            "source_id": "src", "table": "probe_dirty_src2",
            "target_table": "probe_dirty2", "mode": "full", "dirty_limit": 1,
        })
        pv = _preview(client, pid, tid)
        done = _commit(client, pid, tid, pv["preview_id"])
        check("脏数据超上限 → failed + dirty_limit_exceeded",
              done.get("status") == "failed"
              and done.get("rule") == "dirty_limit_exceeded", str(done))
        check("超上限整体回滚（目标表 0 行）",
              _rows("probe_dirty2") == [], str(_rows("probe_dirty2")))

        # ======================================================== E 增量映射
        section("E 增量 + 映射不含水位列：水位仍推进")
        _update(client, pid, tid, {
            "source_id": "src", "table": "probe_order",
            "target_table": "inc_mapped", "mode": "incremental",
            "watermark": "id",
            "columns": [
                {"source": "name", "target": "name"},
                {"source": "amount", "target": "amount"},
            ],
        })
        pv = _preview(client, pid, tid)
        check("首次增量 5 行且水位 5",
              pv.get("rows") == 5 and str(pv.get("watermark_after")) == "5",
              str(pv.get("watermark_after")))
        done = _commit(client, pid, tid, pv["preview_id"])
        check("提交 5 行且目标只有映射列",
              done.get("status") == "committed" and done.get("rows") == 5
              and _columns("inc_mapped") == ["name", "amount"],
              str(_columns("inc_mapped")))
        _src_exec("INSERT INTO probe_order (id, name, amount, status, dt) "
                  "VALUES (6, 'f', 60.0, 'paid', '2024-06-04')")
        pv = _preview(client, pid, tid)
        check("新增 1 行：水位 5→6",
              pv.get("rows") == 1
              and str(pv.get("watermark_before")) == "5"
              and str(pv.get("watermark_after")) == "6", str(pv))
        done = _commit(client, pid, tid, pv["preview_id"])
        check("增量提交 1 行", done.get("status") == "committed"
              and done.get("rows") == 1, str(done))
        info = client.get(f"/api/projects/{pid}/tasks/{tid}/sync/info").json()
        check("水位线推进到 6", str(info["state"]["watermark"]) == "6",
              str(info.get("state")))
        check("目标累计 6 行", len(_rows("inc_mapped")) == 6,
              str(len(_rows("inc_mapped"))))

    if FAIL:
        print(f"\nFAILED_CHECKS {FAIL}")
        return 1
    print("\nALL PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
