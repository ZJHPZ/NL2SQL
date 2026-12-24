"""pytest 配置：script-style 验收脚本不直接收集，由 tests/test_suite.py 以子进程执行。

这些脚本是"可独立运行的验收程序"（`python tests/test_xxx.py`）：
- 辅助函数带自由参数（临时目录、引擎、客户端由 main() 按顺序注入），
  直接被 pytest 收集会报 fixture 错误；
- import 期要做重活（建库、复制黄金集、起服务、读环境）；
- 它们自带的 check() 断言与退出码是验收口径，转成 pytest 用例会改变语义。

所以统一在子进程里跑：保留脚本用法，同时获得隔离、超时与统一报告。
"""

from __future__ import annotations

import glob
import os

_HERE = os.path.dirname(os.path.abspath(__file__))
_KEEP = {"test_suite.py", "test_guard_red.py"}

# 只有 pytest 原生用例（test_suite.py / test_guard_red.py）进入收集；
# 其余脚本由 test_suite.py 参数化执行。
collect_ignore = sorted(
    os.path.basename(p)
    for p in glob.glob(os.path.join(_HERE, "test_*.py"))
    if os.path.basename(p) not in _KEEP
)