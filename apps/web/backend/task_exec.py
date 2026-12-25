"""任务执行入口（薄壳）与任务 SQL 校验助手。

执行逻辑已经下沉到门面：

* `NL2SQL.execute_sql()` —— 守门 → LIMIT → 执行 → 截断判定 → 缓存；
* `NL2SQL.run_task_sql()` —— 把上面的结果压成调度器要的四元组。

保留本模块只是为了让 `workflow_scheduler` 与 `routers.tasks` 有一个稳定的
import 路径（调度线程不应反向 import 路由，否则模块成环）。**这里不再有
任何业务逻辑，也不允许摸 `engine._agent` 之类的私有属性**。

边界：本模块只执行**只读 SQL**；写入任务走受控写链路（write_runner +
预演凭据），永远不经过这里。

任务 SQL 校验（L1 语法 + L2 绑定）：
- `task_source_dialect`：按执行源解析适配器方言；
- `task_source_schema` / `task_source_schema_refresh`：快照表结构 + 缺表时刷新一次；
- `check_task_sql`：`nl2sql.sqlcheck.check_sql` 的薄封装（注入源方言与 schema）；
- `run_sql_task` 在执行前先过校验：不通过就不连库，直接作为步骤失败原因。
"""
from __future__ import annotations

from typing import Any

from nl2sql.sqlcheck import SqlCheckResult, check_sql, dialect_for_adapter


def task_source_dialect(engine: Any, source_id: str = "") -> str | None:
    """按执行源解析适配器方言（sqlite / mysql / postgres / jdbc…）。

    拿不到配置时返回 None（按通用语法解析）；解析不了源时也不抛——
    真正的选源错误由执行层给出更准确的提示。
    """
    config = getattr(engine, "config", None)
    if config is None:
        return None
    try:
        cfg = config.resolve_source(source_id or None)
    except Exception:  # noqa: BLE001 - 方言只做增强，不掩盖选源错误
        return None
    return dialect_for_adapter(getattr(cfg, "adapter", ""))


def task_source_schema(engine: Any, source_id: str = "") -> dict[str, Any] | None:
    """取任务源的快照表结构（``{表: [列...]}``）；取不到返回 None（跳过 L2）。"""
    fn = getattr(engine, "task_schema", None)
    if not callable(fn):
        return None
    try:
        schema = fn(source_id or None)
    except Exception:  # noqa: BLE001 - 取不到结构只跳过 L2，不挡保存
        return None
    return schema or None


def task_source_schema_refresh(engine: Any, source_id: str = ""):
    """返回「刷新快照表结构」的回调；引擎不支持时返回 None。

    回调里的异常不在这里吞：由 `check_sql` 捕获并把缺表错误降级为警告。
    """
    fn = getattr(engine, "refresh_task_schema", None)
    if not callable(fn):
        return None

    def _refresh() -> dict[str, Any] | None:
        return fn(source_id or None) or None

    return _refresh


def check_task_sql(engine: Any, sql: str, source_id: str = "") -> SqlCheckResult:
    """按执行源做 L1 语法 + L2 绑定校验（缺表时刷新一次快照再判）。"""
    return check_sql(
        sql,
        dialect=task_source_dialect(engine, source_id),
        schema=task_source_schema(engine, source_id),
        refresh_schema=task_source_schema_refresh(engine, source_id),
    )


def task_sql_syntax_error(engine: Any, sql: str, source_id: str = "") -> str | None:
    """校验不通过时返回给人看的错误说明；通过返回 None（兼容旧调用名）。"""
    result = check_task_sql(engine, sql, source_id)
    return None if result.ok else result.describe()


def task_sql_error_code(result: SqlCheckResult) -> str:
    """运行结果里的 error_code：语法错误与绑定错误分开，便于前端/日志区分。"""
    binding = any(
        d.severity == "error" and d.code != "SQL_SYNTAX"
        for d in result.diagnostics
    )
    return "TASK_SQL_BINDING_ERROR" if binding else "TASK_SQL_SYNTAX_ERROR"


def run_sql_task(engine: Any, sql: str, *, source_id: str = "",
                 question: str = "") -> dict[str, Any]:
    """执行一条只读 SQL 任务 SQL，返回工作流步骤要的轻量结果。

    返回 `{"status": "ok"|"error", "rows": int, "error": str, "elapsed_ms": int}`。
    blocked / timeout 都归为 error——工作流一步被守门拦下就该停下，
    否则后续步骤会基于错误的前提继续跑。
    进入引擎前先过 L1 语法 + L2 绑定校验：不通过就不连库，直接作为该步失败原因。
    """
    check = check_task_sql(engine, sql, source_id)
    if not check.ok:
        return {
            "status": "error",
            "rows": 0,
            "error": check.describe(),
            "elapsed_ms": 0,
        }
    return engine.run_task_sql(sql, source_id=source_id, question=question)
