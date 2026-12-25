"""请求 / 响应模型。

设计原则：**响应形状由 `QueryOutcome` 决定，不在这里重新发明**。
后端的 status/notes/suggestions/candidates 等字段本身就是为界面准备的，
这一层只做 JSON 安全的转换。
"""
from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from nl2sql.timeanchor import InvalidTimeAnchor, normalize_now


def _must_not_be_blank(v: str) -> str:
    """拒绝纯空白输入。

    只靠 `min_length=1` 不够——`"   "` 长度是 3，能通过长度校验，
    但业务上等同于空输入，会一路走到规划器才失败。
    界面虽然禁用了按钮，但**接口必须自己守住**，
    否则任何脚本调用都能绕过。
    """
    if not v or not v.strip():
        raise ValueError("不能为空或纯空白")
    return v.strip()


def _clean_now(v: str | None) -> str | None:
    """时间锚点只接受 ISO 日期（可带时间），规范化成 YYYY-MM-DD。

    非法值直接 422，**不再静默当成没填**——否则「上个月」会被悄悄
    当成没有时间条件，答成全时段。
    """
    try:
        return normalize_now(v)
    except InvalidTimeAnchor as exc:
        raise ValueError(str(exc)) from None


# --------------------------------------------------------------- 请求
class QueryRequest(BaseModel):
    question: str = Field(..., min_length=1, max_length=2000)
    source_id: str | None = None
    now: str | None = Field(
        default=None,
        description="相对时间锚点（ISO 日期）。留空用配置值；显式传入可保证可复现",
    )
    use_cache: bool | None = None
    session_id: str | None = Field(
        default=None,
        description=(
            "会话标识。**agent 模式下必须带上**，否则多轮上下文（尤其澄清）会断。"
            "首次提问留空，服务端会生成并在 notes 里回传。"
        ),
    )

    _v_question = field_validator("question")(_must_not_be_blank)
    _v_now = field_validator("now")(_clean_now)


class ExecuteRequest(BaseModel):
    """手写 SQL 执行。

    **必须走 guard**——这是安全边界，不是便利接口。
    若允许直接执行，界面就成了绕过只读与 LIMIT 的旁路。
    """

    sql: str = Field(..., min_length=1, max_length=20000)
    source_id: str | None = None
    plan_fingerprint: str | None = None

    _v_sql = field_validator("sql")(_must_not_be_blank)


class SnapshotRequest(BaseModel):
    source_id: str | None = None
    force: bool = False


class KnowledgeUpsertRequest(BaseModel):
    key: str | None = None
    type: Literal["schema", "business", "sql_pair", "correction"] = "business"
    title: str = ""
    body: str = ""
    source_id: str | None = None
    tags: list[str] = Field(default_factory=list)
    note: str = ""


class KnowledgeToggleRequest(BaseModel):
    enabled: bool


class KnowledgeTestRequest(BaseModel):
    text: str = Field(..., min_length=1, max_length=2000)
    source_id: str | None = None
    top_k: int = 8


class CacheRefreshRequest(BaseModel):
    source_id: str | None = None


# --------------------------------------------------------------- 响应
class ResultPayload(BaseModel):
    columns: list[str] = Field(default_factory=list)
    rows: list[list[Any]] = Field(default_factory=list)
    row_count: int = 0
    truncated: bool = False
    elapsed_ms: int = 0
    data_time: str | None = None
    cached: bool = False
    warnings: list[str] = Field(default_factory=list)


class QueryResponse(BaseModel):
    """与 `QueryOutcome` 一一对应。形态刻意保持扁平，便于前端直接渲染。"""

    status: str
    question: str
    source_id: str
    sql: str | None = None
    result: ResultPayload | None = None

    error_code: str | None = None
    message: str | None = None
    suggestions: list[str] = Field(default_factory=list)
    candidates: list[str] = Field(default_factory=list)
    applied_filters: list[str] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)

    plan_fingerprint: str | None = None
    cached: bool = False
    elapsed_ms: int = 0
    data_time: str | None = None
    trace: dict[str, int] = Field(default_factory=dict)

    # 供界面区分成功 / 可挽救 / 失败三态，避免前端自己推断
    ok: bool = False
    planner_mode: str = ""
    # 本轮所属会话。**界面必须把它存下来并在下一轮带上**——
    # agent 的澄清是多轮的，丢了它上下文就断了。首次为空，服务端返回后需记住。
    session_id: str | None = None
    # agent 的散文回答（含真实数字）。结果表在 `result` 里，两者互补：
    # 散文给结论，表格给可排序/可导出的明细。
    answer: str | None = None


