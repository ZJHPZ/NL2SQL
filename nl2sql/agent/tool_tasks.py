"""项目与任务工具（M7）：让智能体看见「当前项目」，并能创建/修改 SQL 任务。

设计边界（与 M7 立项时用户拍板一致）
------------------------------------
* **任务写的是项目任务库，不是业务数据源**：task.create / task.update
  只改 `<项目>/state/tasks.db`；业务库依旧只读。
* 任务**不自动执行**：什么时候跑由用户点按钮决定（`task.run` 在 Web 层，
  不在 agent 工具里）。这里只负责"生成/修改 SQL 资产"。
* **AI 修改必须留痕**：`task.update` 改 SQL 时自动追加
  `-- ai修改，YYYY-MM-DD HH:MM` 注释，并生成新版本（版本历史可回看）。
* 工具依赖全部来自 `ToolContext`，与其它内置工具同一套纪律
  （run 不抛异常、失败信息可行动、不 import 核心私有模块）。
"""
from __future__ import annotations

from typing import Any

from ..contracts.tool import ToolContext, ToolResult, ToolSpec
from ..errors import TaskError
from ..tasks import stamp_ai_comment

__all__ = [
    "ProjectInfoTool",
    "ProjectListTool",
    "ProjectCreateTool",
    "ProjectDeleteTool",
    "TaskListTool",
    "TaskGetTool",
    "TaskCreateTool",
    "TaskUpdateTool",
    "build_task_tools",
    "task_tool_classes",
]


def _resource(ctx: ToolContext, name: str, capability: str
              ) -> tuple[Any, ToolResult | None]:
    """取资源；缺失/未授权时返回**可行动的失败结果**，而不是抛异常。

    工具契约要求 `run` 不抛异常（异常会打断 agent 循环）；资源没装配是
    运行时问题，但要如实告诉模型"不是你的调用错"，别让它反复重试。
    """
    try:
        value = ctx.get(name, capability)
    except (PermissionError, KeyError) as exc:
        return None, ToolResult(
            ok=False, error=f"资源不可用：{exc}",
            hint="这是运行时装配问题，不是你的调用问题",
        )
    if value is None:
        return None, ToolResult(
            ok=False, error="资源未装配",
            hint="这是运行时装配问题，不是你的调用问题",
        )
    return value, None


def _source_dialect(ctx: ToolContext, source_id: str) -> str | None:
    """取任务绑定源的适配器方言（运行时由引擎按 source_dialects 注入）。

    拿不到（旧装配/测试）返回 None → 按通用语法解析；未知方言（jdbc）由
    sqlcheck 自行跳过，不会误杀。工具只通过已授予的 task.write 能力取资源。
    """
    try:
        mapping = ctx.get("source_dialects", "task.write")
    except (PermissionError, KeyError):
        return None
    if not isinstance(mapping, dict):
        return None
    return mapping.get(source_id or "") or mapping.get("") or None


def _schema_bundle(ctx: ToolContext, source_id: str):
    """取任务源的快照表结构 + 缺表刷新回调（运行时由引擎注入）。

    资源缺失（旧装配/测试）返回 (None, None) → 只做 L1 语法解析；
    取结构失败也返回 None（失败开放，不因基础设施挡 AI 保存）。
    """
    schema = None
    refresh = None
    try:
        fn = ctx.get("source_schemas", "task.write")
    except (PermissionError, KeyError):
        fn = None
    if callable(fn):
        try:
            schema = fn(source_id or None)
        except Exception:  # noqa: BLE001 - 失败开放：跳过 L2
            schema = None
    try:
        rfn = ctx.get("source_schema_refresh", "task.write")
    except (PermissionError, KeyError):
        rfn = None
    if callable(rfn):
        def _refresh():
            return rfn(source_id or None)

        refresh = _refresh
    return schema, refresh


