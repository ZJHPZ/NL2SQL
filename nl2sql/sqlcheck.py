"""SQL 校验（L1 语法 + L2 绑定）：任务 SQL 在服务端的唯一裁决实现。

定位
----
前端 CodeMirror / lezer 的实时波浪线只是提示（容错解析，会尽力给出近似树）；
真正能拒绝保存的裁决在这里。解析按**数据源方言**进行：

    sqlite  → sqlite
    mysql   → mysql
    postgres→ postgres
    jdbc 等未支持方言 → 不猜语法、不误杀（checked=False，放行并在说明里标注）

校验分级（docs/23、docs/24）
---------------------------
* L1 语法（`check_sql_syntax`）：纯语法解析，不连数据库；返回结构化行列错误；
* L2 绑定（`check_sql` + schema）：表/列是否存在；纯函数，schema 由调用方注入，
  不连库、不读文件、不缓存；只有「确定不存在」才硬拒绝，其余一律降级为警告；
* L3 EXPLAIN 体检：未做（运行前可选，不进保存门槛）。

L2 的稳定性红线（docs/24 §4）
-----------------------------
* **失败开放**：没有 schema、方言未知、解析器/优化器异常 → 警告跳过，绝不挡保存；
* **不确定不拒绝**：动态表名/列名占位符、表值函数、递归 CTE、LATERAL/PIVOT、
  其他非查询/非写入语句等情形降级为跳过并说明原因；
* **写入语句列校验**：sqlglot `qualify` 不校验 DML 列，INSERT/UPDATE/DELETE 由
  `_dml_column_diagnostics` 直接遍历 AST 对照目标表 schema 校验（列清单 / SET /
  WHERE / VALUES 表达式）；表存在性仍走统一的表检查；
* **刷新确认**：schema 里缺表/缺列时，若调用方给了 ``refresh_schema`` 回调则先刷新一次
  再判；刷新失败/仍无结构 → 缺表/缺列错误降级为警告放行（由数据库执行时最终判定）。
  这样业务库新增表或给已有表加列后，无需人工先刷新快照也能正常保存任务。

占位符分级（docs/24 §7.1）
--------------------------
* 字符串内的 ``'${bizdate}'`` 不处理，原样通过；
* 值/表达式位置（``LIMIT ${n}``、``= ${id}``、``IN (${ids})``、``SELECT ${col}``）：
  等长替换成字符串字面量后**照常**做表/列校验，同条 SQL 的真实错误仍能抓出；
* 动态表名（``FROM ${tbl}``）/ 动态列名（``f.${col}``）：豁免该占位符，只跳过列校验
  （表检查仍对其他表生效），绝不因占位符硬拒。

边界
----
* ``sqlglot`` 是可选依赖：未安装或解析器内部异常时降级为 ``checked=False``
  且 ``ok=True``（不因基础设施缺失挡住保存），由调用方在说明里如实标注。
* 只做语法与绑定；「单条/只读」这类任务规则仍由 ``nl2sql.dialect.tokens`` 与
  ``nl2sql.guard`` 判定，这里不重复、也不替代它们。
"""
from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any

__all__ = [
    "CODE_CHECK_SKIPPED",
    "CODE_COLUMN_NOT_FOUND",
    "CODE_SYNTAX",
    "CODE_TABLE_NOT_FOUND",
    "SEVERITY_ERROR",
    "SEVERITY_WARNING",
    "SUPPORTED_DIALECTS",
    "SqlCheckResult",
    "SqlDiagnostic",
    "SqlSyntaxCheck",
    "SqlSyntaxIssue",
    "check_sql",
    "check_sql_syntax",
    "dialect_for_adapter",
]

# 适配器名 → sqlglot 方言名（只列同义写法；其余小写后原样匹配）
_ADAPTER_DIALECTS = {
    "sqlite": "sqlite",
    "sqlite3": "sqlite",
    "mysql": "mysql",
    "mariadb": "mysql",
    "postgres": "postgres",
    "postgresql": "postgres",
    "pg": "postgres",
}

#: 能真正做语法解析的方言（其余适配器如 jdbc 一律跳过，不猜语法）
SUPPORTED_DIALECTS = frozenset(_ADAPTER_DIALECTS.values())

#: 占位符与 render_params 支持的内置/自定义占位符同形：${bizdate} / ${name}
_PLACEHOLDER_RE = re.compile(r"\$\{[A-Za-z_][A-Za-z0-9_]*\}")
_MAX_ISSUES = 3


