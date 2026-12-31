"""内网部署预检：解释器/依赖/加密/只读默认值/端口。只读检查，不写库不连真库。"""
from __future__ import annotations

import importlib
import socket
import sys
from pathlib import Path

# 包内 preflight 在包根、仓库内在 deploy/；两级目录都加入 path 才能 import app
_here = Path(__file__).resolve().parent
for _cand in (_here, _here.parent):
    sys.path.insert(0, str(_cand))

MIN = (3, 8)
CORE = ["fastapi", "uvicorn", "sqlalchemy", "httpx", "pydantic",
        "multipart", "openpyxl", "cryptography", "docx", "pdfplumber"]
DB_DRV = ["oracledb", "pymysql", "psycopg2"]


def main() -> int:
    ok = True
    print(f"Python {sys.version.split()[0]}  ({sys.platform})")
    if sys.version_info < MIN:
        print(f"[FAIL] 需要 >= {'.'.join(map(str, MIN))}")
        ok = False
    for name in CORE:
        try:
            m = importlib.import_module(name)
            print(f"[ok]   {name} {getattr(m, '__version__', '')}")
        except Exception as e:
            print(f"[FAIL] {name}: {type(e).__name__}")
            ok = False
    try:
        from cryptography.fernet import Fernet  # noqa: F401
        print("[ok]   cryptography.fernet 可用（密钥可加密落库）")
    except Exception:
        print("[WARN] cryptography 不可用：将拒绝保存密钥/密码（不明文落库）")
    for name in DB_DRV:
        try:
            importlib.import_module(name)
            print(f"[ok]   真库驱动 {name}")
        except Exception:
            print(f"[--]   真库驱动 {name} 未装（连该类型真库前 WITH_DB=1 重装）")
    from app.config import settings
    print(f"[info] force_rollback={settings.force_rollback} "
          f"allow_ddl={settings.allow_ddl} allow_drop_table={settings.allow_drop_table}")
    print(f"[info] allowed_hosts={settings.allowed_hosts}")
    # 启动 import 自检：SQLAlchemy/pydantic/FastAPI 会在 import 时 eval 注解，
    # py3.8 上任何残留 PEP585/604 都会在这里暴露，而不是等到 start.sh 才炸
    try:
        import app.main  # noqa: F401
        print("[ok]   app.main 导入成功（启动链路注解兼容本机 Python）")
    except Exception as e:
        print(f"[FAIL] app.main 导入失败：{type(e).__name__}: {e}")
        ok = False
    if not settings.force_rollback:
        print("[WARN] force_rollback=false：真库执行将落库，只读核验请置 true")
    s = socket.socket()
    try:
        s.bind(("127.0.0.1", 8010))
        print("[ok]   端口 8010 空闲")
    except OSError:
        print("[WARN] 端口 8010 被占用，启动时改 PORT")
    finally:
        s.close()
    print("预检", "通过" if ok else "有 FAIL 项")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())