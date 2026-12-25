"""把 `SemanticModel` 写回 dbt `metrics.yml` —— `dbt_loader` 的逆向。

为什么需要它
------------
语义层过去只能手写 YAML。要让业务人员在界面上编辑，后端必须能把
「结构化定义」重新序列化成加载器认得的文件；否则保存下来的东西
下一次装配读不回去，等于白改。

写出的格式刻意与 `golden_set/metrics.yml` 对齐：

* 每张表一个 `semantic_models` 项（`model: ref('表')`），维度走 dbt 的
  `dimensions`，粒度 / 同义词走 `meta.nl2sql.*`（dbt 指定的扩展点）
* 指标走 legacy 的 `calculation_method` + `expression`
* 裸列名靠 `columns:` 补表别名（加载器只认 `columns` 里声明过的列）

两个刻意的约定
--------------
1. **指标统一写 `calculation_method: derived`**：`MetricDefinition.expr`
   已经是完整聚合表达式（`SUM(...)` / 窗口函数），加载器对 derived 不做
   二次包裹，原样返回，round-trip 不丢信息。写成 `sum` 反而会触发
   「expression 已自带聚合」的警告。
2. **JOIN 由 entities 推导**：`JoinSpec.condition` 形如
   `f.customer_id = c.customer_id`，拆成外键实体（挂在事实表）与主键实体
   （挂在维表），正是加载器 `_derive_joins` 的配对方式。这样写出的文件
   拿回 dbt 也是合法语义模型。
"""
from __future__ import annotations

import re
from typing import Any, Iterable

import yaml

from ..contracts.semantic import (
    DimensionDefinition,
    JoinSpec,
    MetricDefinition,
    SemanticModel,
)

__all__ = [
    "dump_metrics_yaml",
    "model_to_dict",
    "semantic_from_dict",
]

# `f.customer_id = c.customer_id`
_JOIN_COND_RE = re.compile(
    r"([A-Za-z_][A-Za-z0-9_]*)\.([A-Za-z_][A-Za-z0-9_]*)\s*=\s*"
    r"([A-Za-z_][A-Za-z0-9_]*)\.([A-Za-z_][A-Za-z0-9_]*)"
)
# `dim_customer c`（表名 + 别名）
_TABLE_ALIAS_RE = re.compile(r"^\s*([A-Za-z_][\w.]*)\s+([A-Za-z_]\w*)\s*$")

_TIME_HINT = ("date", "time", "_at", "day", "dt", "created", "updated")

# 从表达式里抽列名时要排除的 SQL 关键字 / 聚合函数名
_SQL_WORDS = frozenset({
    "SELECT", "FROM", "WHERE", "AND", "OR", "NOT", "IN", "IS", "NULL",
    "CASE", "WHEN", "THEN", "ELSE", "END", "AS", "ON", "JOIN", "LEFT",
    "INNER", "OUTER", "GROUP", "BY", "ORDER", "HAVING", "DISTINCT",
    "SUM", "COUNT", "AVG", "MIN", "MAX", "COALESCE", "NULLIF", "CAST",
    "ROUND", "ABS", "OVER", "PARTITION", "ROWS", "RANGE", "BETWEEN",
    "UNBOUNDED", "PRECEDING", "FOLLOWING", "CURRENT", "ROW", "DESC", "ASC",
    "TRUE", "FALSE", "LIKE", "EXISTS", "WITH", "UNION", "ALL",
})


# ------------------------------------------------------------------ 小工具
def _split_table_alias(spec: str) -> tuple[str, str]:
    """`"dim_customer c"` → (`"dim_customer"`, `"c"`)。"""
    m = _TABLE_ALIAS_RE.match(spec or "")
    if m:
        return m.group(1), m.group(2)
    return (spec or "").strip(), ""


def _parse_condition(cond: str) -> tuple[str, str, str, str] | None:
    """`"f.customer_id = c.customer_id"` → `(f, customer_id, c, customer_id)`。"""
    m = _JOIN_COND_RE.search(cond or "")
    if not m:
        return None
    return m.group(1), m.group(2), m.group(3), m.group(4)


