"""原生同步（一期）：表级全量/增量同步的执行器。

边界
----
* **读**走项目已装配好的只读适配器（sqlite / mysql / postgres），
  与问答、任务执行共用同一个连接层；不额外开可写连接。
* **写**写项目绑定的同步目标：SQLite 测试库（本地文件）或 MySQL 实验库。
  目标为 MySQL 时使用项目 secrets 里的专用账号直连，只对绑定库生效；
  PostgreSQL / JDBC 目标在 P1 一律拒绝（`_sync_target` 校验）。
* 与受控写共用同一套防线思路：**先预演、后确认**——预演只读源表、
  不改目标库；提交前重新读一遍源表，行数/水位不一致就要求重新预演。

目标表不存在时按源表列名/类型自动建表（只做这一种 DDL）。类型映射刻意
保守：整数 → INTEGER/INT，浮点/数值 → REAL/DOUBLE，其余 → TEXT；不复制
主键/索引/约束——同步任务是「搬数据」，不是 schema 迁移工具。
"""
from __future__ import annotations

import re
import sqlite3
import time
from typing import Any

from nl2sql.contracts.source import QueryResult, TableMeta
from nl2sql.errors import TaskError
from nl2sql.params import render_params

_NUMERIC_RE = re.compile(r"^-?\d+(?:\.\d+)?$")
_IDENT_OK_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,62}$")
_TARGET_ADAPTERS = ("sqlite", "mysql")
_MYSQL_SYSTEM_DBS = ("mysql", "information_schema", "performance_schema", "sys")


class SyncError(Exception):
    """同步执行失败。`rule` 给前端/审计一个稳定标签（affected_limit 等）。"""

    def __init__(self, message: str, *, rule: str = "sync_failed") -> None:
        super().__init__(message)
        self.rule = rule


# ---------------------------------------------------------------- 连接 / 工具
def _connect(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 10000")
    return conn


def _target_adapter(target: dict[str, Any]) -> str:
    adapter = str(target.get("adapter") or "sqlite").strip().lower()
    if adapter not in _TARGET_ADAPTERS:
        raise SyncError(
            f"同步目标暂不支持 {adapter or '未知'}；P1 支持 SQLite 测试库与 "
            "MySQL 实验库",
            rule="target_unsupported",
        )
    return adapter


def _mysql_connect(target: dict[str, Any]) -> Any:
    """连 MySQL 实验库；pymysql 是可选的 web 依赖，缺了如实报错。"""
    try:
        import pymysql  # type: ignore[import-not-found]
    except ImportError as exc:  # pragma: no cover - 环境未装 pymysql
        raise SyncError(
            "MySQL 同步目标需要 pymysql；请先安装：pip install pymysql",
            rule="target_driver_missing",
        ) from exc
    database = str(target.get("database") or "").strip()
    if database.lower() in _MYSQL_SYSTEM_DBS:
        raise SyncError(
            f"不能把 MySQL 系统库 {database} 当作同步目标", rule="target_unsafe")
    return pymysql.connect(
        host=str(target.get("host") or "127.0.0.1"),
        port=int(target.get("port") or 3306),
        user=str(target.get("user") or ""),
        password=str(target.get("password") or ""),
        database=database,
        charset="utf8mb4",
        connect_timeout=5.0,
        autocommit=False,
    )


def _quote(identifier: str) -> str:
    return '"' + str(identifier).replace('"', '""') + '"'


def _backtick(identifier: str) -> str:
    return "`" + str(identifier).replace("`", "``") + "`"


def _quote_for(adapter: str, identifier: str) -> str:
    return _backtick(identifier) if adapter == "mysql" else _quote(identifier)


def _source_family(engine: Any, source_id: str) -> str:
    """按源适配器选标识符引用方式（MySQL 用反引号）。"""
    try:
        config = engine.config.resolve_source(source_id)
        adapter = str(getattr(config, "adapter", "") or "").lower()
        if adapter:
            return adapter
    except Exception:  # noqa: BLE001 - 拿不到配置时退回类名推断
        pass
    try:
        name = type(_adapter(engine, source_id)).__name__.lower()
    except Exception:  # noqa: BLE001
        return ""
    if "mysql" in name:
        return "mysql"
    if "postgres" in name:
        return "postgres"
    return "sqlite"


def _jsonable(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, (bytes, bytearray)):
        try:
            return bytes(value).decode("utf-8", "replace")
        except Exception:  # noqa: BLE001
            return repr(value)
    return str(value)


def _sql_literal(value: str) -> str:
    """把水位线的值安全地拼进 SQL（适配器 execute 只接收 SQL 文本）。

    能按数字解释就按数字，否则按字符串字面量转义——水位线的值来自
    上一次同步读出的真实单元格，但仍不直接信任拼接。
    """
    text = str(value)
    if _NUMERIC_RE.match(text):
        return text
    return "'" + text.replace("'", "''") + "'"


def _value_literal(value: Any) -> str:
    """过滤条件值的 SQL 字面量：字符串一律加引号（不像水位线按数字猜）。"""
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, (int, float)):
        return str(value)
    text = str(value)
    return "'" + text.replace("'", "''") + "'"


