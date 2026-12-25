# 23 · 任务 SQL 语法校验（L1）落地记录

> 日期：2026-12-25　状态：**L1 已落地并验收**（L2 绑定 / L3 EXPLAIN 体检 / 编辑器 AI 辅助待做）
> 前置：`docs/22-任务编辑器检查与修复记录.md`（列出「完整 SQL 语法解析仍缺」「编辑器内 AI 辅助仍缺」）

## 1. 定位：任务 SQL 校验分三级

| 级别 | 做什么 | 状态 |
|---|---|---|
| **L1 语法解析** | 按数据源方言用 `sqlglot` 解析；返回行列错误；不连库 | ✅ 本次落地 |
| **L2 规则与绑定** | 表/列是否存在（依赖 schema 快照）；软硬分级避免误杀方言函数 | ⏳ 待做（AI 生成的前置） |
| **L3 EXPLAIN 体检** | 运行前连库编译，抓绑定/权限问题；慢、依赖连接 | ⏳ 待做（可选，不进保存门槛） |

原则：**L1/L2 在保存时硬拒绝，不提供"忽略警告继续保存"开关**；解析器不认但目标库能跑的方言写法，按 bug 修（补方言映射/白名单），而不是放宽门槛。`jdbc` 等未知方言不猜语法、不误杀。

## 2. L1 实现

- 新模块 `nl2sql/sqlcheck.py`（纯函数、无模块级可变状态；`sqlglot` 延迟导入且在 `check_layers.py` 白名单内）：
  - `dialect_for_adapter(adapter)`：`sqlite→sqlite`、`mysql/mariadb→mysql`、`postgres/postgresql→postgres`；空值 → `""`；`jdbc` 等未知 → 原名。
  - `check_sql_syntax(sql, *, dialect=None)` → `SqlSyntaxCheck(ok, checked, dialect, issues, note)`：
    - 已知方言按该方言解析；`None`/空按通用语法（`generic`）；未知方言（如 `jdbc`）跳过并 `checked=False, ok=True`；
    - `${name}` 占位符**等长掩码**为标识符（`pppppp`），避免参数位置误报，同时报错行列仍对应原文；
    - `ParseError` → 取 `errors[:3]` 的 `line/col/description`；`TokenError` → 「引号、注释或字符串未闭合（词法错误）」；多条语句 → `issues` 提示（词法层的单条校验仍先跑）；
    - `sqlglot` 未安装 / 解析器内部异常 → 降级 `checked=False, ok=True`（不因基础设施缺失挡住保存，`note` 如实标注）。
  - `describe()` 文案：`SQL 语法错误（sqlite）：第 1 行第 25 列：Invalid expression / Unexpected token`。
- `pyproject.toml`：`web` extra 增加 `sqlglot>=23.0`（原本只在 `semantic` extra）；`.venv` 已装 `sqlglot 30.41.0`。

## 3. 三处入口同一道门（方言如何传）

| 入口 | 位置 | 方言来源 |
|---|---|---|
| 保存 / 更新 / 回滚 | `apps/web/backend/routers/tasks.py` → `_task_dialect()` | SQL 任务 = 任务绑定（或默认）源适配器；写入任务 = 项目「写目标」`data_write.source_id`；更新时按**更新后**的 `source_id/kind` 取 |
| 运行前语法闸 | `apps/web/backend/task_exec.py` 的 `run_sql_task()`（工作流步骤、定时调度、SQL 补数、`routers/tasks.py` 的 `run_task`） | 实际执行源的实际方言；解析失败**不连库**直接返回错误 |
| 智能体写入 | `nl2sql/agent/tool_tasks.py`（`task.create` / `task.update`） | 运行时注入资源 `source_dialects`（`nl2sql/api.py`，`""` 键 = 默认源）；资源缺失回退通用语法 |

- `nl2sql/tasks.py`：`validate_task_sql / validate_task_write / validate_task_content` 增加 `dialect` 关键字参数；`TaskStore.create / update` 增加可选 `dialect`。
- **改绑数据源也会重新校验**：`TaskStore.update` 在 `sql is None and kind is None` 但 `source_id` 变化时，按新方言重新过 L1（与「改类型也校验当前正文」同口径），不允许留下新方言下跑不了的任务。
- **旧任务逃生**：库中已存的坏 SQL 仍能打开/读取（读路径不校验）；执行时被运行前语法闸拦下，`run_task` 返回 `status=error`、`message=SQL 语法错误（…）`（响应结构与既有 `TASK_PARAM_ERROR` 一致；未改 `openapi` 契约）。

## 4. 前端呈现