@dataclass(frozen=True)
class SqlSyntaxIssue:
    """一条语法问题；行列是原文中的 1 起始位置（词法错误可能没有位置）。"""

    line: int | None
    col: int | None
    message: str


@dataclass(frozen=True)
class SqlSyntaxCheck:
    """一次 L1 语法解析的结果。

    - ``ok``：是否通过（``checked=False`` 时恒为 True：未知方言/解析器不可用不算错）；
    - ``checked``：是否真正做了语法解析（False = 跳过，原因在 ``note``）；
    - ``dialect``：实际使用的方言名（``generic`` 表示未指定方言、用通用语法）；
    - ``issues``：语法问题（最多 3 条）。
    """

    ok: bool
    dialect: str
    checked: bool
    issues: tuple[SqlSyntaxIssue, ...] = ()
    note: str = ""

    def describe(self) -> str:
        """给人看的单行说明；通过时返回空串。"""
        if self.ok:
            return ""
        label = f"SQL 语法错误（{self.dialect}）"
        first = self.issues[0] if self.issues else None
        if first is None:
            return label
        where = ""
        if first.line is not None:
            where = f"第 {first.line} 行"
            if first.col is not None:
                where += f"第 {first.col} 列"
        if where:
            return f"{label}：{where}：{first.message}"
        return f"{label}：{first.message}"

    def to_dict(self) -> dict[str, object]:
        """结构化导出（测试/未来接口内联标记用）。"""
        return {
            "ok": self.ok,
            "checked": self.checked,
            "dialect": self.dialect,
            "issues": [
                {"line": i.line, "col": i.col, "message": i.message}
                for i in self.issues
            ],
            "note": self.note,
        }


def dialect_for_adapter(adapter: str | None) -> str:
    """把数据源适配器名映射为方言名。

    - 已知适配器 → ``sqlite`` / ``mysql`` / ``postgres``；
    - 空值 → ``""``（调用方按「未指定方言」处理：通用语法）；
    - 未知适配器（如 jdbc）→ 原样小写返回，``check_sql_syntax`` 会跳过解析。
    """
    name = (adapter or "").strip().lower()
    if not name:
        return ""
    return _ADAPTER_DIALECTS.get(name, name)


def _mask_placeholders(sql: str) -> str:
    """把 ${name} 等长替换成标识符（pppppp），保持行列不变。"""
    return _PLACEHOLDER_RE.sub(lambda m: "p" * len(m.group(0)), sql)


def _resolve_dialect(dialect: str | None) -> tuple[str, str | None]:
    """返回 (规范方言名, sqlglot read 参数)；不支持的方言返回 (原名, None)。"""
    name = (dialect or "").strip().lower()
    name = _ADAPTER_DIALECTS.get(name, name) if name else ""
    if not name or name == "generic":
        return "generic", "generic"
    if name in SUPPORTED_DIALECTS:
        return name, name
    return name, None


def check_sql_syntax(sql: str, *, dialect: str | None = None) -> SqlSyntaxCheck:
    """按方言解析一条 SQL 的语法（L1）。

    ``dialect=None`` / ``""`` → 通用语法（sqlglot 默认方言）；
    已知方言（sqlite/mysql/postgres）→ 该方言语法；
    未知方言（如 jdbc）→ 跳过并返回 ``checked=False``（不猜、不误杀）。

    不抛异常：解析器未安装 / 内部异常都降级为 ``checked=False, ok=True``。
    """
    resolved, read = _resolve_dialect(dialect)
    if read is None:
        return SqlSyntaxCheck(
            ok=True,
            dialect=resolved,
            checked=False,
            note=f"方言 {resolved} 暂不支持语法解析，已跳过（由数据库执行时判定）",
        )

    try:
        import sqlglot
        from sqlglot.errors import ParseError, TokenError
    except Exception:  # noqa: BLE001 - 可选依赖缺失：降级放行
        return SqlSyntaxCheck(
            ok=True,
            dialect=resolved,
            checked=False,
            note="sqlglot 未安装，已跳过语法解析（安装：pip install 'nl2sql-core[semantic]'）",
        )

    text = _mask_placeholders(sql or "")
    try:
        parsed = sqlglot.parse(text, read=None if read == "generic" else read)
    except ParseError as exc:
        issues: list[SqlSyntaxIssue] = []
        for item in (getattr(exc, "errors", None) or [])[:_MAX_ISSUES]:
            description = str(item.get("description") or "语法错误").strip()
            line = item.get("line")
            col = item.get("col")
            issues.append(
                SqlSyntaxIssue(
                    line=int(line) if line is not None else None,
                    col=int(col) if col is not None else None,
                    message=description,
                )
            )
        if not issues:
            first_line = str(exc).splitlines()[0] if str(exc) else "语法错误"
            issues.append(
                SqlSyntaxIssue(line=None, col=None, message=first_line[:200])
            )
        return SqlSyntaxCheck(
            ok=False, dialect=resolved, checked=True, issues=tuple(issues)
        )
    except TokenError:
        return SqlSyntaxCheck(
            ok=False,
            dialect=resolved,
            checked=True,
            issues=(
                SqlSyntaxIssue(
                    line=None,
                    col=None,
                    message="引号、注释或字符串未闭合（词法错误）",
                ),
            ),
        )
    except Exception as exc:  # noqa: BLE001 - 解析器异常不该让保存 500
        return SqlSyntaxCheck(
            ok=True,
            dialect=resolved,
            checked=False,
            note=f"语法解析器异常，已跳过：{exc}",
        )

    statements = [stmt for stmt in parsed if stmt is not None]
    if len(statements) > 1:
        return SqlSyntaxCheck(
            ok=False,
            dialect=resolved,
            checked=True,
            issues=(
                SqlSyntaxIssue(
                    line=None,
                    col=None,
                    message=f"检测到 {len(statements)} 条语句，只允许一条",
                ),
            ),
        )
    return SqlSyntaxCheck(ok=True, dialect=resolved, checked=True)


