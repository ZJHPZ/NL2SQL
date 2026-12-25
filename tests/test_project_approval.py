"""危险操作代码级审批验收：确认码闸门（不依赖提示词自律）。

守的口径：
    1. requires_approval=True 的工具首次调用**绝不执行**，返回 need_clarification
       并给出一枚 6 位一次性确认码；
    2. 下一轮只有确认码出现在**用户本轮真实输入**里才放行——模型自己在参数里
       编造/塞确认码不算；
    3. 确认码一次性（用后即焚）、与「会话 + 工具 + 关键参数」绑定；
       换个项目 id 必须重新确认；
    4. 普通工具（requires_approval=False）不受影响；
    5. project.delete 规格确实带上了 requires_approval=True。

运行:
    python tests/test_project_approval.py
"""
from __future__ import annotations

import json
import os
import re
import sys
from typing import Any

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

from nl2sql.agent.factory import make_runtime  # noqa: E402
from nl2sql.agent.machine import RunConfig  # noqa: E402
from nl2sql.contracts.llm import LLMResponse  # noqa: E402
from nl2sql.contracts.session import SessionState  # noqa: E402
from nl2sql.contracts.tool import (  # noqa: E402
    Capability,
    ToolResult,
    ToolSpec,
)
from nl2sql.plugins import ToolRegistry  # noqa: E402

NOW = "2024-06-30T00:00:00"
_failures: list[str] = []
_checks = 0


def check(cond: bool, label: str, detail: str = "") -> None:
    global _checks
    _checks += 1
    if cond:
        print(f"  ok    {label}")
    else:
        print(f"  FAIL  {label}  {detail}")
        _failures.append(f"{label} {detail}")


def section(t: str) -> None:
    print("\n" + "=" * 68)
    print(t)
    print("=" * 68)


class ScriptedProvider:
    name = "scripted"
    model = "scripted-1"

    def __init__(self, script: list[Any]) -> None:
        self._script = list(script)

    def available(self) -> bool:
        return True

    def chat(self, messages, **kwargs) -> LLMResponse:
        item = self._script.pop(0) if self._script else {
            "kind": "final", "answer": "（脚本用尽）"}
        text = item if isinstance(item, str) else json.dumps(
            item, ensure_ascii=False)
        return LLMResponse(text=text, model=self.model, latency_ms=1)


class DangerTool:
    """替身危险工具：记录真正被执行的次数与参数。"""

    def __init__(self, *, requires_approval: bool = True) -> None:
        self.spec = ToolSpec(
            name="demo.danger",
            description="替身危险操作",
            params={
                "type": "object",
                "properties": {
                    "project_id": {"type": "string"},
                    "note": {"type": "string"},
                },
                "required": ["project_id"],
            },
            requires=("project.write",),
            kind="write",
            requires_approval=requires_approval,
        )
        self.calls: list[dict] = []

    def run(self, args, ctx) -> ToolResult:
        self.calls.append(dict(args))
        return ToolResult(ok=True, data={"deleted": args.get("project_id")})


def _runtime(provider: ScriptedProvider, tool: DangerTool,
             **cfg_kwargs: Any) -> Any:
    reg = ToolRegistry(granted=(Capability(name="project.write"),), origin="core")
    reg.register(tool)
    cfg = RunConfig(max_steps=4, llm_retry_initial_delay=0.0,
                    tool_retry_initial_delay=0.0, **cfg_kwargs)
    rt, _note = make_runtime(
        "loop", provider=provider, registry=reg, config=cfg,
        capabilities=(Capability(name="project.write"),),
    )
    return rt


def _code(text: str) -> str:
    m = re.search(r"\b(\d{6})\b", text or "")
    return m.group(1) if m else ""


def test_spec() -> None:
    section("[A] 规格：project.delete 必须声明 requires_approval=True")
    from nl2sql.agent.tool_tasks import ProjectDeleteTool, ProjectCreateTool

    check(ProjectDeleteTool.spec.requires_approval is True,
          "project.delete 需要代码级审批")
    check(ProjectCreateTool.spec.requires_approval is False,
          "project.create 不强制审批（低风险写）")


