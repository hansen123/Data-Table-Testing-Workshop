"""内置规则库种子（对齐汇总表 67 行）：入库、旧种子升级、分层匹配、分类。"""
from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest import mock

from fastapi import HTTPException
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import case_rules
from app import db as appdb
from app.models import Base, CaseRule
from app.routers import case_rules as rules_router


def _mem_engine():
    eng = create_engine("sqlite://", connect_args={"check_same_thread": False},
                        poolclass=StaticPool, future=True)
    Base.metadata.create_all(eng)
    return eng


def _mem_session():
    eng = _mem_engine()
    return sessionmaker(bind=eng, autoflush=False,
                        expire_on_commit=False, future=True)()


def _fp(target="", sources=None, name="", summary=""):
    return SimpleNamespace(target_table=target, source_tables=sources or [],
                           name=name, logic_summary=summary, source_quote="",
                           dtu_type="derive")


class SeedRowsTest(unittest.TestCase):
    def test_counts_match_alignment_sheet(self):
        rows = case_rules._seed_rows()
        self.assertEqual(len(rows), 67)
        layers: dict[str, int] = {}
        for r in rows:
            layers[r["layer"]] = layers.get(r["layer"], 0) + 1
        self.assertEqual(layers, {"fdm": 35, "adm": 10, "idm": 6,
                                  "sil": 8, "sdm": 7, "migration": 1})
        self.assertTrue(all(r["intent"] for r in rows))

    def test_supplement_rule_added(self):
        extra = case_rules._extra_rows()
        self.assertEqual(len(extra), 1)
        row = extra[0]
        self.assertEqual((row["layer"], row["intent"]), ("sdm", "字段截断检查"))
        self.assertTrue(row["rule_desc"])
        self.assertEqual(row["source"], case_rules.SUPPLEMENT_SOURCE)
        self.assertNotIn("对齐汇总", row["source"])   # 不冒充对齐汇总表原文

    def test_verbatim_quirks_preserved(self):
        rows = case_rules._seed_rows()
        # 对齐汇总表口径说明里列出的原文瑕疵都照录，不做"顺手修正"
        self.assertTrue(any(r["checkpoint"] == "指标值检查检查" for r in rows))
        self.assertTrue(any("小于大于10%" in r["rule_desc"] for r in rows))
        sdm = [r for r in rows if r["layer"] == "sdm"]
        self.assertTrue(all(r["prompt"] == "" for r in sdm))   # 标准层提示词为空
        tcheck = next(r for r in sdm if r["checkpoint"] == "时间赋值检查点")
        self.assertIn("\n", tcheck["rule_desc"])              # 描述里的硬换行照录
        trunc = next(r for r in rows if r["intent"] == "字段截取检查")
        self.assertEqual(len(trunc["sql_template"]), 10804)    # 集市层长 SQL 完整入库
        # 仅规则无案例：无案例字段，intent 用测试点顶替，规则描述/提示词齐备
        code = next(r for r in rows if r["layer"] == "fdm" and r["checkpoint"] == "码值检查")
        self.assertEqual(code["intent"], "码值检查")
        self.assertEqual(code["description"], "")
        self.assertTrue(code["rule_desc"].startswith("若存在码值字段"))
        self.assertIn("数据质量校验助手", code["prompt"])
        # 仅案例无规则：测试点为空，带原测试意图
        only = next(r for r in rows if r["intent"] == "数据抽样测试")
        self.assertEqual(only["checkpoint"], "")
        self.assertEqual(only["rule_desc"], "")