def _render_param_value(value: Any, params: dict[str, str] | None) -> Any:
    """过滤值/常量列里的 ${参数} 渲染；错误统一翻成 SyncError。"""
    if isinstance(value, str):
        try:
            return render_params(value, params)
        except TaskError as exc:
            raise SyncError(str(exc), rule="param_invalid") from exc
    return value


def _column_mapping(meta: TableMeta, config: dict[str, Any],
                    params: dict[str, str] | None) -> list[dict[str, Any]]:
    """解析列映射：默认全列同名；指定 columns 时按映射裁剪/改名/加常量。"""
    by_name = {col.name: col for col in meta.columns}
    spec = config.get("columns") or []
    if not spec:
        return [{"source": col.name, "target": col.name, "type": col.data_type}
                for col in meta.columns]
    mapping: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in spec:
        target = str(item.get("target") or "").strip()
        if not _IDENT_OK_RE.fullmatch(target):
            raise SyncError(
                f"目标列名「{target}」含不支持字符（只支持字母/数字/下划线）",
                rule="column_unsupported")
        if target in seen:
            raise SyncError(f"目标列「{target}」重复映射",
                            rule="column_duplicate")
        seen.add(target)
        if "const" in item:
            value = _render_param_value(item.get("const"), params)
            if isinstance(value, bool) or isinstance(value, int):
                dtype = "INTEGER"
            elif isinstance(value, float):
                dtype = "REAL"
            else:
                dtype = "TEXT"
            mapping.append({"target": target, "const": value, "type": dtype})
        else:
            source = str(item.get("source") or "").strip()
            col = by_name.get(source)
            if col is None:
                raise SyncError(
                    f"映射列「{source}」不在源表 {meta.name} 中",
                    rule="column_missing")
            mapping.append({"source": source, "target": target,
                            "type": col.data_type})
    return mapping


def _filter_predicates(meta: TableMeta, config: dict[str, Any],
                       quote: Any,
                       params: dict[str, str] | None) -> list[str]:
    """结构化 filters → SQL 谓词（全部参数化转义，不接受裸 SQL 片段）。"""
    by_name = {col.name: col for col in meta.columns}
    preds: list[str] = []
    for item in config.get("filters") or []:
        column = str(item.get("column") or "")
        if column not in by_name:
            raise SyncError(
                f"过滤列「{column}」不在源表 {meta.name} 中",
                rule="filter_column_missing")
        qcol = quote(column)
        op = str(item.get("op") or "eq")
        raw_value = item.get("value")
        if op == "in":
            values = [_render_param_value(v, params) for v in raw_value]
            literals = ", ".join(_value_literal(v) for v in values)
            preds.append(f"{qcol} IN ({literals})")
            continue
        value = _render_param_value(raw_value, params)
        sql_op = {"eq": "=", "ne": "<>", "gt": ">", "gte": ">=",
                  "lt": "<", "lte": "<=", "like": "LIKE"}.get(op)
        if sql_op is None:
            raise SyncError(f"不支持的过滤操作符：{op}",
                            rule="filter_op_invalid")
        preds.append(f"{qcol} {sql_op} {_value_literal(value)}")
    return preds