class InfoResponse(BaseModel):
    """启动自检信息。界面用它决定展示哪些能力（如规划器选择器）。"""

    version: str
    planner_mode: str
    llm_available: bool
    llm_model: str = ""
    # 模型厂商与端点。让「智能体与模型」面板能如实展示 .env 里接的到底是什么，
    # 而不只是一个孤零零的模型名。
    llm_vendor: str = ""
    llm_base_url: str = ""
    sources: list[str] = Field(default_factory=list)
    default_source: str | None = None
    capabilities: dict[str, Any] = Field(default_factory=dict)
    safety: dict[str, Any] = Field(default_factory=dict)
    cache: dict[str, Any] = Field(default_factory=dict)
    knowledge: dict[str, Any] = Field(default_factory=dict)
    snapshot: dict[str, Any] = Field(default_factory=dict)
    # 语义层来源与可移植性（用 dbt metrics.yml 时有话要说：
    # 哪些指标在 dbt 里没有等价物、有多少能拿回 dbt 跑）
    semantic: dict[str, Any] = Field(default_factory=dict)
    # 智能体执行器：名字、要的是什么、有没有降级、图结构。
    # 用户有权知道"这句话是我自己循环跑的，还是 LangGraph 跑的"。
    runtime: dict[str, Any] = Field(default_factory=dict)
    # 引擎是否装配成功。**失败时 /api/info 仍然返回 200**——
    # 界面要能显示"为什么没起来"，而不是拿一个 503 干瞪眼。
    engine_ready: bool = True
    startup_warnings: list[str] = Field(default_factory=list)


class TableInfo(BaseModel):
    name: str
    comment: str = ""
    row_estimate: int | None = None
    column_count: int = 0
    columns: list[dict[str, Any]] = Field(default_factory=list)
    foreign_keys: list[list[str]] = Field(default_factory=list)


class KnowledgeItem(BaseModel):
    key: str
    type: str
    title: str
    body: str
    source_id: str | None = None
    tags: list[str] = Field(default_factory=list)
    enabled: bool = True
    origin: str = "user"
    source_ref: str = ""
    version: int = 1
    created_at: str = ""
    updated_at: str = ""


class KnowledgeHit(BaseModel):
    key: str
    type: str
    title: str
    body: str
    score: float
    why: str = ""


class HistoryItem(BaseModel):
    id: str
    source_id: str
    question: str
    sql: str = ""
    status: str
    row_count: int = 0
    elapsed_ms: int = 0
    created_at: str = ""
    error_code: str | None = None
    error_message: str | None = None
    plan_fingerprint: str = ""
    meta: dict[str, Any] = Field(default_factory=dict)


class ErrorResponse(BaseModel):
    error: str
    detail: str = ""


# --------------------------------------------------------------- 项目（M7）
class ProjectCreateRequest(BaseModel):
    """新建项目。`id` 可省略，服务端从名称生成稳定 slug。"""

    id: str | None = Field(
        default=None,
        description="项目 id（小写字母开头，可含数字/_/-）。省略则从名称生成",
    )
    name: str = Field(default="", max_length=80)
    description: str = Field(default="", max_length=500)
    semantic: Literal["none", "dbt", "auto", "golden"] = "none"
    metrics_path: str = Field(default="", max_length=500)

    _v_name = field_validator("name")(_must_not_be_blank)


class DataWriteSettings(BaseModel):
    """项目受控写设置：默认关闭；source_id 指写入目标数据源；上限按行数。"""

    enabled: bool = False
    source_id: str = Field(default="", max_length=64)
    max_affected: int = Field(default=100, ge=1, le=1000)


