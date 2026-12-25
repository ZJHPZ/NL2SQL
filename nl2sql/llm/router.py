"""多模型路由：让不同组件（规划器 / 智能体）各自绑定不同的模型。

为什么需要这一层
----------------
核心层一直用**单一** provider 贯穿 planner / agent / runtime。多模型管理
要做的不是改 planner 的内部实现，而是在**装配层**把"哪个组件用哪个模型"
这个决定做掉，然后仍给每个组件一个单一的 provider——这样 planner 与
runtime 的代码一行都不用动。

模型配置来源（`config/nl2sql.toml`）：

    [[models]]
    name = "deepseek-flash"          # 唯一标识，[model] 段指向它
    vendor = "deepseek"
    base_url = "https://api.deepseek.com/v1"
    model = "deepseek-flash"
    api_key = "env:NL2SQL_LLM_API_KEY"   # 支持 env:NAME 引用或明文

    [model]
    planner = "deepseek-flash"       # 组件 -> 模型 name
    agent = "deepseek-flash"

`api_key` 遵循项目"密码不落盘"原则：写成 `env:NAME` 时从环境变量取；
未写或写 `env:` 时回落默认环境变量 `NL2SQL_LLM_API_KEY`。
"""
from __future__ import annotations

import os
from typing import Any

from .providers import DEFAULT_MODELS, NullLLM, OpenAICompatProvider

__all__ = ["ModelRouter", "resolve_api_key", "DEFAULT_API_KEY_ENV"]

DEFAULT_API_KEY_ENV = "NL2SQL_LLM_API_KEY"


def _build_provider(*, api_key: str | None, base_url: str | None,
                    model: str | None, vendor: str) -> Any:
    """等价于 `build_provider`，但放在这里避免与 `llm/__init__.py` 循环导入。

    配置齐全返回 `OpenAICompatProvider`，否则 `NullLLM`。
    """
    provider = OpenAICompatProvider(
        api_key=api_key, base_url=base_url,
        model=model or DEFAULT_MODELS.get(vendor, ""),
        vendor=vendor,
    )
    return provider if provider.available() else NullLLM()


def resolve_api_key(ref: str | None) -> str | None:
    """把 `api_key` 字段解析成真实 Key。

    - `None` / 空      → 回落默认环境变量 `NL2SQL_LLM_API_KEY`
    - `"env"`          → 同上
    - `"env:NAME"`     → 环境变量 NAME
    - 其它             → 视为明文（个人工具允许，但注释里建议用 env: 引用）
    """
    ref = (ref or "").strip()
    if not ref or ref == "env":
        return os.environ.get(DEFAULT_API_KEY_ENV)
    if ref.startswith("env:"):
        name = ref[4:].strip()
        return os.environ.get(name) if name else None
    return ref


class ModelRouter:
    """按组件名路由到对应模型 provider。

    用法（装配层）：
        router = ModelRouter(default=provider_from_env,
                             models=runtime_settings.models,
                             bindings=runtime_settings.model_bindings)
        planner_provider = router.provider_for("planner")
        agent_provider = router.provider_for("agent")
    """

    def __init__(self, *, default: Any, models: list[dict[str, str]] | None = None,
                 bindings: dict[str, str] | None = None) -> None:
        self.default = default if default is not None else NullLLM()
        self._providers: dict[str, Any] = {}
        self._bindings: dict[str, str] = dict(bindings or {})
        self._descriptions: dict[str, dict[str, str]] = {}

        for m in (models or []):
            name = m.get("name", "").strip()
            if not name:
                continue
            key = resolve_api_key(m.get("api_key"))
            provider = _build_provider(
                api_key=key,
                base_url=m.get("base_url") or None,
                model=m.get("model") or None,
                vendor=m.get("vendor") or "deepseek",
            )
            self._providers[name] = provider
            self._descriptions[name] = {
                "name": name,
                "vendor": m.get("vendor", ""),
                "base_url": m.get("base_url", ""),
                "model": m.get("model", ""),
                "has_key": bool(key),
            }

    # ------------------------------------------------------------ 查询
    def model_names(self) -> list[str]:
        """库中所有模型名（不含默认）。"""
        return list(self._providers.keys())

    def bindings(self) -> dict[str, str]:
        """组件 -> 模型 name 的绑定表（副本）。"""
        return dict(self._bindings)

    def describe(self) -> list[dict[str, Any]]:
        """供管理界面展示：每个模型的元信息 + 是否可用。"""
        out: list[dict[str, Any]] = []
        for name, meta in self._descriptions.items():
            p = self._providers.get(name)
            out.append({
                **meta,
                "available": bool(p is not None and p.available()),
            })
        return out

    # ------------------------------------------------------------ 路由
    def provider_for(self, component: str) -> Any:
        """返回某组件应使用的 provider。未绑定/绑定了不存在的模型时回落默认。"""
        target = self._bindings.get(component, "").strip()
        if target and target in self._providers:
            return self._providers[target]
        return self.default

    def has_model(self, name: str) -> bool:
        return name in self._providers
