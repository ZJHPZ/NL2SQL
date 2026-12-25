"""从数据源表结构生成一份「参考语义层」草稿。

定位
----
这是**起点**不是终点：schema 能推出的（哪张是事实表、哪些列是维度/度量）
自动填好，推不出的（业务口径、中文名、同义词）留给模型提议 + 人工确认。

两级
----
1. `build_schema_draft(...)` —— 纯规则、确定性、不联网。任何环境都能跑。
   规则只做「有依据的猜测」：行数 / 数值列数 / 外键数 / 命名约定。
2. `enhance_with_llm(...)` —— 把模型返回的 JSON 合并进骨架。
   **只接受真实存在的表/列**：模型编出来的列名直接丢弃，防止草稿里出现
   一条查不动的指标。模型不可用/输出不合法时原样返回骨架。
"""
from __future__ import annotations

import json
import re
from typing import Any, Sequence

from ..contracts.llm import ChatMessage
from ..contracts.semantic import DimensionDefinition, MetricDefinition, SemanticModel
from ..contracts.source import ColumnMeta, TableMeta
from .dbt_writer import _identifiers

__all__ = [
    "build_schema_draft",
    "enhance_with_llm",
    "schema_summary",
    "is_numeric_type",
    "is_time_type",
]

# ------------------------------------------------------------------ 类型判定
_NUMERIC_TYPES = frozenset({
    "int", "integer", "bigint", "smallint", "tinyint", "mediumint",
    "decimal", "numeric", "number", "real", "float", "double",
    "double precision", "money", "smallmoney", "serial", "bigserial",
})
_TEXT_TYPES = frozenset({
    "text", "varchar", "nvarchar", "char", "nchar", "character",
    "character varying", "string", "enum", "clob", "tinytext",
    "mediumtext", "longtext",
})
_TIME_TYPES = frozenset({
    "date", "datetime", "timestamp", "time", "timestamptz",
    "timestamp with time zone", "timestamp without time zone",
    "datetime2", "smalldatetime",
})
_TIME_HINT = ("date", "time", "_at", "day", "created", "updated")
# 像分类值的列名特征（无采样时用它兜底）
_CATEGORY_HINT = (
    "status", "state", "type", "level", "region", "province", "city",
    "country", "category", "channel", "gender", "sex", "grade", "stage",
    "source", "platform", "brand", "kind", "class",
)
_PRICE_HINT = ("price", "rate", "ratio", "avg", "cost", "score", "percent", "pct")
_DATE_VALUE_RE = re.compile(r"^\d{4}[-/]\d{1,2}[-/]\d{1,2}")


def _base_type(data_type: str) -> str:
    return (data_type or "").strip().lower().split("(")[0].strip()


def is_numeric_type(data_type: str) -> bool:
    return _base_type(data_type) in _NUMERIC_TYPES


def is_time_type(data_type: str) -> bool:
    return _base_type(data_type) in _TIME_TYPES


def _is_text(c: ColumnMeta) -> bool:
    return _base_type(c.data_type) in _TEXT_TYPES


def _is_key(c: ColumnMeta) -> bool:
    low = c.name.lower()
    return bool(c.is_primary_key) or low == "id" or low.endswith("_id") \
        or low.endswith("_key")


def _looks_time(c: ColumnMeta, values: Sequence[Any] | None) -> bool:
    if is_time_type(c.data_type):
        return True
    low = c.name.lower()
    if _is_text(c) and any(h in low for h in _TIME_HINT):
        if not values:
            return True
        return all(_DATE_VALUE_RE.match(str(v)) for v in list(values)[:5])
    return False


def _looks_category(c: ColumnMeta, values: Sequence[Any] | None) -> bool:
    """文本列是否适合当维度：低基数（有采样时看实际取值数）+ 命名特征。"""
    if not _is_text(c):
        return False
    if _looks_time(c, values):
        return False
    if values:
        # 采样本身就是「低基数列」的取值集合：非空即说明基数可控
        return 0 < len(values) <= 30
    low = c.name.lower()
    return any(h in low for h in _CATEGORY_HINT)