def _looks_like_time(name: str) -> bool:
    low = (name or "").lower()
    return any(h in low for h in _TIME_HINT)


def _infer_primary_key(table: str, columns: Iterable[str]) -> str | None:
    """从列名猜主键：`id` / `*_id` / `*_key` 优先，退回第一列。"""
    cols = [str(c) for c in columns if str(c).strip()]
    for col in cols:
        low = col.lower()
        if low == "id" or low.endswith("_id") or low.endswith("_key"):
            return col
    return cols[0] if cols else None


def _identifiers(expr: str) -> list[str]:
    """从 SQL 表达式里抽出可能属于表的列名（`f.x` → x；排除关键字/函数名）。"""
    out: list[str] = []
    for m in re.finditer(r"(?:[A-Za-z_]\w*\.)?([A-Za-z_]\w*)", expr or ""):
        name = m.group(1)
        if name.upper() in _SQL_WORDS:
            continue
        tail = expr[m.end():].lstrip()
        if tail.startswith("("):          # 函数调用，不是列
            continue
        if name not in out:
            out.append(name)
    return out


def _dim_type(dim: DimensionDefinition) -> str:
    if dim.grain:
        return "categorical"
    if _looks_like_time(dim.name) or _looks_like_time(dim.expr):
        return "time"
    return "categorical"


# ------------------------------------------------------------ 结构化视图
def model_to_dict(model: SemanticModel) -> dict[str, Any]:
    """`SemanticModel` → 前端可编辑的结构化定义（GET / draft 共用）。"""
    return {
        "source_id": model.source_id,
        "version": model.version,
        "base_table": model.base_table,
        "base_alias": model.base_alias,
        "metrics": [
            {
                "name": m.name,
                "label": m.label,
                "description": m.description,
                "expr": m.expr,
                "synonyms": list(m.synonyms),
                "decimals": m.decimals,
                "ratio": bool(m.ratio),
                "window": bool(m.window),
            }
            for m in model.metrics.values()
        ],
        "dimensions": [
            {
                "name": d.name,
                "expr": d.expr,
                "description": d.description,
                "synonyms": list(d.synonyms),
                "grain": d.grain,
                "table": d.table,
            }
            for d in model.dimensions.values()
        ],
        "joins": [
            {
                "name": j.name,
                "table": j.table,
                "condition": j.condition,
                "kind": j.kind,
            }
            for j in model.joins.values()
        ],
    }


def semantic_from_dict(data: dict[str, Any], *,
                       source_id: str = "") -> SemanticModel:
    """结构化定义 → `SemanticModel`（`model_to_dict` 的逆向）。"""
    base_table = str(data.get("base_table") or "").strip()
    model = SemanticModel(
        source_id=str(data.get("source_id") or source_id or ""),
        version=str(data.get("version") or "draft-v1"),
        base_table=base_table,
        base_alias=str(data.get("base_alias") or "f"),
    )
    for raw in data.get("dimensions") or []:
        if not isinstance(raw, dict):
            continue
        name = str(raw.get("name") or "").strip()
        if not name:
            continue
        model.dimensions[name] = DimensionDefinition(
            name=name,
            expr=str(raw.get("expr") or name).strip(),
            table=(str(raw["table"]).strip() if raw.get("table") else None),
            description=str(raw.get("description") or ""),
            synonyms=[str(x).strip() for x in (raw.get("synonyms") or [])
                      if str(x).strip()],
            grain=(str(raw["grain"]).strip().lower() if raw.get("grain") else None),
        )
    for raw in data.get("metrics") or []:
        if not isinstance(raw, dict):
            continue
        name = str(raw.get("name") or "").strip()
        expr = str(raw.get("expr") or "").strip()
        if not name or not expr:
            continue
        decimals = raw.get("decimals")
        try:
            decimals_val = int(decimals) if decimals not in (None, "") else None
        except (TypeError, ValueError):
            decimals_val = None
        model.metrics[name] = MetricDefinition(
            name=name,
            label=str(raw.get("label") or name).strip() or name,
            description=str(raw.get("description") or ""),
            expr=expr,
            synonyms=[str(x).strip() for x in (raw.get("synonyms") or [])
                      if str(x).strip()],
            decimals=decimals_val,
            ratio=bool(raw.get("ratio")),
            window=bool(raw.get("window")),
        )
    for raw in data.get("joins") or []:
        if not isinstance(raw, dict):
            continue
        name = str(raw.get("name") or "").strip()
        table = str(raw.get("table") or "").strip()
        condition = str(raw.get("condition") or "").strip()
        if not name or not table or not condition:
            continue
        kind = str(raw.get("kind") or "left").strip().lower()
        model.joins[name] = JoinSpec(
            name=name, table=table, condition=condition,
            kind=kind if kind in ("left", "inner") else "left",
        )
        tname, _alias = _split_table_alias(table)
        if tname:
            model.table_joins[tname] = name
    return model