class ProjectUpdateRequest(BaseModel):
    name: str | None = Field(default=None, max_length=80)
    description: str | None = Field(default=None, max_length=500)
    semantic: Literal["none", "dbt", "auto", "golden"] | None = None
    metrics_path: str | None = Field(default=None, max_length=500)
    planner: str | None = None
    runtime: str | None = None
    data_write: DataWriteSettings | None = None


class SourceRequest(BaseModel):
    """新增/修改数据源，也用于「测试连接」。

    `password` 只用于写入项目 secrets（或测试时临时使用），**永不回传**。
    """

    source_id: str = Field(default="", max_length=32)
    adapter: Literal["sqlite", "mysql", "postgres", "jdbc"]
    label: str = Field(default="", max_length=80)
    path: str | None = Field(default=None, max_length=1000)
    host: str | None = Field(default=None, max_length=200)
    port: int | None = None
    user: str | None = Field(default=None, max_length=200)
    database: str | None = Field(default=None, max_length=200)
    charset: str | None = Field(default=None, max_length=32)
    password: str | None = Field(
        default=None,
        description="口令（可选）。保存时写入项目 secrets.json；不回传",
    )
    credential_ref: str | None = Field(default=None, max_length=120)
    jdbc_url: str | None = Field(default=None, max_length=1000)
    driver_class: str | None = Field(default=None, max_length=200)
    jar_paths: list[str] = Field(default_factory=list)
    read_only: bool = True


class DriverDownloadRequest(BaseModel):
    kind: str = Field(..., min_length=1, max_length=32)


# --------------------------------------------------------------- 任务（M7）
class TaskCreateRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=80)
    sql: str = Field(..., min_length=1, max_length=20000)
    description: str = Field(default="", max_length=1000)
    tags: list[str] = Field(default_factory=list)
    source_id: str | None = None
    folder: str = Field(default="", max_length=200, description="任务所在文件夹路径")
    kind: Literal["sql", "pyspark", "write", "workflow", "sync"] = Field(
        default="sql",
        description=("任务类型：sql 只读可运行；pyspark 暂只保存代码；"
                     "write 受控写；workflow 工作流步骤 DAG；"
                     "sync 表级全量/增量同步"),
    )

    _v_name = field_validator("name")(_must_not_be_blank)
    _v_sql = field_validator("sql")(_must_not_be_blank)


class TaskUpdateRequest(BaseModel):
    name: str | None = Field(default=None, max_length=80)
    sql: str | None = Field(default=None, max_length=20000)
    description: str | None = Field(default=None, max_length=1000)
    tags: list[str] | None = None
    enabled: bool | None = None
    source_id: str | None = None
    folder: str | None = Field(default=None, max_length=200)
    kind: Literal["sql", "pyspark", "write", "workflow", "sync"] | None = None
    note: str = Field(default="", max_length=500)


class WorkflowScheduleUpdate(BaseModel):
    """工作流 cron 配置：5 段标准 cron（分 时 日 月 周）。"""

    cron: str = Field(default="", max_length=120,
                      description="5 段 cron，例如 0 2 * * *")
    enabled: bool = False


class TaskMoveRequest(BaseModel):
    folder: str = Field(default="", max_length=200)


class TaskFolderCreateRequest(BaseModel):
    path: str = Field(..., min_length=1, max_length=200)

    _v_path = field_validator("path")(_must_not_be_blank)


class TaskFolderRenameRequest(BaseModel):
    path: str = Field(..., min_length=1, max_length=200)
    new_path: str = Field(..., min_length=1, max_length=200)

    _v_path = field_validator("path")(_must_not_be_blank)
    _v_new = field_validator("new_path")(_must_not_be_blank)


class TaskRunRequest(BaseModel):
    source_id: str | None = None
    params: dict[str, Any] | None = Field(
        default=None,
        description="运行时参数：替换 SQL 里的 ${name} 占位符（如 ${bizdate}）",
    )
    bizdate: str | None = Field(
        default=None, description="业务日期 YYYY-MM-DD（${bizdate} 等内置变量），缺省今天",
    )


