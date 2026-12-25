"""语义层配置接口：读取当前语义层 / 生成参考草稿 / 保存并热生效。

三条设计约束
------------
1. **草稿不落盘**：`/draft` 只读表结构并返回结构化建议；用户确认后由 PUT 保存。
   这样「智能体提议」与「用户决定」在接口层就分开了。
2. **保存前先回读校验**：序列化出的 metrics.yml 会先用 `DbtMetricsLoader`
   读一遍，读不回来就拒绝写入——避免把项目弄成「引擎装配失败」。
3. **保存即热生效**：写 `semantic/metrics.yml` → 更新 `project.toml`
   （`semantic=dbt` / `metrics_path=semantic/metrics.yml`）→ `hub.invalidate`，
   下一次请求自动重建引擎，不需要重启进程。
"""
from __future__ import annotations

import os
from typing import Any

from fastapi import APIRouter, HTTPException, Request

from nl2sql.errors import NL2SQLError
from nl2sql.semantics.dbt_loader import DbtMetricsLoader
from nl2sql.semantics.dbt_writer import (
    dump_metrics_yaml,
    model_to_dict,
    semantic_from_dict,
)
from nl2sql.semantics.draft import (
    build_schema_draft,
    enhance_with_llm,
)

from ..projects import DEFAULT_PROJECT_ID, ProjectHub
from ..schemas import SemanticDraftRequest, SemanticModelIn
from .projects import _entry_for, _hub, _require_project

router = APIRouter(prefix="/api", tags=["semantic"])

# 采样：只取低基数文本列（≤30 个取值），用于识别维度 / 日期文本列
_SAMPLE_LIMIT = 30
_SAMPLE_MAX_TABLES = 6
_SAMPLE_MAX_COLS = 16


# ================================================================== 工具
def _resolved_source_id(engine: Any, requested: str | None) -> str:
    """把「用户没指定 source_id」解析成项目默认数据源的 id。"""
    try:
        return engine.config.resolve_source(requested or None).source_id
    except Exception as exc:  # noqa: BLE001 - 配置缺失按业务错误返回
        raise HTTPException(
            status_code=400,
            detail=f"无法解析数据源：{exc}（请先在「数据源」里配置连接）",
        ) from exc


def _sample_low_cardinality(engine: Any, source_id: str,
                            tables: list[Any]) -> dict[str, dict[str, list[str]]]:
    """采样低基数文本列的取值，帮助识别维度与日期文本列。

    采样失败一律忽略（草稿退化为命名特征判断），不能让一次探测把接口拖挂。
    """
    adapter = engine.adapter(source_id)
    if adapter is None:
        return {}
    quote = '"'
    try:
        quote = engine.capabilities(source_id).get("identifier_quote") or '"'
    except Exception:  # noqa: BLE001
        pass
    out: dict[str, dict[str, list[str]]] = {}
    for table in tables[:_SAMPLE_MAX_TABLES]:
        per: dict[str, list[str]] = {}
        for col in table.columns:
            if len(per) >= _SAMPLE_MAX_COLS:
                break
            dt = (col.data_type or "").lower()
            if not any(k in dt for k in ("char", "text", "string", "enum", "clob")):
                continue
            qcol = f"{quote}{col.name}{quote}"
            qtable = f"{quote}{table.name}{quote}"
            sql = (
                f"SELECT DISTINCT {qcol} AS v FROM {qtable} "
                f"WHERE {qcol} IS NOT NULL LIMIT {_SAMPLE_LIMIT + 1}"
            )
            try:
                res = adapter.execute(sql, limit=_SAMPLE_LIMIT + 1, timeout_s=5)
            except Exception:  # noqa: BLE001 - 采样失败不影响主流程
                continue
            values = [str(row[0]) for row in res.rows
                      if row and row[0] is not None]
            if 0 < len(values) <= _SAMPLE_LIMIT:
                per[col.name] = values
        if per:
            out[table.name] = per
    return out


def _tables_of(engine: Any, source_id: str) -> list[Any]:
    """读某数据源的表结构；快照为空时刷新一次。"""
    tables = engine.tables(source_id)
    if not tables:
        try:
            engine.refresh_snapshot(source_id)
            tables = engine.tables(source_id)
        except Exception:  # noqa: BLE001 - 刷新失败按「没有表结构」处理
            tables = []
    return tables


# ================================================================== 读取
@router.get("/projects/{project_id}/semantic")
def get_semantic(project_id: str, request: Request) -> dict[str, Any]:
    """当前语义层（结构化）。`exists=false` 表示项目还没配语义层。"""
    hub = _hub(request)
    meta = _require_project(hub, project_id)
    entry = hub.entry(project_id)
    engine = entry.engine
    model = getattr(engine, "semantic_model", None) if engine is not None else None
    payload: dict[str, Any] = (
        model_to_dict(model) if model is not None
        else model_to_dict(semantic_from_dict({"base_table": ""}))
    )
    payload["exists"] = bool(model is not None
                             and (model.metrics or model.dimensions))
    payload["semantic_mode"] = meta.get("semantic") or "none"
    payload["metrics_path"] = meta.get("metrics_path") or ""
    payload["engine_ready"] = engine is not None
    payload["engine_error"] = entry.error
    payload["warnings"] = list(entry.warnings)
    return payload