# ===================================================================== 诊断契约
#: 诊断码是契约层（稳定，测试/日志/未来接口可依赖）；message 是展示层（可改文案）
CODE_SYNTAX = "SQL_SYNTAX"
CODE_TABLE_NOT_FOUND = "SQL_TABLE_NOT_FOUND"
CODE_COLUMN_NOT_FOUND = "SQL_COLUMN_NOT_FOUND"
CODE_CHECK_SKIPPED = "SQL_CHECK_SKIPPED"

SEVERITY_ERROR = "error"
SEVERITY_WARNING = "warning"

#: 单次校验最多返回的诊断条数（表不存在时最多报前 5 张）
MAX_BINDING_ISSUES = 5


@dataclass(frozen=True)
class SqlDiagnostic:
    """一条结构化诊断（L1 语法 / L2 绑定 / 跳过说明）。"""

    code: str
    severity: str          # "error" | "warning"
    line: int | None
    col: int | None
    message: str
    table: str | None = None
    column: str | None = None


@dataclass(frozen=True)
class SqlCheckResult:
    """一次 `check_sql` 的结果。

    - ``ok``：没有 error 级诊断（warning / 跳过不算错）；
    - ``checked``：L1 语法是否真正解析（未知方言 / 解析器缺失时为 False）；
    - ``binding_checked``：L2 绑定（表存在性）是否真正执行；
    - ``diagnostics``：error 与 warning 都在这里，按严重级别过滤用 ``errors`` / ``warnings``。
    """

    ok: bool
    checked: bool
    binding_checked: bool
    dialect: str
    diagnostics: tuple[SqlDiagnostic, ...] = ()

    @property
    def errors(self) -> tuple[SqlDiagnostic, ...]:
        return tuple(d for d in self.diagnostics
                     if d.severity == SEVERITY_ERROR)

    @property
    def warnings(self) -> tuple[SqlDiagnostic, ...]:
        return tuple(d for d in self.diagnostics
                     if d.severity == SEVERITY_WARNING)

    def describe(self) -> str:
        """给人看的第一条错误；没有错误返回空串（warning 不拦保存，不进文案）。"""
        errs = self.errors
        if not errs:
            return ""
        first = errs[0]
        where = ""
        if first.line is not None:
            where = f"第 {first.line} 行"
            if first.col is not None:
                where += f"第 {first.col} 列"
        if first.code == CODE_SYNTAX:
            label = f"SQL 语法错误（{self.dialect}）"
        else:
            label = f"SQL 绑定错误（{self.dialect}）"
        if where:
            return f"{label}：{where}：{first.message}"
        return f"{label}：{first.message}"

    def to_dict(self) -> dict[str, object]:
        return {
            "ok": self.ok,
            "checked": self.checked,
            "binding_checked": self.binding_checked,
            "dialect": self.dialect,
            "diagnostics": [
                {
                    "code": d.code,
                    "severity": d.severity,
                    "line": d.line,
                    "col": d.col,
                    "message": d.message,
                    "table": d.table,
                    "column": d.column,
                }
                for d in self.diagnostics
            ],
        }


def _warning(message: str) -> SqlDiagnostic:
    return SqlDiagnostic(
        code=CODE_CHECK_SKIPPED, severity=SEVERITY_WARNING,
        line=None, col=None, message=message,
    )


