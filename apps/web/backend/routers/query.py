"""查询路由：问答、手写 SQL 执行、元数据。

**关键设计：手写 SQL 执行必须走 guard。**
若 `/api/execute` 直接连数据库，界面就成了绕过只读与 LIMIT 的旁路——
用户在编辑框里写 `DROP TABLE` 就执行了。
因此这里显式调用 `guard.check()`，只是跳过规划器（不必为此花模型的钱）。
"""
from __future__ import annotations

import json
import queue
import threading
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import StreamingResponse

from nl2sql.contracts.pipeline import QueryOutcome
from nl2sql.timeanchor import InvalidTimeAnchor, normalize_now

from ..deps import get_engine
from ..schemas import (
    CacheRefreshResponse,
    CacheStatsResponse,
    DdlResponse,
    ExecuteRequest,
    QueryRequest,
    QueryResponse,
    SnapshotRequest,
    SnapshotResponse,
    TableInfo,
)
from ..serializers import outcome_to_response

router = APIRouter(prefix="/api", tags=["query"])


@router.post("/query", response_model=QueryResponse)
def run_query(req: QueryRequest,
              engine: Any = Depends(get_engine)) -> QueryResponse:
    """自然语言 → SQL + 结果表。

    失败**不抛异常**：`QueryOutcome` 里的 status/message/suggestions
    就是给界面用的，直接透出比包成 HTTP 错误更有用。
    """
    outcome = engine.ask(
        req.question, source_id=req.source_id, now=req.now,
        use_cache=req.use_cache, session_id=req.session_id,
    )
    return outcome_to_response(outcome, planner_mode=engine.planner_mode)


