"""L2 绑定校验验收（`nl2sql/sqlcheck.py` 的表/列绑定 + 刷新确认 + 回归语料）。

验收重点（docs/24 的决策口径）：
1. **硬拒只在确定时**：表不存在 / 列不存在（归属确定）→ error；CTE、派生表、
   表值函数、递归 CTE、动态表名/列名占位符、写入语句列校验 → 降级 warning；
2. **失败开放**：无 schema、未知方言、刷新失败 → 不挡保存；
3. **刷新确认**：schema 缺表 → 调 `refresh_schema` 一次；刷新后仍无才硬拒；
   刷新抛异常/返回空 → 缺表错误降级为警告放行；
4. **占位符分级**：字符串内不动；值位置用字符串等长掩码后照常校验（同条 SQL
   的真实坏列仍能抓出）；动态表名/列名只跳过列校验（表检查仍对其他表生效）；
5. **三处入口同门**：TaskStore、智能体 task.create/update、Web API 创建/更新/运行/
   工作流步骤；非法更新不产生新版本；
6. **合法 SQL 回归语料**：一批常见合法 SQL 在各方言下必须 0 条 error（防误杀）。

运行:
    python tests/test_sql_binding.py
"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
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
    ROOT, "data", "_test_sql_binding")
WORK = os.path.join(BASE, "run")
shutil.rmtree(WORK, ignore_errors=True)
os.makedirs(WORK, exist_ok=True)

GOLDEN = os.path.join(ROOT, "golden_set", "ecommerce.db")
SHOP_DB = os.path.join(WORK, "shop.db")
shutil.copyfile(GOLDEN, SHOP_DB)

os.environ["NL2SQL_DB"] = SHOP_DB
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


SCHEMA = {
    "fact_order": [
        "order_id", "order_date", "customer_id", "product_id", "channel_id",
        "quantity", "unit_price", "discount_amount", "order_status", "amount",
    ],
    "dim_channel": ["channel_id", "channel_name", "channel_type"],
    "dim_customer": ["customer_id", "customer_name", "region"],
}


def _codes(result) -> list[str]:
    return [d.code for d in result.errors]


def _warn_text(result) -> str:
    return " | ".join(d.message for d in result.warnings)


# ===================================================================== A
def test_l2_unit() -> None:
    section("A L2 单元：表/列硬拒、降级、占位符分级、刷新确认")
    from nl2sql.sqlcheck import (CODE_CHECK_SKIPPED, CODE_COLUMN_NOT_FOUND,
                                 CODE_SYNTAX, CODE_TABLE_NOT_FOUND,
                                 SEVERITY_WARNING, check_sql)

    def run(sql: str, *, schema=SCHEMA, dialect="sqlite", **kw):
        return check_sql(sql, dialect=dialect, schema=schema, **kw)

    # ---- 合法查询：不误报
    valid_cases = [
        ("基础查询", "SELECT order_id, amount FROM fact_order WHERE order_status = '已支付'"),
        ("别名限定", "SELECT f.order_id FROM fact_order f WHERE f.amount > 1"),
        ("星号", "SELECT * FROM fact_order"),
        ("JOIN USING", "SELECT * FROM fact_order JOIN dim_channel USING (channel_id)"),
        ("CTE", "WITH x AS (SELECT order_id, amount * 2 AS amt FROM fact_order) "
                "SELECT order_id, amt FROM x"),
        ("派生表", "SELECT t.total FROM (SELECT SUM(amount) AS total FROM fact_order) t"),
        ("标量子查询", "SELECT (SELECT MAX(amount) FROM fact_order) AS m"),
        ("相关子查询", "SELECT order_id FROM fact_order f WHERE EXISTS "
                    "(SELECT 1 FROM dim_channel c WHERE c.channel_id = f.channel_id)"),
        ("窗口函数", "SELECT order_id, ROW_NUMBER() OVER (PARTITION BY channel_id "
                  "ORDER BY amount DESC) AS rn FROM fact_order"),
        ("GROUP BY 序号 + 别名排序", "SELECT order_status, COUNT(*) AS n FROM fact_order "
                              "GROUP BY 1 ORDER BY n DESC"),
        ("UNION ALL", "SELECT channel_id FROM fact_order UNION ALL "
                      "SELECT channel_id FROM dim_channel"),
        ("大小写不敏感", "SELECT ORDER_ID FROM FACT_ORDER"),
        ("字符串内占位符", "SELECT COUNT(*) AS n FROM fact_order "
                     "WHERE order_date = '${bizdate}'"),
        ("值占位符 LIMIT/比较", "SELECT order_id FROM fact_order "
                        "WHERE amount > ${min} LIMIT ${n}"),
        ("值占位符 IN", "SELECT order_id FROM fact_order WHERE order_id IN (${ids})"),
        ("值占位符 SELECT 表达式", "SELECT ${col} AS x FROM fact_order"),
        ("值占位符 ORDER BY", "SELECT order_id FROM fact_order ORDER BY ${col}"),
        ("MySQL 反引号", "SELECT `order_id` FROM `fact_order` WHERE `amount` > 0"),
    ]
    for label, sql in valid_cases:
        dialect = "mysql" if "反引号" in label else "sqlite"
        r = run(sql, dialect=dialect)
        check(r.ok and r.binding_checked, f"合法 SQL 通过：{label}", r.describe() or _warn_text(r))

    # ---- 表不存在：硬拒 + 行列 + 文案
    r = run("SELECT id FROM no_such_table")
    d0 = r.errors[0] if r.errors else None
    check(not r.ok and d0 is not None and d0.code == CODE_TABLE_NOT_FOUND,
          "★ 表不存在 → error（SQL_TABLE_NOT_FOUND）", str(r.to_dict())[:240])
    check(d0 is not None and d0.line == 1 and d0.col == 16
          and d0.table == "no_such_table",
          "表不存在带行列（第 1 行第 16 列）与表名", str(d0))
    check(r.describe() == "SQL 绑定错误（sqlite）：第 1 行第 16 列：表不存在：no_such_table",
          "表不存在文案（方言 + 行列 + 中文原因）", r.describe())

    # ---- 列不存在：硬拒 + 行列 + 文案
    r = run("SELECT no_such_col FROM fact_order")
    d0 = r.errors[0] if r.errors else None
    check(not r.ok and d0 is not None and d0.code == CODE_COLUMN_NOT_FOUND,
          "★ 列不存在 → error（SQL_COLUMN_NOT_FOUND）", str(r.to_dict())[:240])
    check(d0 is not None and d0.line == 1 and d0.col == 8
          and d0.column == "no_such_col",
          "列不存在带行列（第 1 行第 8 列）与列名", str(d0))
    check(r.describe() == "SQL 绑定错误（sqlite）：第 1 行第 8 列：列不存在：no_such_col",
          "列不存在文案", r.describe())

    # WHERE 里的坏列 + 多行定位
    r = run("SELECT order_id\nFROM fact_order\nWHERE nope = 1")
    d0 = r.errors[0] if r.errors else None
    check(not r.ok and d0 is not None and d0.line == 3 and d0.col == 7
          and "nope" in d0.message,
          "多行 SQL 的坏列定位（第 3 行第 7 列）", str(d0))

    # 限定列挂错表（sqlglot 不给位置，但仍是 error）
    r = run("SELECT c.order_id FROM fact_order f "
            "JOIN dim_channel c ON f.channel_id = c.channel_id")
    check(not r.ok and r.errors and r.errors[0].code == CODE_COLUMN_NOT_FOUND
          and "不属于该表" in r.errors[0].message,
          "★ 限定列挂错表 → error（列不存在或不属于该表）", r.describe())

    # MySQL 方言 + 反引号坏列
    r = run("SELECT `order_id` FROM `fact_order` WHERE `nope` = 1", dialect="mysql")
    d0 = r.errors[0] if r.errors else None
    check(not r.ok and d0 is not None and d0.col == 44
          and "SQL 绑定错误（mysql）" in r.describe(),
          "MySQL 反引号坏列定位（第 1 行第 44 列）", r.describe())

    # ---- CTE / 派生表 / 表值函数不误判
    r = run("WITH x AS (SELECT order_id FROM fact_order) SELECT order_id FROM x")
    check(r.ok, "CTE 名不当作表校验", r.describe())
    r = run("SELECT value FROM json_each('[1,2]')")
    check(r.ok, "表值函数不当作缺失表", r.describe())
    r = run("SELECT * FROM json_each('[1,2]') j JOIN ghost g ON 1 = 1")
    check(not r.ok and r.errors and r.errors[0].code == CODE_TABLE_NOT_FOUND
          and r.errors[0].table == "ghost",
          "表值函数旁的真正缺表仍被拒", r.describe())
    r = run("WITH RECURSIVE r(n) AS (SELECT 1 UNION ALL "
            "SELECT n + 1 FROM r WHERE n < 3) SELECT n FROM r")
    check(r.ok, "递归 CTE 通过（不误杀）", r.describe())

    # ---- 占位符分级
    r = run("SELECT * FROM ${tbl} WHERE id = 1")
    check(r.ok and r.binding_checked and "动态表名占位符" in _warn_text(r),
          "★ 动态表名占位符：不硬拒，只跳过列校验并说明", _warn_text(r))
    r = run("SELECT * FROM ${tbl} JOIN ghost g ON 1 = 1")
    check(not r.ok and r.errors and r.errors[0].table == "ghost",
          "动态表名旁的静态缺表仍被拒", r.describe())
    r = run("SELECT f.${col} FROM fact_order f")
    check(r.ok and "动态列名占位符" in _warn_text(r),
          "★ 动态列名占位符：不硬拒，只跳过列校验并说明", _warn_text(r))
    r = run("SELECT g.${col} FROM ghost g")
    check(not r.ok and r.errors and r.errors[0].code == CODE_TABLE_NOT_FOUND,
          "动态列名旁的静态缺表仍被拒", r.describe())
    r = run("SELECT no_such_col FROM fact_order WHERE amount > ${min} LIMIT ${n}")
    check(not r.ok and r.errors and r.errors[0].column == "no_such_col"
          and r.errors[0].col == 8,
          "★ 值位置占位符掩码后仍抓出真实坏列（第 1 行第 8 列）", r.describe())
    r = run("SELECT order_id FROM fact_order WHERE order_date = '${bizdate}' "
            "AND amount > ${min}")
    check(r.ok, "字符串占位符 + 值占位符共存不误报", r.describe())

    # ---- 失败开放：无 schema / 未知方言
    r = run("SELECT id FROM ghost", schema=None)
    check(r.ok and not r.binding_checked and "无表结构信息" in _warn_text(r),
          "★ 无 schema：跳过 L2、放行（失败开放）", _warn_text(r))
    r = check_sql("SELECT id FROM ghost", dialect="jdbc", schema=SCHEMA)
    check(r.ok and not r.checked and r.diagnostics
          and r.diagnostics[0].code == CODE_CHECK_SKIPPED
          and r.diagnostics[0].severity == SEVERITY_WARNING,
          "jdbc 未知方言：跳过解析并放行", str(r.to_dict())[:200])

    # ---- L1 优先：语法错误不进入绑定
    r = run("SELECT id FORM fact_order")
    check(not r.ok and r.errors and r.errors[0].code == CODE_SYNTAX
          and not r.binding_checked and "SQL 语法错误（sqlite）" in r.describe(),
          "L1 语法错误优先于 L2（不跑绑定）", r.describe())

    # ---- 写入语句：表存在性 + DML 列校验（INSERT / UPDATE / DELETE）
    r = run("UPDATE fact_order SET amount = amount + 1, order_status = '已退款' "
            "WHERE order_id = 1")
    check(r.ok and not r.warnings, "UPDATE 合法列通过", str(r.to_dict())[:200])
    r = run("UPDATE fact_order SET no_such_col = 1 WHERE order_id = 1")
    d0 = r.errors[0] if r.errors else None
    check(not r.ok and d0 is not None and d0.code == CODE_COLUMN_NOT_FOUND
          and d0.line == 1 and d0.col == 23
          and "列不存在：no_such_col" in r.describe(),
          "★ UPDATE SET 坏列 → error（带行列）", r.describe())
    r = run("UPDATE fact_order SET amount = ghost + 1 WHERE order_id = 1")
    check(not r.ok and r.errors and r.errors[0].column == "ghost",
          "★ UPDATE 表达式坏列 → error", r.describe())
    r = run("UPDATE fact_order SET amount = 1 WHERE nope = 2")
    check(not r.ok and r.errors and r.errors[0].column == "nope"
          and r.errors[0].col == 40,
          "★ UPDATE WHERE 坏列 → error（带行列）", r.describe())
    r = run("UPDATE fact_order\nSET amount = 1\nWHERE ghost = 2")
    check(not r.ok and r.errors and r.errors[0].line == 3
          and r.errors[0].col == 7,
          "多行 UPDATE 坏列定位（第 3 行第 7 列）", r.describe())
    r = run("DELETE FROM fact_order WHERE ghost = 2")
    check(not r.ok and r.errors and r.errors[0].code == CODE_COLUMN_NOT_FOUND
          and r.errors[0].column == "ghost",
          "★ DELETE WHERE 坏列 → error", r.describe())
    r = run("DELETE FROM fact_order WHERE order_id = 1")
    check(r.ok, "DELETE 合法列通过", r.describe())
    r = run("DELETE FROM fact_order AS f WHERE f.order_id = 1")
    check(r.ok, "DELETE 表别名限定列通过", r.describe())
    r = run("DELETE FROM fact_order AS f WHERE x.order_id = 1")
    check(not r.ok and r.errors and "不属于该表" in r.errors[0].message,
          "DELETE 限定符不是目标表/别名 → error", r.describe())
    r = run("INSERT INTO fact_order (order_id, amount, order_status) "
            "VALUES (1, 2, '已支付')")
    check(r.ok, "INSERT 合法列清单通过", r.describe())
    r = run("INSERT INTO fact_order (order_id, nope) VALUES (1, 2)")
    d0 = r.errors[0] if r.errors else None
    check(not r.ok and d0 is not None and d0.column == "nope"
          and d0.col == 35,
          "★ INSERT 列清单坏列 → error（带行列）", r.describe())
    r = run("UPDATE fact_order SET amount = ${v} WHERE order_id = ${id}")
    check(r.ok, "UPDATE 值位置占位符不误报", r.describe())
    r = run("INSERT INTO fact_order (order_id, amount) VALUES (${a}, ${b})")
    check(r.ok, "INSERT 值位置占位符不误报", r.describe())
    r = run("UPDATE fact_order SET ${col} = 1 WHERE order_id = 1")
    check(r.ok and "动态列名占位符" in _warn_text(r),
          "UPDATE 动态列名占位符 → 跳过列校验并说明", _warn_text(r))
    r = run("INSERT INTO fact_order (${cols}) VALUES (1)")
    check(r.ok and "动态列名占位符" in _warn_text(r),
          "INSERT 动态列清单占位符 → 跳过列校验并说明", _warn_text(r))
    r = run("UPDATE ghost SET amount = 1 WHERE order_id = 1")
    check(not r.ok and r.errors and r.errors[0].code == CODE_TABLE_NOT_FOUND,
          "★ 写入语句的缺表被硬拒", r.describe())
    r = run("INSERT INTO ghost (a) VALUES (1)")
    check(not r.ok and r.errors and r.errors[0].code == CODE_TABLE_NOT_FOUND,
          "INSERT 缺表被硬拒", r.describe())

    # ---- 刷新确认：缺表时刷新一次；仍无才拒；失败降级
    calls = {"n": 0}

    def refresh_adds() -> dict:
        calls["n"] += 1
        return {"live_new": ["id", "name"]}

    r = run("SELECT id, name FROM live_new", refresh_schema=refresh_adds)
    check(r.ok and r.binding_checked and calls["n"] == 1,
          "★ 缺表 → 刷新一次 → 新表存在则通过", f"calls={calls['n']} {r.describe()}")

    calls["n"] = 0
    r = run("SELECT order_id FROM fact_order", refresh_schema=refresh_adds)
    check(r.ok and calls["n"] == 0, "表都在 schema 里时不触发刷新", r.describe())

    r = run("SELECT id FROM ghost", refresh_schema=lambda: SCHEMA)
    check(not r.ok and r.errors and r.errors[0].code == CODE_TABLE_NOT_FOUND,
          "★ 刷新后仍不存在 → 保持硬拒", r.describe())

    def boom() -> dict:
        raise RuntimeError("db down")

    r = run("SELECT id FROM ghost", refresh_schema=boom)
    check(r.ok and r.errors == () and r.warnings
          and r.warnings[0].code == CODE_TABLE_NOT_FOUND
          and r.warnings[0].severity == SEVERITY_WARNING
          and "刷新表结构失败" in r.warnings[0].message,
          "★ 刷新失败 → 缺表错误降级为警告并放行", str(r.to_dict())[:260])
    r = run("SELECT id FROM ghost", refresh_schema=lambda: None)
    check(r.ok and r.warnings and "降级为警告" in r.warnings[0].message,
          "刷新返回空 → 同样降级放行", _warn_text(r))

    # 刷新后新增的表若列不存在，仍能给出列错误（列校验随新 schema 一起重跑）
    r = run("SELECT no_such_col FROM live_new",
            refresh_schema=lambda: {"live_new": ["id", "name"]})
    check(not r.ok and r.errors and r.errors[0].code == CODE_COLUMN_NOT_FOUND,
          "刷新后用新 schema 重跑列校验", r.describe())

    # 已有表新增列（快照未刷新）：缺列同样触发刷新确认（防误杀）
    col_calls = {"n": 0}

    def refresh_col() -> dict:
        col_calls["n"] += 1
        return {**SCHEMA, "fact_order": SCHEMA["fact_order"] + ["new_col"]}

    r = run("SELECT new_col FROM fact_order", refresh_schema=refresh_col)
    check(r.ok and r.binding_checked and col_calls["n"] == 1,
          "★ 已有表新增列 → 刷新一次确认 → 通过",
          f"calls={col_calls['n']} {r.describe()}")
    r = run("SELECT ghost_col FROM fact_order", refresh_schema=lambda: SCHEMA)
    check(not r.ok and r.errors and r.errors[0].code == CODE_COLUMN_NOT_FOUND,
          "★ 刷新后列仍不存在 → 保持硬拒", r.describe())
    r = run("SELECT ghost_col FROM fact_order", refresh_schema=boom)
    check(r.ok and r.errors == () and r.warnings
          and r.warnings[0].code == CODE_COLUMN_NOT_FOUND
          and r.warnings[0].severity == SEVERITY_WARNING
          and "刷新表结构失败" in r.warnings[0].message,
          "★ 缺列刷新失败 → 降级为警告放行（失败开放）",
          str(r.to_dict())[:260])

    # 没有任何 base table（SELECT 1）不触发任何警告
    r = run("SELECT 1 AS x")
    check(r.ok and r.binding_checked and not r.diagnostics,
          "无基表查询（SELECT 1）正常通过", str(r.to_dict())[:200])


# ===================================================================== B
def test_valid_corpus() -> None:
    section("B 合法 SQL 回归语料（防误杀：必须 0 error）")
    from nl2sql.sqlcheck import check_sql

    corpus: list[tuple[str, str, str]] = [
        ("sqlite", "基础聚合", "SELECT order_status, COUNT(*) AS n, SUM(amount) AS total "
         "FROM fact_order GROUP BY order_status HAVING COUNT(*) > 0 ORDER BY total DESC LIMIT 10"),
        ("sqlite", "多表 JOIN", "SELECT c.channel_name, ROUND(SUM(f.amount), 2) AS amt "
         "FROM fact_order f JOIN dim_channel c ON f.channel_id = c.channel_id "
         "GROUP BY c.channel_name ORDER BY amt DESC LIMIT 10"),
        ("sqlite", "LEFT JOIN + 空值判断", "SELECT f.order_id, c.channel_name "
         "FROM fact_order f LEFT JOIN dim_channel c ON f.channel_id = c.channel_id "
         "WHERE c.channel_name IS NULL"),
        ("sqlite", "多层 CTE", "WITH a AS (SELECT order_id, amount FROM fact_order), "
         "b AS (SELECT order_id, amount * 2 AS doubled FROM a) "
         "SELECT order_id, doubled FROM b WHERE doubled > 100"),
        ("sqlite", "IN 子查询", "SELECT order_id FROM fact_order WHERE channel_id IN "
         "(SELECT channel_id FROM dim_channel WHERE channel_type = '线上')"),
        ("sqlite", "CASE WHEN", "SELECT order_id, CASE WHEN amount > 1000 THEN '大单' "
         "ELSE '普通' END AS level FROM fact_order"),
        ("sqlite", "窗口 SUM OVER", "SELECT order_id, SUM(amount) OVER "
         "(PARTITION BY channel_id ORDER BY order_date ROWS BETWEEN UNBOUNDED PRECEDING "
         "AND CURRENT ROW) AS running FROM fact_order"),
        ("sqlite", "BETWEEN / LIKE / IN", "SELECT order_id FROM fact_order WHERE "
         "order_date BETWEEN '2024-01-01' AND '2024-12-31' AND order_status IN ('已支付', '已退款') "
         "AND CAST(order_id AS TEXT) LIKE '1%'"),
        ("sqlite", "EXPLAIN 查询", "EXPLAIN SELECT order_id FROM fact_order"),
        ("sqlite", "注释 + 换行", "-- 注释\nSELECT order_id /* 块注释 */ FROM fact_order\nWHERE amount > 0"),
        ("sqlite", "字符串转义 + 占位符", "SELECT order_id FROM fact_order WHERE "
         "order_status <> 'it''s' AND order_date = '${bizdate}' AND amount > ${min} LIMIT ${n}"),
        ("mysql", "MySQL 反引号 + LIMIT 分页", "SELECT `order_id`, `amount` FROM `fact_order` "
         "WHERE `order_status` = '已支付' ORDER BY `order_id` LIMIT 0, 20"),
        ("mysql", "MySQL 函数", "SELECT DATE_FORMAT(order_date, '%Y-%m') AS m, "
         "COUNT(*) AS n FROM fact_order GROUP BY DATE_FORMAT(order_date, '%Y-%m')"),
        ("postgres", "PostgreSQL 类型转换", "SELECT order_id::text AS oid, amount::numeric(12,2) "
         "FROM fact_order WHERE order_status ILIKE 'paid%' LIMIT 5"),
        ("postgres", "PostgreSQL CTE + 窗口", "WITH t AS (SELECT order_id, amount, "
         "RANK() OVER (ORDER BY amount DESC) AS rk FROM fact_order) "
         "SELECT order_id, rk FROM t WHERE rk <= 5"),
        ("sqlite", "写入 INSERT", "INSERT INTO dim_channel (channel_id, channel_name, channel_type) "
         "VALUES (99, '测试渠道', '线上')"),
        ("sqlite", "写入 UPDATE", "UPDATE fact_order SET order_status = '已退款' WHERE order_id = 1"),
        ("sqlite", "写入 DELETE", "DELETE FROM fact_order WHERE order_id = 1"),
    ]
    for dialect, label, sql in corpus:
        r = check_sql(sql, dialect=dialect, schema=SCHEMA)
        errs = [f"{d.code}:{d.message}" for d in r.errors]
        check(r.ok and not errs, f"[{dialect}] {label}", "; ".join(errs) or r.describe())
    check(len(corpus) >= 18, "回归语料规模（≥18 条）", str(len(corpus)))


# ===================================================================== C
def test_store_gate() -> None:
    section("C TaskStore：schema 透传 / 刷新回调 / 非法更新不产生版本")
    from nl2sql.errors import TaskError
    from nl2sql.tasks import TaskStore

    store = TaskStore(os.path.join(WORK, "tasks_c.db"), project_id="proj-c")

    # 不传 schema → 仅 L1（L2 跳过）：缺表不拦
    t_l1 = store.create("只过 L1", "SELECT id FROM ghost", dialect="sqlite")
    check(t_l1.sql == "SELECT id FROM ghost", "不传 schema 时仅做 L1（SDK 兼容）")

    # 传 schema：缺表 / 缺列被拒
    try:
        store.create("坏表", "SELECT id FROM ghost", dialect="sqlite", schema=SCHEMA)
        check(False, "create 缺表应被拒")
    except TaskError as exc:
        check("SQL 绑定错误（sqlite）" in str(exc) and "表不存在：ghost" in str(exc),
              "★ create 缺表被拒（带方言与原因）", str(exc))
    try:
        store.create("坏列", "SELECT no_such_col FROM fact_order",
                     dialect="sqlite", schema=SCHEMA)
        check(False, "create 缺列应被拒")
    except TaskError as exc:
        check("列不存在：no_such_col" in str(exc) and "第 1 行第 8 列" in str(exc),
              "★ create 缺列被拒（带行列）", str(exc))

    good = store.create("合法", "SELECT order_id, amount FROM fact_order "
                        "WHERE order_date = '${bizdate}' AND amount > ${min}",
                        dialect="sqlite", schema=SCHEMA)
    check(good.revision == 1, "合法 SQL（含占位符）保存成功")

    # 刷新回调：schema 缺表 → 刷新一次 → 通过
    calls = {"n": 0}

    def refresh() -> dict:
        calls["n"] += 1
        return {**SCHEMA, "live_new": ["id"]}

    t_new = store.create("刷新后通过", "SELECT id FROM live_new", dialect="sqlite",
                         schema=SCHEMA, schema_refresh=refresh)
    check(t_new.sql == "SELECT id FROM live_new" and calls["n"] == 1,
          "★ TaskStore 缺表时调用 schema_refresh 并重新校验", f"calls={calls['n']}")

    def boom() -> dict:
        raise RuntimeError("db down")

    t_down = store.create("刷新失败放行", "SELECT id FROM ghost", dialect="sqlite",
                          schema=SCHEMA, schema_refresh=boom)
    check(t_down.sql == "SELECT id FROM ghost",
          "★ 刷新失败 → 降级警告放行（不挡保存）")

    # 更新：改坏被拒且版本不变
    before = store.get(good.task_id)
    try:
        store.update(good.task_id, sql="SELECT no_such_col FROM fact_order",
                     dialect="sqlite", schema=SCHEMA)
        check(False, "update 坏列应被拒")
    except TaskError as exc:
        check("列不存在：no_such_col" in str(exc), "★ update 坏列被拒", str(exc))
    after = store.get(good.task_id)
    check(after.revision == before.revision and after.sql == before.sql,
          "非法更新不产生新版本、不改正文")
    upd = store.update(good.task_id, sql="SELECT order_id FROM fact_order",
                       dialect="sqlite", schema=SCHEMA)
    check(upd.revision == before.revision + 1, "合法更新生成新版本")

    # 写入任务：缺表 / 坏列硬拒、合法通过
    try:
        store.create("写坏表", "UPDATE ghost SET a = 1 WHERE id = 1",
                     kind="write", dialect="sqlite", schema=SCHEMA)
        check(False, "写入任务缺表应被拒")
    except TaskError as exc:
        check("表不存在：ghost" in str(exc), "写入任务缺表被拒", str(exc))
    try:
        store.create("写坏列", "UPDATE fact_order SET no_such_col = 1 "
                     "WHERE order_id = 1", kind="write", dialect="sqlite",
                     schema=SCHEMA)
        check(False, "写入任务坏列应被拒")
    except TaskError as exc:
        check("列不存在：no_such_col" in str(exc)
              and "第 1 行第 23 列" in str(exc),
              "★ 写入任务坏列被拒（带行列）", str(exc))
    w = store.create("写合法", "UPDATE fact_order SET order_status = '已退款' "
                     "WHERE order_id = 1", kind="write", dialect="sqlite", schema=SCHEMA)
    check(w.kind == "write", "写入任务合法通过")


# ===================================================================== D
def test_agent_tools() -> None:
    section("D 智能体 task.create / task.update：schema 资源 + 刷新 + 缺资源兼容")
    from nl2sql.agent.tool_tasks import TaskCreateTool, TaskUpdateTool
    from nl2sql.contracts.tool import Capability, ToolContext
    from nl2sql.tasks import TaskStore

    store = TaskStore(os.path.join(WORK, "tasks_d.db"), project_id="proj-d")

    def make_ctx(*, with_schema: bool = True, refresh=None,
                 schema: dict | None = None) -> ToolContext:
        ctx = ToolContext(
            capabilities=(Capability(name="task.read"), Capability(name="task.write")),
            session_id="s-d", source_id="shop", now="2026-12-25",
            question="帮我建个任务",
        )
        ctx.provide("task_store", store)
        ctx.provide("source_dialects", {"": "sqlite", "shop": "sqlite"})
        if with_schema:
            data = SCHEMA if schema is None else schema
            ctx.provide("source_schemas", lambda sid=None: data)
            if refresh is not None:
                ctx.provide("source_schema_refresh", lambda sid=None: refresh())
        return ctx

    create = TaskCreateTool(deps=None)
    update = TaskUpdateTool(deps=None)

    r = create.run({"name": "AI 坏表", "sql": "SELECT id FROM ghost"}, make_ctx())
    check(not r.ok and "SQL 绑定错误（sqlite）" in (r.error or "")
          and "表不存在：ghost" in (r.error or ""),
          "★ task.create 缺表被拒（带方言）", str(r.error))
    r = create.run({"name": "AI 坏列", "sql": "SELECT no_such_col FROM fact_order"},
                   make_ctx())
    check(not r.ok and "列不存在：no_such_col" in (r.error or "")
          and "第 1 行第 8 列" in (r.error or ""),
          "★ task.create 缺列被拒（带行列）", str(r.error))
    r = create.run({"name": "AI 合法", "sql": "SELECT order_id, amount FROM fact_order"},
                   make_ctx())
    check(r.ok, "task.create 合法 SQL 通过", str(r.error))
    tid = str((r.data or {}).get("task_id") or "")

    # 快照过期：初始 schema 缺表 → 调 refresh 资源 → 通过
    calls = {"n": 0}

    def refresh() -> dict:
        calls["n"] += 1
        return {**SCHEMA, "live_new": ["id", "name"]}

    r = create.run({"name": "AI 新表", "sql": "SELECT id, name FROM live_new"},
                   make_ctx(refresh=refresh))
    check(r.ok and calls["n"] == 1,
          "★ task.create 缺表时经 source_schema_refresh 刷新后通过",
          f"calls={calls['n']} {r.error}")

    # 刷新失败 → 放行
    def boom() -> dict:
        raise RuntimeError("db down")

    r = create.run({"name": "AI 刷新失败", "sql": "SELECT id FROM ghost"},
                   make_ctx(refresh=boom))
    check(r.ok, "task.create 刷新失败降级放行", str(r.error))

    # 资源缺失（旧装配）→ 只做 L1，缺表不拦
    r = create.run({"name": "AI 无 schema", "sql": "SELECT id FROM ghost"},
                   make_ctx(with_schema=False))
    check(r.ok, "无 schema 资源时回退 L1（向后兼容）", str(r.error))

    # task.update：改坏被拒且版本不变；合法更新成功
    task = store.get(tid)
    r = update.run({"task_id": tid, "sql": "SELECT no_such_col FROM fact_order"},
                   make_ctx())
    check(not r.ok and "列不存在：no_such_col" in (r.error or ""),
          "★ task.update 改坏列被拒", str(r.error))
    check(store.get(tid).revision == task.revision, "被拒的 AI 更新不产生新版本")
    r = update.run({"task_id": tid, "sql": "SELECT order_id FROM fact_order"},
                   make_ctx())
    check(r.ok and store.get(tid).revision == task.revision + 1,
          "AI 合法更新生成新版本", str(r.error))


# ===================================================================== E
def test_web_api() -> None:
    section("E Web API：创建/更新/运行/工作流步骤同门 + 快照刷新确认")
    from fastapi.testclient import TestClient
    from apps.web.backend.main import create_app

    app = create_app()
    with TestClient(app) as client:
        r = client.post("/api/projects", json={
            "name": "绑定验收", "description": "L2 binding", "semantic": "none"})
        assert r.status_code == 200, r.text
        pid = r.json()["id"]
        r = client.post(f"/api/projects/{pid}/sources", json={
            "source_id": "shop", "adapter": "sqlite", "label": "演示库副本",
            "path": SHOP_DB})
        assert r.status_code == 200, r.text
        r = client.put(f"/api/projects/{pid}", json={
            "data_write": {"enabled": True, "source_id": "shop",
                           "max_affected": 100}})
        check(r.status_code == 200, "配置写目标为 shop（受控写目标库）", r.text[:200])

        # ---- 创建：缺表 / 缺列被拒（400 + 方言 + 行列）
        r = client.post(f"/api/projects/{pid}/tasks", json={
            "name": "缺表", "sql": "SELECT id FROM no_such_table",
            "folder": "ads", "source_id": "shop"})
        check(r.status_code == 400 and "SQL 绑定错误（sqlite）" in r.text
              and "表不存在：no_such_table" in r.text and "第 1 行" in r.text,
              "★ API 创建缺表 SQL → 400 + 方言 + 行列", r.text[:220])
        r = client.post(f"/api/projects/{pid}/tasks", json={
            "name": "缺列", "sql": "SELECT no_such_col FROM fact_order",
            "folder": "ads", "source_id": "shop"})
        check(r.status_code == 400 and "列不存在：no_such_col" in r.text
              and "第 1 行第 8 列" in r.text,
              "★ API 创建缺列 SQL → 400 + 行列", r.text[:220])

        # ---- 合法（含生成列 amount、占位符、动态表名）
        r = client.post(f"/api/projects/{pid}/tasks", json={
            "name": "合法查询", "folder": "ads", "source_id": "shop",
            "sql": "SELECT c.channel_name, ROUND(SUM(f.amount), 2) AS amt "
                   "FROM fact_order f JOIN dim_channel c ON f.channel_id = c.channel_id "
                   "WHERE f.order_date = '${bizdate}' AND f.amount > ${min} "
                   "GROUP BY c.channel_name ORDER BY amt DESC"})
        assert r.status_code == 200, r.text
        tid = r.json()["task"]["task_id"]
        r = client.post(f"/api/projects/{pid}/tasks", json={
            "name": "动态表名任务", "folder": "ads", "source_id": "shop",
            "sql": "SELECT * FROM ${tbl} WHERE order_id = 1"})
        check(r.status_code == 200, "动态表名占位符任务可保存（只跳过列校验）", r.text[:200])

        # ---- 更新：改坏被拒且版本/正文不变
        r = client.put(f"/api/projects/{pid}/tasks/{tid}", json={
            "sql": "SELECT no_such_col FROM fact_order", "note": "改坏"})
        check(r.status_code == 400 and "列不存在：no_such_col" in r.text,
              "★ API 更新缺列 → 400", r.text[:200])
        detail = client.get(f"/api/projects/{pid}/tasks/{tid}").json()
        check(detail["task"]["revision"] == 1
              and "SUM(f.amount)" in detail["task"]["sql"],
              "非法更新不产生新版本、不改正文", str(detail["task"])[:160])

        # ---- 运行前闸：库里已有坏列 SQL（jdbc 方言绕过保存校验）→ 运行时 200 + error
        hub = app.state.project_hub
        engine = hub.entry(pid).engine
        store = engine.task_store
        legacy = store.create("旧坏列任务", "SELECT order_id FROM fact_order",
                              source_id="shop", folder="ads", dialect="sqlite")
        store.update(legacy.task_id, sql="SELECT no_such_col FROM fact_order",
                     dialect="jdbc")
        r = client.post(f"/api/projects/{pid}/tasks/{legacy.task_id}/run", json={})
        payload = r.json()
        check(r.status_code == 200 and payload.get("status") == "error"
              and "SQL 绑定错误（sqlite）" in str(payload.get("message") or "")
              and "列不存在：no_such_col" in str(payload.get("message") or ""),
              "★ 旧坏列 SQL 运行被绑定闸拦下（不连库）",
              str({k: payload.get(k) for k in ("status", "message")})[:260])

        # ---- 工作流步骤：引用坏列任务 → 该步失败，错误带绑定原因，后续步骤跳过
        r = client.post(f"/api/projects/{pid}/tasks", json={
            "name": "正常步骤", "folder": "ads", "source_id": "shop",
            "sql": "SELECT COUNT(*) AS n FROM fact_order"})
        assert r.status_code == 200, r.text
        good_step = r.json()["task"]["task_id"]
        wf_body = json.dumps({"steps": [
            {"key": "s1", "task_id": legacy.task_id, "depends_on": []},
            {"key": "s2", "task_id": good_step, "depends_on": ["s1"]},
        ]})
        r = client.post(f"/api/projects/{pid}/tasks", json={
            "name": "绑定闸工作流", "sql": wf_body, "kind": "workflow",
            "folder": "ads"})
        assert r.status_code == 200, r.text
        wf_id = r.json()["task"]["task_id"]
        r = client.post(f"/api/projects/{pid}/tasks/{wf_id}/workflow/run", json={})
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
              and "列不存在：no_such_col" in str(s1.get("error") or ""),
              "★ 工作流坏列步骤失败且原因是绑定错误",
              str({"run": run.get("status"), "s1": s1.get("error")})[:260])
        check(s2.get("status") == "skipped", "后续步骤被跳过", str(s2)[:120])

        # ---- 快照刷新确认：业务库新建表（快照过期）→ 保存任务触发刷新后通过
        conn = sqlite3.connect(SHOP_DB)
        conn.execute("CREATE TABLE live_new_table (id INTEGER PRIMARY KEY, name TEXT)")
        conn.commit()
        conn.close()
        check("live_new_table" not in engine.task_schema("shop"),
              "（前提）快照里还没有新表 live_new_table")
        r = client.post(f"/api/projects/{pid}/tasks", json={
            "name": "新表任务", "folder": "ads", "source_id": "shop",
            "sql": "SELECT id, name FROM live_new_table"})
        check(r.status_code == 200,
              "★ 快照缺表 → 刷新一次确认 → 新表任务保存成功", r.text[:220])
        check("live_new_table" in engine.task_schema("shop"),
              "刷新后的快照已包含新表", str(sorted(engine.task_schema("shop"))[:8]))

        # 刷新后仍不存在（幽灵表）→ 硬拒
        r = client.post(f"/api/projects/{pid}/tasks", json={
            "name": "幽灵表", "folder": "ads", "source_id": "shop",
            "sql": "SELECT id FROM ghost_after_refresh"})
        check(r.status_code == 400 and "表不存在：ghost_after_refresh" in r.text,
              "★ 刷新后仍不存在 → 硬拒", r.text[:220])

        # 新表的坏列同样被拒（证明刷新后列校验也生效）
        r = client.post(f"/api/projects/{pid}/tasks", json={
            "name": "新表坏列", "folder": "ads", "source_id": "shop",
            "sql": "SELECT no_such_col FROM live_new_table"})
        check(r.status_code == 400 and "列不存在：no_such_col" in r.text,
              "新表上的坏列被拒", r.text[:220])

        # ---- 已有表新增列（快照过期）→ 缺列同样触发刷新确认后通过
        conn = sqlite3.connect(SHOP_DB)
        conn.execute("ALTER TABLE live_new_table ADD COLUMN note TEXT")
        conn.commit()
        conn.close()
        check("note" not in engine.task_schema("shop")["live_new_table"],
              "（前提）快照里 live_new_table 还没有 note 列")
        r = client.post(f"/api/projects/{pid}/tasks", json={
            "name": "新列任务", "folder": "ads", "source_id": "shop",
            "sql": "SELECT id, note FROM live_new_table"})
        check(r.status_code == 200,
              "★ 已有表新增列 → 刷新一次确认 → 保存成功", r.text[:220])
        check("note" in engine.task_schema("shop")["live_new_table"],
              "刷新后的快照已包含新列 note")
        r = client.post(f"/api/projects/{pid}/tasks", json={
            "name": "幽灵列", "folder": "ads", "source_id": "shop",
            "sql": "SELECT ghost_col FROM live_new_table"})
        check(r.status_code == 400 and "列不存在：ghost_col" in r.text,
              "★ 刷新后仍不存在的列 → 硬拒", r.text[:220])

        # ---- 写入任务（DML）列校验：表存在性 + INSERT/UPDATE/DELETE 列存在性
        r = client.post(f"/api/projects/{pid}/tasks", json={
            "name": "写任务坏列", "kind": "write", "folder": "ads",
            "sql": "UPDATE fact_order SET no_such_col = 1 WHERE order_id = 1"})
        check(r.status_code == 400 and "列不存在：no_such_col" in r.text
              and "第 1 行第 23 列" in r.text,
              "★ API 创建写入任务坏列 → 400 + 行列", r.text[:220])
        r = client.post(f"/api/projects/{pid}/tasks", json={
            "name": "写任务坏表", "kind": "write", "folder": "ads",
            "sql": "DELETE FROM ghost WHERE order_id = 1"})
        check(r.status_code == 400 and "表不存在：ghost" in r.text,
              "API 创建写入任务坏表 → 400", r.text[:220])
        r = client.post(f"/api/projects/{pid}/tasks", json={
            "name": "写任务合法", "kind": "write", "folder": "ads",
            "sql": "UPDATE fact_order SET order_status = '已退款' WHERE order_id = 1"})
        check(r.status_code == 200, "API 创建写入任务合法列通过", r.text[:220])


def main() -> int:
    test_l2_unit()
    test_valid_corpus()
    test_store_gate()
    test_agent_tools()
    test_web_api()
    print("\n" + "=" * 68)
    if FAIL:
        print(f"FAILED ({len(FAIL)}): {FAIL}")
        return 1
    print("SQL 绑定校验（L2）验收全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