# ------------------------------------------------------------------ 选事实表
def _score_base(t: TableMeta) -> float:
    score = 0.0
    rows = t.row_estimate or 0
    score += min(rows, 1_000_000) / 1000.0          # 行数越多越像事实表
    nums = sum(1 for c in t.columns if is_numeric_type(c.data_type) and not _is_key(c))
    score += nums * 20.0                            # 数值列（度量）越多越像
    fks = len(t.foreign_keys) + sum(1 for c in t.columns
                                    if c.name.lower().endswith("_id"))
    score += fks * 15.0                             # 外键越多越像事实表
    low = t.name.lower()
    if any(k in low for k in ("fact", "order", "event", "log", "record",
                              "sale", "trade", "payment", "detail")):
        score += 40.0
    if any(k in low for k in ("dim", "dict", "lookup", "category", "config",
                              "code", "meta")):
        score -= 50.0
    return score


def _pick_base(tables: Sequence[TableMeta]) -> TableMeta:
    return max(tables, key=_score_base)


def _pick_pk(t: TableMeta) -> str | None:
    for c in t.columns:
        if c.is_primary_key:
            return c.name
    for c in t.columns:
        low = c.name.lower()
        if low == "id" or low.endswith("_id") or low.endswith("_key"):
            return c.name
    return None


def _decimals_for(c: ColumnMeta) -> int | None:
    t = _base_type(c.data_type)
    if t in ("real", "float", "double", "double precision", "decimal",
             "numeric", "number", "money", "smallmoney"):
        return 2
    return None


def _sample_for(samples: dict[str, dict[str, list[Any]]] | None,
                table: str, col: str) -> list[Any] | None:
    if not samples:
        return None
    return (samples.get(table) or {}).get(col)


# ------------------------------------------------------------------ 草稿骨架
def build_schema_draft(source_id: str,
                       tables: Sequence[TableMeta], *,
                       samples: dict[str, dict[str, list[Any]]] | None = None,
                       max_dimensions: int = 16,
                       max_metrics: int = 10) -> SemanticModel:
    """从表结构生成确定性的语义层骨架（不联网）。

    Args:
        tables: 数据源 introspection 结果（含列类型、行数估计、外键）。
        samples: `{表: {列: [取值...]}}`，用于识别低基数文本列/日期文本列。
            没有也能跑（退化为命名特征判断）。
    """
    usable = [t for t in tables if t.columns]
    if not usable:
        raise ValueError("数据源里没有任何带列信息的表，无法生成语义层草稿")

    base = _pick_base(usable)
    model = SemanticModel(
        source_id=source_id, version="draft-v1",
        base_table=base.name, base_alias="f",
    )

    # ---- 维度 ----
    time_cols = [c for c in base.columns
                 if _looks_time(c, _sample_for(samples, base.name, c.name))]
    for c in time_cols[:2]:
        model.dimensions[c.name] = DimensionDefinition(
            name=c.name, expr=c.name,
            description=c.comment or f"{c.name}（时间）",
        )
    if time_cols:
        primary_time = time_cols[0].name
        if "month" not in model.dimensions:
            model.dimensions["month"] = DimensionDefinition(
                name="month", expr=primary_time, grain="month",
                description=f"{primary_time} 的月份（YYYY-MM）",
            )

    for c in base.columns:
        if len(model.dimensions) >= max_dimensions:
            break
        if _is_key(c) or is_numeric_type(c.data_type):
            continue
        if _looks_time(c, _sample_for(samples, base.name, c.name)):
            continue
        if _looks_category(c, _sample_for(samples, base.name, c.name)):
            if c.name not in model.dimensions:
                model.dimensions[c.name] = DimensionDefinition(
                    name=c.name, expr=c.name,
                    description=c.comment or f"{c.name}（维度）",
                )

    # ---- 指标 ----
    model.metrics["row_count"] = MetricDefinition(
        name="row_count", label="行数",
        description=f"{base.name} 的总行数",
        expr="COUNT(*)",
    )
    pk = _pick_pk(base)
    if pk:
        model.metrics[f"count_distinct_{pk}"] = MetricDefinition(
            name=f"count_distinct_{pk}", label=f"{pk} 去重数",
            description=f"{base.name} 中 {pk} 的去重计数",
            expr=f"COUNT(DISTINCT {pk})",
        )
    measures = [c for c in base.columns
                if is_numeric_type(c.data_type) and not _is_key(c)]
    for c in measures[:max_metrics]:
        low = c.name.lower()
        if any(h in low for h in _PRICE_HINT):
            agg, prefix = "AVG", "avg_"
        else:
            agg, prefix = "SUM", "total_"
        name = f"{prefix}{c.name}"
        if name in model.metrics:
            continue
        model.metrics[name] = MetricDefinition(
            name=name,
            label=c.comment or f"{c.name}（{agg.lower()}）",
            description=f"{base.name}.{c.name} 的 {agg} 聚合",
            expr=f"{agg}({c.name})",
            decimals=_decimals_for(c),
        )
    return model


