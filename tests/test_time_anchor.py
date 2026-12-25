"""时间锚点（now）校验验收。

锚点是「本月 / 上月」这类相对时间的基准日。以前非法值会被静默当成
"没填"，相对时间条件被悄悄丢掉、答成全时段。这里验证三层都守住：

1. 规范化（nl2sql/timeanchor.py）：只收 ISO 日期（可带时间），非法即报错
2. 核心 ask()：非法锚点返回明确错误（INVALID_TIME_ANCHOR），不执行查询；
   合法锚点照常影响 SQL 的时间范围
3. Web 入口：POST /api/query 与 GET /api/query/stream 对非法锚点返回 422

运行:
    python tests/test_time_anchor.py
"""
from __future__ import annotations

import os
import shutil
import sys
import traceback

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

GOLDEN_DB = os.path.join(ROOT, "golden_set", "ecommerce.db")
_failures: list[str] = []


def check(cond: bool, label: str, detail: str = "") -> None:
    if cond:
        print(f"  ok    {label}")
    else:
        print(f"  FAIL  {label}  {detail}")
        _failures.append(f"{label} {detail}")


def main() -> int:
    from nl2sql.timeanchor import InvalidTimeAnchor, is_valid_now, normalize_now

    print("=" * 66)
    print("[A] normalize_now：合法/非法形态")
    print("=" * 66)
    check(normalize_now("2024-06-30") == "2024-06-30", "标准日期原样返回")
    check(normalize_now(" 2024-06-30 ") == "2024-06-30", "两侧空白被去掉")
    check(normalize_now("2024-06-30T08:00:00") == "2024-06-30",
          "带时间的 ISO 取日期部分")
    check(normalize_now("2024-06-30 08:00") == "2024-06-30", "空格分隔的时间也认")
    check(normalize_now("") is None and normalize_now("   ") is None
          and normalize_now(None) is None, "空值 = 不指定锚点")
    for bad in ("2024/06/30", "20240630", "2024-02-31", "2024-13-01", "abc",
                "2024-06-30abc", "2024-6-3", "2024-06-30T25:00:00"):
        try:
            normalize_now(bad)
            check(False, f"非法值被拒: {bad!r}", "居然通过了")
        except InvalidTimeAnchor:
            check(True, f"非法值被拒: {bad!r}")
    check(not is_valid_now("2024/06/30") and is_valid_now("2024-06-30")
          and is_valid_now(""), "is_valid_now 与规范化一致")

    print("=" * 66)
    print("[B] 核心 ask()：非法锚点报错，合法锚点影响时间范围")
    print("=" * 66)
    work = os.path.join(
        os.environ.get("NL2SQL_TEST_TMP") or os.path.join(ROOT, "data", "_test_time_anchor"),
        "run")
    shutil.rmtree(work, ignore_errors=True)
    os.makedirs(work, exist_ok=True)
    from nl2sql.api import NL2SQL
    from nl2sql.config import NL2SQLConfig, SourceConfig, SourceOptions

    cfg = NL2SQLConfig(
        sources={"shop": SourceConfig(source_id="shop", adapter="sqlite",
                                      options=SourceOptions(path=GOLDEN_DB))},
        default_source="shop",
        state_dir=os.path.join(work, "state"),
    )
    cfg.agent.planner = "rule"
    eng = NL2SQL(cfg)

    out = eng.ask("上个月各渠道的销售额", source_id="shop",
                  now="2024/06/30", use_cache=False)
    check(not out.ok, "非法锚点不返回 ok", str(out.status))
    check(out.error_code == "INVALID_TIME_ANCHOR", "错误码明确",
          str(out.error_code))
    check(out.sql is None, "非法锚点不执行查询（没有 SQL）", str(out.sql))
    check("YYYY-MM-DD" in (out.message or ""), "提示里给出正确格式",
          str(out.message))

    out_ok = eng.ask("上个月各渠道的销售额", source_id="shop",
                     now="2024-06-15", use_cache=False)
    check(out_ok.ok and "2024-05-01" in (out_ok.sql or "")
          and "2024-05-31" in (out_ok.sql or ""),
          "锚点 2024-06-15 → 上个月 = 2024-05",
          str(out_ok.sql))
    out_feb = eng.ask("上个月各渠道的销售额", source_id="shop",
                      now="2024-03-10", use_cache=False)
    check(out_feb.ok and "2024-02-01" in (out_feb.sql or "")
          and "2024-02-29" in (out_feb.sql or ""),
          "锚点 2024-03-10 → 上个月 = 2024-02（闰年 29 天）",
          str(out_feb.sql))

    print("=" * 66)
    print("[C] Web 入口：POST /api/query 与 SSE 对非法锚点返回 422")
    print("=" * 66)
    os.environ["NL2SQL_DB"] = GOLDEN_DB
    os.environ["NL2SQL_STATE_DIR"] = os.path.join(work, "web_state")
    os.environ["NL2SQL_SOURCE_ID"] = "shop"
    os.environ["NL2SQL_PLANNER"] = "rule"
    os.environ["NL2SQL_DOTENV"] = "0"
    os.environ.pop("NL2SQL_LLM_API_KEY", None)
    try:
        from fastapi.testclient import TestClient

        from apps.web.backend.main import create_app
    except Exception:
        traceback.print_exc()
        return 1

    with TestClient(create_app()) as client:
        r = client.post("/api/query", json={
            "question": "上个月销售额", "now": "2024/06/30"})
        check(r.status_code == 422, "POST /api/query 非法锚点 → 422",
              f"{r.status_code} {r.text[:160]}")
        check("YYYY-MM-DD" in r.text, "422 里说明正确格式", r.text[:200])

        r = client.post("/api/query", json={
            "question": "上个月销售额", "now": "2024-06-30"})
        check(r.status_code == 200, "POST /api/query 合法锚点 → 200",
              f"{r.status_code} {r.text[:160]}")

        r = client.get("/api/query/stream", params={
            "question": "上个月销售额", "now": "not-a-date"})
        check(r.status_code == 422, "SSE 非法锚点 → 422",
              f"{r.status_code} {r.text[:160]}")

        r = client.get("/api/query/stream", params={
            "question": "上个月销售额", "now": "2024-06-30"})
        check(r.status_code == 200, "SSE 合法锚点 → 200",
              f"{r.status_code} {r.text[:160]}")

    shutil.rmtree(work, ignore_errors=True)
    print()
    if _failures:
        print(f"时间锚点校验验收失败：{len(_failures)} 项")
        for f in _failures:
            print("  -", f)
        return 1
    print("时间锚点校验验收全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