def _dirty_entry(columns: list[str], row: list[Any], exc: Exception) -> dict[str, Any]:
    return {
        "row": {str(col): _jsonable(val) for col, val in zip(columns, row)},
        "error": f"{type(exc).__name__}: {exc}"[:300],
    }


def _adapter(engine: Any, source_id: str) -> Any:
    components = engine.components()
    adapter = components.adapters.get(source_id)
    if adapter is None:
        raise SyncError(
            f"源数据源不可用：{source_id}", rule="source_unavailable")
    return adapter


# ---------------------------------------------------------------- 读源表
def source_table_meta(engine: Any, source_id: str, table: str) -> TableMeta:
    adapter = _adapter(engine, source_id)
    try:
        tables = adapter.introspect(include_comments=False, count_rows=False)
    except Exception as exc:  # noqa: BLE001
        raise SyncError(
            f"读取源数据源元数据失败：{exc}", rule="source_introspect_failed"
        ) from exc
    for meta in tables:
        if meta.name == table:
            return meta
    raise SyncError(
        f"源表「{table}」在数据源 {source_id} 中不存在", rule="source_table_missing")


def read_sync_rows(
    engine: Any,
    config: dict[str, Any],
    *,
    after: str = "",
    max_rows: int,
    params: dict[str, str] | None = None,
) -> tuple[TableMeta, QueryResult, str, list[dict[str, Any]]]:
    """读源表待同步的数据（最多 max_rows + 1 行，超上限报 affected_limit）。

    返回 ``(源表元数据, 映射后的结果, 增量水位值, 列映射)``。
    结果列是**目标列名**（经过 columns 映射/常量列填充），这样预演样本与
    目标表结构一致，模型/用户看到的就是将要落库的样子。
    """
    meta = source_table_meta(engine, config["source_id"], config["table"])
    table = config["table"]
    mode = config["mode"]
    watermark = config.get("watermark") or ""
    quote = lambda ident: _quote_for(  # noqa: E731
        _source_family(engine, config["source_id"]), ident)

    mapping = _column_mapping(meta, config, params)
    source_cols: list[str] = []
    for item in mapping:
        source = item.get("source")
        if source and source not in source_cols:
            source_cols.append(source)

    if mode == "incremental":
        if not watermark:
            raise SyncError(
                "增量同步缺少递增列（watermark）", rule="watermark_missing")
        if not any(c.name == watermark for c in meta.columns):
            raise SyncError(
                f"增量列「{watermark}」不在源表 {table} 中",
                rule="watermark_missing",
            )
        # 即使 columns 没映射水位列，也要读出来用于推进水位（不写入目标）。
        if watermark not in source_cols:
            source_cols.append(watermark)

    select_sql = ", ".join(quote(c) for c in source_cols) if source_cols else "1"
    sql = f"SELECT {select_sql} FROM {quote(table)}"
    preds = _filter_predicates(meta, config, quote, params)
    if mode == "incremental" and after:
        preds.append(f"{quote(watermark)} > {_sql_literal(after)}")
    if preds:
        sql += " WHERE " + " AND ".join(f"({p})" for p in preds)
    if mode == "incremental":
        sql += f" ORDER BY {quote(watermark)}"

    adapter = _adapter(engine, config["source_id"])
    timeout_s = 60.0
    try:
        result = adapter.execute(sql, limit=max_rows + 1, timeout_s=timeout_s)
    except Exception as exc:  # noqa: BLE001
        raise SyncError(f"读取源表失败：{exc}", rule="source_read_failed") from exc

    # execute(limit=N) 返回最多 N 行；传 max_rows+1 时若真拿到 max_rows+1 行，
    # 说明待同步行数已超过上限。
    if result.row_count > max_rows:
        raise SyncError(
            f"待同步行数超过上限 {max_rows}；请缩小范围或调大项目写入上限",
            rule="affected_limit",
        )

    raw_rows = list(result.rows)
    index_of = {name: i for i, name in enumerate(source_cols)}
    mapped_cols = [str(item["target"]) for item in mapping]
    mapped_rows: list[tuple[Any, ...]] = []
    for raw in raw_rows:
        row: list[Any] = []
        for item in mapping:
            if "const" in item:
                row.append(item["const"])
            else:
                row.append(raw[index_of[item["source"]]])
        mapped_rows.append(tuple(row))

    watermark_value = ""
    if mode == "incremental" and raw_rows:
        watermark_value = str(_jsonable(raw_rows[-1][index_of[watermark]]))

    mapped = QueryResult(
        columns=mapped_cols,
        rows=mapped_rows,
        row_count=len(mapped_rows),
        truncated=False,
        elapsed_ms=int(getattr(result, "elapsed_ms", 0) or 0),
        source_id=config["source_id"],
        sql=sql,
        warnings=list(getattr(result, "warnings", []) or []),
    )
    return meta, mapped, watermark_value, mapping