# ------------------------------------------------------------------ LLM 增强
def schema_summary(tables: Sequence[TableMeta], base_table: str,
                   samples: dict[str, dict[str, list[Any]]] | None = None
                   ) -> dict[str, Any]:
    """把表结构压成喂给模型的紧凑 JSON（只保留生成草稿需要的字段）。"""
    out: list[dict[str, Any]] = []
    for t in tables:
        if not t.columns:
            continue
        item: dict[str, Any] = {
            "table": t.name,
            "rows": t.row_estimate,
            "columns": [
                {
                    "name": c.name,
                    "type": c.data_type,
                    **({"pk": True} if c.is_primary_key else {}),
                    **({"comment": c.comment} if c.comment else {}),
                }
                for c in t.columns
            ],
        }
        table_samples = (samples or {}).get(t.name) or {}
        if table_samples:
            item["samples"] = {k: list(v)[:12] for k, v in table_samples.items()}
        out.append(item)
    return {"base_table": base_table, "tables": out}


_SYSTEM_PROMPT = (
    "你是数据语义层设计助手。根据给定的数据库表结构，为「事实表」设计一份"
    "业务可用的语义层草稿：\n"
    "1. 只使用给定的表和列名，**不得编造列**；\n"
    "2. 指标 expr 写完整的 SQL 聚合表达式（如 SUM(amount)、"
    "COUNT(DISTINCT order_id)），只引用 base_table 的列；\n"
    "3. 维度 expr 写列名本身（时间列可写列名，不要写方言函数）；\n"
    "4. 给指标/维度起简短中文 label 与 description，并给出 2~5 个中文同义词；\n"
    "5. 不要臆造业务口径（如'已支付'过滤条件）——不确定就保持简单。\n"
    "只输出 JSON：\n"
    '{"base_table": "表名", '
    '"dimensions": [{"name": "...", "expr": "...", "description": "...", '
    '"synonyms": ["..."]}], '
    '"metrics": [{"name": "...", "label": "...", "description": "...", '
    '"expr": "...", "synonyms": ["..."], "decimals": 2}]}'
)


def _valid_name(name: str) -> bool:
    return bool(re.match(r"^[a-z_][a-z0-9_]*$", name or ""))


def _parse_json(text: str) -> dict[str, Any]:
    """从模型输出里抠出 JSON 对象（兼容 ```json 围栏与前后解释文字）。"""
    raw = (text or "").strip()
    if raw.startswith("```"):
        lines = raw.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip().startswith("```"):
            lines = lines[:-1]
        raw = "\n".join(lines).strip()
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        start, end = raw.find("{"), raw.rfind("}")
        if not (0 <= start < end):
            raise ValueError("模型输出中找不到 JSON 对象")
        data = json.loads(raw[start:end + 1])
    if not isinstance(data, dict):
        raise ValueError("模型返回的不是 JSON 对象")
    return data


def _expr_only_uses(expr: str, allowed: set[str]) -> bool:
    """指标/维度表达式只引用了真实列（去掉 `{{ ... }}` 引用后再查标识符）。"""
    if not expr or ";" in expr or "--" in expr:
        return False
    cleaned = re.sub(r"\{\{.*?\}\}", " ", expr)
    ids = _identifiers(cleaned)
    return all(i in allowed for i in ids)


