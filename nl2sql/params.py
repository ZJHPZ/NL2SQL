"""运行时参数替换（Taier 参数替换的轻量实现）。

支持两类占位符：

* **内置日期变量**：``${bizdate}``、``${yyyyMMdd}``、``${yyyymmdd}``、
  ``${yyyyMM}``、``${yyyy}``、``${MM}``、``${dd}``。由业务日期 ``bizdate``
  （``YYYY-MM-DD``，缺省取当天）推导；补数时每个业务日期各跑一次。
* **自定义参数**：``${name}``，由调用方在 ``params`` 里传入。

安全约束（本地单用户也不放松）
------------------------------
* 参数名必须是合法标识符；
* 参数值禁止包含 SQL 语句分隔/注释/引号等字符（``;``、``--``、``/*``、
  ``*/``、单双引号、反引号、反斜杠、换行、``${``）。替换发生在 SQL 文本层，
  日期、数字、简单标识符已足够，堵住从参数值注入 SQL 的口子；
* 出现未知占位符直接报错（``TaskError``），不静默留空——静默留空会让
  ``WHERE dt = '${bizdate}'`` 变成 ``WHERE dt = ''``，查不到数据还不报错。
"""
from __future__ import annotations

import re
from datetime import date, datetime
from typing import Any, Mapping

from .errors import TaskError

__all__ = [
    "MAX_PARAM_VALUE_CHARS",
    "builtin_params",
    "list_placeholders",
    "render_params",
    "validate_params",
]

_PLACEHOLDER_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
_PARAM_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,40}$")
_FORBIDDEN_VALUE_CHARS = (
    ";", "--", "/*", "*/", "\n", "\r", "\x00",
    "'", '"', "`", "\\", "${",
)
MAX_PARAM_VALUE_CHARS = 200


def builtin_params(bizdate: Any = None) -> dict[str, str]:
    """由业务日期推导内置变量；bizdate 缺省取今天。"""
    if bizdate is None or (isinstance(bizdate, str) and not bizdate.strip()):
        day = date.today()
    elif isinstance(bizdate, datetime):
        day = bizdate.date()
    elif isinstance(bizdate, date):
        day = bizdate
    else:
        text = str(bizdate).strip()
        try:
            day = date.fromisoformat(text)
        except ValueError as exc:
            raise TaskError(
                f"bizdate 格式应为 YYYY-MM-DD：{bizdate!r}") from exc
    return {
        "bizdate": day.isoformat(),
        "yyyyMMdd": day.strftime("%Y%m%d"),
        "yyyymmdd": day.strftime("%Y%m%d"),
        "yyyyMM": day.strftime("%Y%m"),
        "yyyy": day.strftime("%Y"),
        "MM": day.strftime("%m"),
        "dd": day.strftime("%d"),
    }


def validate_params(params: Mapping[str, Any] | None) -> dict[str, str]:
    """校验并规范化自定义参数；不合法直接抛 TaskError。"""
    if not params:
        return {}
    if not isinstance(params, Mapping):
        raise TaskError("params 必须是对象（参数名 → 参数值）")
    clean: dict[str, str] = {}
    for raw_name, raw_value in params.items():
        name = str(raw_name).strip()
        if not _PARAM_NAME_RE.fullmatch(name):
            raise TaskError(
                f"参数名「{raw_name}」不合法：只支持字母/数字/下划线，"
                "以字母或下划线开头，最长 40 字符"
            )
        if raw_value is None:
            value = ""
        elif isinstance(raw_value, bool):
            value = "true" if raw_value else "false"
        else:
            value = str(raw_value)
        if len(value) > MAX_PARAM_VALUE_CHARS:
            raise TaskError(
                f"参数 {name} 的值太长（{len(value)} 字符，上限 "
                f"{MAX_PARAM_VALUE_CHARS}）"
            )
        bad = next((ch for ch in _FORBIDDEN_VALUE_CHARS if ch in value), None)
        if bad is not None:
            shown = "换行" if bad in ("\n", "\r") else repr(bad)
            raise TaskError(
                f"参数 {name} 的值包含不允许的字符 {shown}；"
                "参数值只用于替换进 SQL 文本，不能含语句分隔/注释/引号"
            )
        clean[name] = value
    return clean


def list_placeholders(text: str) -> list[str]:
    """列出文本里出现的占位符名字（去重，保持出现顺序）。"""
    seen: list[str] = []
    for match in _PLACEHOLDER_RE.finditer(text or ""):
        name = match.group(1)
        if name not in seen:
            seen.append(name)
    return seen


def render_params(text: str, params: Mapping[str, Any] | None = None,
                  *, bizdate: Any = None) -> str:
    """把 ``${name}`` 替换为参数值。

    Args:
        text: 含占位符的 SQL / 配置字符串。
        params: 自定义参数；其中也可以带 ``bizdate`` 键。
        bizdate: 显式业务日期，优先级高于 ``params['bizdate']``。

    Raises:
        TaskError: 参数名/值不合法，或出现未知占位符。
    """
    raw = "" if text is None else str(text)
    if "${" not in raw:
        return raw
    custom = validate_params(params)
    day_source = bizdate if bizdate not in (None, "") else custom.get("bizdate")
    values = dict(custom)
    # 内置日期变量优先于同名自定义参数，避免 bizdate 被覆盖导致补数错位。
    values.update(builtin_params(day_source))

    def _replace(match: re.Match[str]) -> str:
        name = match.group(1)
        if name not in values:
            raise TaskError(
                f"未知参数 ${{{name}}}；可用参数："
                f"{', '.join(sorted(values))}"
            )
        return values[name]

    return _PLACEHOLDER_RE.sub(_replace, raw)
