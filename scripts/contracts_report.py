"""契约盘点：HTTP operation 的响应 schema 覆盖率。

两个口径分开算，避免"写了 response_model 但其实还是 dict"的假绿：
- response_model：APIRoute 上确实声明了模型；
- **typed**：OpenAPI 里 200 响应能解析出带 properties 的 schema（含数组元素），
  这是前端能用 openapi-typescript 生成类型的唯一口径。

阶段 1（T1-3）之后只允许一个例外：`GET /api/query/stream` 是 SSE，
响应不是 JSON，只能按 `text/event-stream` 声明（见路由上的 `responses=`）。

用途：
- 给"接口契约没有机械约束"一个可度量基线；
- 作为 stage gate 的检查项：typed 覆盖率不得回退。

用法：
    python scripts/contracts_report.py [--out _tmp/reports/contracts.md]
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

HTTP_METHODS = {"get", "post", "put", "patch", "delete", "head", "options"}


def _schema_kind(schema: dict, schemas: dict) -> str:
    """把 200 响应 schema 归类为 typed / untyped / none。"""
    if not schema:
        return "none"
    if "$ref" in schema:
        name = schema["$ref"].rsplit("/", 1)[-1]
        props = (schemas.get(name) or {}).get("properties")
        return "typed" if props else "untyped"
    if schema.get("type") == "object":
        return "typed" if schema.get("properties") else "untyped"
    if schema.get("type") == "array":
        item = schema.get("items") or {}
        if "$ref" in item:
            name = item["$ref"].rsplit("/", 1)[-1]
            return "typed" if (schemas.get(name) or {}).get("properties") else "untyped"
        return "typed" if item.get("properties") else "untyped"
    return "untyped"


def _model_name(model: object) -> str | None:
    """`list[X]` 这类泛型也要给出可读名字，否则报告里全是 '—'。"""
    if model is None:
        return None
    name = getattr(model, "__name__", None)
    if name:
        return name
    origin = getattr(model, "__origin__", None)
    args = getattr(model, "__args__", ()) or ()
    if origin is list and args:
        inner = getattr(args[0], "__name__", None) or str(args[0])
        return f"list[{inner}]"
    return str(model)


def collect() -> tuple[list[dict], dict]:
    from apps.web.backend.main import app  # noqa: E402

    spec = app.openapi()
    schemas = (spec.get("components") or {}).get("schemas") or {}

    # 路由声明（用于展示 response_model 名字与"声明了但是 dict"这种半真情况）。
    # Starlette 的 route.path 保留 `{key:path}` 的转换器写法，而 OpenAPI 里是
    # `{key}`——不归一化就会把已声明的模型记成 None。
    model_by_route: dict[tuple[str, str], str | None] = {}
    for route in app.routes:
        path = getattr(route, "path", None)
        methods = getattr(route, "methods", None)
        if not path or not methods:
            continue
        path = path.replace("{key:path}", "{key}")
        model = getattr(route, "response_model", None)
        for method in methods:
            model_by_route[(method.lower(), path)] = _model_name(model)

    rows: list[dict] = []
    for path, item in spec.get("paths", {}).items():
        for method, op in item.items():
            if method not in HTTP_METHODS:
                continue
            responses = op.get("responses") or {}
            response = responses.get("200") or responses.get("201") or {}
            content = (response.get("content") or {}).get("application/json") or {}
            kind = _schema_kind(content.get("schema") or {}, schemas)
            rows.append(
                {
                    "method": method.upper(),
                    "path": path,
                    "summary": (op.get("summary") or "").strip(),
                    "response_model": model_by_route.get((method, path)),
                    "kind": kind,
                }
            )
    rows.sort(key=lambda r: (r["path"], r["method"]))
    return rows, {
        "operations": len(rows),
        "unique_paths": len(spec.get("paths", {})),
        "with_model": sum(1 for r in rows if r["response_model"]),
        "typed": sum(1 for r in rows if r["kind"] == "typed"),
    }


def render(rows: list[dict], stats: dict) -> str:
    total = stats["operations"]
    typed = stats["typed"]
    pct = (typed / total * 100) if total else 0.0
    lines = [
        "# HTTP 契约盘点（响应 schema 覆盖率）",
        "",
        "- 生成命令：`python scripts/contracts_report.py`",
        f"- operations：**{total}**（唯一路径 {stats['unique_paths']}）",
        f"- 声明了 response_model：{stats['with_model']}/{total}",
        f"- **typed schema（带 properties）：{typed}/{total}（{pct:.1f}%）**",
        "- 判据：只有 typed 的响应才能被 `openapi-typescript` 生成类型，"
        "`dict[str, Any]` 在 OpenAPI 里只是 `object`，前端只能手写类型，必然漂移。",
        "",
        "## 按 URL 前缀统计",
        "",
        "| 前缀 | operations | typed |",
        "|---|---|---|",
    ]
    prefixes: dict[str, list[dict]] = {}
    for row in rows:
        parts = [p for p in row["path"].split("/") if p]
        prefix = parts[1] if len(parts) > 1 else "/"
        prefixes.setdefault(prefix, []).append(row)
    for prefix in sorted(prefixes):
        group = prefixes[prefix]
        lines.append(
            f"| `{prefix}` | {len(group)} | {sum(1 for r in group if r['kind'] == 'typed')} |"
        )

    lines += [
        "",
        "## 明细（未 typed 的排在前面）",
        "",
        "| method | path | 声明模型 | schema |",
        "|---|---|---|---|",
    ]
    for row in sorted(rows, key=lambda r: (r["kind"] == "typed", r["path"])):
        lines.append(
            f"| {row['method']} | `{row['path']}` | "
            f"{row['response_model'] or '—'} | {row['kind']} |"
        )
    lines.append("")
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--out", default=str(ROOT / "_tmp" / "reports" / "contracts.md")
    )
    args = parser.parse_args()

    rows, stats = collect()
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(render(rows, stats), encoding="utf-8")

    total = stats["operations"]
    print(f"operations      : {total}")
    print(f"unique paths    : {stats['unique_paths']}")
    print(f"response_model  : {stats['with_model']}/{total}")
    print(f"typed schema    : {stats['typed']}/{total} ({stats['typed'] / max(1, total):.1%})")
    print(f"report          : {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())