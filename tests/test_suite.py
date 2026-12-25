"""把 tests/ 下的 script-style 验收脚本逐个放进独立子进程执行。

为什么不让 pytest 直接 import 它们：
- 24 个脚本曾在 import 期替换 sys.stdout（已改为 __main__ 内 reconfigure），
  且很多脚本 import 期复制黄金集、起 uvicorn、写临时库——收集阶段就会互相污染；
- 脚本的验收口径是"进程退出码 0 + check() 无 FAIL"，不是 pytest assert 树；
- 子进程天然隔离临时目录、stdout、端口与全局状态，失败也能拿到完整日志。

用法：
    python -m pytest tests -q                  # 本地：跑全部（缺外部依赖的自动 skip）
    python -m pytest tests -q -m "not external" # CI：只跑离线核心集
    python -m pytest tests -q -k write          # 只跑文件名含 write 的脚本

每个脚本的元信息（是否需要真模型 / MySQL / JDBC / PG）在 EXTERNAL 表中声明。
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
TESTS = ROOT / "tests"

SKIP_FILES = {"test_suite.py", "test_guard_red.py", "conftest.py"}
SCRIPTS = sorted(p for p in TESTS.glob("test_*.py") if p.name not in SKIP_FILES)

# 依赖外部服务/凭据的脚本：pytest -m "not external" 可整体跳过
LLM_SCRIPTS = {"test_s4b_llm.py", "test_t7_agent_live.py", "test_t8_agent_http.py"}
MYSQL_SCRIPTS = {"test_m1_mysql.py", "test_sync_mysql.py", "test_write_mysql.py"}
JDBC_SCRIPTS = {"test_m7_jdbc.py"}
PG_SCRIPTS = {"test_pg_engine.py"}
EXTERNAL = LLM_SCRIPTS | MYSQL_SCRIPTS | JDBC_SCRIPTS | PG_SCRIPTS

DEFAULT_TIMEOUT_S = int(os.environ.get("NL2SQL_TEST_TIMEOUT", "300"))


def _skip_reason(name: str) -> str | None:
    """返回跳过原因；None 表示可运行。"""
    if name in LLM_SCRIPTS and not os.environ.get("NL2SQL_LLM_API_KEY"):
        return "未设置 NL2SQL_LLM_API_KEY（真模型验收）"
    if name in MYSQL_SCRIPTS:
        missing = [
            k for k in ("NL2SQL_MYSQL_USER", "NL2SQL_MYSQL_PASSWORD",
                        "NL2SQL_MYSQL_DATABASE")
            if not os.environ.get(k)
        ]
        if missing:
            return "缺少 MySQL 验收凭据：" + ", ".join(missing)
    if name in JDBC_SCRIPTS and not (shutil.which("java") or os.environ.get("JAVA_HOME")):
        return "未找到 java（JDBC 桥验收）"
    if name in PG_SCRIPTS:
        has_pg = bool(
            os.environ.get("NL2SQL_PG_BIN")
            or shutil.which("pg_ctl")
            or shutil.which("initdb")
        )
        if not has_pg and sys.platform == "win32":
            from pathlib import Path as _P

            has_pg = any(
                (_P(base) / "PostgreSQL").exists()
                for base in (
                    os.environ.get("ProgramFiles", ""),
                    os.environ.get("ProgramFiles(x86)", ""),
                )
                if base
            )
        if not has_pg:
            return "未找到 PostgreSQL 可执行文件（设置 NL2SQL_PG_BIN 后可跑）"
    return None


def _params() -> list:
    out = []
    for script in SCRIPTS:
        marks = [pytest.mark.external] if script.name in EXTERNAL else []
        out.append(pytest.param(script.name, id=script.name, marks=marks))
    return out


@pytest.mark.parametrize("script", _params())
def test_script(script: str, tmp_path: Path) -> None:
    """以 `python tests/<script>` 运行，要求退出码 0。"""
    reason = _skip_reason(script)
    if reason:
        pytest.skip(reason)

    env = os.environ.copy()
    # 每个脚本独立临时目录，脚本内部还会再建 run/ 子目录
    env["NL2SQL_TEST_TMP"] = str(tmp_path)
    # 验收脚本自带环境注入（很多断言「无 Key 时降级」），不读项目根 .env
    env.setdefault("NL2SQL_DOTENV", "0")
    env.setdefault("PYTHONIOENCODING", "utf-8")
    env.setdefault("PYTHONDONTWRITEBYTECODE", "1")

    timeout = DEFAULT_TIMEOUT_S + (240 if script in EXTERNAL else 0)
    proc = subprocess.run(
        [sys.executable, str(TESTS / script)],
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )
    if proc.returncode != 0:
        tail = "\n".join((proc.stdout + "\n" + proc.stderr).splitlines()[-60:])
        pytest.fail(
            f"{script} 退出码 {proc.returncode}\n"
            f"---- 末尾 60 行 ----\n{tail}",
            pytrace=False,
        )