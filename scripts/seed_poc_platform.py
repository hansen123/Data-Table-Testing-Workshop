"""POC 模拟平台任务种子（零 MySQL 闭环用）。

在内置演示库 demo.db 里建 DG_TASK 表并放入一条模拟平台任务：
- DDL_DOC 直接复用 app.demo.DEMO_DDL —— 与演示库三张目标表列名天然对齐；
- REQ_DOC / CALIBER_DOC 与演示库种子数据语义对齐（孤儿账户不入汇总、
  勾稽口径排除孤儿），保证只读核查以通过为主；
- TARGET_DIALECT=sqlite：生成 SQLite 方言 SQL，在演示库上直接执行。

幂等：重复运行只覆盖本脚本自己的那条任务（T20261202001），不碰其他表/行。
演示库「重置演示表」只重建内置三表，DG_TASK 不受影响。

用法：.venv/bin/python scripts/seed_poc_platform.py
"""
from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import demo

TASK_ID = "T20261202001"

REQ_DOC = """对公存款客户级余额汇总加工需求（POC 模拟任务）

1. 从 ODS_ACCT 账户表中剔除已销户账户（STAT_CD='0'）和余额为空的记录，仅保留正常（1）与冻结（2）状态的有效账户。
2. 对 ODS_ACCT 按 CUST_NO 客户号汇总，计算每个客户的余额合计 TOTAL_BAL 和名下有效账户数 ACCT_CNT。
3. 关联 ODS_CUST 客户表补全客户名称；客户号在 ODS_CUST 中不存在的孤儿账户不纳入客户级汇总。
4. 汇总结果写入 DWD_CUST_ACCT_SUM，按客户号 CUST_NO 与数据日期 DT 做幂等处理，同一天重复跑批不得产生重复记录。
5. 校验汇总后的客户级余额合计与 ODS_ACCT 有效账户明细余额之和一致，差额应为 0。
6. 清洗 ODS_CUST 客户名称字段，去除首尾空格。
"""

CALIBER_DOC = """口径说明：
1. 有效账户 = STAT_CD IN ('1','2') 且 BAL_AMT 非空；销户（'0'）剔除。
2. 孤儿账户 = CUST_NO 在 ODS_CUST 中不存在；孤儿账户不纳入客户级汇总。
3. 勾稽口径：DWD_CUST_ACCT_SUM.TOTAL_BAL 合计 = ODS_ACCT 中客户号存在于 ODS_CUST 的有效账户余额之和，差额应为 0。
4. 幂等键：CUST_NO + DT；当前数据日期 DT='20241121'。
5. ACCT_CNT = 该客户名下有效账户数（不含孤儿账户）。
"""

DDL_DOC = demo.DEMO_DDL


def main() -> None:
    path = demo.ensure_demo_db()
    conn = sqlite3.connect(path)
    try:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS DG_TASK (
              TASK_ID        VARCHAR(32) PRIMARY KEY,
              TASK_NAME      VARCHAR(200),
              REQ_DOC        TEXT,
              CALIBER_DOC    TEXT,
              DDL_DOC        TEXT,
              DEVELOPER      VARCHAR(64),
              DEV_TEAM       VARCHAR(64),
              TARGET_DIALECT VARCHAR(16),
              STATUS         VARCHAR(32)
            )
        """)
        conn.execute(
            "INSERT OR REPLACE INTO DG_TASK VALUES (?,?,?,?,?,?,?,?,?)",
            (TASK_ID, "对公存款客户级余额汇总加工（POC演示）",
             REQ_DOC, CALIBER_DOC, DDL_DOC,
             "张工", "数据加工组", "sqlite", "待测试"),
        )
        conn.commit()
        n = conn.execute("SELECT COUNT(*) FROM DG_TASK").fetchone()[0]
        print(f"OK: {path} DG_TASK 共 {n} 条；本任务 {TASK_ID}，方言 sqlite，DDL 与内置三表对齐")
    finally:
        conn.close()


if __name__ == "__main__":
    main()