- `SqlEditor.tsx` 新增 `serverIssue?: { line, col, message } | null`：用 `@codemirror/lint` 的 `setDiagnostics` 在服务端返回的行列处画**红色波浪线**（从出错位置扩展到整个词，如 `fact_order`），悬浮显示完整服务端文案；不改变保存裁决权（仍由服务端决定）。
- `TasksPanel.tsx`：`parseSqlIssue()` 从服务端文案提取「第 N 行第 M 列」；保存失败与运行返回 `status=error` 时设置 `saveIssue`，保存成功/切换任务时清除；顶部 `.editor-note` 同时显示 `请求失败: SQL 语法错误（…）`。
- 原有前端手写结构 lint（括号/多语句/写操作等）保留作为实时提示；服务端 L1 为最终裁决，两者文案可能并存。

## 5. 验收

新增 `tests/test_sql_gate.py`（脚本式，已加入自动发现的测试集；**57 项 PASS / 0 FAIL**）：

- **A L1 单元**：适配器→方言映射；`FORM` 拼写错被拒并带 `第 1 行第 N 列`；多行 SQL 行号正确；未闭合引号词法错误；多语句；`${bizdate}/${id}/${n}/${ids}/${tbl}` 各位置不误报；`USE INDEX` 在 mysql 通过、sqlite/postgres 被拒；`jdbc` 跳过不误杀；未指定方言走 `generic`。
- **B TaskStore**：直接保存不传方言走通用语法；sqlite/mysql 方言差异；非法 `update` 不产生新版本；换方言后旧 SQL 被拒；写入任务同样过语法解析。
- **C 智能体工具**：`task.create` 在 mysql 源接受 MySQL 写法、在 sqlite 源拒绝；`FORM` 带行列拒绝；缺少 `source_dialects` 资源回退通用语法；`task.update` 改坏被拒且版本不变。
- **D 运行前语法闸**：语法错误不调用适配器执行，直接作为步骤失败原因；合法 SQL 正常进入执行；无配置引擎不抛异常。
- **E Web API（TestClient）**：创建坏语法 → 400 + 方言 + 行列；同一 MySQL 写法挂 sqlite 源被拒、挂 mysql 源通过；更新坏语法 400 且版本/正文不变；更新时按新源方言校验（切 mysql 源通过、切回 sqlite 源拒绝）；旧坏 SQL 运行被拦下；工作流引用坏 SQL 步骤 → `failed` 且步骤错误为语法原因、后续步骤 `skipped`。

回归与工程校验：`test_m7_tasks`、`test_m7_agent_tasks`、`test_m7_projects_api`、`test_workflow`、`test_sync_p2`、`test_params_backfill`、`test_project_approval`、`test_s5_web_api` 全过；`npx tsc --noEmit`、`npm run build`、`check_layers.py`、`check_version.py`、`gen_api_types.py --check` 全过。

浏览器实测（无头 Chromium，演示项目 `accept-p2` 的「按日统计已支付订单」）：把 SQL 改为 `SELECT id FORM fact_order WHERE id = 1` 点保存 → 顶部显示 `请求失败: SQL 语法错误（sqlite）：第 1 行第 25 列：Invalid expression / Unexpected token`；编辑器 `fact_order` 出现红色波浪线，悬浮显示同一文案；任务仍未保存（`未保存` 标记保留、服务端 SQL 不变）；控制台无错误。

> 实测时的一个插曲：上一轮遗留的旧 uvicorn 进程仍占着 8000 端口，新服务启动失败导致浏览器一度命中旧代码把坏 SQL 存进演示任务；已终止旧进程、还原该任务 SQL（版本历史 v2/v3 为这次误存、v4 为还原记录），并改用新进程重测通过。

## 6. 边界与未做

- **L2 绑定未做**：`SELECT no_such_column FROM fact_order` 这类表/列错误目前要到运行时报；AI 生成 SQL 前应先做 L2（表/列存在性硬拒绝、函数/类型只警告）。
- **L3 EXPLAIN 未做**：MySQL `EXPLAIN` / SQLite 编译可抓部分绑定与权限问题，但需连库、受权限影响，只应做运行前可选体检。
- **编辑器内 AI 辅助未做**：计划为「解释 / 修复 L1-L2 错误 → 自然语言生成」分步上，统一「候选 diff → 用户确认 → 走现有 `task.update` 写入并留 `AI 修改` 版本」；生成类必须等 L2 就绪；不新增"跳过校验"路径。详见 `docs/22` 第 5 节第 2 条与本文第 1 节分级。
- 词法错误（未闭合引号等）没有精确行列（`sqlglot` `TokenError` 不带位置），只给文案；前端实时 lint 仍会自行波浪线。
- `sqlglot` 对 `EXPLAIN ...` 会打一条 "unsupported syntax. Falling back..." 的日志警告（不影响结果）。
- 直接使用 SDK `TaskStore.create/update` 且不传 `dialect` 时按 `generic` 解析；`jdbc` 源跳过 L1。