class WorkflowRunRequest(BaseModel):
    params: dict[str, Any] | None = Field(
        default=None, description="运行时参数：替换步骤 SQL 里的 ${name} 占位符",
    )
    bizdate: str | None = Field(
        default=None, description="业务日期 YYYY-MM-DD，缺省今天",
    )


class BackfillRequest(BaseModel):
    """补数：按业务日期区间逐日执行任务（Taier FillData 启发）。"""

    start_date: str = Field(..., min_length=10, max_length=10,
                            description="起始业务日期 YYYY-MM-DD")
    end_date: str = Field(..., min_length=10, max_length=10,
                          description="结束业务日期 YYYY-MM-DD（含）")
    params: dict[str, Any] | None = Field(
        default=None, description="自定义参数；每个业务日期自动注入 bizdate",
    )


# --------------------------------------------------------------- 受控写（P1）
class WriteDryRunRequest(BaseModel):
    """预演写：不传 source_id，一律用项目 data_write 里绑定的目标源。"""

    source_id: str | None = Field(
        default=None, description="保留字段；P1 只允许项目设置里的写入源",
    )


class WriteCommitRequest(BaseModel):
    """凭预演凭据提交。must confirm=True，避免误触。"""

    dry_run_id: str = Field(..., min_length=1, max_length=64)
    confirm: bool = Field(default=False, description="必须显式确认才提交")


# --------------------------------------------------------------- 原生同步（P1）
class SyncCommitRequest(BaseModel):
    """凭同步预演凭据提交；必须显式确认。"""

    preview_id: str = Field(..., min_length=1, max_length=64)
    confirm: bool = Field(default=False, description="必须显式确认才提交")
    params: dict[str, Any] | None = Field(
        default=None, description="运行时参数（filters/const 里的 ${name}）",
    )
    bizdate: str | None = None


class SyncExecRequest(BaseModel):
    """同步预演的可选请求体：传运行参数（filters 里的 ${bizdate} 等）。"""

    params: dict[str, Any] | None = None
    bizdate: str | None = None


# --------------------------------------------------- 响应模型（阶段 1 T1-3）
# 原则：**每个路由的响应形状在这里显式声明**，OpenAPI 才有可生成的类型；
# 但只覆盖顶层契约字段，实现细节键交给 extra="allow" 兜住——
# 契约的价值是"前端能生成类型"，不是把内部字段结构钉死。
# 不确定类型的字段用 `Any`：宁可弱类型，也不要写出会 500 的强类型。
class ApiModel(BaseModel):
    """统一响应基类：显式字段 + 允许额外字段。"""

    model_config = ConfigDict(extra="allow")


# ---------------------------------------------------------------- 查询 / 缓存
class HealthResponse(ApiModel):
    ok: bool
    planner_mode: str = ""
    startup_warnings: list[str] = Field(default_factory=list)
    connection: dict[str, Any] | None = None


class DdlResponse(ApiModel):
    ddl: str


class SnapshotResponse(ApiModel):
    source_id: str = ""
    fingerprint: str = ""
    captured_at: str = ""
    table_count: int = 0


class CacheStatsResponse(ApiModel):
    entries: int = 0
    rows_total: int = 0
    by_source: dict[str, int] = Field(default_factory=dict)


class CacheRefreshResponse(ApiModel):
    removed: int = 0


# -------------------------------------------------------------------- 知识库
class KnowledgeDeleteResponse(ApiModel):
    deleted: str


class KnowledgeHistoryItem(ApiModel):
    key: str
    version: int = 0
    title: str = ""
    body: str = ""
    changed_at: str = ""
    changed_by: str = ""
    note: str = ""


class KnowledgeFewShotItem(ApiModel):
    question: str
    sql: str


class KnowledgeReindexResponse(ApiModel):
    indexed: int = 0


class KnowledgeTestResponse(ApiModel):
    hits: list[KnowledgeHit] = Field(default_factory=list)