@router.get(
    "/query/stream",
    # SSE 不走 JSON 校验，但契约仍要写进 OpenAPI：前端据此知道该按事件流解析。
    responses={200: {"content": {"text/event-stream": {"schema": {"type": "string"}}}}},
)
def query_stream(question: str, source_id: str | None = None,
                 session_id: str | None = None, now: str | None = None,
                 use_cache: bool = True,
                 engine: Any = Depends(get_engine)) -> StreamingResponse:
    """流式问答（SSE）：边跑边把步骤推给界面。

    **为什么值得做**：agent 模式下一次问答要 9 秒左右（多步模型调用），
    9 秒白屏和"第 1 秒就看到'正在查语义层'"是完全不同的体验。
    首字节在这个实现里是**立即**发出的，不等第一次模型返回。

    事件格式（`text/event-stream`）：
        event: start     一问就开始（用于首字节）
        event: decision  模型决定下一步（step / kind / tool）
        event: tool      工具执行完（tool / ok / elapsed_ms / observation）
        event: guard     护栏把模型顶回去了（rule）
        event: clarify   agent 选择追问
        event: result    完整结果（与 POST /api/query 的响应体同构）
        event: done      结束
        event: error     出错（正常失败仍走 result，这里只报运行时异常）

    **为什么用线程 + 队列**：`engine.ask` 是同步的，事件在它内部同步产生。
    生成器要"边产生边吐"，就得让查询在另一个线程跑、用队列把事件接出来。
    代价是客户端断开后查询仍会跑完（线程是 daemon，不阻塞退出）——
    本地单用户场景下这比"中途强行取消"简单得多，也不会留下半截状态。
    """
    def _frame(event: str, data: Any) -> str:
        return (f"event: {event}\n"
                f"data: {json.dumps(data, ensure_ascii=False, default=str)}\n\n")

    # SSE 的 now 走 query 参数，不经过 Pydantic；这里同样守住格式：
    # 非法锚点明确 422，不能静默当成没填（否则「上个月」会答成全时段）。
    try:
        now = normalize_now(now)
    except InvalidTimeAnchor as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None

    def gen():
        q: "queue.Queue[dict[str, Any] | None]" = queue.Queue()
        box: dict[str, Any] = {}

        def worker() -> None:
            try:
                box["outcome"] = engine.ask(
                    question, source_id=source_id, now=now,
                    use_cache=use_cache, session_id=session_id,
                    on_event=q.put,
                )
            except BaseException as exc:  # noqa: BLE001 - 要原样报给前端
                box["error"] = exc
            finally:
                q.put(None)   # 哨兵：队列关闭

        threading.Thread(target=worker, name="nl2sql-sse",
                         daemon=True).start()

        # ★ 首字节在这里，不依赖任何模型调用
        yield _frame("start", {"question": question,
                               "session_id": session_id})

        while True:
            item = q.get()
            if item is None:
                break
            name = str(item.get("event") or "step")
            payload = {k: v for k, v in item.items() if k != "event"}
            yield _frame(name, payload)

        if "error" in box:
            yield _frame("error", {"message": str(box["error"])})
        elif isinstance(box.get("outcome"), QueryOutcome):
            payload = outcome_to_response(
                box["outcome"], planner_mode=engine.planner_mode)
            yield _frame("result", payload.model_dump())
        yield _frame("done", {})

    return StreamingResponse(
        gen(), media_type="text/event-stream",
        headers={
            # 关掉中间层缓冲：否则"流式"要等到结束才一次性到浏览器
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.post("/execute", response_model=QueryResponse)
def execute_sql(req: ExecuteRequest,
                engine: Any = Depends(get_engine)) -> QueryResponse:
    """执行用户手写的 SQL。**只读守门照旧生效。**

    这条路径刻意与 `/query` 分开：
      * 不走规划器（用户已经给了 SQL，没必要花模型的钱）
      * 但必须过 `guard`（只读 / 禁多语句 / 强制 LIMIT）
      * 结果同样可写缓存（按 SQL 文本指纹），因此重跑很快
    """
    # 执行逻辑（守门 → LIMIT → 执行 → 截断判定 → 缓存）已下沉到门面
    # `NL2SQL.execute_sql`：手写 SQL、任务 SQL、工作流步骤共用同一条路径。
    if not engine.status()["ready"]:
        raise HTTPException(status_code=503, detail="查询管线未就绪")
    outcome = engine.execute_sql(req.sql, source_id=req.source_id)
    return outcome_to_response(outcome, planner_mode="manual")


@router.get("/tables", response_model=list[TableInfo])
def list_tables(source_id: str | None = None,
                engine: Any = Depends(get_engine)) -> list[TableInfo]:
    """列出某数据源的表结构（来自本地快照，不实时连库）。"""
    tables = engine.tables(source_id)
    out: list[TableInfo] = []
    for t in tables:
        out.append(TableInfo(
            name=t.name,
            comment=t.comment or "",
            row_estimate=t.row_estimate,
            column_count=len(t.columns),
            columns=[
                {
                    "name": c.name,
                    "data_type": c.data_type,
                    "nullable": c.nullable,
                    "comment": c.comment,
                    "is_primary_key": c.is_primary_key,
                    "generated": c.generated,
                }
                for c in t.columns
            ],
            foreign_keys=[list(fk) for fk in t.foreign_keys],
        ))
    return out


@router.get("/ddl", response_model=DdlResponse)
def get_ddl(source_id: str | None = None, max_tables: int = 20,
            engine: Any = Depends(get_engine)) -> dict[str, str]:
    """渲染受限的精简 DDL，便于用户核对语义层与实际库表是否一致。"""
    return {"ddl": engine.ddl(source_id, max_tables=max_tables)}


@router.post("/snapshot", response_model=SnapshotResponse)
def refresh_snapshot(req: SnapshotRequest,
                     engine: Any = Depends(get_engine)) -> dict[str, Any]:
    meta = engine.refresh_snapshot(req.source_id, force=req.force)
    return {
        "source_id": meta.source_id,
        "fingerprint": meta.fingerprint,
        "captured_at": meta.captured_at,
        "table_count": meta.table_count,
    }


@router.get("/cache", response_model=CacheStatsResponse)
def cache_stats(engine: Any = Depends(get_engine)) -> dict[str, Any]:
    return engine.cache_stats()


@router.post("/cache/refresh", response_model=CacheRefreshResponse)
def cache_refresh(engine: Any = Depends(get_engine)) -> dict[str, Any]:
    """手动刷新结果缓存（对应 TTL 之外的"我现在就要最新数据"）。"""
    return {"removed": engine.invalidate_cache()}