# ================================================================== 草稿
@router.post("/projects/{project_id}/semantic/draft")
def draft_semantic(project_id: str, req: SemanticDraftRequest,
                   request: Request) -> dict[str, Any]:
    """读数据源表结构，生成一份**参考**语义层草稿（不写盘）。

    规则骨架（确定性）+ 可选模型增强（补中文名/同义词/指标建议）。
    模型编造的列会被丢弃；模型不可用时退回骨架。
    """
    hub = _hub(request)
    meta = _require_project(hub, project_id)
    entry = _entry_for(hub, project_id)
    engine = entry.engine
    source_id = _resolved_source_id(engine, req.source_id)

    try:
        tables = _tables_of(engine, source_id)
    except NL2SQLError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not tables:
        raise HTTPException(
            status_code=400,
            detail="这个数据源还没有表结构：请先确认连接可用，再刷新元数据快照",
        )

    samples = (_sample_low_cardinality(engine, source_id, tables)
               if req.with_samples else {})
    try:
        draft = build_schema_draft(source_id, tables, samples=samples)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    notes: list[str] = []
    used_llm = False
    if req.use_llm:
        draft, notes = enhance_with_llm(
            draft, getattr(engine, "llm_provider", None), tables, samples=samples,
        )
        used_llm = not any("未接入模型" in n for n in notes)

    payload: dict[str, Any] = model_to_dict(draft)
    payload["exists"] = True
    payload["source_id"] = source_id
    payload["is_draft"] = True
    payload["used_llm"] = used_llm
    payload["semantic_mode"] = meta.get("semantic") or "none"
    payload["metrics_path"] = meta.get("metrics_path") or ""
    payload["warnings"] = notes
    return payload


# ================================================================== 保存
@router.put("/projects/{project_id}/semantic")
def save_semantic(project_id: str, req: SemanticModelIn,
                  request: Request) -> dict[str, Any]:
    """保存语义层：校验 → 序列化 → 写盘 → 更新项目 → 热重建引擎。"""
    hub = _hub(request)
    if project_id == DEFAULT_PROJECT_ID:
        raise HTTPException(
            status_code=400,
            detail="默认项目由环境变量定义，不能在这里修改语义层；请新建项目",
        )
    _require_project(hub, project_id)
    data = req.model_dump()
    model = semantic_from_dict(data)
    if not model.base_table:
        raise HTTPException(status_code=400, detail="语义层缺少 base_table（事实表）")
    if not model.metrics and not model.dimensions:
        raise HTTPException(status_code=400,
                            detail="语义层至少需要一个指标或维度")

    entry = hub.entry(project_id)
    engine = entry.engine
    source_id = model.source_id or ""
    if engine is not None:
        try:
            source_id = engine.config.resolve_source(source_id or None).source_id
        except Exception:  # noqa: BLE001 - 解析失败保留传入值
            pass
    model.source_id = source_id or "shop"

    # 列信息用于生成 `columns:`（加载器靠它给裸列名补表别名）
    columns: dict[str, list[str]] = {}
    if engine is not None:
        try:
            for t in engine.tables(source_id or None):
                columns[t.name] = [c.name for c in t.columns]
        except Exception:  # noqa: BLE001 - 没有快照也能保存（只是少了列名提示）
            columns = {}

    text = dump_metrics_yaml(model, columns=columns or None)

    project_dir = hub.store.project_dir(project_id)
    semantic_dir = os.path.join(project_dir, "semantic")
    os.makedirs(semantic_dir, exist_ok=True)
    tmp_path = os.path.join(semantic_dir, ".metrics.check.yml")
    target = os.path.join(semantic_dir, "metrics.yml")

    with open(tmp_path, "w", encoding="utf-8") as handle:
        handle.write(text)

    # 保存前先回读：读不回来就不写，避免把项目弄成「引擎装配失败」
    loader = DbtMetricsLoader(source_id=model.source_id)
    try:
        loaded = loader.load(tmp_path)
    except Exception as exc:  # noqa: BLE001 - 校验失败按业务错误返回
        try:
            os.remove(tmp_path)
        except OSError:
            pass
        raise HTTPException(
            status_code=400,
            detail=f"语义层无法通过加载校验：{exc}",
        ) from exc

    os.replace(tmp_path, target)
    hub.store.update(project_id, semantic="dbt",
                     metrics_path="semantic/metrics.yml")
    hub.invalidate(project_id)

    # 重建一次引擎，确认热生效且没有装配问题
    new_entry = hub.entry(project_id)
    warnings = list(new_entry.warnings)
    if new_entry.engine is None:
        warnings.append(f"引擎重建失败：{new_entry.error}")

    return {
        "ok": True,
        "path": target,
        "metrics": len(loaded.metrics),
        "dimensions": len(loaded.dimensions),
        "joins": len(loaded.joins),
        "warnings": warnings,
        "load_report": loader.report.describe(),
        "engine_ready": new_entry.engine is not None,
    }
