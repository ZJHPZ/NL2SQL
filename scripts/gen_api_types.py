"""从后端 OpenAPI 生成前端 TypeScript 类型（阶段 1 T1-4）。

链路：`apps.web.backend.main:app` → `openapi.json` → `openapi-typescript` →
`apps/web/frontend/src/api-types.ts`。

为什么值得有这一步：接口契约如果只活在 Pydantic 里、前端手写类型，
两边必然漂移（阶段 0 盘点发现 66 个 operation 里只有 10 个能生成类型）。
生成物入库，CI 用 `--check` 验证"改了后端没重新生成"会失败。

用法：
    python scripts/gen_api_types.py            # 生成（写 openapi.json 与 api-types.ts）
    python scripts/gen_api_types.py --check    # 只校验生成物是否最新（CI 用）
"""
from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

FRONTEND = ROOT / "apps" / "web" / "frontend"
SPEC_PATH = FRONTEND / "openapi.json"
TYPES_PATH = FRONTEND / "src" / "api-types.ts"
CLI = FRONTEND / "node_modules" / "openapi-typescript" / "bin" / "cli.js"


def build_spec() -> str:
    from apps.web.backend.main import app

    spec = app.openapi()
    return json.dumps(spec, ensure_ascii=False, indent=2, sort_keys=True) + "\n"


def find_node() -> str:
    node = shutil.which("node")
    if not node:
        raise SystemExit("找不到 node：生成 TypeScript 类型需要 Node.js（前端构建本来就依赖它）")
    return node


def generate(spec_text: str, out_types: Path) -> None:
    """写 spec 并调用 openapi-typescript 生成类型。"""
    if not CLI.exists():
        raise SystemExit(
            f"缺少 openapi-typescript：{CLI}\n"
            "请先在 apps/web/frontend 下执行 npm install"
        )
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        spec_file = Path(tmp) / "openapi.json"
        spec_file.write_text(spec_text, encoding="utf-8")
        result = subprocess.run(
            [find_node(), str(CLI), str(spec_file), "-o", str(out_types)],
            capture_output=True, text=True, encoding="utf-8", cwd=str(FRONTEND),
        )
        if result.returncode != 0:
            raise SystemExit(
                "openapi-typescript 失败：\n"
                f"{result.stdout}\n{result.stderr}"
            )
        detail = (result.stderr or result.stdout or "").strip()
        if detail:
            print(detail)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--check", action="store_true",
        help="只校验生成物是否最新：有不一致时退出码 1",
    )
    args = parser.parse_args()

    spec_text = build_spec()
    if args.check:
        stale: list[str] = []
        if not SPEC_PATH.exists() or SPEC_PATH.read_text(encoding="utf-8") != spec_text:
            stale.append(str(SPEC_PATH.relative_to(ROOT)))
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            tmp_types = Path(tmp) / "api-types.ts"
            generate(spec_text, tmp_types)
            expected = tmp_types.read_text(encoding="utf-8")
        if not TYPES_PATH.exists() or TYPES_PATH.read_text(encoding="utf-8") != expected:
            stale.append(str(TYPES_PATH.relative_to(ROOT)))
        if stale:
            print("以下生成物不是最新，请运行 python scripts/gen_api_types.py：")
            for item in stale:
                print(f"  - {item}")
            return 1
        print("接口类型生成物是最新的")
        return 0

    SPEC_PATH.write_text(spec_text, encoding="utf-8")
    TYPES_PATH.parent.mkdir(parents=True, exist_ok=True)
    generate(spec_text, TYPES_PATH)
    print(f"spec  : {SPEC_PATH.relative_to(ROOT)}")
    print(f"types : {TYPES_PATH.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())