class EnsureSeedTest(unittest.TestCase):
    def setUp(self):
        self.db = _mem_session()

    def tearDown(self):
        self.db.close()

    def test_empty_db_gets_68_builtin(self):
        n = case_rules.ensure_seed(self.db)
        self.assertEqual(n, 68)
        rows = self.db.scalars(select(CaseRule)).all()
        self.assertEqual(len(rows), 68)
        self.assertTrue(all(r.builtin for r in rows))
        self.assertEqual({r.source for r in rows},
                         {case_rules.SEED_SOURCE, case_rules.SUPPLEMENT_SOURCE})
        sup = [r for r in rows if r.source == case_rules.SUPPLEMENT_SOURCE]
        self.assertEqual(len(sup), 1)
        self.assertEqual(sup[0].group_key, "rule.truncation")
        self.assertEqual(case_rules.ensure_seed(self.db), 0)
        self.assertEqual(len(self.db.scalars(select(CaseRule)).all()), 68)

    def test_legacy_builtin_replaced_manual_kept(self):
        self.db.add(CaseRule(layer="fdm", name="FDM_X", intent="主键唯一", builtin=True,
                             source="内置种子：副本测试案例.xlsx（测试团队分层测试案例，2026-11）"))
        self.db.add(CaseRule(layer="fdm", name="FDM_Y", intent="手工规则",
                             builtin=False, source="手工新增"))
        self.db.commit()
        self.assertEqual(case_rules.ensure_seed(self.db), 68)
        rows = self.db.scalars(select(CaseRule)).all()
        self.assertEqual(len(rows), 69)
        self.assertEqual([r.intent for r in rows if not r.builtin], ["手工规则"])
        self.assertFalse(any(r.source.startswith("内置种子：副本测试案例") for r in rows))
        # 升级后再启动不重复灌、也不动用户删改
        self.assertEqual(case_rules.ensure_seed(self.db), 0)
        self.assertEqual(len(self.db.scalars(select(CaseRule)).all()), 69)

    def test_manual_only_db_untouched(self):
        self.db.add(CaseRule(layer="fdm", name="FDM_Y", intent="手工规则", source="手工新增"))
        self.db.commit()
        self.assertEqual(case_rules.ensure_seed(self.db), 0)
        self.assertEqual(len(self.db.scalars(select(CaseRule)).all()), 1)