# ===================================================================== 占位符 / 偏移工具
def _line_col_at(sql: str, offset: int) -> tuple[int, int]:
    """把 0 起始字符偏移换算成 1 起始 (行, 列)。"""
    offset = max(0, min(offset, len(sql)))
    line = sql.count("\n", 0, offset) + 1
    last_nl = sql.rfind("\n", 0, offset)
    col = offset - last_nl  # last_nl == -1 时即 offset + 1
    return line, col


def _find_placeholders(sql: str, *, hash_comment: bool = False
                       ) -> list[tuple[int, int]]:
    """引号/注释感知地找出**字符串之外**的 ${name} 占位符（返回 [start, end)）。

    字符串、引号标识符、行注释、块注释里的 ${...} 是普通文本，不参与掩码；
    MySQL 额外把 ``#`` 到行尾当注释。
    """
    spans: list[tuple[int, int]] = []
    i = 0
    n = len(sql)
    while i < n:
        ch = sql[i]
        if ch == "'":
            i += 1
            while i < n:
                if sql[i] == "\\":
                    i += 2
                    continue
                if sql[i] == "'":
                    if i + 1 < n and sql[i + 1] == "'":
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
            continue
        if ch in ('"', "`"):
            quote = ch
            i += 1
            while i < n:
                if sql[i] == quote:
                    if i + 1 < n and sql[i + 1] == quote:
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
            continue
        if ch == "-" and i + 1 < n and sql[i + 1] == "-":
            nl = sql.find("\n", i + 2)
            i = n if nl < 0 else nl + 1
            continue
        if ch == "/" and i + 1 < n and sql[i + 1] == "*":
            end = sql.find("*/", i + 2)
            i = n if end < 0 else end + 2
            continue
        if hash_comment and ch == "#":
            nl = sql.find("\n", i + 1)
            i = n if nl < 0 else nl + 1
            continue
        if ch == "$" and i + 1 < n and sql[i + 1] == "{":
            match = _PLACEHOLDER_RE.match(sql, i)
            if match is not None:
                spans.append((match.start(), match.end()))
                i = match.end()
                continue
        i += 1
    return spans


def _mask_placeholders_as_strings(sql: str,
                                  spans: list[tuple[int, int]]) -> str:
    """把字符串外的占位符等长替换成字符串字面量（``${n}`` → ``'pp'``）。"""
    if not spans:
        return sql
    parts: list[str] = []
    last = 0
    for start, end in spans:
        parts.append(sql[last:start])
        width = end - start
        parts.append("'" + "p" * max(1, width - 2) + "'")
        last = end
    parts.append(sql[last:])
    return "".join(parts)


def _classify_placeholders(tree: Any, spans: list[tuple[int, int]]
                           ) -> tuple[bool, bool]:
    """判断占位符是否落在「表名位置」或「限定列名位置」（返回 (有表名, 有列名)）。

    输入是「全部占位符等长掩码成标识符」后的 AST；标识符 meta 的 start/end 是
    原文字符偏移，和占位符 span 可直接比对。未限定标识符位置（``SELECT ${col}``）
    按值位置处理（字符串掩码后仍可校验同条 SQL 里的其他真实错误）。
    """
    if not spans:
        return False, False
    from sqlglot import exp

    table_pos = False
    dyn_col = False
    for node in tree.walk():
        if not isinstance(node, exp.Identifier):
            continue
        meta = node.meta or {}
        start = meta.get("start")
        end = meta.get("end")
        if start is None or end is None:
            continue
        if not any(s <= start and end < e for s, e in spans):
            continue
        parent = node.parent
        kind = "value"
        while parent is not None:
            if isinstance(parent, exp.Table):
                kind = "table"
                break
            if isinstance(parent, exp.Column):
                parts = parent.parts
                last_part = parts[-1] if parts else None
                if len(parts) > 1 and (
                    last_part is node
                    or (getattr(last_part, "meta", None) or {}).get("start")
                    == start
                ):
                    kind = "column"
                break
            parent = parent.parent
        if kind == "table":
            table_pos = True
        elif kind == "column":
            dyn_col = True
    return table_pos, dyn_col


# ===================================================================== L2 绑定
@dataclass(frozen=True)
class _BindingOutcome:
    diagnostics: tuple[SqlDiagnostic, ...]
    binding_checked: bool


