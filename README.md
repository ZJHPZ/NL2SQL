# talk-to-sql

自然语言查询数仓：**多数据源 + 可自定义 RAG 智库 + 可插拔智能体组件**。

> 定位：**小而精，面向个人开发者**，优化个人工作场景。
> 交付物：**SQL + 结果表**（不做长篇分析讲解）。
>
> 版本 `0.1.0` · 仓库 <https://github.com/ZJHPZ/NL2SQL> · README 更新 2026-12-25

**目录**：[快速开始](#快速开始) · [它现在能做什么](#它现在能做什么) · [关键设计与实测结论](#关键设计与实测结论) · [里程碑与验收](#里程碑与验收) · [仓库结构](#仓库结构) · [文档索引](#文档索引) · [下一步与明确不做](#下一步与明确不做)

---

## 快速开始

### 1. 环境要求

- Python ≥ 3.10
- Node.js ≥ 18（仅构建前端时需要）
- 可选：Java 17（JDBC 泛用桥）、MySQL / PostgreSQL（跨引擎验收）

### 2. 安装

```bash
python -m venv .venv
# Windows: .venv\Scripts\activate
# macOS / Linux: source .venv/bin/activate

# 核心 + Web + 智能体 + 语义层（dbt YAML）
pip install -e ".[web,agent,semantic]"
# 需要其它数据源 / 开发工具时追加：,mysql,postgres,dev

# 构建前端
cd apps/web/frontend && npm install && npm run build && cd ../../..
```

### 3. 配置（`.env` 自动加载）

后端启动时自动读取**项目根目录**的 `.env`（优先 `python-dotenv`，未安装时退化为极简解析）。

- 优先级：**已存在的环境变量 > `.env` > 代码默认**，命令行注入不会被文件覆盖
- 没有模型 Key 时自动降级为规则规划器（`rule`），不报错
- `.env` 已在 `.gitignore` 中，**绝不入库**；`NL2SQL_DOTENV=0` 可关闭自动加载（测试要干净环境时用）

`.env` 模板：

```dotenv
# 模型（OpenAI 兼容协议，默认 DeepSeek）
NL2SQL_LLM_VENDOR=deepseek
NL2SQL_LLM_BASE_URL=https://api.deepseek.com/v1
NL2SQL_LLM_MODEL=deepseek-chat
NL2SQL_LLM_API_KEY=sk-your-key-here

# 默认演示数据源（不配时可用 golden_set/ecommerce.db）
NL2SQL_ADAPTER=sqlite
NL2SQL_DB=golden_set/ecommerce.db

# 可选：MySQL 数据源（只读账号，口令只从环境读）
# NL2SQL_MYSQL_HOST=127.0.0.1
# NL2SQL_MYSQL_PORT=3306
# NL2SQL_MYSQL_USER=nl2sql_ro
# NL2SQL_MYSQL_PASSWORD=...
# NL2SQL_MYSQL_DATABASE=nl2sql_golden
```

其它常用环境变量：`NL2SQL_PLANNER`（`agent` / `rule` / `hybrid` / `llm`，默认 `agent`）、`NL2SQL_RUNTIME`（`auto` / `loop` / `langgraph`）、`NL2SQL_METRICS`（语义层 `metrics.yml`）、`NL2SQL_STATE_DIR`、`NL2SQL_CONFIG`、`NL2SQL_PROJECTS_DIR`、`NL2SQL_PLUGINS`、`NL2SQL_SKILLS`。

**多模型（可选）**：在 `config/nl2sql.toml` 中声明模型库与组件绑定：

```toml
[[models]]
name = "deepseek-chat"                 # 唯一标识，[model] 段按它引用
vendor = "deepseek"
base_url = "https://api.deepseek.com/v1"
model = "deepseek-chat"
api_key = "env:NL2SQL_LLM_API_KEY"     # 密码不落盘：env:NAME 从环境变量取

[model]
planner = "deepseek-chat"
agent = "deepseek-chat"
```

也可在界面「**智能体与模型 → 模型**」里查看**当前生效模型**、增删模型库、测试连通性、给组件绑定（绑定/增删模型需重启进程生效）。界面写回的 `config/nl2sql.toml` 属于本机运行时状态，已 gitignore；文件不存在时一切按代码默认运行。

### 4. 启动 Web 工作台

```bash
.venv/Scripts/python.exe -m uvicorn apps.web.backend.main:app --host 127.0.0.1 --port 8000
```

打开 <http://127.0.0.1:8000>。顶层导航三个：**工作台 / 项目 / 智能体与模型**；进入项目后展开「概览 / 任务」（IDE 式数据开发工作台）。

### 5. Python 门面最小示例

```python
from nl2sql import NL2SQL, NL2SQLConfig

cfg = NL2SQLConfig(state_dir="data").add_sqlite("golden_set/ecommerce.db")
with NL2SQL(cfg) as engine:
    engine.refresh_snapshot()
    out = engine.ask("2024年6月，数码品类的实收金额是多少？", now="2024-06-30")
    print(out.status)
    print(out.sql)
    print(out.result.columns, out.result.rows)
```

### 6. 黄金集自检

```bash
cd golden_set
python seed_data.py
python build_baseline.py
python evaluate.py        # 应输出 30/30
cd ..
```

### 7. 验收测试

`tests/` 下每个 `test_*.py` 都是**可独立运行的验收脚本**（`python tests/test_xxx.py`，退出码 0 + 0 FAIL）。全量执行需要 `dev` 依赖：

```bash
pip install -e ".[dev]"
python -m pytest tests -q -m "not external"   # 离线核心集
python -m pytest tests -q                     # 缺外部依赖的自动 skip
```

| 领域 | 脚本 |
|---|---|
| 架构约束 | `python scripts/check_layers.py`、`scripts/check_version.py`、`scripts/precommit.py` |
| 存储 / 编译 / 规划 | `test_s2_storage.py`、`test_s3_pipeline.py`、`test_s4_agent.py`、`test_s4c_hybrid.py`、`test_s6_knowledge.py` |
| 语义层 | `test_s3b_dbt_loader.py`、`test_s3c_expressiveness.py`、`test_m3_semantics.py` |
| 智能体 / 插件 / 技能 | `test_t1_agent.py`、`test_p0_plugin_admin.py`、`test_p0b_skills.py`、`test_agent_resilience.py`、`test_project_approval.py` |
| Web / 前端接口 | `test_s5_web_api.py`、`test_s5_web_static.py`、`test_m5_observability.py` |
| 跨引擎 / 执行器 | `test_m1_mysql.py`、`test_pg_engine.py`、`test_m2_langgraph.py` |
| 数据开发工作台 | `test_m7_tasks.py`、`test_m7_agent_tasks.py`、`test_m7_projects_api.py`、`test_m7_jdbc.py`、`test_workflow.py`、`test_sync.py`、`test_sync_p2.py`、`test_params_backfill.py` |
| 受控写 | `test_write_guard.py`、`test_write_api.py`、`test_write_mysql.py` |
| 任务 SQL 校验 | `test_sql_gate.py`（L1）、`test_sql_binding.py`（L2 + DML + 占位符分级） |
| 时间锚点 | `test_time_anchor.py` |
| 实验（M4） | `scripts/coverage_scan.py`、`scripts/drift_table.py`、`scripts/ablation.py`、`scripts/heldout_eval.py` |
| 真模型 / 外部服务 | `test_s4b_llm.py`、`test_t7_agent_live.py`、`test_t8_agent_http.py`、`test_m1_mysql.py`、`test_sync_mysql.py`、`test_write_mysql.py`、`test_m7_jdbc.py`、`test_pg_engine.py`（缺依赖自动 skip，**未跑 ≠ 通过**） |

语义层单文件自检（把口径展开成纯 SQL）：

```bash
python -m nl2sql.semantics.dbt_loader golden_set/metrics.yml --show-sql
```

---

## 它现在能做什么

| 能力域 | 一句话 |
|---|---|
| 问答链路 | 中文提问 → 语义层 → 规划 → 只读 SQL → 结果表 + 结论，SSE 流式可取消 |
| 语义层 | dbt `metrics.yml` 加载 + 表达能力 + **界面生成草稿 → 编辑 → 保存即生效** |
| 智能体与模型 | 工具循环、插件/技能、追问边界、容错预算、**多模型管理与审批门** |
| 数据开发工作台 | 多项目、四类数据源、五类任务、工作流画布、同步二期、参数与补数 |
| SQL 校验 | 任务 SQL 的 L1 语法 + L2 表/列绑定 + DML 列校验，三处入口同一道门 |
| 安全与审计 | 问答链路永远只读；受控写两阶段 + 一次性凭据 + 审计；危险工具确认码闸门 |
| 可观测 | 九态失败归因、`/api/admin/stats`、append-only 观测账本 |

### 问答链路

- 规划器可切 `agent`（默认：有模型走智能体，无模型自动回落线性管线）/ `rule` / `hybrid` / `hybrid_verified` / `llm`。
- **SSE 流式**：`GET /api/query/stream`，进度实时可见、可取消、结论 Markdown 渲染、首字节实测 < 0.5s。
- **时间锚点**：前端默认本地今天，留空按服务端今天；非法输入在核心层、`POST /api/query`、SSE 三处明确报错（`INVALID_TIME_ANCHOR` / 422），不再静默当成没填。当前锚点只在规则/语义规划器与 `nl2sql.solve` / `sql.plan` / `sql.compile` 等工具生效；**agent 自己写 SQL 调 `sql.execute` 的路径尚未注入锚点**（按讨论暂缓，追问规则保持不变）。
- **追问边界写死**在 `nl2sql/agent/machine.py` 的 `DECISION_PROMPT`：问指标具体数值但缺时间范围 → 先追问、不默认全时段；比较/排名 → 用默认口径作答并披露标准；预测类 → 明说无法预测，不编数字。
- **两道运行时防线**：没执行过查询不许给数据类回答；过程叙述不算最终回答。

### 语义层：dbt `metrics.yml` + 界面编辑闭环

**加载器**（`nl2sql/semantics/dbt_loader.py`）

| 能力 | 说明 |
|---|---|
| 两套规范 | legacy `calculation_method` + latest `type`（`simple` / `derived` / `ratio`） |
| JOIN 自动推导 | 由 `entities` 外键配对生成，不另写 join 配置 |
| 过滤语义 | `filters` → **条件聚合**（不是 WHERE），否则口径会静默改变 |
| 扩展边界 | dbt 没有的（窗口指标、同义词、精度、派生表 FROM）走 `meta.nl2sql.*` |
| 可移植性报告 | 区分「标注类」与「结构类」扩展，给出可移植性比例 |
| 明确拒绝 | `cumulative` / `conversion` 报错并说明替代做法，不近似 |

**表达能力**（计划层构造，不是新指标类型）：HAVING、累计（窗口滚动）、跨期对比 / 分类转列（透视）、分组内条件筛选（`PARTITION BY` + 前 N）、时间粒度 `grain`（编译器按方言展开）、标量比较 `ScalarCompare(measure, against, op, factor)`。

**2026-12 编辑闭环**（新项目不再需要手写 YAML）

| 组件 | 作用 |
|---|---|
| `nl2sql/semantics/draft.py` | 读数据源表结构（低基数文本列采样）→ 规则骨架（事实表打分、时间/低基数维度、数值指标）→ 可选 LLM 增强（补中文名/描述/同义词；只接受给定列表达式、丢弃主键维度、按归一化表达式去重；异常降级骨架） |
| `nl2sql/semantics/dbt_writer.py` | `SemanticModel` 逆向序列化为 dbt `metrics.yml`：指标写 `derived` + 完整聚合表达式，JOIN 从 `condition` 拆实体；e2e-shop 参考模型 17 指标 / 20 维度 / 2 JOIN **dump→load round-trip 无损** |
| `GET /api/projects/{id}/semantic` | 读取当前语义层，报告 `exists` / 模式 / `metrics_path` / `engine_ready` / `warnings` |
| `POST /api/projects/{id}/semantic/draft` | 生成参考草稿（`use_llm`、`with_samples` 可调），**不落盘** |
| `PUT /api/projects/{id}/semantic` | 写临时文件 → `DbtMetricsLoader` 回读校验（失败 400 并清理）→ 原子替换 `semantic/metrics.yml` → 项目改 `semantic="dbt"` → `hub.invalidate` **热生效** |
| 前端 `SemanticEditor.tsx` | 项目详情「语义层 指标 · 维度 · 口径」：生成草稿 → 表格编辑事实表/指标/维度/同义词/粒度 → 保存即生效 |

实测：规则骨架对 `fact_order` 生成 6 指标 3 维度；开启模型增强后补出中文名与同义词（去重后 8 指标 7 维度）；保存后 `/api/info` 显示 `source: dbt metrics.yml`，按项目头提问「按月份统计成交金额合计」命中语义层别名与指标；浏览器端到端走通「生成草稿 → 编辑 → 保存 → 工作台显示语义层已就绪」。

### 智能体与模型

- **工具循环**：模型每步自主选工具，失败信息回灌，防打转 + 步数上限。
- **内置工具 10 个**：`semantic.list_metrics`、`semantic.describe`、`schema.describe`、`knowledge.search`、`clarify.ask`、`sql.plan`、`sql.compile`、`sql.execute`、`nl2sql.solve`、`skill.load`；另有按项目资源条件注册的 `project.*` / `task.*` 工具。
- **插件**：`plugins/demo`（2 工具）、`plugins/trend`（1 工具）；`plugins/<name>/plugin.toml` + `plugin.py`，能力必须显式声明；**外部插件默认不加载**（`enabled_plugins = ()`）；隔离由层检查强制（`PLUGIN_IMPORT`）。
- **技能**：`skills/` 下 3 份项目 playbook（跨期对比 / HAVING vs 组级过滤 / 口径未注册披露）+ `skill.load`；引导注入与决策场景集对照实验见 `docs/08`。
- **容错与预算**：模型调用仅重试瞬态故障（退避 + 抖动）、输出损坏修复重问、只读工具瞬态重试、Prompt 历史与会话渲染按预算裁旧（不引入摘要模型）；见 `docs/03 §14`。
- **多模型管理**：`ModelRouter` 在装配层按组件（`planner` / `agent`）路由到不同 provider，规划器与运行时零改动；`/api/admin/models` CRUD、`/bindings`、`/test`；前端「模型」页签含「当前生效模型」与「模型库」。
- **危险操作审批门**（代码级，不靠提示词自律）：`requires_approval=True` 的工具（如 `project.delete`）首次调用绝不执行，返回 `need_clarification` + 6 位一次性确认码；下一轮只有确认码出现在**用户真实输入**里才放行，与「会话 + 工具 + 关键参数」绑定，用后即焚。
- **管理界面**「智能体与模型」：模型 / 工具 / 插件 / 能力 / 配置五个页签，看得见、管得了、配得了；循环参数与能力改动热生效，插件与模型改动明确提示需重启。

### 数据开发工作台

- **多项目**：`projects/<pid>/project.toml` + `secrets.json` + `state/`；每项目一个独立引擎，懒加载；项目与凭据不入库。
- **四类数据源**：SQLite（`mode=ro`）、MySQL（PyMySQL）、PostgreSQL（psycopg3）、JDBC 泛用桥（Java 17 长驻桥，驱动固定版本 + 状态报告）。
- **五类任务**：`sql`（只读）、`pyspark`（只保存代码与版本，执行器未接入并如实提示）、`write`（受控写）、`workflow`（DAG + cron）、`sync`（表级搬运）。
- **任务资产**：文件夹树（默认 `ods` / `dwd` / `dwm` / `ads`）、版本历史与回滚、`-- ai修改` 留痕、运行实例、重跑、定时调度（cron 由 APScheduler 解析，线程用 stdlib）。
- **工作流**：`steps[{key, task_id, depends_on, ui?}]`，服务端校验引用/无环后拓扑排序串行执行、失败即停；步骤只允许只读 SQL 任务。**可视化画布**（`@xyflow/react`，一期）：节点卡片、贝塞尔连线、属性栏、依赖高亮、位置存 `steps[].ui`，后端零改动、旧数据兼容。
- **同步二期**：字段映射（裁剪/改名/常量列）、结构化行过滤（`eq/ne/gt/gte/lt/lte/in/like`，不收裸 SQL）、脏数据上限 + `sync_dirty`、指标（`read_rows / dirty_rows / elapsed_ms`）；全量先清空、增量按水位、目标表自动建表、超限回滚。
- **参数与补数**：正文支持 `${bizdate}` `${yyyyMMdd}` `${yyyymmdd}` `${yyyyMM}` `${yyyy}` `${MM}` `${dd}` 与 `${name}`，值做注入校验；补数按业务日期逐日执行（≤ 31 天）、逐日明细落库。
- **编辑器**：CodeMirror 6 高亮 / 补全 / 服务端诊断波浪线 / 格式化（懒加载）；按任务绑定数据源加载 schema 与方言，PySpark 用 Python 高亮；未保存切换确认。
- **任务 SQL 三级校验**（`nl2sql/sqlcheck.py`）：

| 级别 | 内容 | 现状 |
|---|---|---|
| L1 语法 | 按方言解析（sqlglot），错误带行列 | ✅ 保存 / 运行前 / 智能体写入三处同一道门 |
| L2 绑定 | 表/列存在性：先刷新一次 schema 再判定；占位符分级（值位置等长掩码照查、动态表名豁免该表、动态列名跳过列校验）；DML（UPDATE/DELETE/INSERT）列校验 | ✅ 失败开放：无 schema / 未知方言 / 解析异常 → warning 放行，不挡保存 |
| L3 / AI 辅助 | EXPLAIN 预检、编辑器内生成/修复/解释 | ⬜ 明确未做 |

### 安全与审计

- **问答链路永远只读**：守门只允许单语句、只读关键字，自动注入/收敛 `LIMIT`。
- **受控写**（默认关闭）：开启需输入项目名二次确认；只绑定项目自己的写目标（SQLite 测试库或 MySQL 实验库）；单次影响行数上限（默认 100，1–1000）；流程是「预演（事务内真执行并回滚 + 前后样本）→ 5 分钟一次性凭据 → 确认提交」；每次预演 / 提交 / 拒绝写「写入审计」。
- **写目标边界**：系统库与任务库拒绝；PostgreSQL / JDBC 写事务未接入，明确报错，不假装支持。
- **危险工具审批门**：见上（一次性确认码必须来自用户真实输入）。
- **凭据不入库**：`.env`、`projects/`、`config/nl2sql.toml` 均在 `.gitignore`；提交前有 `scripts/precommit.py`（层约束 + 机密扫描 + 版本一致性）。

### 可观测

- `GET /api/admin/stats?days=7`：问答次数、九态分布、成功率 / 失败率、缓存命中、延迟 P50·P95、工具失败率、最近失败列表。
- 数据来自 append-only 的 `query_log` / `tool_log`（不复用 `history`，避免回放契约与观测列互相绑架）。
- `QueryStatus` 九种状态在界面上各有「为什么 + 怎么办」文案；`need_clarification` 不算失败，`empty` / `truncated` 算成功。
- 管理页「使用统计」可按 1 / 7 / 30 / 90 天回看。

---

## 关键设计与实测结论

### 语义层为什么兼容 dbt（S3b）

`golden_set/metrics.yml` 用 dbt 语法重述黄金语义模型，`tests/test_s3b_dbt_loader.py` 断言它与手写参考模型**计划 / 编译 SQL 文本 / 结果集三层、30 题逐题一致**（0 处差异）——文本完全一致说明加载器没有丢失任何进入编译的信息。

### 表达能力与规划器实测（S3c）

| | 动手前 | 动手后 |
|---|---|---|
| 真实语义计划 | 21/30 | **28/30** |
| 规则规划器准确率 | 17/30 = 56.7% | **25/30 = 83.3%** |

+8 题没有一道来自调 Prompt 或加示例；剩余 2 题走逃生通道并记录原因。四种模式实测（黄金集 30 题，同一 Key）：

| 模式 | 严格正确 | 模型调用 | 定位 |
|---|---|---|---|
| `rule`（无模型） | 25/30 = 83.3% | 0 | 零成本零延迟，全部确定性 |
| `hybrid` | 25/30 = 83.3% | ~1 | 并列最高分 + 最低代价，29/30 确定性（S3c 后曾为默认） |
| `hybrid_verified` | 25/30 = 83.3% | ~30 | 并列但贵 30 倍，且引入不确定性 |
| `llm`（DeepSeek） | 23/30 = 76.7% | 30 | 准确率最低、最贵、run-to-run 非确定 |

> 默认规划器现在是 **`agent`**（有模型走智能体、无模型回落线性管线）；`rule` / `hybrid` 仍可通过 `NL2SQL_PLANNER` 显式选择。
> 结论：**瓶颈在语义层表达能力，不在规划器**；换规划器没有提高上限（M4 模型档同样印证）。

### 四个实验（M4，`docs/14`）

- **① 覆盖率扫描**：语义模型按指标删减 8 档，规则规划器与「语义天花板」差恒为 0–1 题（三档 29/24/20）；推翻原预判——缺覆盖时不会老实 `UNRESOLVED`，中配档 6 个失败全是 `status=ok`，**失败不可见是覆盖率不足本身的性质**。
- **② 口径漂移**：13 个常见指标，绕开语义层手写 SQL 的偏差 13/13 > 5%，中位 **22.5%**，最大 66.5 倍。
- **③ 消融**：缓存暖路径快 28%；知识库对规则规划器 0 差异；守门改写 `LIMIT` 零准确率影响；窗口指标是独立能力项（去掉后 5 题必错）。
- **④ 留出集**（开发期唯一一次）：**13/20 = 65.0%**，7 个失败全部 `status=ok`；与黄金集 96.7% 的差距说明开发集数字不能外推。模型档覆盖率三档 23/20/17、留出集 12/20。

### 两个执行器等价（M2）

`NL2SQL_RUNTIME=auto / loop / langgraph`（默认 `auto`，装了 langgraph 即用图执行器）。两者 6 个场景逐字段一致（含事件序列）；30 题**录制—重放 30/30 一致**（Prompt 逐字相同）。请求图执行器但未安装时降级并留痕（`/api/info` 的 `runtime.note` + 界面「已降级」标记），不静默替换。

### 跨引擎等价（M1 / M3）

- 换引擎只改环境变量：`NL2SQL_ADAPTER=mysql` / `postgres` + 对应连接变量；上层零改动。
- SQLite vs MySQL：C 节在 M3 后 **30/30** 逐题一致；SQLite vs PostgreSQL：**30/30** 逐题一致、端到端 29/30 同失败集。
- 语义层补了 `grain` 与 `ScalarCompare`（`against` 显式区分整表平均 / 当前结果集平均）后，规则规划器黄金集 **25/30 → 29/30 = 96.7%**；唯一失败 D3 是黄金集题面与 SQL 口径不一致。

### 插件与工具管理：一个被推翻的设计决定

最初坚持「界面不能改能力」，理由是能力白名单是安全边界；**后来推翻了**——面向个人工作者，用户是自己数据的主人。补上的可控措施：每项能力标注 `risk` 与 `unlocks`（元数据在后端）；界面摆出「还有几道防线」（guard 只读状态、是否存在写工具）；授予高危能力给提示、收回能力提示受影响工具。

> 诚实点：授予 `source.write` 不会让**问答链路**变成可写——当前没有面向问答的写工具，受控写是独立的任务路径，且 guard 的只读守门独立于此。

两件明确不做：运行时热插拔插件代码（Python 卸载模块有诡异问题）、插件市场。界面上明说「新增插件需重启」，不假装热插拔。

### 时间锚点：从静默丢弃到显式校验

- 相对时间（本月/上月/昨天）必须有一个「现在」做锚点；`ask()` 缺省用服务端当天（`date.today()`），评测/回放应显式传 `now=`。
- 曾有一个 **quietly wrong**：锚点缺失时规划器静默丢掉时间条件、把「上个月」答成全时段，状态仍是 `ok`。现在 `nl2sql/timeanchor.py` 只接受 ISO 日期并规范化，非法值直接返回 `INVALID_TIME_ANCHOR`，Web 两入口返回 422，前端标红并拦截提交。
- agent 模式下模型自写 SQL 调 `sql.execute` 仍看不到锚点（只在 `nl2sql.solve` / `sql.plan` / `sql.compile` 路径生效）；**是否注入系统提示词待讨论**，当前按「只做校验、暂不注入、不动追问规则」执行。

---

## 里程碑与验收

| 阶段 | 内容 | 状态 / 关键数字 |
|---|---|---|
| S1–S3 | 契约 / 存储 / 方言编译 / 守门 / 缓存 | ✅ 手写逻辑计划黄金集编译 30/30、守门 30/30、结果 30/30 |
| S3b | dbt `metrics.yml` 加载器 | ✅ 与参考模型 30 题三层一致，见 `docs/06` |
| S3c | 语义层表达能力（累计 / HAVING / 跨期对比 / 组内筛选） | ✅ 规则规划器 25/30，见 `docs/07` |
| S4 / S6 | 语义编排 + 可插拔规划器 + 知识库 | ✅ 见上表；few-shot 贡献 0 题的负结果见 `docs/02` §19 |
| S5 | Web 工作台（FastAPI + React/Vite） | ✅ |
| T1–T7 / P0 / P0b / P1 | 智能体工具循环、插件与工具管理、技能机制与 playbook | ✅ 见 `docs/03`、`docs/04`、`docs/08` |
| M1 | MySQL 适配器 + PostgreSQL 第三引擎 + 跨引擎等价 | ✅ 30/30，见 `docs/11` |
| M2 | LangGraph 执行器 + SSE | ✅ 录制—重放 30/30，首字节 < 0.5s，见 `docs/12` |
| M3 | 时间粒度 + 标量比较 | ✅ 黄金集 29/30（D3 口径说明），见 `docs/13` |
| M4 | 覆盖率 / 口径漂移 / 消融 / 留出集 | ✅ 留出集 13/20，见 `docs/14` |
| M5 | 观测与失败归因 | ✅ 离线部分完成；**真实试用 0/20 未开始**，见 `docs/15` |
| M7 | 数据开发工作台（多项目 / 数据源 / 任务 / 版本） | ✅ 见 `docs/16` |
| 2026-10 增量 | 调度 P1、受控写 P1/P1.2、原生同步 P1/P1.1 | ✅ 见 `docs/17`、`docs/18` |
| 2026-12 增量 | 审批门、同步二期 / 参数补数、可视化工作流、L1/L2 SQL 校验、`.env` 自动加载、多模型管理、语义层编辑闭环、时间锚点校验、工作台视觉与可拖拽分栏 | ✅ 见 `docs/20`–`docs/26` |
| S7–S9 | SDK / 多方言 / 其余引擎 | ⬜ 未开工 |

**已知缺口（如实记录）**

- **M5 真实试用 0/20 未开始**：机制齐了，样本为 0。
- **评测集存在调试污染（G2）**：黄金集参与过调参，精度不可当泛化成绩讲；需重建留出集或声明口径。
- 受控写 / 同步的写目标只覆盖 SQLite 与 MySQL；PostgreSQL / JDBC 写入未接入。
- PySpark 任务只保存不执行。
- 工作流二期（多类型节点、条件分支、节点级重试/参数）与同步定时未做；L3 EXPLAIN、编辑器内 AI 辅助未做。
- 管理接口 `tools/toggle` 切换工具后尚未触发 `engine.rebuild_toolset()`（需重启或改配置重载生效）。
- 多模型增删与绑定需重启进程生效（界面已明示）。

---

## 仓库结构

```
talk-to-sql/
├── nl2sql/                  ★ 核心引擎（可独立 pip install，无 Web 依赖）
│   ├── contracts/           接口与数据模型（仅标准库）
│   ├── storage/             元数据 / 知识 / 缓存 / 会话 / 观测账本（默认全 SQLite）
│   ├── sources/             数据源适配器：sqlite / mysql / postgres / jdbc（+ drivers 注册表）
│   ├── dialect/             按方言能力声明做确定性编译（sqlglot 仅作可选体检）
│   ├── guard/               执行前确定性安全校验（只读 / 写守卫 / LIMIT）
│   ├── catalog/             元数据快照
│   ├── semantics/           语义层
│   │   ├── dbt_loader.py    dbt metrics.yml 加载器（两种规范 + entities 推导 JOIN）
│   │   ├── dbt_writer.py    逆向序列化为 metrics.yml（界面保存用）
│   │   ├── draft.py         按数据源结构生成参考草稿（规则骨架 + LLM 增强）
│   │   ├── golden_model.py  黄金集参考模型（评测基准，非本体）
│   │   └── golden_plans.py  黄金集手写逻辑计划
│   ├── knowledge/           知识条目 / 版本 / 多路召回
│   ├── cache/               结果缓存（逻辑计划指纹）
│   ├── plugins/             插件加载 + 对外稳定接口 ToolRegistry
│   ├── skills/              技能加载（SKILL.md → 只读目录 + 报告）
│   ├── llm/                 planners / providers / verifier / router（多模型路由）
│   ├── agent/               智能体：machine / resilience / context / runtime / graph / factory / builtin / tool_tasks
│   ├── tasks.py             任务库（任务 + 版本 + 工作流 / 同步 / 写入 / 补数 / 审计）
│   ├── sqlcheck.py          SQL 校验（L1 语法 + L2 绑定 + DML 列 + 占位符分级）
│   ├── params.py            任务参数（内置日期参数 + 自定义参数渲染与注入校验）
│   ├── timeanchor.py        时间锚点规范化与校验
│   ├── config.py            核心配置（显式、pydantic-free）
│   ├── config_file.py       config/nl2sql.toml 读写（含 [[models]] 与 [model] 绑定）
│   ├── registry.py          组件注册表（实例级）
│   └── api.py               门面 `NL2SQL`
│
├── plugins/                 用户插件目录（默认不加载）
│   ├── demo/                示例插件：数据质量探查（2 工具）
│   └── trend/               示例插件：跨期对比（1 工具）
├── skills/                  声明式技能（SKILL.md）：跨期对比 / HAVING vs 组级过滤 / 口径未注册披露
├── apps/
│   ├── web/                 壳① 本地 Web 工作台
│   │   ├── backend/         FastAPI：装配 + 序列化 + 静态托管
│   │   │   ├── projects.py  ProjectStore + ProjectHub（每项目一个引擎，懒加载）
│   │   │   ├── sync_runner.py / workflow_runner.py / workflow_schedule(r).py / write_runner.py / task_exec.py
│   │   │   └── routers/     info / query / knowledge / admin / projects / tasks / semantic
│   │   └── frontend/        React + Vite + TS（工作台 / 项目 / 智能体与模型）
│   │       └── src/components/  SemanticEditor / Splitter / SqlEditor / TasksPanel /
│   │                            WorkflowEditor / workflow/ / SyncEditor / ProjectsPanel /
│   │                            PluginAdminPanel / AgentDock / …
│   ├── sdk/                 壳② 对外 Python SDK（占位）
│   └── internal/            壳③ 内部工具（占位）
│
├── golden_set/              黄金评测集（30 题 + 判分器）
│   ├── metrics.yml          黄金语义模型的 dbt 语法版本
│   ├── schema_postgres.sql  PostgreSQL 版 DDL
│   └── heldout.json         留出集 20 题（M4 一次性跑完）
├── scripts/                 开发工具（check_layers / precommit / scan_secrets / 实验脚本 / gen_api_types …）
├── docs/                    设计与记录文档（01–26）
├── tests/                   验收脚本（40 个，可独立运行）
├── data/                    运行时状态（gitignore）
├── config/                  运行时配置（nl2sql.toml 已 gitignore）
├── 方案骨架.md              项目设计骨架与决策记录
└── 题库分析.md              3,378 题题库评估
```

---

## 文档索引

**总览与规划**

| 文档 | 内容 |
|---|---|
| `docs/10-全局规划.md` | 整体路线图：真缺口、论文主线与实验、阶段计划、不做清单 |
| `docs/18-项目进度总览（2026-10-30）.md` | 全盘进度唯一入口：能力清单、验证证据、缺口与下一步 |
| `docs/19-技术框架与原理详解与开题答辩问答.md` | 技术框架与原理详解、答辩问答 |
| `docs/01-仓库结构与依赖方向.md` | 目录布局、依赖方向、落地顺序 |

**核心与算法**

| 文档 | 内容 |
|---|---|
| `docs/02-模块边界.md` | 每个模块的职责 / 明确不做 / 关键取舍 / §16–19 踩坑与负结果 |
| `docs/03-智能体与插件架构.md` | 工具循环、能力白名单、护栏、§14 容错与上下文预算 |
| `docs/04-插件与工具管理.md` | 插件作者视角、管理界面、能力授予 |
| `docs/05-内部试用记录.md` | 内部试用问题清单 |
| `docs/06-dbt指标加载.md` | `metrics.yml` 两套规范、表达式与 JOIN 推导、portability |
| `docs/07-语义层表达能力.md` | 缺口清单、四个真坑、四种规划器实测 |
| `docs/08-技能设计草案.md` | `SKILL.md` 机制、引导注入、3 份 playbook、决策场景集实验 |
| `docs/09-参考实现-superpowers.md` | 可迁移的五条、不该抄的四条 |
| `docs/11-MySQL适配器与跨引擎等价.md` | 适配器四层、判分器漂移、只读账号；§10 PostgreSQL 第三引擎 |
| `docs/12-LangGraph执行器与等价性.md` | 单步状态机、图谱、两执行器等价、SSE 首字节 |
| `docs/13-语义表达力.md` | 时间粒度、标量比较、`against` 歧义建模、29/30 与 D3 |
| `docs/14-实验.md` | 覆盖率扫描、口径漂移、消融、留出集与复现命令 |
| `docs/15-观测与试用记录.md` | 观测两表与统计口径、九态归因、试用模板（0/20 未开始） |

**工作台与数据开发**

| 文档 | 内容 |
|---|---|
| `docs/16-数据开发工作台（M7）.md` | 多项目 / 数据源 / SQL 任务 / 项目信息注入 |
| `docs/17-受控写设计（草案）.md` | 受控写边界、四层安全模型、分阶段 |
| `docs/20-同步二期与参数补数（数栈启发）.md` | 字段映射 / 行过滤 / 脏数据 / 指标、参数替换、补数 |
| `docs/21-工作流可视化拖拽编辑器方案与可行性.md` | 一期（已实现）与二期方案、差距与工作量 |
| `docs/22-任务编辑器检查与修复记录.md` | 方言/补全/语法提醒/PySpark 高亮等检查与修复 |
| `docs/23-任务SQL语法校验（L1）落地记录.md` | L1 语法校验、三处入口、前端呈现 |
| `docs/24-L2绑定与编辑器AI辅助-必要性与稳定性分析.md` | L2 必要性与稳定性分析、决策记录 |
| `docs/25-L2绑定校验落地记录.md` | 表/列存在性、刷新确认、占位符分级、DML 列校验 |
| `docs/26-工作台视觉对比度与可拖拽分栏.md` | v17 三层明度、可拖拽分栏、项目列表提速、窄屏修复 |

**评测与其它**

| 文档 | 内容 |
|---|---|
| `golden_set/README.md` | 评测集用法、口径约定、多方言扩展 |
| `PRODUCT.md` / `DESIGN.md` | 产品定位 / 设计系统与纪律 |
| `方案骨架.md` / `题库分析.md` | 设计骨架与决策记录 / 题库评估结论 |

---

## 下一步与明确不做

**下一步（按优先级）**

1. **真实试用 20 题**（自己 + 同学各 10 题）→ 补齐 M5 的真实数据。
2. **重建留出集**（未参与调参的 20 题），冻结后只跑一次，得到干净的精度口径。
3. 论文实验章节骨架（消融 / 覆盖率 / 口径漂移 / 留出集四张表）。
4. 可选的工程收尾：受控写/同步 PostgreSQL 目标、工作流二期（多类型节点）、编辑器内 AI 辅助（L3）、`tools/toggle` 热重建工具集。
5. 待讨论：是否把时间锚点注入 agent 系统提示词（需同时调整追问规则措辞，避免「锚点 = 默认时间范围」）。

**明确不做**：NoSQL 数据源、面向问答链路的写操作、多方言转译、dbt `cumulative` / `conversion`、知识库审批流。理由逐条写在 `docs/10` 第 6 节。
