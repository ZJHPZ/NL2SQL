"""守卫契约"红测"：当前实现放行、但设计上应拒绝的写法（阶段 2 / T2-5 转绿）。

这些用例是**债务账本**，不是功能测试：
- 现在它们必须 xfail（已知缺陷），CI 保持绿；
- 阶段 2 修复后它们会 XPASS（strict=True 会让 CI 变红），
  届时删掉 xfail 标记、改成正常断言，即为该步的验收通过。

对应设计契约：
- docs/17：UPDATE/DELETE 必须有非恒真 WHERE，且至少一个列条件；
- docs/01：用 AST 判语句类型，不用黑名单正则；
- 设计评审 S1-4/S1-5（_tmp/audit/设计评审-2026-11-09.md）。
"""

from __future__ import annotations

import pytest

from nl2sql.guard.write import WriteGuard

RED_CASES = [
    ("tautology_gt", "UPDATE fact_order SET amount=1 WHERE 2>1"),
    ("self_compare", "UPDATE fact_order SET amount=1 WHERE a=a"),
    ("zero_eq", "DELETE FROM fact_order WHERE 0=0"),
    (
        "write_subquery",
        "DELETE FROM fact_order WHERE order_id IN (SELECT order_id FROM fact_order)",
    ),
]


@pytest.mark.xfail(
    strict=True,
    reason="S1-4/S1-5：WHERE 未校验列引用、子查询写未拦截；阶段 2 T2-5 修复后删除本标记",
)
@pytest.mark.parametrize(
    "label,sql", RED_CASES, ids=[c[0] for c in RED_CASES]
)
def test_dangerous_write_should_be_rejected(label: str, sql: str) -> None:
    verdict = WriteGuard().check(sql)
    assert not verdict.allowed, f"{label} 当前被放行，且没有可读理由"


def test_normal_write_allowed() -> None:
    """正向对照：正常的列条件写语句必须放行（防止"修红测"时把正常路径也拦掉）。"""
    verdict = WriteGuard().check(
        "UPDATE fact_order SET amount=1 WHERE order_id='o1'"
    )
    assert verdict.allowed, verdict.reason