def _normalize_schema(schema: Any) -> dict[str, dict[str, Any]]:
    """把调用方给的 schema 归一为 {表名小写: {name, columns{小写:原名}, types}}。

    接受 ``{表: [列名...]}`` 或 ``{表: {列名: 类型}}``；大小写不敏感匹配
    （SQL 标识符在 sqlite/mysql 大小写不敏感，postgres 未加引号也折叠为小写——
    宁可宽松，不因大小写误杀）。
    """
    if not schema:
        return {}
    out: dict[str, dict[str, Any]] = {}
    try:
        items = list(schema.items())
    except AttributeError:
        return {}
    for table, cols in items:
        tname = str(table or "").strip()
        if not tname:
            continue
        col_items: list[tuple[str, str]] = []
        if isinstance(cols, Mapping):
            for cname, ctype in cols.items():
                col_items.append((str(cname or "").strip(), str(ctype or "TEXT")))
        elif cols is not None:
            try:
                for cname in cols:
                    col_items.append((str(cname or "").strip(), "TEXT"))
            except TypeError:
                col_items = []
        columns: dict[str, str] = {}
        types: dict[str, str] = {}
        for cname, ctype in col_items:
            if not cname:
                continue
            key = cname.casefold()
            columns[key] = cname
            types[key] = ctype or "TEXT"
        out[tname.casefold()] = {
            "name": tname, "columns": columns, "types": types,
        }
    return out


def _has_unsupported_scope(tree: Any, exp: Any) -> bool:
    """列校验覆盖不了的结构（递归 CTE / LATERAL / PIVOT）→ 降级跳过。"""
    for node in tree.walk():
        if isinstance(node, exp.With) and node.args.get("recursive"):
            return True
        if isinstance(node, exp.Lateral):
            return True
        pivot_cls = getattr(exp, "Pivot", None)
        if pivot_cls is not None and isinstance(node, pivot_cls):
            return True
    return False


def _token_start_col(sql: str, line: int, col: int) -> int:
    """sqlglot 的报错 Col 指向 token 末尾；从原文回退到 token 起始列。"""
    lines = sql.split("\n")
    if not (1 <= line <= len(lines)):
        return max(1, col)
    text = lines[line - 1]
    if not text:
        return max(1, col)
    idx = min(max(col - 1, 0), len(text) - 1)
    token_chars = set("_$`\"")
    j = idx
    while j > 0 and (text[j - 1].isalnum() or text[j - 1] in token_chars):
        j -= 1
    if j < len(text) and text[j] in "`\"":
        # 反引号/双引号标识符：指到名字本身（跳过开引号），前端标红才能扩到整个词
        j += 1
    return j + 1


def _column_diag_from_error(message: str, sql: str) -> SqlDiagnostic | None:
    """把 sqlglot 的 OptimizeError 文案翻成中文列诊断；认不出的返回 None（调用方降级跳过）。"""
    line = col = None
    pos = re.search(r"Line:\s*(\d+),\s*Col:\s*(\d+)", message)
    if pos:
        line = int(pos.group(1))
        col = int(pos.group(2))
    name = ""
    kind = ""
    m = re.search(r"Column '([^']+)' could not be resolved", message)
    if m:
        name, kind = m.group(1), "missing"
    else:
        m = re.search(r"Unknown column:\s*(.+)", message)
        if m:
            name, kind = m.group(1).strip(), "unknown"
    if not name:
        return None
    if line is not None and col is not None:
        col = _token_start_col(sql, line, col)
    text = (
        f"列不存在：{name}" if kind == "missing"
        else f"列不存在或不属于该表：{name}"
    )
    return SqlDiagnostic(
        code=CODE_COLUMN_NOT_FOUND, severity=SEVERITY_ERROR,
        line=line, col=col, message=text, column=name,
    )