def enhance_with_llm(skeleton: SemanticModel,
                     provider: Any,
                     tables: Sequence[TableMeta], *,
                     samples: dict[str, dict[str, list[Any]]] | None = None
                     ) -> tuple[SemanticModel, list[str]]:
    """让模型给骨架补中文名/同义词/更贴切的指标。

    返回 `(模型, 提示)`。任何失败（模型不可用、JSON 不合法、超时）都
    降级为骨架本身，不抛异常——草稿是辅助，不能把主流程拖死。
    """
    notes: list[str] = []
    if provider is None or not getattr(provider, "available", lambda: False)():
        notes.append("未接入模型，草稿由规则生成（无中文名/同义词建议）")
        return skeleton, notes

    base_table = skeleton.base_table
    base_meta = next((t for t in tables if t.name == base_table), None)
    allowed_cols = {c.name for c in base_meta.columns} if base_meta else set()
    base_pk = _pick_pk(base_meta) if base_meta else None
    payload = schema_summary(tables, base_table, samples)
    try:
        resp = provider.chat(
            [
                ChatMessage(role="system", content=_SYSTEM_PROMPT),
                ChatMessage(role="user",
                            content=json.dumps(payload, ensure_ascii=False)),
            ],
            temperature=0.1,
            json_mode=True,
        )
        parsed = _parse_json(resp.text)
    except Exception as exc:  # noqa: BLE001 - 模型失败降级为骨架
        notes.append(f"模型草稿增强失败，已退回规则骨架：{exc}")
        return skeleton, notes

    out = SemanticModel(
        source_id=skeleton.source_id, version=skeleton.version,
        base_table=base_table, base_alias=skeleton.base_alias,
        metrics=dict(skeleton.metrics), dimensions=dict(skeleton.dimensions),
        joins=dict(skeleton.joins), entities=dict(skeleton.entities),
        synonyms=dict(skeleton.synonyms), table_joins=dict(skeleton.table_joins),
    )
    skipped = 0

    # ---- 维度：只接受引用真实列的项 ----
    for raw in parsed.get("dimensions") or []:
        if not isinstance(raw, dict):
            continue
        name = str(raw.get("name") or "").strip()
        expr = str(raw.get("expr") or name).strip()
        if not name or not _valid_name(name) or not _expr_only_uses(expr, allowed_cols):
            skipped += 1
            continue
        if base_pk and name == base_pk:
            skipped += 1          # 主键列是行标识，当维度没有意义
            continue
        syn = [str(x).strip() for x in (raw.get("synonyms") or []) if str(x).strip()]
        desc = str(raw.get("description") or "").strip()
        prev = out.dimensions.get(name)
        out.dimensions[name] = DimensionDefinition(
            name=name, expr=expr,
            description=desc or (prev.description if prev else ""),
            synonyms=syn or (list(prev.synonyms) if prev else []),
            grain=prev.grain if prev else None,
            table=prev.table if prev else None,
        )

    # ---- 指标：只接受名字合法 + 表达式只引用真实列的项 ----
    llm_metric_names: set[str] = set()
    for raw in parsed.get("metrics") or []:
        if not isinstance(raw, dict):
            continue
        name = str(raw.get("name") or "").strip()
        expr = str(raw.get("expr") or "").strip()
        if not name or not _valid_name(name) or not _expr_only_uses(expr, allowed_cols):
            skipped += 1
            continue
        llm_metric_names.add(name)
        syn = [str(x).strip() for x in (raw.get("synonyms") or []) if str(x).strip()]
        desc = str(raw.get("description") or "").strip()
        label = str(raw.get("label") or "").strip()
        decimals = raw.get("decimals")
        try:
            decimals_val = int(decimals) if decimals not in (None, "") else None
        except (TypeError, ValueError):
            decimals_val = None
        prev = out.metrics.get(name)
        out.metrics[name] = MetricDefinition(
            name=name,
            label=label or (prev.label if prev else name),
            description=desc or (prev.description if prev else ""),
            expr=expr,
            synonyms=syn or (list(prev.synonyms) if prev else []),
            decimals=(decimals_val if decimals_val is not None
                      else (prev.decimals if prev else None)),
            ratio=bool(raw.get("ratio")) or bool(prev.ratio if prev else False),
            window=bool(raw.get("window")) or bool(prev.window if prev else False),
        )

    # ---- 去重：同一聚合表达式只留一个（优先保留模型命名的那个）----
    def _norm_expr(e: str) -> str:
        return re.sub(r"\s+", "", e or "").lower()

    by_expr: dict[str, str] = {}
    for name, metric in out.metrics.items():
        key = _norm_expr(metric.expr)
        prev = by_expr.get(key)
        if prev is None:
            by_expr[key] = name
        elif name in llm_metric_names and prev not in llm_metric_names:
            by_expr[key] = name
    keep = set(by_expr.values())
    for name in [n for n in out.metrics if n not in keep]:
        out.metrics.pop(name, None)

    if skipped:
        notes.append(f"模型建议里有 {skipped} 项引用了不存在的列/非法名字，已丢弃")
    notes.append("草稿已由模型增强（中文名 / 同义词 / 指标建议）")
    return out, notes