# ------------------------------------------------------------ 序列化
def _meta_ext(payload: dict[str, Any]) -> dict[str, Any]:
    """把非空扩展字段收进 `meta.nl2sql`；全空时返回空 dict（不写 meta）。"""
    ext = {k: v for k, v in payload.items()
           if v not in (None, "", [], False)}
    return {"nl2sql": ext} if ext else {}


def _dimension_yaml(d: DimensionDefinition) -> dict[str, Any]:
    item: dict[str, Any] = {
        "name": d.name,
        "type": _dim_type(d),
        "expr": d.expr or d.name,
    }
    if d.description:
        item["description"] = d.description
    ext: dict[str, Any] = {}
    if d.synonyms:
        ext["synonyms"] = list(d.synonyms)
    if d.grain:
        ext["grain"] = d.grain
    if d.table:
        ext["table"] = d.table
    if ext:
        item["meta"] = {"nl2sql": ext}
    return item


def _metric_yaml(m: MetricDefinition, base_table: str) -> dict[str, Any]:
    item: dict[str, Any] = {
        "name": m.name,
        "label": m.label or m.name,
        "description": m.description,
        "model": f"ref('{m.table or base_table}')",
        # 见模块文档：expr 已是完整聚合表达式，derived 让加载器原样采用
        "calculation_method": "derived",
        "expression": m.expr,
    }
    ext = _meta_ext({
        "synonyms": list(m.synonyms),
        "decimals": m.decimals,
        "ratio": bool(m.ratio),
        "window": bool(m.window),
    })
    if ext:
        item["meta"] = ext
    return item