# ---------------------------------------------------------------- 目标表
def target_table_exists(target: dict[str, Any], table: str) -> bool:
    adapter = _target_adapter(target)
    if adapter == "sqlite":
        with _connect(str(target.get("path") or "")) as conn:
            row = conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name = ?",
                (table,),
            ).fetchone()
        return row is not None
    conn = _mysql_connect(target)
    try:
        with conn.cursor() as cur:
            cur.execute("SHOW TABLES LIKE %s", (table,))
            return cur.fetchone() is not None
    finally:
        conn.close()


def _count_rows(target: dict[str, Any], table: str) -> int:
    adapter = _target_adapter(target)
    quote = lambda ident: _quote_for(adapter, ident)  # noqa: E731
    try:
        if adapter == "sqlite":
            with _connect(str(target.get("path") or "")) as conn:
                return int(conn.execute(
                    f"SELECT COUNT(*) FROM {quote(table)}").fetchone()[0])
        conn = _mysql_connect(target)
        try:
            with conn.cursor() as cur:
                cur.execute(f"SELECT COUNT(*) FROM {quote(table)}")
                row = cur.fetchone()
                return int(row[0]) if row else 0
        finally:
            conn.close()
    except Exception:  # noqa: BLE001 - 目标表不存在/读不到时按 0 行展示
        return 0


def _sqlite_type(data_type: str) -> str:
    text = (data_type or "").upper()
    if "INT" in text:
        return "INTEGER"
    if any(token in text for token in ("REAL", "FLOA", "DOUB", "NUM", "DEC")):
        return "REAL"
    return "TEXT"


def _mysql_type(data_type: str) -> str:
    text = (data_type or "").upper()
    if "INT" in text:
        return "INT"
    if any(token in text for token in ("REAL", "FLOA", "DOUB", "NUM", "DEC")):
        return "DOUBLE"
    return "TEXT"


def _ensure_target_table(
    conn: Any, target: dict[str, Any], table: str, meta: TableMeta,
    mapping: list[dict[str, Any]] | None = None,
) -> bool:
    """目标表不存在时按映射后的目标列建表；返回是否新建。"""
    adapter = _target_adapter(target)
    quote = lambda ident: _quote_for(adapter, ident)  # noqa: E731
    if adapter == "sqlite":
        row = conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name = ?",
            (table,),
        ).fetchone()
        if row is not None:
            return False
    else:
        with conn.cursor() as cur:
            cur.execute("SHOW TABLES LIKE %s", (table,))
            if cur.fetchone() is not None:
                return False
    specs = mapping or [
        {"target": c.name, "type": c.data_type} for c in meta.columns]
    if not specs:
        raise SyncError(
            f"源表「{meta.name}」没有可同步的列", rule="source_columns_missing")
    for item in specs:
        name = str(item.get("target") or "")
        if not _IDENT_OK_RE.fullmatch(name):
            raise SyncError(
                f"列名「{name}」含不支持字符（只支持字母/数字/下划线）",
                rule="column_unsupported",
            )
    type_of = _mysql_type if adapter == "mysql" else _sqlite_type
    cols = ", ".join(
        f"{quote(str(item['target']))} "
        f"{type_of(str(item.get('type') or 'TEXT'))}"
        for item in specs)
    if adapter == "sqlite":
        conn.execute(f"CREATE TABLE IF NOT EXISTS {quote(table)} ({cols})")
    else:
        with conn.cursor() as cur:
            cur.execute(
                f"CREATE TABLE IF NOT EXISTS {quote(table)} ({cols})"
                " ENGINE=InnoDB DEFAULT CHARSET=utf8mb4")
    return True