class ProjectInfoTool:
    spec = ToolSpec(
        name="project.info",
        description=(
            "查看当前项目的信息：项目名、描述、数据源列表、任务数量与任务清单。"
            "**当用户提到「这个项目」「当前项目」「我有哪些任务」，或你准备"
            "创建/修改任务之前，先调用它确认项目上下文**，不要凭空猜测。"
        ),
        params={"type": "object", "properties": {}, "required": []},
        requires=("project.read",),
        kind="none",
    )

    def __init__(self, deps: Any) -> None:
        self._deps = deps

    def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        info, err = _resource(ctx, "project_info", "project.read")
        if err is not None:
            return err
        data = info() if callable(info) else info
        return ToolResult(ok=True, data=data)


def _project_manager(ctx: ToolContext) -> tuple[Any, ToolResult | None]:
    """取跨项目管理回调（Web 层注入）。缺失时返回可行动的失败结果。"""
    mgr = ctx.maybe("project_manager")
    if mgr is None:
        return None, ToolResult(
            ok=False, error="项目增删功能未启用",
            hint="当前运行环境没有装配项目管理能力；创建/删除项目请改用界面",
        )
    return mgr, None


class ProjectListTool:
    """列出工作区里的所有项目（含默认项目），让模型知道有哪些项目可选。"""

    spec = ToolSpec(
        name="project.list",
        description=(
            "列出工作区里的所有项目（id、名称、描述、数据源数量、任务数量）。"
            "用户问「我有哪些项目」「项目列表」时调用它；"
            "创建/删除项目前也应先调用它确认现状，避免重复创建。"
        ),
        params={"type": "object", "properties": {}, "required": []},
        requires=("project.read",),
        kind="none",
    )

    def __init__(self, deps: Any) -> None:
        self._deps = deps

    def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        mgr, err = _project_manager(ctx)
        if err is not None:
            return err
        try:
            data = mgr("list")
        except Exception as exc:  # noqa: BLE001 - 工具不抛异常
            return ToolResult(ok=False, error=f"读取项目列表失败：{exc}",
                              hint="检查项目中心是否可用")
        return ToolResult(ok=True, data=data)


class ProjectCreateTool:
    """按用户指令创建一个新项目（写项目定义文件，不自动配数据源）。"""

    spec = ToolSpec(
        name="project.create",
        description=(
            "创建一个新项目（工作区）。用户说「新建/创建一个项目叫 XX」时调用它。"
            "**创建前必须先跟用户确认数据源**：连 MySQL/Postgres 还是 SQLite，"
            "以及必要的连接信息；拿到确认后再调用本工具。"
            "项目刚创建时引擎可能尚未就绪（还没配数据源），这属正常。"
        ),
        params={
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "项目名称（必填，简短）"},
                "description": {"type": "string", "description": "项目描述（可选）"},
                "project_id": {
                    "type": "string",
                    "description": "项目 id（可选；不填则按名称自动生成。"
                                   "只允许小写字母开头，后接小写字母/数字/_/-）",
                },
            },
            "required": ["name"],
        },
        requires=("project.write",),
        kind="write",
        requires_approval=False,
    )

    def __init__(self, deps: Any) -> None:
        self._deps = deps

    def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        mgr, err = _project_manager(ctx)
        if err is not None:
            return err
        name = str(args.get("name") or "").strip()
        if not name:
            return ToolResult(ok=False, error="缺少参数 name",
                              hint="提供项目名称，例如「销售分析」")
        try:
            data = mgr("create", name=name,
                       description=str(args.get("description") or "").strip(),
                       project_id=str(args.get("project_id") or "").strip())
        except Exception as exc:  # noqa: BLE001 - 工具不抛异常
            return ToolResult(ok=False, error=f"创建项目失败：{exc}",
                              hint="项目 id 需小写字母开头；若重名请换一个名字")
        return ToolResult(ok=True, data=data)


