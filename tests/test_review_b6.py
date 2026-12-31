"""B6 回归：C15 规则导入流式+行帽 / A5 版本化迁移与默认值回填。"""
from __future__ import annotations

import io
import unittest
from unittest import mock

from fastapi import HTTPException
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import db as appdb
from app.models import Base, CaseRule, Project
from app.routers import case_rules as rules_router


def _mem_engine():
    eng = create_engine("sqlite://", connect_args={"check_same_thread": False},
                        poolclass=StaticPool, future=True)
    Base.metadata.create_all(eng)
    return eng


def _xlsx(rows):
    import openpyxl
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "模型层"
    for r in rows:
        ws.append(r)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


class _FakeUpload:
    def __init__(self, raw):
        self._raw = raw
        self.filename = "rules.xlsx"

    async def read(self):
        return self._raw


class RuleImportCapTest(unittest.IsolatedAsyncioTestCase):
    """C15：导入不再整表载入；超过行帽直接 413。"""

    def setUp(self):
        self.engine = _mem_engine()
        self.Session = sessionmaker(bind=self.engine, autoflush=False,
                                    expire_on_commit=False, future=True)
        self.db = self.Session()

    def tearDown(self):
        self.db.close()
        self.engine.dispose()

    async def test_import_and_dedup(self):
        rows = [["名称", "测试字段中文名", "测试字段英文名", "测试意图",
                 "测试描述", "预期结果", "测试sql"]]
        rows += [[f"T{i}", "字段", "F", f"意图{i}", "描述", "0", "SELECT 1"]
                 for i in range(3)]
        raw = _xlsx(rows)
        r = await rules_router.import_rules(_FakeUpload(raw), self.db)
        self.assertEqual(r["added"], 3)
        r2 = await rules_router.import_rules(_FakeUpload(raw), self.db)
        self.assertEqual(r2["added"], 0)
        self.assertEqual(r2["skipped"], 3)

    async def test_row_cap_rejects(self):
        rows = [[f"T{i}", "字段", "F", f"意图{i}", "描述", "0", "SELECT 1"]
                for i in range(10)]
        with mock.patch.object(rules_router, "_MAX_IMPORT_ROWS", 5):
            with self.assertRaises(HTTPException) as ctx:
                await rules_router.import_rules(_FakeUpload(_xlsx(rows)), self.db)
        self.assertEqual(ctx.exception.status_code, 413)
        self.db.rollback()
        self.assertEqual(self.db.scalars(select(CaseRule)).all(), [])


class VersionedMigrationTest(unittest.TestCase):
    """A5：补列带默认值回填、user_version 打标、重复启动幂等。"""

    def setUp(self):
        self.engine = _mem_engine()
        self.Session = sessionmaker(bind=self.engine, autoflush=False,
                                    expire_on_commit=False, future=True)

    def tearDown(self):
        self.engine.dispose()

    def test_backfills_default_for_existing_rows(self):
        with self.Session() as s:
            s.add(Project(name="老项目"))
            s.commit()
        # 模拟旧库：删掉一个带标量默认值的列，留下存量行
        with self.engine.begin() as conn:
            conn.execute(text("ALTER TABLE projects DROP COLUMN llm_model"))
        with mock.patch.object(appdb, "engine", self.engine):
            appdb.init_db()
        with self.Session() as s:
            self.assertEqual(s.scalar(select(Project.llm_model)), "")

    def test_stamps_schema_version(self):
        with mock.patch.object(appdb, "engine", self.engine):
            appdb.init_db()
        with self.engine.connect() as conn:
            self.assertEqual(
                conn.execute(text("PRAGMA user_version")).scalar(),
                appdb.SCHEMA_VERSION)

    def test_idempotent_double_start(self):
        with mock.patch.object(appdb, "engine", self.engine):
            appdb.init_db()
            appdb.init_db()   # 第二次不得撞 duplicate column

    def test_default_literal_rendering(self):
        from app.models import ModelProfile
        cols = {c.name: c for c in ModelProfile.__table__.columns}
        self.assertEqual(appdb._column_default_sql(cols["base_url"]), "''")
        self.assertEqual(appdb._column_default_sql(cols["is_default"]), "0")
        self.assertEqual(appdb._column_default_sql(cols["mode"]), "'openai_compat'")
        self.assertIsNone(appdb._column_default_sql(cols["created_at"]))


if __name__ == "__main__":
    unittest.main()