# ---------------------------------------------------------------- 预演 / 提交
def preview(
    *,
    target: dict[str, Any],
    engine: Any,
    config: dict[str, Any],
    state: dict[str, Any] | None,
    max_affected: int,
    sample_limit: int = 20,
    params: dict[str, str] | None = None,
) -> dict[str, Any]:
    """预演：只读源表 + 读目标表现状，不修改任何数据。"""
    started = time.perf_counter()
    _target_adapter(target)  # 提前校验目标适配器，别等提交才发现不支持
    mode = config["mode"]
    after = ""
    if mode == "incremental" and state:
        after = str(state.get("watermark") or "")
    meta, result, watermark_value, mapping = read_sync_rows(
        engine, config, after=after, max_rows=int(max_affected), params=params)

    columns = list(result.columns)
    rows = [list(row) for row in result.rows]
    sample = [
        {str(col): _jsonable(value) for col, value in zip(columns, row)}
        for row in rows[:sample_limit]
    ]

    target_table = config["target_table"]
    target_exists = target_table_exists(target, target_table)
    target_rows = _count_rows(target, target_table) if target_exists else 0

    # 增量任务还没有水位（first run）时，如果目标表里已经有数据，
    # 直接追加会造成重复行；如实拒绝，要求先全量初始化或清空目标表。
    if mode == "incremental" and not after and target_exists and target_rows > 0:
        raise SyncError(
            f"增量任务还没有水位，且目标表「{target_table}」已有 {target_rows} 行；"
            "请先用全量模式初始化一次，或先清空目标表再运行增量",
            rule="incremental_needs_init",
        )

    # 无新行时水位保持上一次的值（不能把已有水位清空）。
    watermark_after = (watermark_value
                       if mode == "incremental" and watermark_value
                       else after)
    mapping_view = [
        ({"target": item["target"], "source": item["source"]}
         if "source" in item
         else {"target": item["target"], "const": _jsonable(item["const"])})
        for item in mapping
    ]
    return {
        "rows": len(rows),
        "read_rows": len(rows),
        "columns": columns,
        "sample": sample,
        "mapping": mapping_view,
        "dirty_limit": int(config.get("dirty_limit") or 0),
        "target_table": target_table,
        "target_exists": target_exists,
        "target_rows": target_rows,
        "watermark_before": after,
        "watermark_after": watermark_after,
        "mode": mode,
        "target_adapter": _target_adapter(target),
        "target_label": str(target.get("label") or target.get("source_id") or ""),
        "elapsed_ms": int((time.perf_counter() - started) * 1000),
    }