def _run_binding(sql: str, resolved: str, read: str | None,
                 norm: dict[str, dict[str, Any]]) -> _BindingOutcome:
    """L2 绑定：表存在性 + 列存在性（按占位符分级与安全跳过规则）。"""
    try:
        import sqlglot
        from sqlglot import exp
    except Exception:  # noqa: BLE001 - 可选依赖缺失
        return _BindingOutcome((_warning("sqlglot 未安装，已跳过绑定校验"),), False)

    hash_comment = resolved == "mysql"
    spans = _find_placeholders(sql, hash_comment=hash_comment)
    ident_sql = _mask_placeholders(sql)
    try:
        tree = sqlglot.parse_one(ident_sql, read=read)
    except Exception as exc:  # noqa: BLE001 - 解析失败降级（L1 已通过，属意外）
        return _BindingOutcome(
            (_warning(f"绑定校验已跳过：占位符掩码后解析失败（{type(exc).__name__}）"),),
            False,
        )
    if tree is None:
        return _BindingOutcome((_warning("绑定校验已跳过：未解析出语句"),), False)

    table_pos, dyn_col = _classify_placeholders(tree, spans)

    cte_names: set[str] = set()
    for cte in tree.find_all(exp.CTE):
        alias = cte.alias_or_name
        if alias:
            cte_names.add(alias.casefold())

    diagnostics: list[SqlDiagnostic] = []
    referenced: list[str] = []
    has_table_function = False
    for table in tree.find_all(exp.Table):
        if not isinstance(table.this, exp.Identifier):
            # 表值函数 / 特殊表引用（json_each、UNNEST…）：不按普通表判
            has_table_function = True
            continue
        name = (table.name or "").strip()
        if not name:
            continue
        meta = table.this.meta or {}
        start = meta.get("start")
        end = meta.get("end")
        if (start is not None and end is not None and spans
                and any(s <= start and end < e for s, e in spans)):
            continue  # 动态表名占位符：豁免（不判存在性）
        key = name.casefold()
        if key in cte_names:
            continue
        if key not in norm:
            line = col = None
            if start is not None:
                line, col = _line_col_at(sql, start)
            diagnostics.append(SqlDiagnostic(
                code=CODE_TABLE_NOT_FOUND, severity=SEVERITY_ERROR,
                line=line, col=col, message=f"表不存在：{name}", table=name,
            ))
            continue
        if key not in referenced:
            referenced.append(key)

    if diagnostics:
        return _BindingOutcome(tuple(diagnostics[:MAX_BINDING_ISSUES]), True)
    if table_pos or dyn_col:
        why = "含动态表名占位符" if table_pos else "含动态列名占位符"
        return _BindingOutcome(
            (_warning(f"{why}，已跳过列绑定校验"),), True)
    if not referenced:
        # 没有需要校验的基表（如 SELECT 1）
        return _BindingOutcome((), True)

    # ---- 列校验的降级条件（不确定不拒绝）
    if has_table_function:
        return _BindingOutcome(
            (_warning("含表值函数/特殊表引用，已跳过列绑定校验"),), True)
    if _has_unsupported_scope(tree, exp):
        return _BindingOutcome(
            (_warning("含递归 CTE / LATERAL / PIVOT，已跳过列绑定校验"),), True)

    # 仅值/表达式位置占位符 → 字符串等长掩码后照常校验（原文偏移不变）
    check_text = _mask_placeholders_as_strings(sql, spans)
    try:
        expr = sqlglot.parse_one(check_text, read=read)
    except Exception as exc:  # noqa: BLE001 - 掩码后解析失败只跳过列校验
        return _BindingOutcome(
            (_warning(
                f"占位符掩码后解析失败，已跳过列绑定校验（{type(exc).__name__}）"
            ),),
            True,
        )
    if expr is None:
        return _BindingOutcome((_warning("列绑定校验已跳过：未解析出语句"),), True)
    if isinstance(expr, exp.Query):
        q_schema: dict[str, dict[str, str]] = {}
        for key in referenced:
            info = norm[key]
            if not info["columns"]:
                return _BindingOutcome(
                    (_warning(
                        f"表 {info['name']} 缺少列信息，已跳过列绑定校验"
                    ),),
                    True,
                )
            q_schema[info["name"]] = {
                col: "TEXT" for col in info["columns"].values()
            }

        try:
            from sqlglot.errors import OptimizeError
            from sqlglot.optimizer.qualify import qualify

            qualify(
                expr, schema=q_schema, dialect=read,
                validate_qualify_columns=True,
            )
        except OptimizeError as exc:
            diag = _column_diag_from_error(str(exc), sql)
            if diag is not None:
                return _BindingOutcome((diag,), True)
            first_line = str(exc).splitlines()[0][:120] if str(exc) else ""
            return _BindingOutcome(
                (_warning(f"列校验未能完成，已跳过：{first_line}"),), True)
        except Exception as exc:  # noqa: BLE001 - 优化器异常不能挡保存
            return _BindingOutcome(
                (_warning(f"列校验异常，已跳过：{type(exc).__name__}"),), True)
        return _BindingOutcome((), True)

    if isinstance(expr, (exp.Insert, exp.Update, exp.Delete)):
        if spans and _dml_dynamic_column(expr, exp):
            return _BindingOutcome(
                (_warning("含动态列名占位符，已跳过列绑定校验"),), True)
        diags, skip_note = _dml_column_diagnostics(expr, exp, sql, norm)
        if skip_note:
            return _BindingOutcome((_warning(skip_note),), True)
        return _BindingOutcome(tuple(diags), True)

    return _BindingOutcome(
        (_warning("非查询/非写入语句，已跳过列绑定校验"),), True)