class ProjectDeleteTool:
    """删除一个项目（危险操作，模型须先向用户二次确认）。"""

    spec = ToolSpec(
        name="project.delete",
        description=(
            "删除一个项目（连同它的数据源配置与任务库）。"
            "**这是危险操作：调用前必须明确告诉用户要删哪个项目，并得到确认**。"
            "默认项目（default）不能删除；不要凭猜测删除。"
            "系统会拦截首次调用并要求用户回复一次性确认码；"
            "只有用户明确回复确认码后，才可再次调用本工具完成删除。"
        ),
        params={
            "type": "object",
            "properties": {
                "project_id": {"type": "string", "description": "要删除的项目 id（必填）"},
            },
            "required": ["project_id"],
        },
        requires=("project.write",),
        kind="write",
        # 代码级审批：AgentCore 会拦截首次调用并生成一次性确认码，
        # 必须由用户在本轮输入中回复确认码后才会真正执行。
        requires_approval=True,
    )

    def __init__(self, deps: Any) -> None:
        self._deps = deps

    def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        mgr, err = _project_manager(ctx)
        if err is not None:
            return err
        project_id = str(args.get("project_id") or "").strip()
        if not project_id:
            return ToolResult(ok=False, error="缺少参数 project_id",
                              hint="先调用 project.list 拿项目 id")
        try:
            data = mgr("delete", project_id=project_id)
        except Exception as exc:  # noqa: BLE001 - 工具不抛异常
            return ToolResult(ok=False, error=f"删除项目失败：{exc}",
                              hint="默认项目不能删除；先 project.list 确认 id 是否正确")
        return ToolResult(ok=True, data=data)


class TaskListTool:
    spec = ToolSpec(
        name="task.list",
        description=(
            "列出当前项目的 SQL 任务（任务 id、名称、版本、最近修改与执行状态）。"
            "用户问「我有哪些任务」「最近改了什么任务」时调用它。"
            "需要看某条任务的具体 SQL 时再调用 task.get。"
        ),
        params={
            "type": "object",
            "properties": {
                "limit": {"type": "integer",
                          "description": "最多返回几条，默认 20"},
            },
            "required": [],
        },
        requires=("task.read",),
        kind="none",
    )

    def __init__(self, deps: Any) -> None:
        self._deps = deps

    def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        store, err = _resource(ctx, "task_store", "task.read")
        if err is not None:
            return err
        try:
            limit = int(args.get("limit") or 20)
        except (TypeError, ValueError):
            limit = 20
        limit = max(1, min(limit, 100))
        tasks = store.list()[:limit]
        return ToolResult(ok=True, data={
            "total": store.count(),
            "tasks": [
                {
                    "task_id": t.task_id,
                    "name": t.name,
                    "revision": t.revision,
                    "enabled": t.enabled,
                    "updated_at": t.updated_at,
                    "last_run_at": t.last_run_at,
                    "last_status": t.last_status,
                }
                for t in tasks
            ],
        })


class TaskGetTool:
    spec = ToolSpec(
        name="task.get",
        description=(
            "读取一条 SQL 任务的完整内容（含当前 SQL、版本号、说明）以及最近的"
            "版本历史（谁改的、什么时候、备注）。"
            "**修改任务前必须先 task.get 读到当前 SQL**，不要凭记忆改。"
        ),
        params={
            "type": "object",
            "properties": {
                "task_id": {"type": "string", "description": "任务 id"},
            },
            "required": ["task_id"],
        },
        requires=("task.read",),
        kind="none",
    )

    def __init__(self, deps: Any) -> None:
        self._deps = deps

    def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        store, err = _resource(ctx, "task_store", "task.read")
        if err is not None:
            return err
        task_id = str(args.get("task_id") or "").strip()
        if not task_id:
            return ToolResult(ok=False, error="缺少参数 task_id",
                              hint="先调用 task.list 拿任务 id")
        task = store.get(task_id)
        if task is None:
            names = [t.name for t in store.list()[:8]]
            return ToolResult(
                ok=False, error=f"任务不存在: {task_id}",
                hint="先调用 task.list 查看有哪些任务",
                candidates=names,
            )
        revisions = [
            {
                "revision": r.revision,
                "author": r.author,
                "is_ai": r.is_ai,
                "note": r.note,
                "created_at": r.created_at,
            }
            for r in store.revisions(task_id)[:8]
        ]
        data = task.to_dict()
        data["revisions"] = revisions
        return ToolResult(ok=True, data=data)


