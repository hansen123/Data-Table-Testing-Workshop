"""离线冒烟：规则库 / 任务并发 / 查数验证（临时库，不碰运行中的服务数据）。"""
import io
import os
import sys
import tempfile
import time
import types

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
TMP = tempfile.mkdtemp(prefix="dg_smoke_")

from app import config
config.settings.db_path = os.path.join(TMP, "app.db")

from fastapi.testclient import TestClient
from app.main import app

ok = fail = 0


def check(name, cond, extra=""):
    global ok, fail
    if cond:
        ok += 1
        print(f"PASS {name}")
    else:
        fail += 1
        print(f"FAIL {name} {extra}")


with TestClient(app, base_url="http://127.0.0.1") as c:
    # ---- 1. 规则库种子与 API ----
    r = c.get("/api/case-rules").json()
    check("种子 68 条（对齐汇总 67 + 补充 1）", r["total"] == 68, r["total"])
    layers = {}
    for x in r["rules"]:
        layers[x["layer"]] = layers.get(x["layer"], 0) + 1
    check("分层数量 35/10/6/8/8/1",
          layers == {"fdm": 35, "adm": 10, "idm": 6, "sil": 8, "sdm": 8, "migration": 1},
          layers)
    check("首行带测试点/规则描述/提示词",
          r["rules"][0]["checkpoint"] == "字段空值率"
          and r["rules"][0]["rule_desc"] and r["rules"][0]["prompt"])
    r2 = c.get("/api/case-rules", params={"layer": "idm"}).json()
    check("层级筛选", len(r2["rules"]) == 6)
    r3 = c.get("/api/case-rules", params={"q": "年化利率"}).json()
    check("关键词搜索", len(r3["rules"]) >= 1)

    # ---- 2. 分层匹配与槽位 ----
    from app import case_rules, slots
    from app.db import SessionLocal
    s = SessionLocal()
    fp = types.SimpleNamespace(target_table="FDM.FDM_DEMO_CARD_INSTL_INF",
                               source_tables=["SDM_X"], name="分期信息加工",
                               logic_summary="", source_quote="", dtu_type="derive")
    matched = case_rules.match_rules(s, fp)
    check("FDM 匹配 35 条", len(matched) == 35, len(matched))
    rs = case_rules.rule_slots(matched)
    keys = {x.key for x in rs}
    check("FDM 槽位组 11 个", len(rs) == 11, sorted(keys))
    full = slots.build_slots(fp, True, rule_slots=rs)
    check("derive 加 direction 两槽", len(full) == 13, len(full))
    limit_slot = next(x for x in rs if x.key == "rule.limit")
    check("limit 槽含全部 17 字段", limit_slot.hint.count(">=0") == 17,
          limit_slot.hint.count(">=0"))
    fp_adm = types.SimpleNamespace(target_table="ADM_DEMO_TXN_DETL",
                                   source_tables=["FDM.FDM_DEMO_TXN_DETL"],
                                   name="资产计划交易明细", logic_summary="",
                                   source_quote="", dtu_type="join")
    m_adm = case_rules.match_rules(s, fp_adm)
    check("ADM 目标优先匹配集市层 10 条", len(m_adm) == 10, len(m_adm))
    fp_idm = types.SimpleNamespace(target_table="IDM_DEMO_MER_RES",
                                   source_tables=[], name="商户指标",
                                   logic_summary="", source_quote="", dtu_type="aggregate")
    m_idm = case_rules.match_rules(s, fp_idm)
    check("IDM 匹配 6 条", len(m_idm) == 6)
    check("IDM 自动槽 3 个（业务口径/指标名称为指导项）",
          len(case_rules.rule_slots(m_idm)) == 3)
    fp_sil = types.SimpleNamespace(target_table="SIL_ORD_INFO", source_tables=[],
                                   name="订单接口", logic_summary="",
                                   source_quote="", dtu_type="derive")
    m_sil = case_rules.match_rules(s, fp_sil)
    check("SIL 匹配 8 条 / 8 槽", len(m_sil) == 8
          and len(case_rules.rule_slots(m_sil)) == 8)
    fp_sdm = types.SimpleNamespace(target_table="SDM_CUST_BASE", source_tables=[],
                                   name="客户标准层", logic_summary="",
                                   source_quote="", dtu_type="clean")
    m_sdm = case_rules.match_rules(s, fp_sdm)
    sdm_slots = case_rules.rule_slots(m_sdm)
    check("SDM 匹配 8 条 / 6 槽（阈值类为指导项）", len(m_sdm) == 8
          and len(sdm_slots) == 6, (len(m_sdm), len(sdm_slots)))
    sdm_map = {x.key: x for x in sdm_slots}
    check("SDM 新槽位：时间赋值/截断/数据量（abs 1 容差）",
          [x.key for x in sdm_slots][-3:] == ["rule.date_default",
                                              "rule.truncation", "rule.row_count"]
          and sdm_map["rule.date_default"].dimension == "timeliness"
          and (sdm_map["rule.row_count"].tol_type,
               sdm_map["rule.row_count"].tol_value) == ("abs", 1.0),
          [x.key for x in sdm_slots])
    fp_mig = types.SimpleNamespace(target_table="T_NEW", source_tables=["T_OLD"],
                                   name="信创迁移新老比对", logic_summary="",
                                   source_quote="", dtu_type="load")
    m_mig = case_rules.match_rules(s, fp_mig)
    check("迁移文本匹配 migration 规则", len(m_mig) == 1)
    fp_plain = types.SimpleNamespace(target_table="DWD_X", source_tables=["ODS_Y"],
                                     name="普通加工", logic_summary="",
                                     source_quote="", dtu_type="clean")
    check("无层级前缀不匹配", case_rules.match_rules(s, fp_plain) == [])
    ref = case_rules.sql_reference(m_adm, "rule.null_rate",
                                   case_rules.fdm_fallback_rules(s))
    check("同模型层回退取 FDM 模板", "CRTCARD_ACCT_NO" in ref, ref[:80])
    ref2 = case_rules.sql_reference(matched, "rule.limit")
    check("limit 模板参考非空", "ANNL_INT_RATE" in ref2)
    s.close()

    # ---- 3. 规则编辑 / 启停 / 导入 ----
    rid = r["rules"][0]["id"]
    body = {k: r["rules"][0][k] for k in
            ("layer", "name", "field_cn", "field_en", "intent", "description",
             "expected", "sql_template")}
    body["enabled"] = False
    ru = c.put(f"/api/case-rules/{rid}", json=body).json()
    check("停用规则且不丢新字段", ru["enabled"] is False
          and ru["checkpoint"] == "字段空值率" and ru["rule_desc"])
    body["enabled"] = True
    c.put(f"/api/case-rules/{rid}", json=body)
    import openpyxl
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "模型层测试点"
    ws.append(["模型名称", "测试字段中文名", "测试字段英文名", "测试意图", "测试描述", "预期结果", "测试sql"])
    ws.append(["FDM_NEW_TAB", "金额", "AMT", "表内关系检查", "极限数据", "金额>=0", "select 1"])
    ws.append(["FDM_NEW_TAB", "金额", "AMT", "表内关系检查", "极限数据", "金额>=0", "select 1"])
    buf = io.BytesIO()
    wb.save(buf)
    ri = c.post("/api/case-rules/import",
                files={"file": ("案例.xlsx", buf.getvalue(),
                                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")}).json()
    check("导入去重 1 增 1 跳", ri["added"] == 1 and ri["skipped"] == 1, ri)

    # ---- 4. 异步生成 + 全局任务列表 ----
    demo = c.get("/api/demo").json()
    p = c.post("/api/projects", json={
        "name": "冒烟项目", "req_text": demo["requirement"],
        "ddl_text": demo["ddl"], "llm_mode": "mock"}).json()
    pid = p["id"]
    ra = c.post(f"/api/projects/{pid}/generate/async", params={"stage": "all"})
    check("异步生成 202", ra.status_code == 202, ra.status_code)
    tid = ra.json()["task_id"]
    status = ""
    for _ in range(60):
        t = c.get(f"/api/tasks/{tid}").json()
        status = t["status"]
        if status in ("done", "failed", "cancelled"):
            break
        time.sleep(0.3)
    check("异步任务完成", status == "done", t)
    tl = c.get("/api/tasks").json()
    check("全局任务列表带项目名", any(x["id"] == tid and x["project_name"] == "冒烟项目" for x in tl))
    detail = c.get(f"/api/projects/{pid}").json()
    check("mock 生成不受规则影响（无 rule 槽位）",
          all(not (cc.get("slot") or "").startswith("rule.")
              for pt in detail["points"] for cc in pt["cases"]))

    # ---- 5. 全局平台连接 / 查数 / 查数验证 ----
    check("未配平台连接时拒绝", c.post(f"/api/projects/{pid}/query",
                                       json={"sql": "select 1"}).status_code == 400)
    # SQLite 查数只放行内置演示库（sqlguard 的硬约束），冒烟也遵守
    from app.config import DATA_DIR
    qdb = str(DATA_DIR / "demo.db")
    rq = c.put("/api/platform/conn",
               json={"type": "sqlite", "host": qdb, "dbname": "", "user": ""})
    check("保存全局平台连接", rq.json()["ok"] is True, rq.json())
    rt = c.post("/api/platform/conn/test",
                json={"type": "sqlite", "host": qdb})
    check("平台试连", rt.json()["ok"] is True, rt.json())
    check("查数连接不改方言", c.get(f"/api/projects/{pid}").json()["dialect"] == p.get("dialect", "oracle"))
    three = "select 1 as id union all select 2 union all select 3"
    rqq = c.post(f"/api/projects/{pid}/query", json={"sql": three}).json()
    check("查数返回 3 行", rqq.get("row_count") == 3, rqq)
    check("查数限行", c.post(f"/api/projects/{pid}/query",
                             json={"sql": three, "limit": 2}).json().get("truncated") is True)
    check("拒绝写语句", c.post(f"/api/projects/{pid}/query",
                               json={"sql": "delete from ODS_CUST"}).status_code == 400)
    check("拒绝多语句", c.post(f"/api/projects/{pid}/query",
                               json={"sql": "select 1; select 2"}).status_code == 400)
    rv = c.post(f"/api/projects/{pid}/query-verify", json={})
    check("查数验证 202", rv.status_code == 202, rv.status_code)
    vtid = rv.json()["task_id"]
    vstat = ""
    for _ in range(60):
        vt = c.get(f"/api/tasks/{vtid}").json()
        vstat = vt["status"]
        if vstat in ("done", "failed", "cancelled"):
            break
        time.sleep(0.3)
    check("查数验证任务结束", vstat in ("done", "failed"), vt)
    runs = c.get(f"/api/projects/{pid}/runs").json()
    check("Run trigger=query", any(x["trigger"] == "query" for x in runs),
          [x["trigger"] for x in runs])

print(f"\n{ok} passed, {fail} failed; tmp={TMP}")
sys.exit(1 if fail else 0)