# ---------------------------------------------------------------- 管理 / 配置
class ToolToggleResponse(ApiModel):
    ok: bool = True
    name: str = ""
    enabled: bool = False
    disabled: list[str] = Field(default_factory=list)
    warning: str = ""
    restart_required: bool = False
    note: str = ""


class PluginToggleResponse(ApiModel):
    ok: bool = True
    name: str = ""
    enabled: bool = False
    plugins_enabled: list[str] = Field(default_factory=list)
    warning: str = ""
    note: str = ""


class ToolsResponse(ApiModel):
    tools: list[dict[str, Any]] = Field(default_factory=list)
    plugins: list[dict[str, Any]] = Field(default_factory=list)
    plugins_available: list[dict[str, Any]] = Field(default_factory=list)
    plugins_enabled: list[str] = Field(default_factory=list)
    plugins_allow_all: bool = False
    plugin_errors: list[str] = Field(default_factory=list)
    skills: list[dict[str, Any]] = Field(default_factory=list)
    skill_report: dict[str, Any] = Field(default_factory=dict)
    capabilities: list[dict[str, Any]] = Field(default_factory=list)
    disabled_tools: list[str] = Field(default_factory=list)
    safety: dict[str, Any] = Field(default_factory=dict)
    loop: dict[str, Any] = Field(default_factory=dict)
    planner_mode: str = ""
    version: str = ""


class StatsResponse(ApiModel):
    total: int = 0
    by_status: dict[str, int] = Field(default_factory=dict)
    success: int = 0
    clarify: int = 0
    failure: int = 0
    success_rate: float = 0.0
    failure_rate: float = 0.0
    cached: int = 0
    cached_rate: float = 0.0
    latency_ms: dict[str, float] = Field(default_factory=dict)
    tools: dict[str, Any] = Field(default_factory=dict)
    recent_failures: list[dict[str, Any]] = Field(default_factory=list)
    planner_mode: str = ""


class ConfigTextResponse(ApiModel):
    path: str = ""
    exists: bool = False
    text: str = ""


class CapabilitiesUpdateResponse(ApiModel):
    ok: bool = True
    capabilities: list[str] = Field(default_factory=list)
    notice: str = ""
    reload_required: bool = True
    reload_reason: str = ""


class LoopUpdateResponse(ApiModel):
    ok: bool = True
    loop: dict[str, Any] = Field(default_factory=dict)
    restart_required: bool = False


class ConfigWriteResponse(ApiModel):
    ok: bool = True
    path: str = ""
    applied: dict[str, Any] = Field(default_factory=dict)
    restart_required: bool = False
    note: str = ""


class ReloadResponse(ApiModel):
    ok: bool = True
    applied: dict[str, Any] = Field(default_factory=dict)
    tools: Any = None
    plugin_errors: list[str] = Field(default_factory=list)
    note: str = ""


# ---------------------------------------------------------------------- 项目
class SourceOut(ApiModel):
    source_id: str
    adapter: str = ""
    label: str = ""
    path: str = ""
    host: str = ""
    port: int = 0
    user: str = ""
    database: str = ""
    has_password: bool = False
    driver_class: str = ""
    jdbc_url: str = ""
    jar_paths: list[str] = Field(default_factory=list)


class ProjectDetail(ApiModel):
    id: str
    name: str = ""
    description: str = ""
    semantic: str = "none"
    metrics_path: str = ""
    sources: list[SourceOut] = Field(default_factory=list)
    data_write: dict[str, Any] = Field(default_factory=dict)
    created_at: str = ""
    updated_at: str = ""
    is_default: bool = False
    engine_ready: bool = False
    engine_error: str = ""
    warnings: list[str] = Field(default_factory=list)
    task_count: int = 0
    tasks_enabled: bool = False


class ProjectListItem(ApiModel):
    id: str
    name: str = ""
    description: str = ""
    semantic: str = "none"
    metrics_path: str = ""
    sources: list[str] = Field(default_factory=list)
    is_default: bool = False
    task_count: int = 0
    tasks_enabled: bool = False