class TaskCreateTool:
    spec = ToolSpec(
        name="task.create",
        description=(
            "把一条 **只读** SQL 保存成当前项目的任务。"
            "用户说「帮我创建一个查询…的任务」「把这个查询存成任务」时调用它。"
            "SQL 必须是单条 SELECT / WITH / EXPLAIN；任务只是保存 SQL 供用户"
            "之后手动执行，**不会自动运行，也不会写业务数据**。"
            "创建后把 task_id 告诉用户。"
        ),
        params={
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "任务名称（必填，简短）"},
                "sql": {"type": "string", "description": "单条只读 SQL"},
                "description": {"type": "string",
                                "description": "任务说明（可选）"},
                "tags": {"type": "array", "items": {"type": "string"},
                         "description": "标签（可选）"},
            },
            "required": ["name", "sql"],
        },
        requires=("task.write",),
        kind="write",
        requires_approval=False,
    )

    def __init__(self, deps: Any) -> None:
        self._deps = deps

    def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        store, err = _resource(ctx, "task_store", "task.write")
        if err is not None:
            return err
        try:
            source_id = str(getattr(ctx, "source_id", "") or "")
            schema, schema_refresh = _schema_bundle(ctx, source_id)
            task = store.create(
                str(args.get("name") or ""),
                str(args.get("sql") or ""),
                description=str(args.get("description") or ""),
                tags=tuple(str(t) for t in (args.get("tags") or [])),
                source_id=source_id,
                author="ai",
                note="AI 创建任务",
                dialect=_source_dialect(ctx, source_id),
                schema=schema,
                schema_refresh=schema_refresh,
            )
        except TaskError as exc:
            return ToolResult(ok=False, error=str(exc),
                              hint="任务只允许单条只读 SQL；请改完再试")
        except Exception as exc:  # noqa: BLE001 - 工具不抛异常
            return ToolResult(ok=False, error=f"创建任务失败：{exc}",
                              hint="检查任务库是否可写")
        return ToolResult(ok=True, data={
            "task_id": task.task_id,
            "name": task.name,
            "revision": task.revision,
            "note": "任务已保存，不会自动执行；由用户在任务面板手动运行",
        })