def _dml_dynamic_column(expr: Any, exp: Any) -> bool:
    """占位符被字符串掩码后落在「列名位置」（SET 左值 / INSERT 列清单）→ 动态列名。

    这类占位符无法对照 schema 校验，调用方应跳过列校验并说明，而不是误报。
    """
    if isinstance(expr, exp.Insert) and isinstance(expr.this, exp.Schema):
        for item in expr.this.expressions:
            if not isinstance(item, (exp.Identifier, exp.Column)):
                return True
        return False
    if isinstance(expr, exp.Update):
        for item in expr.expressions:
            if isinstance(item, exp.EQ) and isinstance(item.this, exp.Literal):
                return True
    return False


def _dml_target_table(node: Any, exp: Any) -> Any | None:
    """取写入语句的目标表节点（INSERT 的 this 可能是包着列清单的 Schema）。"""
    this = getattr(node, "this", None)
    if isinstance(this, exp.Schema):
        this = this.this
    if isinstance(this, exp.Table):
        return this
    return None


def _dml_column_diagnostics(expr: Any, exp: Any, sql: str,
                            norm: dict[str, dict[str, Any]]
                            ) -> tuple[list[SqlDiagnostic], str]:
    """写入语句（INSERT / UPDATE / DELETE）的列存在性校验。

    为什么不用 sqlglot `qualify`：实测它只解析查询，对 DML 的坏列直接放行
    （`UPDATE t SET no_such = 1 WHERE id = 1` 也通过）。WriteGuard 已保证
    单表单语句（INSERT 只允许 `INSERT INTO 表 (列…) VALUES (…)`），所以这里
    直接遍历 AST：
    - UPDATE / DELETE：SET 左值与表达式、WHERE 里的所有列；
    - INSERT：列清单（Schema.expressions 里的 Identifier）+ VALUES 里的表达式列。

    返回 ``(diagnostics, skip_note)``：skip_note 非空表示无法校验、调用方转 warning
    （失败开放：不因不确定情形硬拒）。
    限定符只允许目标表名或其别名，否则按「列不存在或不属于该表」报错。
    """
    table = _dml_target_table(expr, exp)
    if table is None:
        return [], "无法确定写入目标表，已跳过列绑定校验"
    name = (table.name or "").strip()
    if not name:
        return [], "无法确定写入目标表，已跳过列绑定校验"
    info = norm.get(name.casefold())
    if info is None:
        # 目标表不存在：表检查阶段已报错（正常到不了这里）
        return [], ""
    if not info["columns"]:
        return [], f"表 {info['name']} 缺少列信息，已跳过列绑定校验"
    columns = info["columns"]

    valid_qualifiers = {name.casefold()}
    alias = (table.alias_or_name or "").strip()
    if alias:
        valid_qualifiers.add(alias.casefold())

    out: list[SqlDiagnostic] = []
    seen: set[tuple[str, int | None]] = set()

    def add(col_name: str, line: int | None, col: int | None,
            message: str) -> None:
        marker = (message, line if line is not None else -1)
        if marker in seen:
            return
        seen.add(marker)
        out.append(SqlDiagnostic(
            code=CODE_COLUMN_NOT_FOUND, severity=SEVERITY_ERROR,
            line=line, col=col, message=message,
            table=info["name"], column=col_name,
        ))

    def check_identifier(node: Any, col_name: str, qualifier: str = "") -> None:
        ident = node if isinstance(node, exp.Identifier) else getattr(node, "this", None)
        meta = (ident.meta if isinstance(ident, exp.Identifier) else {}) or {}
        start = meta.get("start")
        line = col = None
        if start is not None:
            line, col = _line_col_at(sql, start)
        if qualifier and qualifier.casefold() not in valid_qualifiers:
            add(col_name, line, col, f"列不存在或不属于该表：{col_name}")
            return
        if col_name.casefold() not in columns:
            add(col_name, line, col, f"列不存在：{col_name}")

    # INSERT 的列清单：(col1, col2) → Schema.expressions 里的 Identifier
    if isinstance(expr, exp.Insert) and isinstance(expr.this, exp.Schema):
        for item in expr.this.expressions:
            if isinstance(item, exp.Identifier) and item.name:
                check_identifier(item, item.name)
            elif isinstance(item, exp.Column) and item.name:
                check_identifier(item, item.name, (item.table or "").strip())

    # 语句里所有 Column：UPDATE 的 SET 左值/表达式、WHERE，DELETE 的 WHERE，
    # INSERT VALUES 里的表达式（通常是字面量/占位符，掩码后为 Literal）。
    for column in expr.find_all(exp.Column):
        col_name = (column.name or "").strip()
        if not col_name or col_name == "*":
            continue
        check_identifier(column, col_name, (column.table or "").strip())

    return out[:MAX_BINDING_ISSUES], ""