class ProjectListResponse(ApiModel):
    default_project_id: str
    projects: list[ProjectListItem] = Field(default_factory=list)


class OkResponse(ApiModel):
    ok: bool = True


class SourceTestResponse(ApiModel):
    ok: bool
    message: str = ""
    dialect: str = ""
    elapsed_ms: int = 0
    tables: list[dict[str, Any]] = Field(default_factory=list)


class SourceTablesResponse(ApiModel):
    source_id: str
    tables: list[dict[str, Any]] = Field(default_factory=list)
    truncated: bool = False


class SnapshotRefreshResponse(ApiModel):
    table_count: int = 0
    fingerprint: str = ""
    warnings: list[str] = Field(default_factory=list)


class JdbcDriversResponse(ApiModel):
    drivers: list[dict[str, Any]] = Field(default_factory=list)


class JdbcDownloadResponse(ApiModel):
    ok: bool = True
    path: str = ""


# ---------------------------------------------------------------------- 任务
class TaskSummary(ApiModel):
    task_id: str
    project_id: str = ""
    source_id: str = ""
    folder: str = ""
    kind: str = "sql"
    name: str = ""
    description: str = ""
    sql: str = ""
    revision: int = 0
    enabled: bool = True
    tags: list[str] = Field(default_factory=list)
    created_by: str = ""
    updated_by: str = ""
    created_at: str = ""
    updated_at: str = ""
    last_run_at: str = ""
    last_status: str = ""
    sql_preview: str = ""
    status: str = ""


class TaskRevisionOut(ApiModel):
    task_id: str
    revision: int = 0
    source_id: str = ""
    name: str = ""
    description: str = ""
    sql: str = ""
    note: str = ""
    author: str = ""
    is_ai: bool = False
    created_at: str = ""


class TaskListResponse(ApiModel):
    project_id: str
    tasks: list[TaskSummary] = Field(default_factory=list)
    total: int = 0


class TaskCreateResponse(ApiModel):
    task: TaskSummary
    revision: int = 0


class TaskDetailResponse(ApiModel):
    task: TaskSummary
    revisions: list[TaskRevisionOut] = Field(default_factory=list)


class TaskMoveResponse(ApiModel):
    task: TaskSummary


class TaskFolderListResponse(ApiModel):
    project_id: str
    folders: list[dict[str, Any]] = Field(default_factory=list)
    defaults: list[str] = Field(default_factory=list)


class TaskFolderCreateResponse(ApiModel):
    folder: dict[str, Any] = Field(default_factory=dict)


class TaskFolderRenameResponse(ApiModel):
    ok: bool = True
    folder: dict[str, Any] = Field(default_factory=dict)
    folders: list[dict[str, Any]] = Field(default_factory=list)


class TaskFolderDeleteResponse(ApiModel):
    ok: bool = True
    removed: Any = None
    folders: list[dict[str, Any]] = Field(default_factory=list)


class TaskRevisionsResponse(ApiModel):
    task_id: str
    current_revision: int = 0
    revisions: list[TaskRevisionOut] = Field(default_factory=list)


class TaskRestoreResponse(ApiModel):
    task: TaskSummary
    revision: int = 0
    restored_from: int = 0


class TaskRunResponse(QueryResponse):
    """任务执行：查询结果 + 任务快照。"""

    task: TaskSummary


class WorkflowStartResponse(ApiModel):
    status: str = "running"
    run: dict[str, Any] = Field(default_factory=dict)
    task: TaskSummary | None = None


class BackfillResponse(ApiModel):
    backfill: dict[str, Any] = Field(default_factory=dict)
    task: TaskSummary | None = None


class BackfillListResponse(ApiModel):
    task_id: str
    backfills: list[dict[str, Any]] = Field(default_factory=list)


class WorkflowRunsResponse(ApiModel):
    task_id: str
    running: bool = False
    running_run_id: str = ""
    runs: list[dict[str, Any]] = Field(default_factory=list)


class WorkflowRunDetailResponse(ApiModel):
    run: dict[str, Any] = Field(default_factory=dict)
    task: TaskSummary | None = None