class TaskUpdateTool:
    spec = ToolSpec(
        name="task.update",
        description=(
            "修改一条已有任务的 SQL（或名称/说明），生成新版本。"
            "用户说「把任务 X 里的某段逻辑改成…」「这个任务再加一个筛选条件」时，"
            "**先用 task.get 读到当前 SQL**，改好后调用本工具；"
            "SQL 修改会自动追加 `-- ai修改，时间` 注释并记入版本历史。"
            "只有只读 SQL 才能保存；任务不会自动执行。"
        ),
        params={
            "type": "object",
            "properties": {
                "task_id": {"type": "string", "description": "任务 id（必填）"},
                "sql": {"type": "string",
                        "description": "修改后的完整单条只读 SQL（可选）"},
                "name": {"type": "string", "description": "新任务名（可选）"},
                "description": {"type": "string", "description": "新说明（可选）"},
                "note": {"type": "string",
                         "description": "这次修改的备注（可选，写清改了什么）"},
            },
            "required": ["task_id"],
        },
        requires=("task.write",),
        kind="write",
        requires_approval=False,
    )

    def __init__(self, deps: Any) -> None:
        self._deps = deps

    def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        store, err = _resource(ctx, "task_store", "task.write")
        if err is not None:
            return err
        task_id = str(args.get("task_id") or "").strip()
        if not task_id:
            return ToolResult(ok=False, error="缺少参数 task_id",
                              hint="先调用 task.list 拿任务 id")
        current = store.get(task_id)
        if current is None:
            names = [t.name for t in store.list()[:8]]
            return ToolResult(ok=False, error=f"任务不存在: {task_id}",
                              hint="先调用 task.list 查看有哪些任务",
                              candidates=names)
        raw_sql = args.get("sql")
        kwargs: dict[str, Any] = {}
        note = str(args.get("note") or "").strip()
        if raw_sql is not None and str(raw_sql).strip():
            # AI 修改留痕：注释追加在 SQL 末尾（版本历史里也能看到 note）。
            kwargs["sql"] = stamp_ai_comment(str(raw_sql), summary=note)
            kwargs["note"] = note or "AI 修改 SQL"
            kwargs["author"] = "ai"
        if args.get("name") is not None:
            kwargs["name"] = str(args.get("name") or "")
        if args.get("description") is not None:
            kwargs["description"] = str(args.get("description") or "")
        if not kwargs:
            return ToolResult(
                ok=False, error="没有可更新的内容",
                hint="至少提供 sql / name / description 之一",
            )
        kwargs.setdefault("author", "ai")
        kwargs.setdefault("note", note or "AI 修改任务")
        if not current.source_id and getattr(ctx, "source_id", ""):
            kwargs.setdefault("source_id", str(ctx.source_id))
        effective_source = str(
            kwargs.get("source_id") or current.source_id
            or getattr(ctx, "source_id", "") or ""
        )
        kwargs["dialect"] = _source_dialect(ctx, effective_source)
        schema, schema_refresh = _schema_bundle(ctx, effective_source)
        kwargs["schema"] = schema
        kwargs["schema_refresh"] = schema_refresh
        try:
            task = store.update(task_id, **kwargs)
        except TaskError as exc:
            return ToolResult(ok=False, error=str(exc),
                              hint="任务只允许单条只读 SQL；请改完再试")
        except Exception as exc:  # noqa: BLE001 - 工具不抛异常
            return ToolResult(ok=False, error=f"更新任务失败：{exc}",
                              hint="检查任务库是否可写")
        return ToolResult(ok=True, data={
            "task_id": task.task_id,
            "name": task.name,
            "revision": task.revision,
            "sql": task.sql,
            "note": "新版本已保存；任务不会自动执行，由用户手动运行",
        })


def task_tool_classes() -> tuple[type, ...]:
    """任务/项目工具类集合（不实例化即可枚举规格，供管理界面用）。"""
    return (
        ProjectInfoTool,
        ProjectListTool,
        ProjectCreateTool,
        ProjectDeleteTool,
        TaskListTool,
        TaskGetTool,
        TaskCreateTool,
        TaskUpdateTool,
    )


def build_task_tools(deps: Any) -> list[Any]:
    """按装配情况返回可用的任务/项目工具实例。

    * 没有 `task_store` → 任务工具一个都不注册（与 skill.load 的条件注册同一原则：
      留一个只会回"未装配"的工具，等于让模型白花一步）；
    * 没有 `project_info` → 不注册 project.info；
    * 没有 `project_manager` → 不注册 project.list/create/delete。
    """
    tools: list[Any] = []
    if getattr(deps, "project_info", None) is not None:
        tools.append(ProjectInfoTool(deps))
    if getattr(deps, "project_manager", None) is not None:
        tools.extend([
            ProjectListTool(deps),
            ProjectCreateTool(deps),
            ProjectDeleteTool(deps),
        ])
    if getattr(deps, "task_store", None) is not None:
        tools.extend([
            TaskListTool(deps),
            TaskGetTool(deps),
            TaskCreateTool(deps),
            TaskUpdateTool(deps),
        ])
    return tools