class LayerMatchTest(unittest.TestCase):
    def setUp(self):
        self.db = _mem_session()
        case_rules.ensure_seed(self.db)
        self.db.commit()

    def tearDown(self):
        self.db.close()

    def test_layer_counts_and_slots(self):
        for table, n_rules, n_slots in [
                ("FDM.FDM_DEMO_CARD_INSTL_INF", 35, 11),
                ("ADM_DEMO_TXN_DETL", 10, 9),
                ("IDM_DEMO_MER_RES", 6, 3),
                ("SIL_ORD_INFO", 8, 8),
                ("SDM.SDM_CUST_BASE", 8, 6)]:
            matched = case_rules.match_rules(self.db, _fp(target=table))
            self.assertEqual(len(matched), n_rules, table)
            self.assertEqual(len(case_rules.rule_slots(matched)), n_slots, table)

    def test_sdm_new_slots_hints_and_tolerance(self):
        matched = case_rules.match_rules(
            self.db, _fp(target="SDM.SDM_DEMO_APPLY"))
        slots = {s.key: s for s in case_rules.rule_slots(matched)}
        self.assertEqual(list(slots), ["rule.pk_unique", "rule.null_rate",
                                       "rule.code_valid", "rule.date_default",
                                       "rule.truncation", "rule.row_count"])
        dd = slots["rule.date_default"]
        self.assertEqual((dd.dimension, dd.assertion_kind, dd.priority),
                         ("timeliness", "timeliness", "P1"))
        self.assertIn("9999-12-31", dd.hint)
        self.assertIn("1900-01-02", dd.hint)
        self.assertNotIn("\n", dd.hint)
        self.assertIn("合法落位", dd.expected_desc)
        self.assertIn("9999-12-31", dd.expected_desc)
        tr = slots["rule.truncation"]
        self.assertEqual((tr.dimension, tr.assertion_kind), ("reconcile", "compare"))
        self.assertIn("截断", tr.hint)
        self.assertIn("非转码", tr.expected_desc)
        self.assertIn("STD_CODEVL", slots["rule.code_valid"].expected_desc)
        rc = slots["rule.row_count"]
        self.assertEqual((rc.dimension, rc.assertion_kind, rc.priority),
                         ("reconcile", "reconcile", "P0"))
        self.assertEqual((rc.tol_type, rc.tol_value), ("abs", 1.0))
        self.assertIn("≤ 1", rc.expected_desc)
        self.assertIn("差值<=1", rc.hint)
        self.assertEqual(slots["rule.pk_unique"].tol_type, "")
        # SDM 专属通过条件不扩散到其它层的同组槽位
        fdm = case_rules.match_rules(self.db, _fp(target="FDM.FDM_DEMO_CARD_INSTL_INF"))
        fdm_code = next(s for s in case_rules.rule_slots(fdm) if s.key == "rule.code_valid")
        self.assertEqual(fdm_code.expected_desc, "违规条数应为 0")

    def test_migration_and_unknown(self):
        mig = case_rules.match_rules(self.db, _fp(name="信创迁移新老比对"))
        self.assertEqual([r.layer for r in mig], ["migration"])
        self.assertEqual(case_rules.match_rules(
            self.db, _fp(target="DWD_X", sources=["ODS_Y"], name="普通加工")), [])

    def test_limit_slot_still_17_fields(self):
        matched = case_rules.match_rules(self.db, _fp(target="FDM.FDM_DEMO_CARD_INSTL_INF"))
        slot = next(s for s in case_rules.rule_slots(matched) if s.key == "rule.limit")
        self.assertEqual(slot.hint.count(">=0"), 17)

    def test_rule_only_slot_hint_falls_back_to_rule_desc(self):
        matched = case_rules.match_rules(self.db, _fp(target="SIL_ORD_INFO"))
        slot = next(s for s in case_rules.rule_slots(matched) if s.key == "rule.code_valid")
        self.assertIn("若存在码值字段", slot.hint)

    def test_rules_prompt_and_sql_fallback(self):
        matched = case_rules.match_rules(self.db, _fp(target="ADM_DEMO_TXN_DETL"))
        prompt = case_rules.rules_prompt(matched)
        self.assertIn("rule.code_valid", prompt)
        self.assertIn("数值下限与极限值", prompt)
        # 集市层只有 SQL、无描述/预期的两条规则，提示词退化用原测试意图占位
        self.assertIn("字段截取检查", prompt)
        ref = case_rules.sql_reference(matched, "rule.null_rate",
                                       case_rules.fdm_fallback_rules(self.db))
        self.assertIn("CRTCARD_ACCT_NO", ref)


class ClassifyTest(unittest.TestCase):
    def test_new_intents(self):
        c = case_rules.classify
        self.assertEqual(c("fdm", "码值检查", ""), "rule.code_valid")
        self.assertEqual(c("adm", "金额校验", ""), "rule.limit")
        self.assertEqual(c("idm", "极限值检查", ""), "rule.metric_abnormal")
        self.assertEqual(c("sil", "表间关系检查", ""), "rule.relation")
        self.assertEqual(c("sdm", "时间赋值检查点", ""), "rule.date_default")
        self.assertEqual(c("sdm", "数据量验证", ""), "rule.row_count")
        self.assertEqual(c("sdm", "字段截断检查", ""), "rule.truncation")
        self.assertEqual(c("idm", "指标名称检查", ""), "")
        self.assertEqual(c("sdm", "法人号验证", ""), "")
        self.assertEqual(c("sdm", "字符串类型数据检查", ""), "")

    def test_existing_intents_unchanged(self):
        c = case_rules.classify
        self.assertEqual(c("fdm", "表内关系检查", "年化利率>=0"), "rule.limit")
        self.assertEqual(c("fdm", "表内关系检查", "科目编号在科目信息表中"), "rule.fk_ref")
        self.assertEqual(c("fdm", "表内关系检查", "分期申请日期最高不超过当日且为日期格式"),
                         "rule.date_valid")
        self.assertEqual(c("fdm", "表内关系检查", "分期到期日期大于分期申请日期"), "rule.relation")
        self.assertEqual(c("fdm", "表外关系检查", ""), "rule.fk_external")
        self.assertEqual(c("adm", "表内字段检查", ""), "rule.limit")
        self.assertEqual(c("adm", "逻辑分析", ""), "rule.logic_count")
        self.assertEqual(c("adm", "码值分布", ""), "rule.code_dist")
        self.assertEqual(c("idm", "指标值异常值检查", ""), "rule.metric_abnormal")
        self.assertEqual(c("fdm", "数据抽样测试", ""), "rule.sampling")
        self.assertEqual(c("migration", "DS信创迁移，迁移前后表数据一致", ""), "")