class WorkflowScheduleResponse(ApiModel):
    task_id: str
    cron: str = ""
    enabled: bool = False
    next_run_at: str = ""
    last_run_at: str = ""
    running: bool = False
    running_run_id: str = ""


class WriteDryRunResponse(ApiModel):
    status: str = ""
    dry_run_id: str = ""
    expires_at: str = ""
    rows: Any = None
    before: Any = None
    after: Any = None
    kind: str = ""
    table: str = ""
    sql: str = ""
    audit_id: Any = None
    task: TaskSummary | None = None
    max_affected: Any = None


class WriteCommitResponse(ApiModel):
    status: str = ""
    rows: Any = None
    kind: str = ""
    table: str = ""
    before: Any = None
    audit_id: Any = None
    task: TaskSummary | None = None


class WriteAuditListResponse(ApiModel):
    project_id: str
    audit: list[dict[str, Any]] = Field(default_factory=list)


class SyncPreviewResponse(ApiModel):
    status: str = ""
    preview_id: str = ""
    expires_at: str = ""
    rows: Any = None
    read_rows: Any = None
    columns: Any = None
    sample: Any = None
    mapping: Any = None
    dirty_limit: Any = None
    source_id: str = ""
    source_table: str = ""
    target_table: str = ""
    target_exists: bool = False
    target_rows: Any = None
    watermark_before: Any = None
    watermark_after: Any = None
    mode: str = ""
    audit_id: Any = None
    task: TaskSummary | None = None
    max_affected: Any = None
    elapsed_ms: Any = None


class SyncCommitResponse(ApiModel):
    status: str = ""
    rows: Any = None
    read_rows: Any = None
    dirty_rows: Any = None
    dirty: Any = None
    target_rows: Any = None
    target_table: str = ""
    created_table: bool = False
    watermark_after: Any = None
    audit_id: Any = None
    elapsed_ms: Any = None
    task: TaskSummary | None = None


class SyncInfoResponse(ApiModel):
    task_id: str
    state: dict[str, Any] = Field(default_factory=dict)
    events: list[dict[str, Any]] = Field(default_factory=list)
    dirty: list[dict[str, Any]] = Field(default_factory=list)


# ---------------------------------------------------------------- 语义层编辑
class SemanticMetricIn(ApiModel):
    """语义层草稿/保存里的单个指标。expr 是完整 SQL 聚合表达式。"""

    name: str = Field(..., min_length=1, max_length=80)
    label: str = Field(default="", max_length=120)
    description: str = Field(default="", max_length=500)
    expr: str = Field(..., min_length=1, max_length=2000)
    synonyms: list[str] = Field(default_factory=list)
    decimals: int | None = Field(default=None, ge=0, le=8)
    ratio: bool = False
    window: bool = False


class SemanticDimensionIn(ApiModel):
    name: str = Field(..., min_length=1, max_length=80)
    expr: str = Field(default="", max_length=1000)
    description: str = Field(default="", max_length=500)
    synonyms: list[str] = Field(default_factory=list)
    grain: str | None = Field(default=None, max_length=16)
    table: str | None = Field(default=None, max_length=120)


class SemanticJoinIn(ApiModel):
    name: str = Field(..., min_length=1, max_length=80)
    table: str = Field(..., min_length=1, max_length=200)
    condition: str = Field(..., min_length=1, max_length=1000)
    kind: str = Field(default="left", max_length=16)


class SemanticModelIn(ApiModel):
    source_id: str = Field(default="", max_length=80)
    version: str = Field(default="draft-v1", max_length=40)
    base_table: str = Field(..., min_length=1, max_length=200)
    base_alias: str = Field(default="f", max_length=32)
    metrics: list[SemanticMetricIn] = Field(default_factory=list)
    dimensions: list[SemanticDimensionIn] = Field(default_factory=list)
    joins: list[SemanticJoinIn] = Field(default_factory=list)


class SemanticDraftRequest(ApiModel):
    source_id: str | None = Field(default=None, max_length=80)
    use_llm: bool = True
    with_samples: bool = True
