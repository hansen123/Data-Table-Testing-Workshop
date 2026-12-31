"""一次性回填：给已有项目的 source_status 补上平台需求状态。

新增 projects.source_status 列后，存量项目该列为空。本脚本按 source_task_id
到「当前配置的任务来源库（连接1）」的 DG_TASK 里查 STATUS 回填：
- 只更新 source_status 仍为空串的行，不覆盖任何已有值；
- 来源库连不上 / 任务不存在 → 保持空串（界面归入「未记录」），不报错退出；
- 不碰归档项目以外的任何数据，不删不改其他字段。

用法：.venv/bin/python scripts/backfill_source_status.py
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import select, text

from app.db import SessionLocal, init_db
from app.models import Project


def main() -> None:
    init_db()
    db = SessionLocal()
    try:
        targets = db.scalars(
            select(Project).where(Project.source_task_id != "",
                                  Project.source_status == "")).all()
        if not targets:
            print("没有需要回填的项目")
            return
        # 延迟导入：平台连接不可用时也不影响脚本给出明确结论
        from app.routers.task_source import platform_dsn
        from app.executor import _engine_for
        try:
            dsn, dialect_code = platform_dsn(db)
            eng = _engine_for(dsn, dialect_code)
            try:
                with eng.connect() as c:
                    rows = c.execute(text(
                        "SELECT TASK_ID, STATUS FROM DG_TASK")).fetchall()
            finally:
                eng.dispose()
            status_by_tid = {r[0]: (r[1] or "") for r in rows}
        except Exception as e:
            print(f"来源库不可用，跳过回填（{type(e).__name__}: {e}）；"
                  f"{len(targets)} 个项目保持「未记录」")
            return
        filled = 0
        for p in targets:
            st = (status_by_tid.get(p.source_task_id) or "")[:32]
            if st:
                p.source_status = st
                filled += 1
        db.commit()
        print(f"回填完成：{filled}/{len(targets)} 个项目补上状态；"
              f"其余 {len(targets) - filled} 个在来源库无对应任务，保持「未记录」")
    finally:
        db.close()


if __name__ == "__main__":
    main()