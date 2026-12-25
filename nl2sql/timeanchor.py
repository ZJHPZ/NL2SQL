"""相对时间锚点（``now``）的校验与规范化。

锚点是「本月 / 上月 / 去年」这类相对时间的基准日，只接受 ISO 日期
（``YYYY-MM-DD``；带时间的 ISO 8601 取日期部分）。

为什么不能静默忽略：规划器里的 ``_anchor()`` 遇到解析失败会返回 None，
「上个月」就会被悄悄当成没有时间条件、答成全时段——错得很难发现。
所以这里统一抛 :class:`InvalidTimeAnchor`，由调用方（核心 ``ask()`` /
Web 入口 / 界面）转成明确的错误反馈，而不是当作没填。
"""
from __future__ import annotations

from datetime import date, datetime

__all__ = ["InvalidTimeAnchor", "normalize_now", "is_valid_now", "DATE_HINT"]

DATE_HINT = "YYYY-MM-DD（例如 2024-06-30）"


class InvalidTimeAnchor(ValueError):
    """时间锚点格式不合法。"""


def normalize_now(value: str | None) -> str | None:
    """None / 空白 → None；合法 ISO 日期或时间 → ``YYYY-MM-DD``；否则抛异常。

    只认 ISO 形态（带连字符的日期，可带时间）：``date.fromisoformat`` 在
    3.11+ 还接受 ``20240630`` 这类紧凑写法，这里刻意不收，保持输入形态唯一。
    """
    if value is None:
        return None
    raw = value.strip()
    if not raw:
        return None
    # 至少 10 个字符、第 5/8 位是连字符，挡掉 "20240630"、"2024/06/30" 等
    if len(raw) < 10 or raw[4] != "-" or raw[7] != "-":
        raise InvalidTimeAnchor(
            f"时间锚点 {raw!r} 不是合法日期，应为 {DATE_HINT}")
    try:
        day = date.fromisoformat(raw[:10])
    except ValueError:
        raise InvalidTimeAnchor(
            f"时间锚点 {raw!r} 不是合法日期，应为 {DATE_HINT}") from None
    rest = raw[10:]
    if rest:
        # 允许带时间的 ISO 8601（"2024-06-30T08:00" / "2024-06-30 08:00"），
        # 但 "2024-06-30abc" 这种尾巴不认。
        if rest[0] not in ("T", " "):
            raise InvalidTimeAnchor(
                f"时间锚点 {raw!r} 不是合法日期，应为 {DATE_HINT}")
        try:
            datetime.fromisoformat(raw)
        except ValueError:
            raise InvalidTimeAnchor(
                f"时间锚点 {raw!r} 不是合法日期，应为 {DATE_HINT}") from None
    return day.isoformat()


def is_valid_now(value: str | None) -> bool:
    """空值视为合法（表示不指定锚点，用配置值/今天）。"""
    try:
        normalize_now(value)
    except InvalidTimeAnchor:
        return False
    return True