def commit(
    *,
    target: dict[str, Any],
    engine: Any,
    config: dict[str, Any],
    state: dict[str, Any] | None,
    max_affected: int,
    expected_rows: int,
    expected_watermark_after: str,
    params: dict[str, str] | None = None,
) -> dict[str, Any]:
    """提交：重新读源表核对后，在目标库单事务里写入。"""
    started = time.perf_counter()
    adapter = _target_adapter(target)
    mode = config["mode"]
    after = ""
    if mode == "incremental" and state:
        after = str(state.get("watermark") or "")
    meta, result, current_watermark, mapping = read_sync_rows(
        engine, config, after=after, max_rows=int(max_affected), params=params)

    columns = list(result.columns)
    rows = [list(row) for row in result.rows]
    if len(rows) != int(expected_rows):
        raise SyncError(
            "源表数据在预演后发生变化（行数不一致）；请重新预演",
            rule="source_changed",
        )
    watermark_after = expected_watermark_after
    watermark = config.get("watermark") or ""
    if mode == "incremental" and watermark and rows:
        if str(current_watermark) != str(expected_watermark_after):
            raise SyncError(
                "源表水位在预演后发生变化；请重新预演", rule="source_changed")

    target_table = config["target_table"]
    # 增量首跑（水位为空）且目标表已有数据：拒绝，避免追加出重复行。
    if mode == "incremental" and not after and target_table_exists(target, target_table):
        existing = _count_rows(target, target_table)
        if existing > 0:
            raise SyncError(
                f"增量任务还没有水位，且目标表「{target_table}」已有 {existing} 行；"
                "请先用全量模式初始化一次，或先清空目标表再运行增量",
                rule="incremental_needs_init",
            )
    quote = lambda ident: _quote_for(adapter, ident)  # noqa: E731
    created_table = False
    dirty_limit = int(config.get("dirty_limit") or 0)
    dirty: list[dict[str, Any]] = []

    if adapter == "sqlite":
        conn = _connect(str(target.get("path") or ""))
        try:
            conn.execute("BEGIN IMMEDIATE")
            created_table = _ensure_target_table(
                conn, target, target_table, meta, mapping)
            if mode == "full":
                conn.execute(f"DELETE FROM {quote(target_table)}")
            if rows:
                placeholders = ", ".join("?" for _ in columns)
                col_sql = ", ".join(quote(c) for c in columns)
                insert_sql = (
                    f"INSERT INTO {quote(target_table)} ({col_sql})"
                    f" VALUES ({placeholders})"
                )
                if dirty_limit <= 0:
                    conn.executemany(insert_sql, [tuple(row) for row in rows])
                else:
                    # 脏数据容错：逐行写入，失败行记录后继续；超过上限整体回滚。
                    for row in rows:
                        try:
                            conn.execute(insert_sql, tuple(row))
                        except sqlite3.Error as exc:
                            dirty.append(_dirty_entry(columns, row, exc))
                            if len(dirty) > dirty_limit:
                                raise SyncError(
                                    f"脏数据 {len(dirty)} 行超过上限 "
                                    f"{dirty_limit}，已回滚",
                                    rule="dirty_limit_exceeded",
                                ) from exc
            conn.execute("COMMIT")
        except sqlite3.Error as exc:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise SyncError(f"写入目标库失败：{exc}", rule="sqlite_error") from exc
        except SyncError:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()
    else:
        conn = _mysql_connect(target)
        try:
            conn.begin()
            created_table = _ensure_target_table(
                conn, target, target_table, meta, mapping)
            with conn.cursor() as cur:
                if mode == "full":
                    cur.execute(f"DELETE FROM {quote(target_table)}")
                if rows:
                    placeholders = ", ".join("%s" for _ in columns)
                    col_sql = ", ".join(quote(c) for c in columns)
                    insert_sql = (
                        f"INSERT INTO {quote(target_table)} ({col_sql})"
                        f" VALUES ({placeholders})"
                    )
                    if dirty_limit <= 0:
                        cur.executemany(
                            insert_sql, [tuple(row) for row in rows])
                    else:
                        for row in rows:
                            try:
                                cur.execute(insert_sql, tuple(row))
                            except Exception as exc:  # noqa: BLE001
                                dirty.append(_dirty_entry(columns, row, exc))
                                if len(dirty) > dirty_limit:
                                    raise SyncError(
                                        f"脏数据 {len(dirty)} 行超过上限 "
                                        f"{dirty_limit}，已回滚",
                                        rule="dirty_limit_exceeded",
                                    ) from exc
            conn.commit()
        except SyncError:
            conn.rollback()
            raise
        except Exception as exc:  # noqa: BLE001 - pymysql 错误统一成业务结果
            conn.rollback()
            raise SyncError(f"写入 MySQL 目标失败：{exc}", rule="mysql_error") from exc
        finally:
            conn.close()

    written = len(rows) - len(dirty)
    target_rows = _count_rows(target, target_table)
    return {
        "rows": written,
        "read_rows": len(rows),
        "dirty_rows": len(dirty),
        "dirty": dirty[:100],
        "target_rows": target_rows,
        "watermark_after": watermark_after,
        "target_table": target_table,
        "created_table": created_table,
        "mode": mode,
        "target_adapter": adapter,
        "elapsed_ms": int((time.perf_counter() - started) * 1000),
    }
