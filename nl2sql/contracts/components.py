"""组件视图：门面向壳层暴露"已经装配好的执行组件"。

设计要点
--------
1. **这是门面的公开出口，不是内部结构**。壳层（Web / SDK / CLI）需要
   guard / cache / 只读适配器来执行任务、同步与手写 SQL，但**不应该**
   通过 `engine._agent._guard` 这类私有属性穿透——那样核心一改壳就碎。
2. **只读视角**：字段都是"拿到即可用"的引用，壳层不得借它写入或替换组件；
   真正的装配仍只发生在 `NL2SQL.connect()`。
3. **契约层不依赖任何实现**：这里只放标准库类型与 `Any` 占位。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping


@dataclass(frozen=True)
class EngineComponents:
    """一次 `NL2SQL.connect()` 之后的组件快照。

    `None` 表示该组件在当前项目里未装配（例如知识库关闭、任务库未启用）。
    """

    guard: Any = None
    cache: Any = None
    adapters: Mapping[str, Any] = field(default_factory=dict)
    catalog: Any = None
    knowledge: Any = None
    agent: Any = None
    runtime: Any = None
    task_store: Any = None
    tools: Any = None