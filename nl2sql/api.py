"""对外门面：`NL2SQL`。

这是三个壳（Web / SDK / 内部工具）唯一需要接触的类。

设计要点
--------
1. **构造即装配**：依赖在 `__init__` 里一次性建好并持有，运行时不再查全局。
2. **无模块级状态**：同一个进程里可以有多个 `NL2SQL` 实例互不干扰
   （多数据源、测试、内部工具的多个工作区都靠这个）。
3. **门面只做编排，不做业务**：真正的逻辑在各模块里。
"""
from __future__ import annotations

import os
from datetime import date
from typing import Any, Callable

from . import __version__
from .config import NL2SQLConfig
from .contracts.components import EngineComponents
from .contracts.knowledge import KnowledgeEntry, RetrievalHit
from .contracts.pipeline import QueryOutcome
from .contracts.source import QueryResult, TableMeta
from .contracts.storage import StorageBundle
from .errors import ConfigError, QueryTimeoutError
from .registry import Registry
from .sqlcheck import dialect_for_adapter
from .timeanchor import DATE_HINT, InvalidTimeAnchor, normalize_now


class NL2SQL:
    """自然语言查询数据仓的核心门面。

    用法::

        cfg = NL2SQLConfig(state_dir="data").add_sqlite("golden_set/ecommerce.db")
        engine = NL2SQL(cfg)
        out = engine.ask("2024年6月，数码品类的实收金额是多少？")
        if out.ok:
            print(out.sql)
            print(out.result.columns, out.result.rows)

    一期只实现 `ask()`；`history` / `sources` 等只读能力随 S2/S6 补齐。
    """

    def __init__(self, config: NL2SQLConfig, *, registry: Registry | None = None,
                 semantic_model: Any = None, llm_provider: Any = None) -> None:
        config.validate()
        self.config = config
        # 每个实例自己的注册表：先装入内置实现，再允许外部覆盖
        self.registry = registry or Registry()
        self._register_builtins()

        # 语义模型与模型提供者：显式注入，不读全局、不读环境变量
        # 加载报告（若语义模型来自 dbt metrics.yml）：可移植性 / 被拒绝的指标
        self.semantic_report: Any = None
        self.semantic_model = semantic_model or self._default_semantic_model()
        self.llm_provider = llm_provider
        # 实际生效的规划器模式（可能因缺少模型而降级），供壳层展示
        self.planner_mode: str = "未装配"
        # 执行器降级说明（空 = 没有降级）。壳层把它放进启动告警。
        self.runtime_note: str = ""

        # 存储装配
        self.storage: StorageBundle | None = None
        # 运行时组件（按数据源惰性装配，缓存在实例上而非模块上）
        self._adapters: dict[str, Any] = {}
        self._catalog: Any = None
        self._knowledge: Any = None
        self._cache: Any = None
        self._agent: Any = None
        # agent 模式组件
        self._runtime: Any = None
        self._tools: Any = None
        self._tool_deps: Any = None
        self._guard: Any = None
        self._validator: Any = None
        self._pipeline_planner: Any = None
        self.tools: Any = None
        self.tool_skipped: list[str] = []
        self.plugin_errors: list[str] = []
        # 技能目录与报告（装配期一次加载，运行期只读）
        self.skill_catalog: Any = None
        self.skill_report: Any = None
        # M7：项目任务库（None = 未启用任务工具）。任务库是项目自己的 SQL
        # 资产库，与业务数据源的只读访问是两件事。
        self.task_store: Any = None
        # M7.5：跨项目管理回调（None = 未启用项目增删工具）。
        # 由 Web 层注入一个 `(action, **kwargs) -> dict` 的可调用对象，
        # 封装 ProjectStore 的 list/create/delete；核心层不 import Web 层。
        # 这样模型才能「自然语言创建/删除项目」，同时保持依赖方向单向。
        self.project_manager: Any = None

    def _default_semantic_model(self) -> Any:
        """装配默认语义模型。**优先用 dbt metrics.yml**。

        优先级：
            1. 数据源配置里的 `semantic_path`（dbt 指标文件）—— 显式指定优先
            2. 内置黄金集模型（电商数仓）—— 评测与演示用

        为什么内置模型还留着：黄金集是评测基准，30 题基线、缓存指纹、
        同义词表都建立在它上面。它现在**不再是有语义层本体**，而是一份
        "参考实现"——`golden_set/metrics.yml` 用 dbt 语法重述了它，
        并由 `tests/test_s3b_dbt_loader.py` 断言两者行为等价。
        """
        path = None
        source_id = "shop"
        try:
            cfg = self.config.resolve_source()
            path = cfg.semantic_path
            source_id = cfg.source_id
        except Exception:  # noqa: BLE001 - 配置尚未就绪时走内置模型
            path = None

        if path:
            from .semantics.dbt_loader import DbtMetricsLoader

            loader = DbtMetricsLoader(source_id=source_id)
            model = loader.load(path)
            self.semantic_report = loader.report
            return model

        mode = (getattr(self.config, "semantic_mode", "auto") or "auto").strip()
        if mode == "dbt":
            from .errors import ConfigError

            raise ConfigError(
                "semantic_mode=dbt 但没有配置语义指标文件（semantic_path）"
            )
        if mode == "none":
            # 接任意业务库：不假装有语义层。指标/维度为空，agent 走
            # schema.describe + sql.execute 直接写只读 SQL。
            from .contracts.semantic import SemanticModel

            return SemanticModel(source_id=source_id)

        from .semantics.golden_model import build_model

        return build_model(order_level=True)

    # ------------------------------------------------------------ 装配
    def connect(self) -> "NL2SQL":
        """装配存储、适配器与元数据目录。**幂等**。

        刻意做成本地显式调用而非 `__init__` 里自动执行：
        `__init__` 不该有副作用（连数据库/写文件），否则构造一个实例就会失败。
        """
        if self.storage is not None:
            return self

        from .catalog import CatalogService
        from .sources import build_adapter
        from .storage import build_storage
        from .storage.sqlite_meta import source_config_to_storage

        self.storage = build_storage(self.config)

        # 把数据源配置落盘，便于 Web 壳重启后恢复
        for cfg in self.config.sources.values():
            self.storage.meta.save_source(source_config_to_storage(cfg))

        for cfg in self.config.sources.values():
            self._adapters[cfg.source_id] = build_adapter(
                cfg, registry=self.registry,
                # M7：连接凭据由壳在内存里注入（source_id → {"password": ...}），
                # 不落配置文件。默认项目没有凭据时传 None，行为与 M7 之前一致。
                credentials=(self.config.credentials or {}).get(cfg.source_id),
            )

        self._catalog = CatalogService(self.storage.meta, self._adapters)
        self._build_task_store()
        self._build_knowledge()
        self._build_skills()
        self._build_pipeline()
        return self

    def _build_task_store(self) -> None:
        """装配项目任务库（M7）。**没有配置路径 = 不启用任务/项目工具**。

        任务库是独立 SQLite 文件（默认 `<state_dir>/tasks.db`），与业务
        数据源、与 app.db 都分开：任务写坏最多影响任务面板，不会污染
        问答用的元数据/缓存/会话。
        """
        path = (self.config.task_store_path or "").strip()
        if not path:
            self.task_store = None
            return
        from .tasks import TaskStore

        self.task_store = TaskStore(
            path, project_id=self.config.project_id,
        )

    # ------------------------------------------------------------ 技能装配
    def _build_skills(self) -> None:
        """装配技能目录（`SKILL.md`）。**失败不阻断启动**，但必须可见。

        技能是"声明式档"的文件格式：纯文本流程说明，按 description 匹配后
        整份加载。与知识库的分工是**事实 vs 流程**（见 `contracts/skill.py`）。

        装配期一次加载、运行期只读——技能在运行期被换掉会让
        "同一问题的行为"不可复现，而缓存指纹与回归测试都建立在可复现上。
        """
        from .skills import LoadedSkillCatalog, SkillLoader

        cfg = self.config.skills
        if not cfg.enabled:
            self.skill_catalog = LoadedSkillCatalog()
            self.skill_report = None
            return

        loader = SkillLoader(max_body_chars=cfg.max_body_chars)
        try:
            source_id = self.config.resolve_source().source_id
        except Exception:  # noqa: BLE001 - 配置未就绪时按全局处理
            source_id = None
        self.skill_catalog = loader.load(
            project_dirs=cfg.dirs,
            external_dirs=cfg.external_dirs,
            enabled_external=cfg.enabled_external,
            source_id=source_id,
        )
        self.skill_report = loader.report

    def skills(self) -> list[Any]:
        """已加载技能清单（管理界面用）。"""
        return self.skill_catalog.all() if self.skill_catalog else []

    # ------------------------------------------------------------ 知识库装配
    def _build_knowledge(self, *, auto_generate: bool = True) -> None:
        """装配知识库，并在有元数据快照时自动生成 schema 条目。

        注意时序：`connect()` 时元数据快照可能还不存在（要 `refresh_snapshot()`
        才有），因此自动生成**必须可重复调用**——它是幂等的，
        所以 `refresh_snapshot()` 之后会再触发一次，把库表结构补进知识库。
        """
        if not self.config.knowledge.enabled or self.storage is None:
            self._knowledge = None
            return

        from .knowledge import KnowledgeService

        if self._knowledge is None:
            self._knowledge = KnowledgeService(
                self.storage.knowledge,
                vector_store=self.storage.vector,
                hybrid=self.config.knowledge.hybrid,
            )
        if not (auto_generate and self.config.knowledge.auto_generate_from_comments):
            return
        for sid in self.config.sources:
            tables = self._catalog.tables(sid)
            if tables:
                self._knowledge.auto_generate_from_comments(sid, tables)

    # ------------------------------------------------------------ 管线装配
    def _build_pipeline(self) -> None:
        """装配查询管线：规划器 + 编译器 + 守门 + 缓存 + 编排。

        规划器选择（`config.agent.planner`）：
            `"agent"`  **默认**：智能体模式；线性管线只作为 `nl2sql.solve`
                       工具与无模型时的兜底（规划器取 hybrid/rule）
            `"rule"`   确定性规则规划器，零模型依赖
            `"llm"`    模型驱动
            `"hybrid"` **规则优先 + 模型兜底**（需注入 provider）
            `"auto"`   旧默认：有可用模型则 hybrid，否则 rule

        hybrid 的依据是实测：规则与模型覆盖不同的题，合并能提升准确率，
        同时把"确定的题"留在零延迟、零成本、可复现的路径上。
        """
        from .agent import AgentGraph, build_default_graph
        from .cache import CacheService
        from .dialect import SqlCompiler, SqlValidator
        from .guard import Guard
        from .llm import HybridPlanner, LLMPlanner, NullLLM, RulePlanner

        cfg = self.config.resolve_source()
        adapter = self._adapters[cfg.source_id]
        caps = adapter.capabilities

        model = self.semantic_model
        provider = self.llm_provider or NullLLM()
        llm_ready = bool(provider.available())

        # 多模型路由：让 planner / agent 各自绑定不同模型（见 nl2sql/llm/router.py）。
        # 未配置多模型时，router 对任何组件都回落 default provider，行为与旧版一致。
        from .llm.router import ModelRouter

        self.model_router = ModelRouter(
            default=provider,
            models=list(self.config.agent.models),
            bindings=self.config.agent.model_bindings,
        )
        planner_provider = self.model_router.provider_for("planner")
        agent_provider = self.model_router.provider_for("agent")
        planner_ready = bool(planner_provider.available())

        configured_mode = self.config.agent.planner
        mode = configured_mode
        if mode == "agent":
            # 默认模式：线性管线不再是主路径，而是 `nl2sql.solve` 工具与
            # 无模型时的兜底。它的规划器仍选实测最优的 hybrid（无模型则 rule），
            # 这样 agent 调 solve 拿到的计划质量与其他模式一致。
            mode = "hybrid" if planner_ready else "rule"
        elif mode == "auto":
            # 旧默认：有模型就用 **hybrid（规则优先 + 模型兜底）**。
            #
            # 依据（S3c 扩容后重测，黄金集 30 题，同一 Key）：
            #
            #   rule              25/30 = 83.3%   0 次调用   全部确定性
            #   hybrid            25/30 = 83.3%   ~1 次调用  29/30 确定性
            #   hybrid_verified   25/30 = 83.3%   ~30 次调用 不确定
            #   llm               23/30 = 76.7%   30 次调用  不确定
            #
            # 三种准确率并列，那么决策变量就只剩**代价与确定性**：
            # hybrid 用约 1 次调用拿到并列最高分，且 29/30 的题走确定性路径
            # （缓存指纹稳定、结果可复现、便于回归）。
            #
            # 注意这推翻了两件事：
            #   * 早先"llm 更准"的结论（那时语义层只会表达 21/30 种问法，
            #     规则规划器覆盖率不足才显得模型更强）——见 docs/07
            #   * "hybrid 准确率≈rule 但省调用"的定位：现在它的意义是
            #     **并列最高分 + 最低代价**，而不是"省钱但略差"
            #
            # 没有可用模型时退化为 rule（hybrid 没有模型就是 rule）。
            mode = "hybrid" if planner_ready else "rule"

        planner: object
        if mode == "llm" and planner_ready:
            planner = LLMPlanner(planner_provider, model)
            self.planner_mode = "llm"
        elif mode == "hybrid_verified" and planner_ready:
            from .llm import PlanVerifier, VerifiedHybridPlanner

            planner = VerifiedHybridPlanner(
                RulePlanner(model), LLMPlanner(planner_provider, model),
                verifier=PlanVerifier(planner_provider, model),
            )
            self.planner_mode = "hybrid_verified"
        elif mode in ("hybrid", "hybrid_verified"):
            planner = HybridPlanner(
                RulePlanner(model), LLMPlanner(planner_provider, model) if planner_ready else None,
            )
            self.planner_mode = "rule(hybrid 降级)"
        else:
            planner = RulePlanner(model)
            self.planner_mode = "rule"

        self._cache = CacheService(
            self.storage.cache,  # type: ignore[union-attr]
            enabled=self.config.cache.enabled,
            ttl_seconds=self.config.cache.ttl_seconds,
        )
        self._validator = SqlValidator(caps, self._catalog.tables(cfg.source_id))
        self._guard = Guard(caps, max_rows=self.config.safety.max_rows,
                            timeout_s=self.config.safety.timeout_s)
        self._pipeline_planner = planner

        self._agent = AgentGraph(
            build_default_graph(),
            planner=planner,
            compiler=SqlCompiler(caps),
            guard=self._guard,
            adapter=adapter,
            semantic_model=model,
            cache=self._cache,
            validator=self._validator,
            history=self.storage.meta,  # type: ignore[union-attr]
            knowledge=self._knowledge,
            max_rows=self.config.safety.max_rows,
            timeout_s=self.config.safety.timeout_s,
        )
        self._build_agent_runtime(configured_mode, agent_provider, model, adapter, caps)

    # ------------------------------------------------------------ agent 装配
    def _build_agent_runtime(self, mode: str, provider: Any, model: Any,
                             adapter: Any, caps: Any) -> None:
        """装配工具注册表与 agent 运行时。

        与线性管线的区别：这里注册的是**工具**，运行时会在循环里
        让模型自主选择调用哪个、以及失败后怎么改。线性管线本身
        被包装成 `nl2sql.solve` 工具——旧能力不丢，只是从"唯一路径"
        变成"其中一个选项"。
        """
        from .agent.builtin import BuiltinDeps, build_builtin_tools
        from .agent.runtime import RunConfig
        from .contracts.tool import CAPABILITIES, Capability
        from .dialect import SqlCompiler
        from .plugins import ToolRegistry
        from .plugins.loader import PluginLoader

        cfg = self.config.sources[self.config.resolve_source().source_id]
        adapter_caps = adapter.capabilities

        # 授予哪些能力由配置决定——**能力是显式授予的，不是默认可得的**
        granted_names = list(self.config.agent.capabilities)
        granted = tuple(
            Capability(name=n, granted_by="config")
            for n in granted_names if n in CAPABILITIES
        )
        registry = ToolRegistry(granted=granted, origin="core")

        self._tool_deps = BuiltinDeps(
            semantic_model=model,
            compiler=SqlCompiler(adapter_caps),
            guard=self._guard,
            adapter=adapter,
            cache=self._cache,
            catalog=self._catalog,
            knowledge=self._knowledge,
            planner=self._pipeline_planner,
            skill_catalog=self.skill_catalog,
            # M7：任务库与项目信息按需装配。默认项目（无任务库）不注册
            # 项目/任务工具——工具清单与 M7 之前保持一致，旧断言不被动摇。
            task_store=self.task_store,
            project_info=self._project_info if self.task_store is not None else None,
            project_manager=self.project_manager,
        )
        registered, skipped = 0, []
        disabled_tools = set(self.config.agent.disabled_tools)
        for tool in build_builtin_tools(self._tool_deps):
            need = set(tool.spec.requires)
            if need - {c.name for c in granted}:
                # 能力未授予的工具不注册。它的 description 也就不会出现在
                # 模型的工具清单里——模型不会去调一个它看不见的工具。
                skipped.append(tool.spec.name)
                continue
            if tool.spec.name in disabled_tools:
                # 用户主动停用：同样不注册。这是**收紧**操作。
                skipped.append(tool.spec.name)
                continue
            registry.register(tool)
            registered += 1
        self.tool_skipped = skipped

        # 加载外部插件（可选）。单个插件坏掉不影响启动。
        plugins_dir = self.config.agent.plugins_dir
        self.plugin_errors: list[str] = []
        self.plugins_dir = plugins_dir
        self.plugin_manifests: list[dict[str, Any]] = []
        # 插件白名单：**空集 = 不加载任何外部插件**。
        #
        # 这里一开始写成了"空集 = 不设限 = 全加载"，方向是反的：
        # 插件是可执行代码，默认必须**不运行**，由用户显式点名才加载。
        # 想省事的用户可以显式写 `enabled_plugins = ["*"]`。
        allow_all = "*" in self.config.agent.enabled_plugins
        allowed_plugins = set(self.config.agent.enabled_plugins) - {"*"}
        if plugins_dir and (allowed_plugins or allow_all):
            loader = PluginLoader()
            for loaded in loader.load_all(plugins_dir):
                m = loaded.manifest
                if not allow_all and m.name not in allowed_plugins:
                    self.plugin_errors.append(
                        f"{m.name}: 不在 plugins.enabled 白名单中，未加载"
                    )
                    continue
                # 记下清单供管理界面展示（含未注册的工具规格）
                self.plugin_manifests.append({
                    "name": m.name,
                    "version": m.version,
                    "description": m.description,
                    "author": m.author,
                    "path": str(m.path) if m.path else "",
                    "requires": list(m.requires),
                    "warnings": list(loaded.warnings),
                    "tool_specs": [t.spec for t in loaded.tools],
                })
                # 插件能力不会超出它声明的范围；但**核心可以收回**：
                # 只授予配置里也允许的能力。
                plugin_caps = {c.name for c in loaded.capabilities}
                effective = plugin_caps & {c.name for c in granted}
                if plugin_caps - effective:
                    self.plugin_errors.append(
                        f"{m.name}: 能力 "
                        f"{sorted(plugin_caps - effective)} 未被配置授予，"
                        f"其工具不会注册"
                    )
                    continue
                for tool in loaded.tools:
                    # 停用的工具不注册——它的说明也就不进入模型的工具清单
                    if tool.spec.name in disabled_tools:
                        continue
                    try:
                        registry.register(tool,
                                          origin=f"plugin:{m.name}")
                        registered += 1
                    except (ValueError, PermissionError) as e:
                        self.plugin_errors.append(
                            f"{m.name}/{tool.spec.name}: {e}")
            self.plugin_errors.extend(loader.errors)

        self.tools = registry
        run_cfg = RunConfig(
            max_steps=self.config.agent.max_steps,
            max_repeat=self.config.agent.max_repeat,
            temperature=self.config.agent.temperature,
        )
        from .agent.factory import make_runtime

        # 技能目录只进**目录**（name + description），正文按需通过 skill.load
        # 加载。没有技能时为空串，system prompt 与加机制之前逐字相同
        # （P0 的"机制通了、行为不变"断言仍成立）。
        skill_brief = ""
        if self.skill_catalog is not None:
            skill_brief = self.skill_catalog.catalog_text(
                source_id=cfg.source_id)

        self._runtime, runtime_note = make_runtime(
            self.config.agent.runtime,
            provider=provider, registry=registry, config=run_cfg,
            capabilities=granted,
            project_brief=self._project_brief(),
            schema_brief=self._schema_brief(),
            skill_brief=skill_brief,
            on_tool_call=self._record_tool_call,
        )
        # 降级要留痕：用户以为在跑图执行器、实际没有，是最难排查的那种沉默
        self.runtime_note = runtime_note
        if mode == "agent":
            self.planner_mode = ("agent" if provider.available()
                                 else "rule(agent 降级：无模型)")

    def _schema_brief(self) -> str:
        """渲染库表事实，供决策 Prompt 直接引用。

        为什么直接喂而不是让模型去调工具：
            内部试用里问"这个库有什么数据"，模型从语义摘要推断出三张维度表，
            漏了 dim_product、事实表也说得含糊。它不算错（有依据），
            但明显不完整——而完整的表清单我们本来就有。
            把事实摆在 Prompt 里，比要求模型"先去查"更省一轮调用也更准。

        只给"表名 + 行数 + 列名"，不给类型与注释：
        决策阶段够用，且能控制 Prompt 体积。
        """
        if self._catalog is None:
            return ""
        lines: list[str] = []
        for sid in self.config.sources:
            tables = self._catalog.tables(sid)
            if not tables:
                continue
            if len(self.config.sources) > 1:
                lines.append(f"[数据源 {sid}]")
            for t in tables:
                cols = "、".join(c.name for c in t.columns)
                rows = f"{t.row_estimate} 行" if t.row_estimate is not None else "行数未知"
                lines.append(f"- {t.name}（{rows}）：{cols}")
        return "\n".join(lines)

    # ------------------------------------------------------------ 项目上下文（M7）
    def _project_info(self) -> dict[str, Any]:
        """当前项目信息（`project.info` 工具与界面用）。

        只给**安全字段**：数据源路径/主机/库名/标签，绝不带密码与凭据。
        任务清单只给概要（id/名称/版本/更新时间），正文走 `task.get`。
        """
        sources: list[dict[str, Any]] = []
        for sid, sc in self.config.sources.items():
            item: dict[str, Any] = {
                "source_id": sid,
                "adapter": sc.adapter,
                "label": sc.label or sid,
            }
            if sc.adapter == "sqlite":
                item["path"] = sc.options.path
            elif sc.adapter == "jdbc":
                item["jdbc_url"] = (sc.options.params or {}).get("jdbc_url", "")
            else:
                item["host"] = sc.options.host
                item["port"] = sc.options.port
                item["database"] = sc.options.database
            sources.append(item)
        tasks = self.task_store.list() if self.task_store is not None else []
        return {
            "project_id": self.config.project_id,
            "name": self.config.project_name or self.config.project_id,
            "description": self.config.project_description,
            "sources": sources,
            "task_count": len(tasks),
            "tasks_enabled": self.task_store is not None,
            "tasks": [
                {
                    "task_id": t.task_id,
                    "name": t.name,
                    "revision": t.revision,
                    "updated_at": t.updated_at,
                    "last_status": t.last_status,
                }
                for t in tasks[:20]
            ],
        }

    def _project_brief(self) -> str:
        """把「当前项目」压成一小段常驻 Prompt（没有项目配置时为空串）。

        为什么常驻而不是每次调 `project.info`：
            模型判断"要不要创建任务"需要知道当前项目有没有任务库、有哪些
            数据源；这段信息很小，常驻比多调一轮工具更省、也更稳。
            空串时 system prompt 与 M7 之前逐字相同（旧回归不受影响）。
        """
        name = (self.config.project_name or "").strip()
        description = (self.config.project_description or "").strip()
        if not name and not description and self.task_store is None:
            return ""
        lines: list[str] = [
            f"- 项目：{name or self.config.project_id}"
            f"（id={self.config.project_id}）"
        ]
        if description:
            lines.append(f"- 项目描述：{description}")
        if self.config.sources:
            src = "、".join(
                f"{sc.label or sid}（{sc.adapter}，source_id={sid}）"
                for sid, sc in self.config.sources.items()
            )
            lines.append(f"- 数据源：{src}")
        if (getattr(self.config, "semantic_mode", "auto") or "auto") == "none":
            lines.append(
                "- 语义层：本项目**未配置指标/维度定义**。不要调用 "
                "nl2sql.solve（会因缺指标定义而失败）；看表用 schema.describe，"
                "取数直接写只读 SQL 调 sql.plan / sql.execute，并如实说明"
                "结果口径由你自己拼的 SQL 决定。"
            )
        if self.task_store is not None:
            tasks = self.task_store.list()
            names = "、".join(t.name for t in tasks[:5])
            lines.append(
                f"- 已有任务：{len(tasks)} 条"
                + (f"（{names}）" if names else "")
            )
            lines.append(
                "- 任务操作：用 task.list / task.get 查看，task.create 创建、"
                "task.update 修改；**任务只保存 SQL，不自动执行、不写业务数据**，"
                "AI 修改会自动追加 `-- ai修改，时间` 注释并生成新版本。"
            )
        else:
            lines.append("- 本次运行未启用任务库，不能创建/修改任务。")
        if self.project_manager is not None:
            lines.append(
                "- 项目管理：用户说「新建/创建项目」「删除项目」「我有哪些项目」时，"
                "用 project.list / project.create / project.delete 操作。"
                "**创建项目必须先向用户确认数据源**（连 MySQL/Postgres 还是 SQLite，"
                "以及连接信息），不要凭空假设；删除项目前要跟用户二次确认。"
                "project.delete 首次调用会被系统拦截并生成一次性确认码，"
                "必须等用户明确回复确认码后才能再次调用完成删除。"
            )
        return "\n".join(lines)

    # ------------------------------------------------------------ 运行期管理
    def apply_runtime_settings(self) -> None:
        """把 `AgentConfig` 的运行期参数同步到已装配的组件。

        **这是"改配置无需重启"的落点**：循环参数与 Prompt 模板都不涉及
        模块导入，所以可以就地更新。插件代码的增删不在此列（需重启）。
        """
        if self._runtime is None:
            return
        cfg = self._runtime.config
        cfg.max_steps = self.config.agent.max_steps
        cfg.max_repeat = self.config.agent.max_repeat
        cfg.temperature = self.config.agent.temperature
        self._runtime.set_system_prompt(self._load_decision_prompt())
        self._runtime.set_schema_brief(self._schema_brief())
        self._runtime.set_project_brief(self._project_brief())
        if self.skill_catalog is not None:
            self._runtime.set_skill_brief(self.skill_catalog.catalog_text(
                source_id=self.config.resolve_source().source_id))

    def _load_decision_prompt(self) -> str:
        """加载外置决策 Prompt。读不到时回退内置默认，**但不再静默**。

        P0.5 修的就是这个"静默"：原来文件不存在、路径写错、读不了都
        `return ""`，用户以为自己的 Prompt 生效了，其实用的是内置的。
        那与本项目反复强调的"不静默"原则直接冲突。

        现在仍然回退（可用性优先：用户可能刚删了文件），
        但把原因记进 `skill_report.prompt_issues`，透出到管理界面。
        """
        spec = (self.config.agent.prompt_files or {}).get("decision")
        if not spec:
            return ""
        if not os.path.isfile(spec):
            self._note_prompt_issue(
                f"decision Prompt 路径不存在: {spec}——已回退内置 Prompt"
                f"（你的外置 Prompt **没有生效**）"
            )
            return ""
        try:
            with open(spec, encoding="utf-8") as f:
                text = f.read()
        except OSError as e:
            self._note_prompt_issue(
                f"decision Prompt 读取失败: {spec}（{e}）——已回退内置 Prompt"
            )
            return ""
        if not text.strip():
            self._note_prompt_issue(
                f"decision Prompt 是空文件: {spec}——已回退内置 Prompt"
            )
            return ""
        return text

    def _note_prompt_issue(self, message: str) -> None:
        """把 Prompt 加载问题挂到报告上，让界面能显示。"""
        if self.skill_report is None:
            # 技能机制关掉时也要能透出 Prompt 问题，所以单独兜一份
            from .skills import SkillLoadReport

            self.skill_report = SkillLoadReport()
        self.skill_report.prompt_issues.append(message)

    def all_tool_specs(self) -> list[Any]:
        """工具规格**全集**：内置 + 插件，含未注册的。

        管理界面靠它展示"有哪些可启用"。若只看注册表，被停用或
        未授权的工具就消失了，用户找不到它们，也就无从恢复。
        """
        from .agent.builtin import builtin_tool_specs

        specs: list[Any] = list(builtin_tool_specs())
        seen = {s.name for s in specs}
        for manifest in getattr(self, "plugin_manifests", []) or []:
            for spec in manifest.get("tool_specs", []):
                if spec.name not in seen:
                    specs.append(spec)
                    seen.add(spec.name)
        return specs

    def rebuild_toolset(self) -> None:
        """按当前配置重新装配工具集（能力或停用清单变更后调用）。

        与首次装配的区别：**不重新导入插件模块**——
        Python 卸载已导入模块有诡异问题（旧引用仍活、单例残留），
        个人工具不值得冒这个险。插件代码的增删请重启进程。
        """
        if self._agent is None or self.storage is None:
            return  # 尚未 connect
        cfg = self.config.resolve_source()
        adapter = self._adapters.get(cfg.source_id)
        if adapter is None:
            return
        from .llm import NullLLM

        provider = self.llm_provider or NullLLM()
        mode = self.config.agent.planner
        if mode == "auto":
            mode = "llm" if provider.available() else "rule"
        self._build_agent_runtime(mode, provider, self.semantic_model,
                                  adapter, adapter.capabilities)
        self.apply_runtime_settings()

    # ------------------------------------------------------------ 内置注册
    def _register_builtins(self) -> None:
        """注册内置实现。外部可在构造前用 `registry` 参数覆盖或新增。"""
        from .sources.sqlite import SqliteAdapter

        if not self.registry.adapters.has("sqlite"):
            self.registry.adapters.register("sqlite", SqliteAdapter)

        from .storage.memory_vector import HashEmbedder, MemoryVectorStore

        if not self.registry.embedders.has("hash"):
            self.registry.embedders.register("hash", HashEmbedder)
        if not self.registry.vector_stores.has("memory"):
            self.registry.vector_stores.register("memory", MemoryVectorStore)

    # ------------------------------------------------------------ 门面方法
    def ask(
        self,
        question: str,
        *,
        source_id: str | None = None,
        now: str | None = None,
        use_cache: bool | None = None,
        session_id: str | None = None,
        on_event: Callable[[dict[str, Any]], None] | None = None,
    ) -> QueryOutcome:
        """自然语言 → SQL + 结果表。agent 模式下走工具循环。

        Args:
            question: 业务问题（自然语言）。
            source_id: 数据源标识；None 用默认数据源。
            now: 相对时间锚点（ISO 日期）。**评测/复现时必须显式传入**，
                否则相对时间（本月/上月等）会以真实今天为锚点，结果随日期漂移。
            use_cache: 覆盖配置中的缓存开关。
            session_id: 会话标识。**agent 模式（尤其澄清）必须传**，
                否则下一轮接不上上下文。不传时自动生成单轮会话。
            on_event: 进度事件回调（SSE 用）。**只对 agent 模式生效**——
                线性管线是同步的一次性调用，没有中间状态可报。
                回调抛异常不会影响查询。

        Returns:
            `QueryOutcome`。失败不抛异常，而是带 status/message/suggestions。
            agent 模式下可能返回 `status="need_clarification"`——
            这是**正常状态**：智能体在信息不足时选择不猜。
        """
        source_cfg = self.config.resolve_source(source_id)
        # 相对时间（本月/上月/昨天）必须有锚点，否则规划器会静默丢掉时间
        # 条件、把"上个月"答成全时段（实测踩过：status=ok 但口径是错的）。
        # 优先级：显式参数 > 配置 > 真实今天。评测/复现仍应显式传 now。
        # 非法锚点**不能静默当成没填**：直接返回明确错误，避免相对时间被悄悄忽略。
        raw_now = now or self.config.now
        try:
            resolved_now = normalize_now(raw_now) or date.today().isoformat()
        except InvalidTimeAnchor as exc:
            return QueryOutcome(
                status="error", question=question,
                source_id=source_cfg.source_id,
                error_code="INVALID_TIME_ANCHOR",
                message=str(exc),
                suggestions=[f"把时间锚点改成 {DATE_HINT}，或留空使用今天"],
                notes=[f"收到的时间锚点: {raw_now!r}"],
            )

        self.connect()
        if self._agent is None:
            return self._not_ready(question, source_cfg.source_id, resolved_now)

        # agent 模式：交给运行时循环
        if (self.config.agent.planner == "agent"
                and self._runtime is not None
                and self._runtime.available()):
            return self._run_agent(
                question, source_id=source_cfg.source_id,
                now=resolved_now, session_id=session_id,
                on_event=on_event,
            )

        outcome = self._agent.run(
            question, source_id=source_cfg.source_id, now=resolved_now,
            use_cache=use_cache,
        )
        self._record_query(outcome)
        return outcome

    # ------------------------------------------------------------ 观测写入
    def _record_query(self, outcome: QueryOutcome, *,
                      session_id: str = "", steps: int = 0) -> None:
        """把一次问答写入观测存储（append-only）。

        **写入失败不影响问答**：统计是旁路。这条原则与历史写入一致——
        一个用来"看趋势"的表，不能因为磁盘满或锁表把查询本身搞挂。
        """
        store = getattr(self.storage, "stats", None) if self.storage else None
        if store is None:
            return
        try:
            from datetime import datetime

            from .contracts.storage import QueryLogRecord

            store.add_query(QueryLogRecord(
                created_at=datetime.now().replace(microsecond=0).isoformat(),
                source_id=outcome.source_id or "",
                status=str(outcome.status),
                question=outcome.question,
                session_id=session_id,
                planner=self.planner_mode,
                runtime=self.runtime_name,
                error_code=outcome.error_code,
                cached=bool(outcome.cached),
                elapsed_ms=int(outcome.elapsed_ms or 0),
                row_count=int(outcome.result.row_count) if outcome.result else 0,
                steps=int(steps),
            ))
        except Exception:  # noqa: BLE001 - 观测是旁路
            pass

    def _record_tool_call(self, payload: dict[str, Any]) -> None:
        """工具调用观测回调（由 AgentCore 在每次 invoke 后调用）。"""
        store = getattr(self.storage, "stats", None) if self.storage else None
        if store is None:
            return
        try:
            from datetime import datetime

            from .contracts.storage import ToolCallRecord

            store.add_tool_call(ToolCallRecord(
                created_at=datetime.now().replace(microsecond=0).isoformat(),
                tool=str(payload.get("tool") or ""),
                ok=bool(payload.get("ok")),
                elapsed_ms=int(payload.get("elapsed_ms") or 0),
                session_id=str(payload.get("session_id") or ""),
                source_id=str(payload.get("source_id") or ""),
                error=payload.get("error") or None,
            ))
        except Exception:  # noqa: BLE001
            pass

    # ------------------------------------------------------------ agent 运行
    def _run_agent(self, question: str, *, source_id: str, now: str | None,
                   session_id: str | None,
                   on_event: Callable[[dict[str, Any]], None] | None = None
                   ) -> QueryOutcome:
        """跑一轮 agent 循环，并负责会话的读写与资源注入。"""
        import uuid

        from .contracts.session import SessionState

        store = self.storage.sessions if self.storage else None
        sid = session_id or uuid.uuid4().hex[:16]
        session = store.load(sid) if store is not None else None
        if session is None:
            session = SessionState(session_id=sid, source_id=source_id)
        # 时间锚点：会话已有时沿用，避免用户回答澄清问题后「本月」漂移
        session.now = session.now or now
        session.source_id = source_id

        adapter = self._adapters.get(source_id)
        # 各数据源的适配器方言：任务工具保存/修改 SQL 时按同一方言做语法解析
        # （与任务执行一致；"" 键 = 默认源，供未绑定 source_id 的任务使用）
        source_dialects = {
            sid: dialect_for_adapter(getattr(cfg, "adapter", ""))
            for sid, cfg in self.config.sources.items()
        }
        try:
            default_sid = self.config.resolve_source().source_id
            source_dialects[""] = source_dialects.get(default_sid, "")
        except Exception:  # noqa: BLE001 - 默认源解析失败不阻塞本轮问答
            source_dialects[""] = ""
        resources = {
            "semantic_model": self.semantic_model,
            "compiler": self._tool_deps.compiler,
            "guard": self._guard,
            "adapter": adapter,
            "cache": self._cache,
            "catalog": self._catalog,
            "knowledge": self._knowledge,
            "planner": self._pipeline_planner,
            "skill_catalog": self.skill_catalog,
            "max_rows": self.config.safety.max_rows,
            "source_dialects": source_dialects,
            # L2 绑定校验的表结构：快照读取 + 缺表时按需刷新（与 Web 壳同一套口径）
            "source_schemas": self.task_schema,
            "source_schema_refresh": self.refresh_task_schema,
            # M7：项目/任务工具的资源（未启用任务库时为 None，工具也不会注册）
            "task_store": self.task_store,
            "project_info": (self._project_info
                             if self.task_store is not None else None),
            # M7.5：跨项目管理回调（None = 未启用项目增删工具）
            "project_manager": self.project_manager,
        }

        def _pipeline(q: str, ctx: Any) -> QueryOutcome:
            """把线性管线暴露给 `nl2sql.solve` 工具。

            复用现有 `AgentGraph`，因此旧能力（校验、缓存、结果组装）
            一样生效——升级为 agent 不等于丢掉原来的东西。
            """
            assert self._agent is not None
            return self._agent.run(
                q, source_id=source_id, now=session.now,
                use_cache=self.config.cache.enabled,
            )

        resources["pipeline"] = _pipeline
        outcome = self._runtime.run(question, session=session,
                                    resources=resources,
                                    on_event=on_event)
        outcome.plan_fingerprint = outcome.plan_fingerprint or None
        # 观测：模型跑了几步（trace 里 decide_* 的条数）也要落库——
        # 步数是成本的可观测代理，压到 1 步和压到 8 步不是一回事。
        steps = sum(1 for key in outcome.trace if key.startswith("decide_"))
        self._record_query(outcome, session_id=sid, steps=steps)
        if store is not None:
            try:
                store.save(session)
            except Exception:  # noqa: BLE001 - 会话保存失败不该让问答失败
                pass
        # 把会话标识透出，界面下一轮要带上它
        outcome.notes.append(f"会话: {sid}")
        return outcome

    def new_session_id(self) -> str:
        import uuid

        return uuid.uuid4().hex[:16]

    def _not_ready(self, question: str, source_id: str, now: str | None) -> QueryOutcome:
        """保留的安全网：管线未装配时明确告知，而不是抛异常或返回假数据。"""
        return QueryOutcome(
            status="error", question=question, source_id=source_id,
            error_code="NOT_IMPLEMENTED",
            message="查询管线未装配。",
            suggestions=["检查 NL2SQLConfig 中数据源与语义模型配置"],
            notes=[f"nl2sql {__version__}"],
        )

    # ------------------------------------------------------------ 只读能力
    @property
    def runtime_name(self) -> str:
        """当前**实际生效**的执行器名（`loop` / `langgraph`）。"""
        return getattr(self._runtime, "name", "") or ""

    def runtime_describe(self) -> dict[str, Any]:
        """执行器的自述：名字、要的是什么、有没有降级、图长什么样。

        给界面与测试用。**降级必须能被看到**——`note` 非空就说明
        用户要的执行器没给成。
        """
        rt = self._runtime
        out: dict[str, Any] = {
            "name": self.runtime_name,
            "requested": self.config.agent.runtime,
            "note": self.runtime_note,
            "available": bool(rt is not None and rt.available()),
        }
        describe = getattr(rt, "describe", None)
        if callable(describe):
            try:
                out["graph"] = describe()
            except Exception:  # noqa: BLE001 - 自述失败不该影响接口
                pass
        return out

    def sources(self) -> list[str]:
        return sorted(self.config.sources)

    def capabilities(self, source_id: str | None = None) -> dict[str, Any]:
        """返回某数据源的能力声明，供壳层做界面降级。"""
        cfg = self.config.resolve_source(source_id)
        self.connect()
        adapter = self._adapters[cfg.source_id]
        caps = adapter.capabilities
        return {
            "dialect": caps.dialect,
            "sql": caps.sql,
            "pagination": caps.pagination,
            "supports_cte": caps.supports_cte,
            "supports_window": caps.supports_window,
            "identifier_quote": caps.identifier_quote,
        }

    def test_connection(self, source_id: str | None = None) -> dict[str, Any]:
        """连接自检。返回结构化结果而不是抛异常，便于壳层直接展示。"""
        cfg = self.config.resolve_source(source_id)
        self.connect()
        adapter = self._adapters[cfg.source_id]
        try:
            adapter.test_connection()
        except Exception as e:  # noqa: BLE001 - 自检失败是预期情况
            return {"ok": False, "source_id": cfg.source_id, "message": str(e)}
        return {"ok": True, "source_id": cfg.source_id, "dialect": adapter.capabilities.dialect}

    def tables(self, source_id: str | None = None) -> list[TableMeta]:
        """列出某数据源的表（来自本地快照，不实时连库）。"""
        cfg = self.config.resolve_source(source_id)
        self.connect()
        return self._catalog.tables(cfg.source_id)

    def adapter(self, source_id: str | None = None) -> Any:
        """返回某数据源的适配器（壳层做取值采样等只读探测用）。"""
        cfg = self.config.resolve_source(source_id)
        self.connect()
        return self._adapters.get(cfg.source_id)

    def task_schema(self, source_id: str | None = None) -> dict[str, list[str]]:
        """任务 SQL 绑定校验用的表结构（``{表: [列...]}``，来自本地快照，不连库）。"""
        cfg = self.config.resolve_source(source_id)
        self.connect()
        return {
            t.name: [c.name for c in t.columns]
            for t in self._catalog.tables(cfg.source_id)
        }

    def refresh_task_schema(self, source_id: str | None = None
                            ) -> dict[str, list[str]]:
        """刷新快照后再返回表结构。

        仅由 L2 绑定校验在「快照缺表」时按需调用一次（fingerprint 未变时
        catalog.refresh 不会重写快照）；不重建知识库/管线，避免保存请求变慢。
        """
        cfg = self.config.resolve_source(source_id)
        self.connect()
        self._catalog.refresh(cfg.source_id, force=False)
        return {
            t.name: [c.name for c in t.columns]
            for t in self._catalog.tables(cfg.source_id)
        }

    def refresh_snapshot(self, source_id: str | None = None, *,
                         force: bool = False) -> Any:
        """抽取/刷新元数据快照。随后把库表结构补进知识库与决策 Prompt。"""
        cfg = self.config.resolve_source(source_id)
        self.connect()
        meta = self._catalog.refresh(cfg.source_id, force=force)
        # 快照就绪后再触发一次自动生成（幂等，不会覆盖用户编辑）
        self._build_knowledge()
        # ★ 关键：装配管线时快照可能还不存在（首次启动），
        # 那时的 `schema_brief` 是空的。快照落盘后必须重新同步一次，
        # 否则模型永远看不到库表清单——这个漏同步真实导致过
        # "问库里有什么数据时漏表、事实表说不清"。
        self.apply_runtime_settings()
        return meta

    def ddl(self, source_id: str | None = None, **kwargs: Any) -> str:
        """渲染受限的精简 DDL（**不要全量塞 prompt**）。"""
        cfg = self.config.resolve_source(source_id)
        self.connect()
        return self._catalog.render_ddl(cfg.source_id, **kwargs)

    def history(self, *, source_id: str | None = None, limit: int = 50) -> list[Any]:
        """查询历史（个人场景的体验组成部分：可回看、可复用）。"""
        self.connect()
        sid = source_id or (
            self.config.resolve_source().source_id if self.config.sources else None
        )
        return self.storage.meta.list_history(source_id=sid, limit=limit)  # type: ignore[union-attr]

    # ------------------------------------------------------------ 观测（统计）
    def stats(self, *, since: str | None = None) -> dict[str, Any]:
        """使用统计：问答次数、状态分布、延迟分位、工具调用失败率。

        `since` 是 ISO 时间字符串（含则只统计该时刻之后）。口径见
        `docs/15`：**need_clarification 单列，不算失败**——追问是正常交互，
        把它算进失败率会让"主动澄清"看起来像系统出错。
        """
        self.connect()
        store = getattr(self.storage, "stats", None) if self.storage else None
        if store is None:
            # 统计不可用不该让管理页整页失败：返回空结构，界面显示"暂无数据"
            payload: dict[str, Any] = {
                "total": 0, "by_status": {}, "success": 0, "clarify": 0,
                "failure": 0, "success_rate": 0.0, "failure_rate": 0.0,
                "cached": 0, "cached_rate": 0.0,
                "latency_ms": {"p50": 0, "p95": 0, "avg": 0},
                "tools": {"total": 0, "failures": 0,
                          "failure_rate": 0.0, "by_tool": {}},
                "recent_failures": [],
            }
        else:
            payload = store.query_stats(since=since)
            payload["recent_failures"] = store.recent_failures(
                limit=10, since=since)
        payload["since"] = since
        payload["planner_mode"] = self.planner_mode
        payload["runtime"] = self.runtime_name
        return payload

    # ------------------------------------------------------------ 壳层接口
    def components(self) -> EngineComponents:
        """返回已装配组件的**只读视图**，替代壳层对私有属性的穿透。

        壳层需要 guard 执行手写 SQL / 任务、需要只读适配器做同步预演，
        这些都是合理需求；不合理的只是 `engine._agent._guard` 这种摸私有链。
        本方法把这条路径收成公开契约（`contracts/components.py`）。
        """
        self.connect()
        return EngineComponents(
            guard=self._guard,
            cache=self._cache,
            adapters=dict(self._adapters),
            catalog=self._catalog,
            knowledge=self._knowledge,
            agent=self._agent,
            runtime=self._runtime,
            task_store=self.task_store,
            tools=self.tools,
        )

    def status(self) -> dict[str, Any]:
        """门面自述：是否就绪、规划器/执行器、装配期的降级与跳过。

        壳层用它决定"能不能接查询"（替代 `engine._agent is None` 这类判断）。
        """
        self.connect()
        try:
            default_source = self.config.resolve_source(None).source_id
        except Exception:  # noqa: BLE001 - 没有数据源时也要能自述
            default_source = ""
        return {
            "ready": self._agent is not None and self._guard is not None,
            "planner_mode": self.planner_mode,
            "runtime": self.runtime_describe(),
            "runtime_note": self.runtime_note,
            "sources": self.sources(),
            "default_source": default_source,
            "task_store": self.task_store is not None,
            "tool_skipped": list(self.tool_skipped),
            "plugin_errors": list(self.plugin_errors),
        }

    def execute_sql(
        self,
        sql: str,
        *,
        source_id: str | None = None,
        question: str = "（手写 SQL）",
        notes: list[str] | None = None,
    ) -> QueryOutcome:
        """执行一段**只读** SQL（手写 SQL、任务 SQL、工作流步骤共用这一条路径）。

        为什么放在门面而不是壳层：守门、LIMIT、截断判定、缓存写入是**同一套**
        规则，壳层各写一遍就会漂移（此前 `/api/execute` 与 `task_exec` 就是
        两份几乎逐行重复的实现）。这里保留"不抛异常、失败进 QueryOutcome"
        的约定，壳层只负责渲染。
        """
        import time

        self.connect()
        if self._agent is None or self._guard is None:
            raise ConfigError("查询管线未就绪：缺少 SQL 守门组件")

        sid = self.config.resolve_source(source_id).source_id
        max_rows = self.config.safety.max_rows
        t0 = time.perf_counter()

        # SQL 级 LIMIT 取展示上限 + 1：适配器要能读到"多出的那一行"才判断得出
        # 截断（详见 sources/sqlite.py::execute 的约定说明）。
        decision = self._guard.check(sql, limit=max_rows + 1)
        if not decision.allowed:
            return QueryOutcome(
                status="blocked",
                question=question,
                source_id=sid,
                sql=sql,
                error_code="BLOCKED",
                message=decision.message or "SQL 被安全策略拒绝",
                suggestions=[decision.suggestion] if decision.suggestion else [],
                notes=[f"命中规则：{decision.rule}"],
                elapsed_ms=int((time.perf_counter() - t0) * 1000),
            )

        adapter = self._adapters.get(sid)
        if adapter is None:
            return QueryOutcome(
                status="error", question=question, source_id=sid, sql=sql,
                error_code="NO_ADAPTER", message=f"数据源未装配：{sid}",
                suggestions=["检查项目的数据源配置后重试"],
                elapsed_ms=int((time.perf_counter() - t0) * 1000),
            )

        try:
            result = adapter.execute(
                decision.sql,
                # 传**展示上限**：适配器内部自己取 N+1 行判断截断。
                limit=max_rows,
                timeout_s=self.config.safety.timeout_s,
            )
        except QueryTimeoutError as e:
            return QueryOutcome(
                status="timeout",
                question=question,
                source_id=sid,
                sql=decision.sql,
                error_code="TIMEOUT",
                message=f"查询超时：{e}",
                elapsed_ms=int((time.perf_counter() - t0) * 1000),
            )
        except Exception as e:  # noqa: BLE001 - 转成可展示的反馈
            return QueryOutcome(
                status="error",
                question=question,
                source_id=sid,
                sql=decision.sql,
                error_code=type(e).__name__,
                message=f"执行失败：{e}",
                suggestions=["检查字段名与语法，或先在数据库客户端验证该查询"],
                elapsed_ms=int((time.perf_counter() - t0) * 1000),
            )

        result.source_id = sid
        result.sql = decision.sql
        outcome = QueryOutcome(
            status="truncated" if result.truncated else (
                "empty" if result.row_count == 0 else "ok"),
            question=question,
            source_id=sid,
            sql=decision.sql,
            result=result,
            notes=notes if notes is not None
            else ["手写 SQL 执行（未经语义层校验，口径未验证）"],
            suggestions=(["结果被截断，可缩小范围或加 LIMIT"]
                         if result.truncated else []),
            elapsed_ms=int((time.perf_counter() - t0) * 1000),
        )
        # 手写/任务 SQL 的结果也缓存：重跑同一段 SQL 不必再打数据库。
        # 缓存失败不影响返回——缓存只是优化，不参与正确性判断。
        if self._cache is not None and not result.truncated:
            try:
                self._cache.store_sql(sid, decision.sql, result)
            except Exception:  # noqa: BLE001
                pass
        return outcome

    def run_task_sql(self, sql: str, *, source_id: str = "",
                     question: str = "") -> dict[str, Any]:
        """任务/工作流步骤的 SQL 执行：把 QueryOutcome 压成调度器要的四元组。

        返回 `{"status": "ok"|"error", "rows": int, "error": str, "elapsed_ms": int}`。
        调度器只关心成败与行数，不需要完整结果表（避免把大结果留在内存里）。
        """
        import time

        t0 = time.perf_counter()
        try:
            outcome = self.execute_sql(
                sql,
                source_id=source_id or None,
                question=question or "（任务 SQL）",
                notes=["任务执行（只读 SQL，未经语义层校验，口径未验证）"],
            )
        except Exception as e:  # noqa: BLE001 - 任务失败要变成结构化结果
            return {
                "status": "error",
                "rows": 0,
                "error": f"{type(e).__name__}: {e}",
                "elapsed_ms": int((time.perf_counter() - t0) * 1000),
            }
        ok = outcome.status in ("ok", "empty", "truncated")
        return {
            "status": "ok" if ok else "error",
            "rows": outcome.result.row_count if outcome.result is not None else 0,
            "error": "" if ok else (outcome.message or outcome.status),
            "elapsed_ms": int((time.perf_counter() - t0) * 1000),
        }

    def cache_stats(self) -> dict[str, Any]:
        """结果缓存的运行统计（命中率、条数等）；未启用时返回空 dict。"""
        self.connect()
        return self._cache.stats() if self._cache is not None else {}

    def invalidate_cache(self, source_id: str | None = None) -> int:
        """手动刷新某数据源的缓存，返回清掉的条数。"""
        self.connect()
        if self._cache is None:
            return 0
        sid = self.config.resolve_source(source_id).source_id
        return int(self._cache.invalidate(sid))

    def snapshot_info(self, source_id: str | None = None) -> dict[str, Any] | None:
        """当前快照的元信息（指纹/采集时间/表数）；无快照返回 None。"""
        self.connect()
        if self._catalog is None:
            return None
        sid = self.config.resolve_source(source_id).source_id
        meta = self._catalog.snapshot_meta(sid)
        if meta is None:
            return None
        return {
            "source_id": meta.source_id,
            "fingerprint": meta.fingerprint,
            "captured_at": meta.captured_at,
            "table_count": meta.table_count,
        }

    # ------------------------------------------------------------ 知识库
    def _require_knowledge(self) -> Any:
        self.connect()
        if self._knowledge is None:
            raise ConfigError("知识库未启用（config.knowledge.enabled = False）")
        return self._knowledge

    def knowledge_upsert(self, entry: KnowledgeEntry, *, note: str = "") -> KnowledgeEntry:
        """写入知识条目（免审，但留版本）。"""
        return self._require_knowledge().upsert(entry, note=note)

    def knowledge_upsert_many(self, entries: list[KnowledgeEntry], *,
                              note: str = "") -> list[KnowledgeEntry]:
        return self._require_knowledge().upsert_many(entries, note=note)

    def knowledge_list(self, *, source_id: str | None = None,
                       types: tuple[Any, ...] = (),
                       include_disabled: bool = False) -> list[KnowledgeEntry]:
        return self._require_knowledge().list(
            source_id=source_id, types=types, include_disabled=include_disabled)

    def knowledge_get(self, key: str) -> KnowledgeEntry | None:
        """按 key 取单条知识；不存在返回 None（壳层据此 404）。"""
        return self._require_knowledge().get(key)

    def knowledge_set_enabled(self, key: str, enabled: bool) -> None:
        """停用/启用某条知识。怀疑它污染结果时可立即下线。"""
        self._require_knowledge().set_enabled(key, enabled)

    def knowledge_delete(self, key: str) -> None:
        self._require_knowledge().delete(key)

    def knowledge_history(self, key: str) -> list[Any]:
        return self._require_knowledge().history(key)

    def knowledge_rollback(self, key: str, version: int) -> KnowledgeEntry:
        return self._require_knowledge().rollback(key, version)

    def knowledge_test_retrieve(
        self, text: str, *, source_id: str | None = None, top_k: int = 8,
    ) -> list[RetrievalHit]:
        """测试检索：查看某问题实际命中了哪些知识条目、为什么命中。

        这是知识库可用性的唯一可靠验证方式——没有它，
        "上传的知识是否生效"只能靠猜。
        """
        return self._require_knowledge().test_retrieve(
            text, source_id=source_id, top_k=top_k)

    def knowledge_few_shot(self, question: str, *, source_id: str | None = None,
                           top_k: int = 3) -> list[tuple[str, str]]:
        """取相似的历史 (问题, SQL) 对（供排查与调试）。"""
        return self._require_knowledge().few_shot_examples(
            question, source_id=source_id, top_k=top_k)

    def knowledge_reindex(self) -> int:
        """全量重建向量索引。换 embedding 模型后必须调用。"""
        return self._require_knowledge().reindex()

    def close(self) -> None:
        """释放适配器连接与存储句柄。壳层应在退出时调用。"""
        for adapter in self._adapters.values():
            try:
                adapter.close()
            except Exception:  # noqa: BLE001 - 关闭失败不应阻断退出
                pass
        self._adapters.clear()

        if self.storage is not None:
            from .storage import close_storage

            close_storage(self.storage)
            self.storage = None
        self._catalog = None
        self._knowledge = None
        self._cache = None
        self._agent = None

    def __enter__(self) -> "NL2SQL":
        return self.connect()

    def __exit__(self, *exc: object) -> None:
        self.close()