def check_sql(
    sql: str,
    *,
    dialect: str | None = None,
    schema: Mapping[str, Any] | None = None,
    refresh_schema: Callable[[], Mapping[str, Any] | None] | None = None,
) -> SqlCheckResult:
    """L1 语法 + L2 绑定的统一入口（纯函数；I/O 全部通过参数注入）。

    Args:
        sql: 任务 SQL 原文（可含 ${name} 占位符）。
        dialect: 适配器方言名（sqlite/mysql/postgres/generic；jdbc 等跳过）。
        schema: 表结构（``{表: [列...]}`` 或 ``{表: {列: 类型}}``）；None/空 → 跳过 L2。
        refresh_schema: 可选的「刷新表结构」回调；仅当 schema 里缺表时调用一次。
            返回新 schema → 重新绑定；抛异常/返回空 → 缺表错误降级为警告（放行）。

    不抛异常：解析器/优化器异常都降级为 warning。
    """
    syntax = check_sql_syntax(sql, dialect=dialect)
    if not syntax.checked:
        return SqlCheckResult(
            ok=True, checked=False, binding_checked=False,
            dialect=syntax.dialect,
            diagnostics=(_warning(syntax.note or "语法解析已跳过"),),
        )
    if not syntax.ok:
        diags = tuple(
            SqlDiagnostic(
                code=CODE_SYNTAX, severity=SEVERITY_ERROR,
                line=i.line, col=i.col, message=i.message,
            )
            for i in syntax.issues
        )
        return SqlCheckResult(
            ok=False, checked=True, binding_checked=False,
            dialect=syntax.dialect, diagnostics=diags,
        )

    resolved = syntax.dialect
    read = None if resolved == "generic" else resolved
    norm = _normalize_schema(schema)
    if not norm:
        return SqlCheckResult(
            ok=True, checked=True, binding_checked=False, dialect=resolved,
            diagnostics=(_warning("无表结构信息，已跳过表/列绑定校验"),),
        )

    outcome = _run_binding(sql, resolved, read, norm)

    # 刷新确认：出现缺表/缺列错误时，按需刷新一次快照再判
    # （防快照过期误杀：业务库新增表、给已有表加列后无需人工先刷新快照）
    unconfirmed = any(
        d.severity == SEVERITY_ERROR
        and d.code in (CODE_TABLE_NOT_FOUND, CODE_COLUMN_NOT_FOUND)
        for d in outcome.diagnostics
    )
    if unconfirmed and callable(refresh_schema):
        fresh_norm: dict[str, dict[str, Any]] = {}
        failure_note = ""
        try:
            fresh = refresh_schema()
        except Exception as exc:  # noqa: BLE001 - 刷新失败 → 降级放行
            failure_note = (
                f"刷新表结构失败（{type(exc).__name__}），"
                "表/列不存在未能确认，已降级为警告"
            )
        else:
            fresh_norm = _normalize_schema(fresh) if fresh else {}
            if not fresh_norm:
                failure_note = (
                    "刷新后仍无表结构信息，表/列不存在未能确认，已降级为警告"
                )
        if fresh_norm:
            # 刷新成功：用最新 schema 重跑；仍缺表/缺列 → 保持硬错误（确认不存在）
            outcome = _run_binding(sql, resolved, read, fresh_norm)
        else:
            downgraded: list[SqlDiagnostic] = []
            for d in outcome.diagnostics:
                if (d.severity == SEVERITY_ERROR
                        and d.code in (CODE_TABLE_NOT_FOUND,
                                       CODE_COLUMN_NOT_FOUND)):
                    downgraded.append(SqlDiagnostic(
                        code=d.code, severity=SEVERITY_WARNING,
                        line=d.line, col=d.col,
                        message=f"{d.message}（{failure_note}）",
                        table=d.table, column=d.column,
                    ))
                else:
                    downgraded.append(d)
            outcome = _BindingOutcome(
                tuple(downgraded), outcome.binding_checked)

    ok = not any(d.severity == SEVERITY_ERROR for d in outcome.diagnostics)
    return SqlCheckResult(
        ok=ok, checked=True, binding_checked=outcome.binding_checked,
        dialect=resolved, diagnostics=outcome.diagnostics,
    )
