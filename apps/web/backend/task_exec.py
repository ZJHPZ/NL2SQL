"""任务执行入口（薄壳）。

执行逻辑已经下沉到门面：

* `NL2SQL.execute_sql()` —— 守门 → LIMIT → 执行 → 截断判定 → 缓存；
* `NL2SQL.run_task_sql()` —— 把上面的结果压成调度器要的四元组。

保留本模块只是为了让 `workflow_scheduler` 与 `routers.tasks` 有一个稳定的
import 路径（调度线程不应反向 import 路由，否则模块成环）。**这里不再有
任何业务逻辑，也不允许摸 `engine._agent` 之类的私有属性**。

边界：本模块只执行**只读 SQL**；写入任务走受控写链路（write_runner +
预演凭据），永远不经过这里。
"""
from __future__ import annotations

from typing import Any


def run_sql_task(engine: Any, sql: str, *, source_id: str = "",
                 question: str = "") -> dict[str, Any]:
    """执行一条只读 SQL 任务 SQL，返回工作流步骤要的轻量结果。

    返回 `{"status": "ok"|"error", "rows": int, "error": str, "elapsed_ms": int}`。
    blocked / timeout 都归为 error——工作流一步被守门拦下就该停下，
    否则后续步骤会基于错误的前提继续跑。
    """
    return engine.run_task_sql(sql, source_id=source_id, question=question)