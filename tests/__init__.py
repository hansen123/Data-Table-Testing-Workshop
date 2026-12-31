"""回归测试基线（标准库 unittest，无第三方依赖）。

运行：
    .venv/bin/python -m unittest discover -s tests -v
或：
    ./run_tests.sh
"""


# 新克隆首次跑测试时 data/app.db 还不存在：先建好应用库表，
# 否则依赖全局 SessionLocal 的用例（拉取互斥锁）会因缺表失败。
from app.db import init_db as _init_db  # noqa: E402

_init_db()