class RouterFieldsTest(unittest.TestCase):
    def setUp(self):
        self.db = _mem_session()
        case_rules.ensure_seed(self.db)
        self.db.commit()

    def tearDown(self):
        self.db.close()

    def test_list_order_search_and_layers(self):
        d = rules_router.list_rules(layer="", q="", db=self.db)
        self.assertEqual(d["total"], 68)
        self.assertEqual([r["checkpoint"] for r in d["rules"][:3]],
                         ["字段空值率", "金额校验", "金额校验"])
        self.assertEqual(d["rules"][-1]["layer"], "migration")
        self.assertEqual(len(rules_router.list_rules(layer="sil", q="", db=self.db)["rules"]), 8)
        sdm = rules_router.list_rules(layer="sdm", q="", db=self.db)["rules"]
        self.assertEqual(len(sdm), 8)
        labels = {r["intent"]: r["group_label"] for r in sdm}
        self.assertEqual(labels["时间赋值检查点"], "时间赋值检查")
        self.assertEqual(labels["数据量验证"], "数据量核对")
        self.assertEqual(labels["字段截断检查"], "字段截取长度比对")
        self.assertEqual(labels["法人号验证"], "人工核查指导")
        hit = rules_router.list_rules(layer="", q="数据质量校验助手", db=self.db)["rules"]
        self.assertGreaterEqual(len(hit), 28)

    def test_update_without_new_fields_keeps_them(self):
        rule = self.db.scalars(select(CaseRule).where(
            CaseRule.layer == "sil", CaseRule.checkpoint == "码值检查")).first()
        body = rules_router.CaseRuleIn(
            layer=rule.layer, name=rule.name, field_cn=rule.field_cn,
            field_en=rule.field_en, intent=rule.intent, description=rule.description,
            expected=rule.expected, sql_template=rule.sql_template, enabled=False)
        out = rules_router.update_rule(rule.id, body, self.db)
        self.assertFalse(out["enabled"])
        self.assertEqual(out["checkpoint"], "码值检查")
        self.assertTrue(out["rule_desc"].startswith("若存在码值字段"))
        self.assertTrue(out["prompt"])

    def test_create_with_new_fields_and_bad_layer(self):
        body = rules_router.CaseRuleIn(
            layer="sil", checkpoint="字段空值率", name="SIL_X", intent="字段空值率",
            description="", expected="", rule_desc="zz定制标记", prompt="提示")
        out = rules_router.create_rule(body, self.db)
        self.assertEqual(out["layer_label"], "接口层")
        self.assertEqual(out["group_label"], "关键字段空值率")
        d = rules_router.list_rules(layer="sil", q="zz定制标记", db=self.db)
        self.assertEqual([r["id"] for r in d["rules"]], [out["id"]])
        with self.assertRaises(HTTPException):
            rules_router.create_rule(rules_router.CaseRuleIn(layer="xyz", intent="x"), self.db)


class SchemaUpgradeTest(unittest.TestCase):
    def test_old_case_rules_gets_new_columns(self):
        eng = _mem_engine()
        with eng.begin() as conn:
            for col in ("checkpoint", "rule_desc", "prompt"):
                conn.execute(text(f"ALTER TABLE case_rules DROP COLUMN {col}"))
        with mock.patch.object(appdb, "engine", eng):
            appdb.init_db()
        with eng.connect() as conn:
            have = {r[1] for r in conn.execute(text("PRAGMA table_info(case_rules)"))}
        self.assertTrue({"checkpoint", "rule_desc", "prompt"} <= have)
        eng.dispose()


if __name__ == "__main__":
    unittest.main()