def dump_metrics_yaml(model: SemanticModel, *,
                      columns: dict[str, list[str]] | None = None,
                      description: str = "") -> str:
    """`SemanticModel` → dbt `metrics.yml` 文本。

    Args:
        columns: `{表名: [列名...]}`。来自数据源 introspection 时最完整；
            缺省时退化为「维度名 + 指标表达式里认得出的裸列名」。
    """
    columns = {str(k): [str(c) for c in (v or [])]
               for k, v in (columns or {}).items()}
    base_table = model.base_table
    base_alias = model.base_alias or "f"

    # ---- 按表拆分维度 ----
    dims_by_table: dict[str, list[DimensionDefinition]] = {}
    for d in model.dimensions.values():
        owner = d.table or base_table
        dims_by_table.setdefault(owner, []).append(d)

    # ---- 按表拆分列（columns 缺省时从维度/指标表达式里抽裸列名兜底）----
    def cols_for(table: str, dims: list[DimensionDefinition]) -> list[str]:
        if columns.get(table):
            return columns[table]
        seen: list[str] = []
        for d in dims:
            for c in _identifiers(d.expr or d.name):
                if c not in seen:
                    seen.append(c)
        if table == base_table:
            for m in model.metrics.values():
                for c in _identifiers(m.expr):
                    if c not in seen:
                        seen.append(c)
        return seen

    # ---- JOIN 解析：base 侧的外键 + 目标表的主键 ----
    foreign_by_base: list[tuple[str, str]] = []      # (entity_name, fk_col)
    joined: dict[str, dict[str, Any]] = {}           # table → {alias, pk, entity}

    for j in model.joins.values():
        tname, alias = _split_table_alias(j.table)
        if not tname:
            continue
        parsed = _parse_condition(j.condition)
        fk_col = pk_col = ""
        if parsed:
            l_alias, l_col, r_alias, r_col = parsed
            if l_alias == base_alias:
                fk_col, pk_col = l_col, r_col
            else:
                fk_col, pk_col = r_col, l_col
        if not pk_col:
            pk_col = _infer_primary_key(tname, columns.get(tname, [])) or ""
        foreign_by_base.append((j.name, fk_col or (columns.get(base_table, [""])[0]
                                                    if columns.get(base_table) else "")))
        joined[tname] = {
            "alias": alias,
            "pk": pk_col,
            "entity": j.name,
            "kind": j.kind,
        }

    semantic_models: list[dict[str, Any]] = []

    # ---- base 模型 ----
    base_dims = dims_by_table.get(base_table, [])
    base_cols = cols_for(base_table, base_dims)
    base_entities: list[dict[str, Any]] = []
    pk = _infer_primary_key(base_table, base_cols)
    if pk:
        base_entities.append({"name": f"{base_table}_pk", "type": "primary",
                              "expr": pk})
    for entity_name, fk_col in foreign_by_base:
        if fk_col:
            base_entities.append({"name": entity_name, "type": "foreign",
                                  "expr": fk_col})

    base_ext: dict[str, Any] = {"alias": base_alias}
    if model.version:
        base_ext["version"] = model.version
    if model.logical_source:
        base_ext["logical_source"] = model.logical_source
    if model.logical_tables:
        base_ext["logical_tables"] = list(model.logical_tables)
    if model.logical_join_key:
        base_ext["logical_join_key"] = model.logical_join_key

    base_item: dict[str, Any] = {
        "name": base_table,
        "model": f"ref('{base_table}')",
        "description": description or f"{base_table} 语义模型",
        "meta": {"nl2sql": base_ext},
    }
    if base_entities:
        base_item["entities"] = base_entities
    if base_dims:
        base_item["dimensions"] = [_dimension_yaml(d) for d in base_dims]
    if base_cols:
        base_item["columns"] = [{"name": c} for c in base_cols]
    semantic_models.append(base_item)

    # ---- 维表模型 ----
    for tname, info in joined.items():
        dims = dims_by_table.get(tname, [])
        cols = cols_for(tname, dims)
        item: dict[str, Any] = {
            "name": tname,
            "model": f"ref('{tname}')",
            "description": f"{tname} 维表",
            "meta": {"nl2sql": {"alias": info["alias"] or tname[:2]}},
        }
        pk_col = info["pk"] or _infer_primary_key(tname, cols)
        if pk_col:
            item["entities"] = [{"name": info["entity"], "type": "primary",
                                 "expr": pk_col}]
        if dims:
            item["dimensions"] = [_dimension_yaml(d) for d in dims]
        if cols:
            item["columns"] = [{"name": c} for c in cols]
        semantic_models.append(item)

    # ---- 只出现在维度里、没有 JOIN 的表（如 logical_source 已并入的表）----
    for tname, dims in dims_by_table.items():
        if tname == base_table or tname in joined:
            continue
        cols = cols_for(tname, dims)
        item = {
            "name": tname,
            "model": f"ref('{tname}')",
            "description": f"{tname} 维表",
            "dimensions": [_dimension_yaml(d) for d in dims],
        }
        if cols:
            item["columns"] = [{"name": c} for c in cols]
        semantic_models.append(item)

    metrics = [_metric_yaml(m, base_table) for m in model.metrics.values()]

    doc: dict[str, Any] = {"version": 2}
    if semantic_models:
        doc["semantic_models"] = semantic_models
    if metrics:
        doc["metrics"] = metrics

    header = (
        "# 由 talk-to-sql 语义层编辑器生成（dbt metrics.yml 兼容格式）。\n"
        "# 可直接用 nl2sql.semantics.dbt_loader 加载；也可拿回 dbt 使用。\n"
    )
    body = yaml.safe_dump(
        doc, allow_unicode=True, sort_keys=False, default_flow_style=False,
        width=1000,
    )
    return header + body