def test_first_call_blocked_and_second_turn_passes() -> None:
    section("[B] 首调拦截 → 用户回复确认码 → 二次调用放行")
    tool = DangerTool()
    provider = ScriptedProvider([
        {"kind": "tool", "tool": "demo.danger",
         "args": {"project_id": "p1"}},
    ])
    rt = _runtime(provider, tool)
    session = SessionState(session_id="s-approval", source_id="shop", now=NOW)
    events: list[dict] = []

    out1 = rt.run("删掉 p1 项目", session=session,
                  on_event=lambda e: events.append(dict(e)))
    check(out1.status == "need_clarification", "首调不执行，状态为待确认",
          f"{out1.status} / {out1.message[:80]}")
    check(len(tool.calls) == 0, "首调工具真的没被执行", str(tool.calls))
    code = _code(out1.message)
    check(len(code) == 6, "提示里带 6 位一次性确认码", out1.message[:120])
    check(any(e.get("event") == "guard" and e.get("rule") == "approval"
              for e in events), "SSE 事件流里有 approval 守卫记录")

    # 第二轮：用户回复确认码，模型再次调用同一工具同一参数
    provider2 = ScriptedProvider([
        {"kind": "tool", "tool": "demo.danger",
         "args": {"project_id": "p1"}},
        {"kind": "final", "answer": "已删除 p1。"},
    ])
    rt2 = _runtime(provider2, tool)
    # 同一引擎在真实场景下复用 AgentCore；这里重建 runtime 会丢挑战，
    # 所以直接用同一 runtime 的 provider 脚本队列继续。
    rt._core._provider = provider2  # noqa: SLF001 - 测试注入
    out2 = rt.run(code, session=session)
    check(len(tool.calls) == 1 and tool.calls[0].get("project_id") == "p1",
          "用户回复确认码后工具被执行一次", str(tool.calls))
    check(out2.status == "ok", "第二轮正常收敛", f"{out2.status} {out2.message[:80]}")

    # 第三轮：同一确认码再次使用必须失效（一次性）
    provider3 = ScriptedProvider([
        {"kind": "tool", "tool": "demo.danger",
         "args": {"project_id": "p1"}},
    ])
    rt._core._provider = provider3  # noqa: SLF001
    out3 = rt.run(code, session=session)
    check(out3.status == "need_clarification" and len(tool.calls) == 1,
          "确认码用后即焚，复用被重新拦截", f"{out3.status} {len(tool.calls)}")


def test_code_must_come_from_user_input() -> None:
    section("[C] 确认码必须来自用户输入，模型参数里塞码不算")
    tool = DangerTool()
    provider = ScriptedProvider([
        {"kind": "tool", "tool": "demo.danger", "args": {"project_id": "p2"}},
    ])
    rt = _runtime(provider, tool)
    session = SessionState(session_id="s-approval-2", source_id="shop", now=NOW)
    out1 = rt.run("删掉 p2", session=session)
    code = _code(out1.message)
    check(len(code) == 6 and len(tool.calls) == 0, "先拿到挑战码且未执行")

    # 模型把确认码塞进工具参数，但用户本轮输入里没有确认码 → 必须继续拦截
    provider2 = ScriptedProvider([
        {"kind": "tool", "tool": "demo.danger",
         "args": {"project_id": "p2", "note": f"用户已确认 {code}"}},
    ])
    rt._core._provider = provider2  # noqa: SLF001
    out2 = rt.run("好的你看着办", session=session)
    check(out2.status == "need_clarification" and len(tool.calls) == 0,
          "★ 确认码不在用户输入里 → 不执行",
          f"{out2.status} calls={len(tool.calls)}")

    # 同一会话换成另一个项目 id：不能拿旧码去删新项目
    provider3 = ScriptedProvider([
        {"kind": "tool", "tool": "demo.danger", "args": {"project_id": "p3"}},
    ])
    rt._core._provider = provider3  # noqa: SLF001
    out3 = rt.run(code, session=session)
    check(out3.status == "need_clarification" and len(tool.calls) == 0,
          "★ 确认码绑定参数：换项目 id 需重新确认",
          f"{out3.status} calls={len(tool.calls)}")


def test_non_dangerous_tool_unaffected() -> None:
    section("[D] 普通工具不受审批影响；开关可关闭")
    tool = DangerTool(requires_approval=False)
    provider = ScriptedProvider([
        {"kind": "tool", "tool": "demo.danger", "args": {"project_id": "p9"}},
        {"kind": "final", "answer": "完成"},
    ])
    rt = _runtime(provider, tool)
    session = SessionState(session_id="s-approval-3", source_id="shop", now=NOW)
    out = rt.run("处理 p9", session=session)
    check(out.status == "ok" and len(tool.calls) == 1,
          "requires_approval=False 的工具直接执行",
          f"{out.status} calls={len(tool.calls)}")

    tool2 = DangerTool(requires_approval=True)
    provider2 = ScriptedProvider([
        {"kind": "tool", "tool": "demo.danger", "args": {"project_id": "p9"}},
        {"kind": "final", "answer": "完成"},
    ])
    rt2 = _runtime(provider2, tool2, require_approval_for_writes=False)
    out2 = rt2.run("处理 p9", session=session)
    check(out2.status == "ok" and len(tool2.calls) == 1,
          "显式关闭审批开关时放行（受控环境）",
          f"{out2.status} calls={len(tool2.calls)}")


def main() -> int:
    print("危险操作代码级审批验收（确认码闸门）")
    try:
        test_spec()
        test_first_call_blocked_and_second_turn_passes()
        test_code_must_come_from_user_input()
        test_non_dangerous_tool_unaffected()
    except Exception:
        import traceback
        traceback.print_exc()
        _failures.append("未捕获异常")
    print("\n" + "-" * 68)
    if _failures:
        print(f"失败 {len(_failures)} 项 / 共 {_checks} 项")
        for f in _failures:
            print("  -", f)
        return 1
    print(f"审批闸门验收全部通过（{_checks} 项）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
