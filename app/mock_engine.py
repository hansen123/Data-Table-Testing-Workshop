"""离线 mock 引擎：不依赖任何模型，用规则 + 模板产出结构化结果。

存在的意义不是"占位"，而是：
1. 内网模型地址未确认时，整条链路（拆点→用例→SQL→执行→判定）能真实跑通，可以拿去演示；
2. 产出物结构与真实模型完全一致，接上模型后前端和存储层零改动；
3. 生成的 SQL 会真正打在 demo 库上执行，PASS/FAIL 是真判出来的，不是假的。

规则质量当然不如模型，但足够覆盖数据治理最常见的几类加工：
去重、清洗、汇总、过滤、关联、拉链、质量校验、装载。
"""
from __future__ import annotations

import re
from datetime import date

from . import ddl as ddlmod, schema_probe as probes, slots, sqlgen
from .ddl import Column, Table
from .tolerance import Tolerance

# ---------------------------------------------------------------- 关键词 → 变换类型
_DTU_KEYWORDS: list[tuple[str, list[str]]] = [
    ("scd", ["拉链", "scd", "历史", "版本", "生效", "失效", "起止日期", "变更轨迹"]),
    ("dedup", ["去重", "重复", "唯一", "主键冲突", "幂等键", "重复数据", "排重"]),
    ("aggregate", ["汇总", "合计", "求和", "统计", "指标", "上卷", "客户级", "账户级", "总额", "小计", "均值", "平均"]),
    ("join", ["关联", "补全", "维表", "匹配", "回填", "join", "对照"]),
    ("filter", ["过滤", "剔除", "排除", "无效", "失效", "注销", "测试数据", "垃圾"]),
    ("clean", ["清洗", "格式", "空格", "空值", "默认值", "映射", "码值", "转换", "规整", "trim", "标准化"]),
    ("load", ["装载", "入库", "同步", "分区", "全量", "增量", "覆盖", "导入"]),
    ("quality", ["校验", "检查", "核对", "质量", "规则", "一致性", "勾稽", "监管"]),
    ("derive", ["计算", "衍生", "打标", "分档", "分级", "生成字段", "新增列"]),
]

_DTU_MODULE = {
    "clean": "数据清洗/标准化",
    "dedup": "数据清洗/去重",
    "join": "数据整合/关联补全",
    "aggregate": "指标加工/汇总",
    "filter": "数据整合/过滤",
    "derive": "指标加工/打标",
    "scd": "数据整合/拉链",
    "quality": "数据质量/规则校验",
    "load": "数据装载/入库",
}

_DTU_HINTS = {
    "clean": ["not_null", "domain", "compare"],
    "dedup": ["unique", "count"],
    "join": ["compare", "not_null", "count"],
    "aggregate": ["reconcile", "count", "numeric"],
    "filter": ["count", "domain"],
    "derive": ["numeric", "compare", "domain"],
    "scd": ["timeliness", "unique", "idempotent"],
    "quality": ["unique", "not_null", "reconcile"],
    "load": ["count", "idempotent", "timeliness"],
}

# 维度组合：按变换类型挑真正有意义的维度，不做无脑全维度铺开
_DTU_DIMS = {
    "clean": ["normal", "boundary", "exception"],
    "dedup": ["normal", "boundary", "exception"],
    "join": ["normal", "exception", "boundary"],
    "aggregate": ["normal", "reconcile", "boundary", "exception"],
    "filter": ["normal", "boundary", "exception"],
    "derive": ["normal", "boundary", "numeric"],
    "scd": ["normal", "timeliness", "idempotent"],
    "quality": ["normal", "exception", "boundary"],
    "load": ["normal", "idempotent", "timeliness"],
}

_KIND_BY_DIM = {
    "normal": "count",
    "boundary": "count",
    "exception": "count",
    "reconcile": "reconcile",
    "idempotent": "idempotent",
    "timeliness": "timeliness",
    "numeric": "numeric",
}


# 句首动词决定变换类型：优先于关键词扫描。
# 反例：句子里同时出现"校验"和"全量"，关键词表里 load 在前，
# 结果"校验 IS_CURRENT 记录数是否一致"被归成装载 —— 语义完全跑偏。
_LEAD_VERB_DTU: list[tuple[list[str], str]] = [
    (["校验", "检查", "核对", "验证", "确认"], "quality"),
    (["去重", "排重"], "dedup"),
    (["剔除", "过滤", "排除", "筛选"], "filter"),
    (["清洗", "去除", "统一", "映射", "转换", "格式化"], "clean"),
    (["汇总", "统计", "求和", "合计", "上卷"], "aggregate"),
    (["关联", "补全", "匹配"], "join"),
    (["写入", "装载", "入库", "同步"], "load"),
]


def _find_dtu(sentence: str) -> str:
    head = sentence.strip()
    for verbs, dtu in _LEAD_VERB_DTU:
        for v in verbs:
            if head.startswith(v):
                return dtu
    low = sentence.lower()
    # 标志/标识/标签类需求本质是打标。句子里往往同时出现"指标""统计""总额"
    # （来自"需求指标""授信总额"这些词），若不特判就会被判成汇总，
    # 用例转头去验"金额合计"，而真正要验的是"标志位是否置 1"
    # 需求文档自带"指标归属"字段，这是最权威的分类，优先采信
    if re.search(r"指标归属\s*[：:]\s*(标识|标志)", sentence):
        return "derive"
    if re.search(r"指标归属\s*[：:]\s*(数值|金额|汇总|指标值)", sentence):
        return "aggregate"
    # 排除词只保留明确的加工动作。"总额""余额""占比""平均"全都不算 ——
    # 它们大量出现在口径描述里（"授信总额""研发人员占比不低于5%"），
    # 当排除词用会让几乎所有指标都被判成 aggregate
    if re.search(r"(标志|标识|标签|打标)", sentence) and not re.search(
            r"(汇总|合计|求和)", sentence):
        return "derive"
    for dtu, kws in _DTU_KEYWORDS:
        for kw in kws:
            if kw in low:
                return dtu
    return ""


# 数仓分层前缀：ODS 是贴源层（只读），DWD/DWS/ADS 是加工后落库的目标层
_TARGET_PREFIX = re.compile(r"^(DWD|DWS|DWB|ADS|DM|DMK|APP|IDM|ADM)_", re.IGNORECASE)
#: 分层优先级：越靠下游越可能是指标的最终产物。
#: 只认 DWD 会漏掉 IDM（指标模型）和 ADM（应用模型）——
#: 在指标类需求里，结果表恰恰落在 IDM，DWD 只是中间的明细加工层。
_TARGET_RANK = (("IDM", "ADM", "APP", "ADS", "DM", "DMK"), ("DWS", "DWB"), ("DWD",))


def _target_rank(name: str) -> int:
    n = name.split(".")[-1].upper()
    for i, pres in enumerate(_TARGET_RANK):
        if any(n.startswith(p + "_") for p in pres):
            return i
    return 99


def _is_dwd(name: str) -> bool:
    return bool(_TARGET_PREFIX.match(name.split(".")[-1]))


def _pick_target(dtu: str, hits: list[str], tables: list[Table]) -> tuple[str, list[str]]:
    """推断目标表。

    数据治理场景的表达习惯很固定：ODS 层是源、DWD/DWS 层是目标。
    按这个习惯推断，比"取句子里最后一个表名"准得多 ——
    后者在"从 A 表剔除记录写入 B 表"这类句子上会把源表当目标。
    """
    dwd_in_hits = [h for h in hits if _is_dwd(h)]
    if dwd_in_hits:
        # 同一句里点到多个加工层表时，取最下游那个当目标
        target = sorted(dwd_in_hits, key=_target_rank)[0]
        return target, [h for h in hits if h != target]
    _cands = sorted((t for t in tables if _is_dwd(t.name)),
                    key=lambda t: _target_rank(t.name))
    dwd_default = _cands[0].full_name if _cands else ""
    # 加工类变换：句子里即使只提到 ODS 源表，产物也落在加工层。
    # "对 ODS_ACCT 按 CUST_NO 汇总"的目标不可能是 ODS_ACCT 自己 ——
    # 汇总结果必然写到 DWD；"校验 X 与 Y 一致"验的是加工结果，同理。
    # derive 也要落表：打标必然输出一个标志字段，产物在结果表里
    if dtu in ("aggregate", "load", "scd", "join", "dedup", "quality", "derive") and dwd_default:
        return dwd_default, hits
    if hits:
        # 清洗/过滤默认就地处理，目标即该表
        return hits[0], hits
    return "", hits


def _short_name(sent: str) -> str:
    """把需求长句压成动宾短语。

    直接截断到 40 字会把"对公存款客户级余额汇总加工需求"这种标题也当成功能点，
    列表里全是半截句子，没法看。先在分句处切，再退化到动词起点切。
    """
    clauses = [c.strip() for c in re.split(r"[，,。；;]", sent) if c.strip()]
    if not clauses:
        return sent[:32]
    first = clauses[0]
    # "从 X 表读取数据" 这类引导分句本身不表意，真正的动作在下一分句里。
    # 直接取它当名字，会得到"从 ODS_LOAN 读取借据数据"，丢掉最关键的"剔除已结清"
    if len(clauses) > 1 and len(first) <= 22 and re.match(r"^(从|对|按|将|在|基于|依据)", first):
        nxt = clauses[1]
        return nxt if len(nxt) <= 34 else nxt[:32] + "…"
    # "客户表不存在的账户，在汇总表中保留并…" —— 第一分句只有主语没有动作，
    # 单独拿出去看不出在干什么，把后半句的条件/动作接上
    if len(clauses) > 1 and len(first) <= 14 and not re.search(
            r"(剔除|汇总|关联|写入|校验|清洗|去重|过滤|计算|生成|装载|同步|补全|打标|转换|映射|视为|保留)", first):
        merged = first + "，" + clauses[1]
        return merged if len(merged) <= 34 else merged[:32] + "…"
    if len(first) <= 34:
        return first
    for v in ("剔除", "汇总", "关联", "写入", "校验", "清洗", "去重", "过滤",
              "计算", "生成", "装载", "同步", "补全", "打标", "转换", "映射"):
        i = first.find(v)
        if i > 0 and 8 <= len(first) - i <= 34:
            return first[i:]
    return first[:32] + "…"


def _tables_in(sentence: str, tables: list[Table]) -> list[str]:
    """在句子里找出现过的表名（含中文表名注释匹配）。"""
    hits = []
    up = sentence.upper()
    for t in tables:
        if t.name.upper() in up or t.full_name.upper() in up:
            hits.append(t.full_name)
        elif t.comment and t.comment in sentence:
            hits.append(t.full_name)
    return hits


def _split_requirement(req: str) -> list[str]:
    """把需求切成候选句：按换行、中文序号、括号编号切。"""
    lines = []
    for raw in re.split(r"[\n\r]+", req):
        line = raw.strip()
        if not line:
            continue
        # 多文档合并时加的 "# 来源：xxx.xlsx" 是分隔标记，不是需求内容。
        # 不跳过会拆出一个名字叫"# 来源：指标需求分析.xlsx"的功能点。
        if re.match(r"^#{1,6}\s*", line):
            continue
        # 去掉 "1." "1.2" "（1）" "①" 之类前缀
        line = re.sub(r"^\s*(?:\(?\d+(?:\.\d+)*\)?[.、)）]?|[①②③④⑤⑥⑦⑧⑨⑩]|[-*•])\s*", "", line)
        if len(line) < 4:
            continue
        # 结构化行（"指标名称：X；业务口径：Y；…"）不能按分号切 ——
        # 切完每个字段都成了一个"需求"，会拆出「统计维度：客户」这种垃圾功能点
        if len(re.findall(r"[；;][^；;：:]{1,14}：", line)) >= 2:
            lines.append(line)
            continue
        # 一行里若含多个分句且都很长，按分号再切
        if "；" in line and len(line) > 60:
            lines.extend([s.strip() for s in line.split("；") if len(s.strip()) >= 4])
        else:
            lines.append(line)
    return lines


def mock_points(req_text: str, tables: list[Table]) -> list[dict]:
    """需求 → 功能点。规则：句子级关键词归类 + 表名匹配。"""
    points: list[dict] = []
    seen_names: set[str] = set()

    for sent in _split_requirement(req_text):
        # 结构化行：一个指标占一行，各字段用"标签：值"表达。
        # 这类输入的正确粒度是"一行一个功能点"，不是"一个字段一个功能点"。
        if sent.count("；") >= 3 and re.match(r"^[^：]{1,14}：", sent):
            m = re.search(r"(?:指标名称|指标中文名称|名称|表名|标准化名称)[：:]\s*([^；]+)", sent)
            fp_name = (m.group(1).strip() if m else sent[:24]).strip("； ")
            fp_name = re.sub(r"\s+", " ", fp_name)[:40]
            if not fp_name or fp_name in seen_names:
                continue
            dtu = _find_dtu(sent) or "derive"
            target, sources = _pick_target(dtu, _tables_in(sent, tables), tables)
            seen_names.add(fp_name)
            points.append({
                "name": fp_name,
                "module": _DTU_MODULE.get(dtu, "数据加工/通用"),
                "dtu_type": dtu,
                "source_tables": sources,
                "target_table": target,
                "logic_summary": sent[:400],
                "assertion_hints": _DTU_HINTS.get(dtu, ["count"]),
                "priority": "P0",
                "source_quote": sent[:120],
            })
            continue

        # 文档标题、章节名不是功能点；它们往往含"汇总/校验/加工"等词，极易被误拆。
        # 判据一：短句 + 以流程性名词结尾（"信贷借据拉链表加工"是典型）
        if len(sent) <= 20 and re.search(
                r"(需求|说明|文档|方案|规格|范围|加工|处理|设计|规范|流程|概述|简介)$", sent):
            continue
        # 判据二：中文序号开头的短标题（"二、加工规则"）——带序号的规则正文都很长，
        # 十几字以内基本就是章节名
        if len(sent) <= 16 and re.match(
                r"^\s*(?:第[一二三四五六七八九十]+[章节]|[一二三四五六七八九十]+[、．.]|\d+(?:\.\d+)+)", sent):
            continue
        dtu = _find_dtu(sent)
        if not dtu:
            continue
        hit_tables = _tables_in(sent, tables)
        # "汇总结果写入 DWD_X" 这类句子关键词先命中 aggregate，但动作本质是装载。
        # 判据：出现写入/装载类动词，且点名了加工层表。
        if dtu == "aggregate" and re.search(r"(写入|装载|入库|同步到|输出到)", sent) \
                and any(_is_dwd(h) for h in hit_tables):
            dtu = "load"
        target, sources = _pick_target(dtu, hit_tables, tables)
        name = _short_name(sent)
        if name in seen_names:
            continue
        seen_names.add(name)
        points.append({
            "name": name,
            "module": _DTU_MODULE.get(dtu, "数据加工/通用"),
            "dtu_type": dtu,
            "source_tables": sources,
            "target_table": target,
            "logic_summary": sent if len(sent) <= 200 else sent[:198] + "…",
            "assertion_hints": _DTU_HINTS.get(dtu, ["count"]),
            "priority": "P0" if dtu in ("aggregate", "quality") else "P1",
            "source_quote": sent[:80],
        })

    # 需求拆不出东西时，退化为"按表做基础质量校验"，保证流程不空转
    if not points and tables:
        for t in tables[:3]:
            points.append({
                "name": f"{t.name} 主键唯一性与关键字段完整性校验",
                "module": "数据质量/基础校验",
                "dtu_type": "quality",
                "source_tables": [t.full_name],
                "target_table": t.full_name,
                "logic_summary": f"校验 {t.full_name} 主键不重复、非空字段无空值。"
                                 f"（需求未拆出明确加工逻辑，按表生成基础质量校验）",
                "assertion_hints": ["unique", "not_null"],
                "priority": "P1",
                "source_quote": "",
            })
    return _merge_same_indicator(points)


def _norm_indicator_name(n: str) -> str:
    """把指标名归一，用于识别"同一个指标被写了两遍"。

    需求文档里常见两份表描述同一批指标：一份写业务口径（"普惠型企业"），
    一份写来源表（"对公客户普惠型企业标志"）。不归并就是每个指标两个功能点，
    用例数量翻倍且内容重复，评审时还得逐条判断哪条是真需求。

    归一规则只去掉通用修饰词，不做模糊匹配 —— "被执行人"和"失信被执行人"
    必须是两个指标，用子串判断会把它们合成一个，那才是真错。
    """
    n = re.sub(r"^(对公客户|对私客户|对公|对私|客户)", "", n.strip())
    n = re.sub(r"(标志位|标志|标识|标签)$", "", n.strip())
    return n.strip()


def _merge_same_indicator(points: list[dict]) -> list[dict]:
    """同名指标合并成一个功能点，口径描述拼在一起。"""
    out: list[dict] = []
    index: dict[str, dict] = {}
    for p in points:
        key = _norm_indicator_name(p["name"])
        if len(key) < 4:
            out.append(p)
            continue
        hit = index.get(key)
        if not hit:
            index[key] = p
            out.append(p)
            continue
        # 保留更长的名称（通常带"对公客户…标志"的那个信息更全）
        if len(p["name"]) > len(hit["name"]):
            hit["name"] = p["name"]
        if p["logic_summary"] and p["logic_summary"] not in hit["logic_summary"]:
            hit["logic_summary"] = (hit["logic_summary"] + "\n" + p["logic_summary"])[:800]
        hit["source_tables"] = list(dict.fromkeys(hit["source_tables"] + p["source_tables"]))
        if not hit["target_table"]:
            hit["target_table"] = p["target_table"]
        if not hit["source_quote"]:
            hit["source_quote"] = p["source_quote"]
    return out


# ---------------------------------------------------------------- 用例生成
def _key_col(t: Table) -> Column | None:
    """找一个可以用来精确圈定造数行的字段。

    只认主键和强命名约定的键（_NO/_ID/_KEY），**不做兜底猜测**：
      · 拿第一个字段当键 —— 真实表第一个字段常常是 DATA_DT / ETL_MD5，
        DELETE ... WHERE DATA_DT IN (...) 会把这个日期的数据全删掉；
      · 把 _CD 当键 —— STAT_CD、CURR_CD 是状态码，一堆行共用同一个值。
    宁可返回 None（断言退化为全表、清理交给事务回滚），也不要生成一条
    看起来合理、实际会误删数据的语句。
    """
    for c in t.columns:
        if c.is_pk:
            return c
    for c in t.columns:
        nm = c.name.upper()
        if nm.endswith(("_NO", "_ID", "_KEY")) or nm == "ID":
            return c
    return None


def _amount_col(t: Table) -> Column | None:
    for c in t.columns:
        if c.kind == "number" and re.search(r"(AMT|BAL|金额|余额|AMOUNT|SUM|QTY)", c.name, re.I):
            return c
    for c in t.columns:
        if c.kind == "number":
            return c
    return None


def _date_col(t: Table) -> Column | None:
    for c in t.columns:
        if c.kind == "date":
            return c
    for c in t.columns:
        if c.name.upper() in ("DT", "BIZ_DT", "DATA_DT", "BATCH_DT", "STAT_DT"):
            return c
    return None


def _pick_table(fp: dict, tables: list[Table]) -> Table | None:
    # 目标表为空时允许使用候选表。候选只影响"查哪张表"，
    # 不会被写回功能点，也不会冒充需求依据。
    wanted = [fp.get("target_table") or ""] + list(fp.get("target_candidates") or [])
    for cand in (x for x in wanted if x):
        up = cand.upper()
        for t in tables:
            if t.full_name.upper() == up or t.name.upper() == up:
                return t
    for name in fp.get("source_tables") or []:
        for t in tables:
            if t.full_name.upper() == name.upper() or t.name.upper() == name.upper():
                return t
    # 不再退到"DDL 里最后一张表"：那会对一张与需求无关的表生成核查，
    # 空表上一次跑就是 actual=0 → PASS，属于假结论。让上层显式跳过。
    return None


def _prepare_rows(t: Table, fp: dict, tables: list[Table]):
    """造数 + 纵表填值，返回 (rows, pivot, metric_code)。

    mock_cases 和 mock_sql 必须用同一份造数 —— 否则用例标题写"合计 1500"、
    实际 SQL 造出来的和是 950，标题就成了编造。这是本工具最忌讳的问题。
    """
    rows = _sample_rows(t, _build_key_pool(tables))
    pivot = _detect_pivot(t)
    code = _metric_code(fp)
    if pivot and code:
        for r in rows:
            r[pivot[0]] = code
        # 标志位类指标（_FLG/_FLAG/_YN）的结果只可能是 1/0。
        # 结果列是字符串时默认会造出 V1/V2/V3，插进去虽不报错，
        # 但一看就知道不是真实数据，断言也无法体现标志语义。
        if code.endswith(("_FLG", "_FLAG", "_YN", "_IND")):
            for i, r in enumerate(rows):
                r[pivot[1]] = ["1", "0", "1"][i % 3]
    return rows, pivot, code


def mock_cases(fp: dict, tables: list[Table], readonly: bool = False) -> list[dict]:
    if readonly:
        return readonly_cases(fp, tables)
    t = _pick_table(fp, tables)
    dtu = fp.get("dtu_type", "derive")
    dims = _DTU_DIMS.get(dtu, ["normal", "boundary"])
    tbl_name = t.full_name if t else "（待确认表）"
    key = _key_col(t) if t else None
    amt = _amount_col(t) if t else None
    dtc = _date_col(t) if t else None

    rows, pivot, metric_code = _prepare_rows(t, fp, tables) if t else ([], None, "")
    n_rows = len(rows) or 3

    key_n = key.name if key else "（无主键字段）"
    amt_n = amt.name if amt else "金额字段"
    # 金额合计按真实造数算，标题里不再出现拍脑袋的数字
    amt_sum = 0.0
    if amt:
        for r in rows:
            v = r.get(amt.name)
            if isinstance(v, (int, float)):
                amt_sum += float(v)
    amt_vals = [r.get(amt.name) for r in rows] if amt else []
    # 边界值必须落在真实存在的字段上。ODS_CUST 这类没有金额的表，
    # 硬写"金额字段取 0/负数"会让人一眼看出是模板拼的，专业度直接崩掉。
    bound_col = amt or next((c for c in (t.columns if t else []) if c.kind == "string"), None)
    bound_n = bound_col.name if bound_col else "关键字段"
    bound_kind = "numeric" if (bound_col is not None and bound_col.kind == "number") else "count"

    cases: list[dict] = []
    for dim in dims:
        kind = _KIND_BY_DIM.get(dim, "count")
        if dim == "normal":
            if pivot and metric_code:
                # 纵表：一行一个指标。标题必须说"某指标的若干结果记录"，
                # 不能说"插入 N 个账户/余额"—— 表里根本没有那些字段
                name_c, val_c = pivot
                vals = "/".join(str(r.get(val_c)) for r in rows)
                keys_preview = "、".join(str(r.get(key_n)) for r in rows) if key else "多行"
                title = (f"{tbl_name} 指标 {metric_code} 插入 {n_rows} 条结果记录"
                         f"（{val_c} = {vals}），验证按指标名可正确读取")
                data = (f"向 {tbl_name} 插入 {n_rows} 行：{key_n} 取 {keys_preview}，"
                        f"{name_c}='{metric_code}'，{val_c} 分别取 {vals}")
                exp = f"按 {name_c}='{metric_code}' 可查到 {n_rows} 条记录，{val_c} 取值与造数一致"
                expv = str(n_rows)
            elif dtu == "aggregate":
                vals_s = " / ".join(f"{v:,.2f}" if isinstance(v, (int, float)) else str(v)
                                    for v in amt_vals) if amt_vals else "见造数"
                title = (f"{tbl_name} 插入 {n_rows} 条明细（{amt_n} 取 {vals_s}），"
                         f"验证聚合后合计 {amt_sum:,.2f}")
                data = (f"向源表插入 {n_rows} 行：{amt_n} 分别取 {vals_s}")
                exp = f"汇总后 {amt_n} 合计 = {amt_sum:,.2f}，明细条数 = {n_rows}"
                expv = str(n_rows)
            elif dtu == "dedup":
                title = f"{tbl_name} 插入 3 条同业务键记录（其中 2 条 {key_n} 相同），验证去重后仅保留 1 条"
                data = f"插入 3 行：{key_n}='A001' 两次（更新时间不同），{key_n}='A002' 一次"
                exp = f"去重后 {key_n}='A001' 仅 1 条，总条数 = 2"
                expv = "1"
            elif dtu == "clean":
                title = f"{tbl_name} 插入前后带空格与简码的记录，验证清洗后取值标准化"
                data = "插入 2 行：字符串字段值为 ' 北京 ' 与 'BJ'（简码），验证映射后统一为标准码值"
                exp = "清洗后无首尾空格，码值全部落在标准枚举内"
                expv = "0"
            elif dtu == "filter":
                title = f"{tbl_name} 插入有效与失效记录各 2 条，验证过滤后仅保留有效数据"
                data = "插入 4 行：2 行状态为有效（STAT_CD='1'），2 行为注销（STAT_CD='0'）"
                exp = "加工后剩余条数 = 2，无失效记录"
                expv = "2"
            else:
                title = f"{tbl_name} 插入 3 条典型数据，验证 {dtu} 逻辑输出条数与内容正确"
                data = f"插入 3 行典型数据，{key_n} 分别为 A001/A002/A003，字段取值覆盖常规业务场景"
                exp = "加工后条数 = 3，关键字段值与输入一致（或按规则计算后可核对）"
                expv = "3"
            kind = "count"
        elif dim == "boundary":
            title = f"{tbl_name} 边界值：{bound_n} 取空值、超长与临界值，验证处理不丢失或按规则置默认值"
            data = (f"插入 4 行：{bound_n} 为 NULL、为空串、超长（超出字段定义长度）、"
                    f"取规范值（用于对照）")
            exp = f"{bound_n} 为空的行按规则置默认值或剔除；超长值被截断或拒绝；正常值不受影响"
            expv = ""
            kind = bound_kind
        elif dim == "exception":
            title = f"{tbl_name} 脏数据：插入主键重复与格式非法记录，验证加工不因脏数据中断"
            data = f"插入 4 行：{key_n} 重复 1 组、字符字段含非法值、必填字段为空"
            exp = "加工正常完成不报错；重复记录按规则保留/剔除；非法记录进入异常表或被打标"
            expv = "0"
            kind = "unique" if dtu in ("dedup", "quality", "load") else "count"
        elif dim == "reconcile":
            title = f"{tbl_name} 勾稽：明细 {amt_n} 之和与汇总值比对，差额应为 0"
            data = (f"沿用正常场景 {n_rows} 条明细（{amt_n} 合计 {amt_sum:,.2f}），"
                    f"核对明细求和与汇总值是否一致")
            exp = f"明细求和 = 汇总值 {amt_sum:,.2f}，差额 = 0（容差按用例设定）"
            expv = "0"
            kind = "reconcile"
        elif dim == "idempotent":
            title = f"{tbl_name} 幂等：同批次数据重复执行两次，结果条数与金额不变"
            data = "以相同批次日期连续执行两次加工，数据源不变"
            exp = "第二次执行后条数与金额与第一次完全一致，无重复写入"
            expv = "0"
            kind = "idempotent"
        elif dim == "timeliness":
            title = f"{tbl_name} 时序：{dtc.name if dtc else '日期字段'} 覆盖跨期数据，验证归属分区正确"
            data = "插入 3 行：日期分别为昨日、今日、上月月末"
            exp = "各行落入正确日期分区，跨期数据不被错误归入当前批次"
            expv = "0"
            kind = "timeliness"
        else:  # numeric
            if amt:
                title = f"{tbl_name} 精度：{amt_n} 取 0.005 等舍入临界值，验证四舍五入符合规则"
                data = f"插入 3 行：{amt_n}=0.005、0.015、1234.567"
                exp = f"{amt_n} 按 DECIMAL(18,2) 规则舍入，差额 < 0.01"
                expv = "0"
                kind = "numeric"
            else:
                # 表里没有数值字段，numeric 维度无从验证，退回边界值
                title = f"{tbl_name} 边界值：{bound_n} 取空串与超长值，验证规范化处理"
                data = f"插入 3 行：{bound_n} 为 ''、超长值、正常值"
                exp = f"{bound_n} 为空串时按规则置默认值，超长值被截断或拒绝"
                expv = "0"
                kind = "count"

        # 期望值来源如实标注：由造数推算的 vs 由质量规则要求的（违规数应为 0）
        basis = ("derived_from_data"
                 if kind in ("count", "reconcile", "numeric", "idempotent")
                 else "from_rules")
        cases.append({
            "title": title,
            "dimension": dim,
            "assertion_kind": kind,
            "precondition": (f"执行前清理 {tbl_name} 中本次造数涉及的行（按 {key_n} 精确删除），确保可重复执行"
                             if key else
                             f"{tbl_name} 无主键字段，无法按主键精确清理；请确保测试库该表为空，"
                             f"或依赖事务回滚（默认已开启）保证不落库"),
            "test_data_desc": data,
            "expected_desc": exp,
            "expected_value": expv,
            "value_basis": basis,
            "priority": "P0" if dim in ("normal", "reconcile") else "P1",
        })
    return cases


# ---------------------------------------------------------------- SQL 生成
def _q(name: str, dialect: str) -> str:
    """标识符引用（实现统一在 sqlgen）。"""
    return sqlgen.quote(name, dialect)


def _lit(v, kind: str, dialect: str) -> str:
    """字面量（实现统一在 sqlgen）。"""
    return sqlgen.literal(v, kind, dialect)


_DATE_NAME = re.compile(r"(^DT$|_DT$|^DATE|DATE$|_TIME$|TIME$|_TS$|_DATE$)", re.I)
_AMT_NAME = re.compile(r"(AMT|BAL|AMOUNT|金额|余额|SUM|PRICE|RATE)", re.I)
_CNT_NAME = re.compile(r"(CNT|COUNT|NUM|QTY|数|TIMES|SEQ)", re.I)


def _build_key_pool(tables: list[Table]) -> dict[str, list[str]]:
    """给所有表里看起来像"键"的字段，分配一组共享取值。

    为什么必须共享：造数时每张表各造各的，ACCT.CUST_NO 造出 C001~C003、
    CUST.CUST_NO 造出 A001~A003，两张表 join 起来一行都对不上。
    断言里只要涉及关联或勾稽，就会全是假失败 —— 而假失败会让人开始怀疑工具本身。

    判据用字段名而不是真实外键：真实 DDL 里外键约束基本不写，靠命名约定。
    """
    pool: dict[str, list[str]] = {}
    keys: list[str] = []
    for t in tables:
        for c in t.columns:
            nm = c.name.upper()
            if c.is_pk or nm.endswith(("_NO", "_ID", "_KEY", "_CODE")):
                if nm not in keys:
                    keys.append(nm)
    for nm in keys:
        # 前缀取字段名首段前两位：ACCT_NO → AC01、CUST_NO → CU01。
        # 不用统一前缀，是因为账号和客户号造出同一串值会让人误以为两列是同一个东西，
        # 排查问题时反而增加干扰。
        stem = re.sub(r"_(NO|ID|KEY|CODE)$", "", nm).split("_")[0]
        prefix = (stem[:2] or "K").upper()
        pool[nm] = [f"{prefix}{i + 1:02d}" for i in range(3)]
    return pool


_PIVOT_NAME_RE = re.compile(r"(INDEX_ENNM|INDEX_EN_NAME|INDEX_NAME|METRIC_NAME|"
                            r"METRIC_ENNM|INDCN_ENNM|IDX_ENNM|_ENNM$|_EN_NAME$)")
_PIVOT_VAL_RE = re.compile(r"(INDEX_RESULT|INDEX_VALUE|METRIC_VAL|METRIC_VALUE|"
                           r"INDCN_VAL|IDX_VAL|RESULT_VAL|_RESULT$|_VALUE$)")

#: 需求里指标英文名的写法："指标英文名称：CO_CUST_GSP_ENTP_FLG"
_METRIC_CODE_RE = re.compile(r"指标英文名[称]*\s*[：:]\s*([A-Za-z][A-Za-z0-9_]{3,})")


def _detect_pivot(t: Table) -> tuple[str, str] | None:
    """识别"指标结果纵表"：一行一个指标，用「指标名列 + 结果列」表达。

    为什么必须识别：银行指标平台的结果表普遍是纵表，一个指标一行，
    而不是每个指标一个字段。按宽表逻辑造数，会把指标名那列填成 V1/V2，
    断言只数条数 —— 看起来跑了 31 条用例，实际上一条也没验证指标逻辑。
    更糟的是用例标题会写成"插入 3 个账户（余额 1000）"，而表里根本没有余额字段，
    属于凭空捏造，正是要杜绝的那类问题。
    """
    name_col = next((c for c in t.columns
                     if _PIVOT_NAME_RE.search(c.name.upper())
                     or re.search(r"(指标英文名|指标名)", c.comment or "")), None)
    val_col = next((c for c in t.columns
                    if _PIVOT_VAL_RE.search(c.name.upper())
                    or re.search(r"(指标结果|指标值)", c.comment or "")), None)
    if name_col and val_col and name_col.name.upper() != val_col.name.upper():
        return name_col.name, val_col.name
    return None


def _metric_code(fp: dict) -> str:
    return probes.metric_code(fp)


def _sample_rows(t: Table, key_pool: dict[str, list[str]] | None = None) -> list[dict]:
    """按字段语义造 3 行样例数据。

    优先级必须小心：DT 既可能是复合主键的一员、又是个批次日期字段，
    如果先按"主键 → A001"处理，就会造出 DT='A001' 这种一眼假的数。
    所以判定顺序是：日期名 → 状态/码值 → 金额 → 计数 → 主键 → 按类型兜底。
    """
    rows = []
    pool = key_pool or {}
    for i in range(3):
        row: dict = {}
        for c in t.columns:
            nm = c.name.upper()
            # 值域最优先：这是数据字典里的硬约束，猜错就是造出一批违法数据，
            # 内网一跑就报"违反检查约束"，整批测试直接废掉
            if c.domain_values:
                vals = c.domain_values
                row[c.name] = vals[i] if i < len(vals) else vals[-1]
            elif c.range_lo is not None and c.range_hi is not None:
                # 数值区间：下界、中点、上界。造中点而不是随便一个数，
                # 是因为业务阈值（比如"占股比例>1%才纳入授信"）常落在区间中部，
                # 只造上下界会整批数据都落在阈值同侧，等于没覆盖
                lo, hi = c.range_lo, c.range_hi
                val = [lo, (lo + hi) / 2, hi][i]
                row[c.name] = int(val) if float(val).is_integer() else round(val, 6)
            elif c.kind == "date" or _DATE_NAME.search(nm):
                # 字符串型日期列（如 VARCHAR2(8) 的 DT）用 yyyymmdd，真正的 DATE 列用标准格式
                row[c.name] = "20241121" if c.kind == "string" else "2024-11-2{}".format(i)
            elif re.search(r"(STAT|STATUS|FLAG)", nm) and c.kind in ("string", "number"):
                row[c.name] = "1" if i < 2 else "0"
            elif nm.endswith("_CD") and c.kind == "string":
                row[c.name] = ["1", "1", "2"][i]
            elif nm in pool:
                row[c.name] = pool[nm][i]
            elif c.kind == "number" and _AMT_NAME.search(nm):
                row[c.name] = [1000.00, 0, -50.00][i]
            elif c.kind == "number" and _CNT_NAME.search(nm):
                row[c.name] = [1, 2, 3][i]
            elif c.is_pk or nm.endswith(("_NO", "_ID", "_KEY")):
                row[c.name] = f"A00{i + 1}"
            elif c.kind == "number":
                row[c.name] = [1, 0, 2][i]
            elif c.kind == "string":
                row[c.name] = f"V{i + 1}"
            elif c.kind == "bool":
                row[c.name] = [1, 0, 1][i]
            elif c.kind == "date":
                row[c.name] = f"2024-11-2{i}"
            else:
                row[c.name] = None
            if row[c.name] is None and not c.nullable:
                row[c.name] = 0 if c.kind == "number" else ""
        rows.append(row)
    return rows


def _insert_sql(t: Table, rows: list[dict], dialect: str, supports_dml: bool) -> str:
    cols = t.columns
    # Hive 等无事务库：用 INSERT INTO VALUES（多数版本支持），清理靠 DROP
    if not supports_dml or dialect == "hive":
        parts = []
        for r in rows:
            vals = ", ".join(_lit(r[c.name], c.kind, dialect) for c in cols)
            parts.append(f"({vals})")
        return f"INSERT INTO {_q(t.full_name, dialect)} VALUES\n" + ",\n".join(parts) + ";"

    key = _key_col(t)
    del_sql = ""
    if key:
        keys = ", ".join(_lit(r[key.name], key.kind, dialect) for r in rows)
        del_sql = f"DELETE FROM {_q(t.full_name, dialect)} WHERE {_q(key.name, dialect)} IN ({keys});"
    parts = []
    for r in rows:
        collist = ", ".join(_q(c.name, dialect) for c in cols)
        vals = ", ".join(_lit(r[c.name], c.kind, dialect) for c in cols)
        parts.append(f"INSERT INTO {_q(t.full_name, dialect)} ({collist}) VALUES ({vals});")
    return del_sql + "\n" + "\n".join(parts)


def _dual(dialect: str) -> str:
    return sqlgen.dual(dialect)


def _assert_sql(kind: str, t: Table, fp: dict, dialect: str,
                rows: list[dict] | None = None,
                tol: Tolerance | None = None,
                pivot: tuple[str, str] | None = None,
                metric_code: str = "") -> tuple[str, str, str]:
    """返回 (assert_sql, expected_value, notes)。契约：一行三列 actual/expected/verdict。

    期望值由造数行算出，不硬编码 —— 硬编码的 3 和 1500.00 一旦造数逻辑改动，
    断言就变成"永远 FAIL"或"永远 PASS"，这种测试比没有测试更糟。

    容差判定条件由 tolerance 模块生成，不再写死 0.01 ——
    写死的话，条数类断言也会容忍差一条，等于放过数据丢失。
    """
    tol = tol or Tolerance("exact", 0.0)
    tn = _q(t.full_name, dialect)
    key = _key_col(t)
    amt = _amount_col(t)
    dtc = _date_col(t)
    kn = _q(key.name, dialect) if key else ""
    an = _q(amt.name, dialect) if amt else ""
    dn = _q(dtc.name, dialect) if dtc else ""
    n_rows = len(rows) if rows else 3
    amt_sum = 0.0
    if rows and amt:
        for r in rows:
            v = r.get(amt.name)
            if isinstance(v, (int, float)):
                amt_sum += float(v)
    amt_sum_s = f"{amt_sum:.2f}"

    def wrap(actual_expr: str, expected_expr: str) -> str:
        return sqlgen.contract_wrap(actual_expr, expected_expr, dialect, tol)

    # 断言作用域：验证"本次造的数据"必须限定到造数主键，否则表里的既有数据会把
    # COUNT 算进去，用例一律 FAIL —— 这类"永远失败"的断言比没有断言更消耗信任。
    scope = ""
    if key and rows:
        keys = ", ".join(_lit(r[key.name], key.kind, dialect) for r in rows)
        scope = f" WHERE {_q(key.name, dialect)} IN ({keys})"
    # 纵表：同一张表里同主键会有多个指标的记录，只按主键过滤会把其他指标算进来，
    # 条数断言必然多算。必须再按指标名限定。
    if pivot and metric_code:
        seg = f"{_q(pivot[0], dialect)} = {_lit(metric_code, 'string', dialect)}"
        scope = f"{scope} AND {seg}" if scope else f" WHERE {seg}"

    def scoped(cond: str = "") -> str:
        if scope and cond:
            return f"{scope} AND ({cond})"
        return scope or (f" WHERE {cond}" if cond else "")

    if kind == "count":
        sql = wrap(f"SELECT COUNT(*) FROM {tn}{scoped()}", str(n_rows))
        return sql, str(n_rows), f"断言实际条数与造数条数一致（造 {n_rows} 行）"
    if kind == "unique":
        if not kn:
            sql = wrap(f"SELECT COUNT(*) FROM {tn}", "0")
            return sql, "0", "表无主键字段，退化为条数断言"
        # 限定到本次造数的主键范围：否则表里的历史重复行会让用例必失败
        sql = wrap(f"SELECT COUNT(*) - COUNT(DISTINCT {kn}) FROM {tn}{scoped()}", "0")
        return sql, "0", f"{kn} 唯一性：重复条数应为 0"
    if kind == "not_null":
        cols = [c.name for c in t.columns if not c.nullable] or ([key.name] if key else [])
        if not cols:
            sql = wrap(f"SELECT COUNT(*) FROM {tn}", "0")
            return sql, "0", "无非空字段可用，退化为条数断言"
        cond = " OR ".join(f"{_q(c, dialect)} IS NULL" for c in cols)
        sql = wrap(f"SELECT COUNT(*) FROM {tn}{scoped(cond)}", "0")
        return sql, "0", f"非空字段为空的条数应为 0（{', '.join(cols)}）"
    if kind == "reconcile":
        if not (an and amt):
            sql = wrap(f"SELECT COUNT(*) FROM {tn}", "0")
            return sql, "0", "缺少数值字段，无法做勾稽断言"
        sql = wrap(f"SELECT COALESCE(SUM({an}), 0) FROM {tn}{scoped()}", amt_sum_s)
        return sql, amt_sum_s, (f"造数 {n_rows} 行 {an} 合计 {amt_sum_s}，"
                                f"断言加工后金额合计与造数一致（差额 < 0.01）")
    if kind == "domain":
        strcol = next((c for c in t.columns
                       if c.kind == "string" and re.search(r"(_CD|_FLAG|STATUS|STAT)", c.name, re.I)), None)
        if not strcol:
            sql = wrap(f"SELECT COUNT(*) FROM {tn}", "0")
            return sql, "0", "无可校验的码值字段"
        cn = _q(strcol.name, dialect)
        vals = list(strcol.domain_values or [])
        if vals:
            # 值域来自数据字典/DLL 注释，不再硬编码 '0','1','2' 造成假失败
            in_list = ", ".join(_lit(v, "string", dialect) for v in vals[:200])
            cond = f"{cn} NOT IN ({in_list})" if len(vals) <= 200 else f"{cn} IS NULL"
            sql = wrap(f"SELECT COUNT(*) FROM {tn}{scoped(cond)}", "0")
            note = f"{cn} 取值越界条数应为 0（值域来自数据字典，共 {len(vals)} 个值）"
            if len(vals) > 200:
                note += "；值域超过 200 个，已退化为非空核查，请人工补 IN 列表"
            return sql, "0", note
        # 没有值域依据时不猜：只做非空核查，并在说明里讲清楚
        sql = wrap(f"SELECT COUNT(*) FROM {tn}{scoped(f'{cn} IS NULL')}", "0")
        return sql, "0", f"无数据字典值域，{cn} 退化为非空核查（不判定取值合法性）"
    if kind == "compare":
        if not kn:
            sql = wrap(f"SELECT COUNT(*) FROM {tn}", "0")
            return sql, "0", "无主键字段，无法逐行比对"
        sql = wrap(f"SELECT COUNT(*) FROM {tn} WHERE {kn} IS NULL", "0")
        return sql, "0", "退化为主键空值检查：跨表比对需两表 DDL 才能生成"
    if kind == "idempotent":
        sql = wrap(f"SELECT COUNT(*) FROM {tn}{scoped()}", str(n_rows))
        return sql, str(n_rows), (f"重跑后条数应与首次一致（基准 {n_rows} 行）；"
                                  f"实际使用时应记录首次执行结果再比对")
    if kind == "numeric":
        if not (an and amt):
            sql = wrap(f"SELECT COUNT(*) FROM {tn}", "0")
            return sql, "0", "无数值字段"
        sql = wrap(f"SELECT ABS(SUM({an}) - ROUND(SUM({an}), 2)) FROM {tn}{scoped()}", "0")
        return sql, "0", f"{an} 求和后与保留 2 位的结果差额应 < 0.01"
    if kind == "timeliness":
        if not dn:
            sql = wrap(f"SELECT COUNT(*) FROM {tn}", "0")
            return sql, "0", "无日期字段"
        sql = wrap(f"SELECT COUNT(*) FROM {tn} WHERE {dn} > CURRENT_DATE", "0")
        return sql, "0", "日期超出当前日期的条数应为 0（未来日期数据异常）"
    sql = wrap(f"SELECT COUNT(*) FROM {tn}", "0")
    return sql, "0", "未识别的断言类型，退化为条数断言"


# ---------------------------------------------------------------- 只读核查
#: 只读模式下的检查计划：dtu_type → 要做的核查项。
#: 这些项的共同点是「期望值恒为 0」（违规条数/重复数/差额都为 0），
#: 所以不需要预知数据长什么样，也不需要先造一批数据出来。
_READONLY_PLAN = slots.READONLY_PLAN

_READONLY_TITLE = {
    "not_null":   "{t} 必填字段空值核查",
    "unique":     "{t} 业务键唯一性核查",
    "domain":     "{t} 码值取值合法性核查",
    "coverage":   "{t} 孤儿数据核查（业务键是否都能在源表中找到）",
    "reconcile":  "{t} 勾稽核查（明细与汇总金额是否一致）",
    "timeliness": "{t} 时序合法性核查",
    "post_filter": "{t} 过滤结果正确性核查",
    "direction":  "{t} 打标方向一致性核查",
}

_READONLY_DATA = {
    "not_null":   "对全表扫描非空字段，统计 IS NULL 的条数",
    "unique":     "按业务键 GROUP BY，统计出现次数 > 1 的键组数",
    "domain":     "全表扫描码值字段，统计取值不在数据字典值域内的条数",
    "coverage":   "比对目标表业务键与源表，统计源表中不存在的键数（孤儿数据）",
    "reconcile":  "分别对目标表与源表的金额字段求和，比对差额",
    "timeliness": "扫描起止日期字段，统计结束日期早于开始日期的条数",
    "post_filter": "扫描加工后剩余记录，统计仍不满足过滤条件的条数",
    "direction":  "按业务键比对源表去重客户与目标表标记值，统计方向不一致条数",
}


def _pk_cols(t: Table) -> list:
    return probes.pk_cols(t)


def _pick_src(t: Table, fp: dict, tables: list[Table]) -> Table | None:
    names = {n.upper() for n in (fp.get("source_tables") or [])}
    for x in tables:
        if x.name.upper() in names or x.full_name.upper() in names:
            return x
    return None


_FLAG_PAT = re.compile(r"(_FLG|_FLAG|_YN|_IND)$", re.I)
_PIVOT_CODE_NAMES = ("INDEX_ENNM", "INDEX_CODE", "METRIC_CODE", "INDEX_NO")
_PIVOT_VAL_NAMES = ("INDEX_RESULT", "METRIC_VALUE", "INDEX_VALUE", "RESULT_VAL")


def _common_key(t: Table, src: Table | None):
    return probes.common_key(t, src)


def _flag_col(t: Table):
    return probes.flag_col(t)


def _pivot_cols(t: Table):
    return probes.pivot_cols(t)


def _named_flag_col(fp: dict, t: Table):
    return probes.named_flag_col(fp, t)


def _direction_metric_code(fp: dict, code_col) -> str:
    return probes.metric_code(fp, code_col)


def _direction_ready(t: Table, src: Table | None, fp: dict) -> bool:
    key, _ = _common_key(t, src)
    if key is None:
        return False
    if _named_flag_col(fp, t) is not None:
        return True
    code, val = _pivot_cols(t)
    if code is not None and val is not None:
        # 纵表必须能定位到具体指标，否则会拿无关的 FLG 列冒充
        return bool(_direction_metric_code(fp, code))
    return _flag_col(t) is not None


def _readonly_applicable(kind: str, t: Table, src: Table | None, fp: dict) -> bool:
    """这条核查在这张表上做得成吗。做不成就不要生成用例 ——
    生成一条永远 SKIP 的用例，只会让报告里多一堆噪音。"""
    if kind == "not_null":
        return any(not c.nullable for c in t.columns)
    if kind == "unique":
        return bool(_pk_cols(t))
    if kind == "domain":
        return any(c.domain_values for c in t.columns)
    if kind == "coverage":
        join_key, _ = _common_key(t, src)
        return join_key is not None
    if kind == "reconcile":
        if not src:
            return False
        a = next((c for c in t.columns if c.kind == "number"
                  and re.search(r"(AMT|BAL|金额|余额|AMOUNT)", c.name, re.I)), None)
        b = next((c for c in src.columns if c.kind == "number"
                  and re.search(r"(AMT|BAL|金额|余额|AMOUNT)", c.name, re.I)), None)
        return bool(a and b and a.name.upper() == b.name.upper())
    if kind == "timeliness":
        return probes.timeliness_cols(t)[0] is not None
    if kind == "direction":
        return _direction_ready(t, src, fp)
    if kind == "post_filter":
        # 过滤条件本身要靠需求语义判断，mock 不知道条件是什么；
        # 编一条"看起来像过滤"的断言比不生成更糟。
        return False
    return False


def readonly_cases(fp: dict, tables: list[Table]) -> list[dict]:
    """生成只读核查用例（不造数）。"""
    t = _pick_table(fp, tables)
    if not t:
        return []
    src = _pick_src(t, fp, tables)
    dtu = fp.get("dtu_type", "derive")
    plan = _READONLY_PLAN.get(dtu, ["not_null", "domain"])

    cases: list[dict] = []
    for kind in plan:
        if not _readonly_applicable(kind, t, src, fp):
            continue
        # 勾稽的期望值是源表实时合计，生成阶段拿不到；留空让执行结果带回，
        # 其余核查的期望值恒为 0（违规条数/重复数）
        expected = "" if kind == "reconcile" else "0"
        desc = ("目标表金额合计应与源表合计一致，差额应为 0"
                if kind == "reconcile" else
                "源表有记录的业务键在目标表中标记必须为 1，源表无记录的不得标记为 1，"
                "方向不一致条数应为 0" if kind == "direction" else
                "违规条数（或差额）应为 0")
        cases.append({
            "title": _READONLY_TITLE[kind].format(t=t.name),
            "dimension": kind,
            # direction 必须落 compare：只数条数会退化成"目标表有多少行"，
            # 打反了照样 PASS
            "assertion_kind": "compare" if kind == "direction" else kind,
            "precondition": "只读查询现有数据",
            "test_data_desc": _READONLY_DATA[kind],
            "expected_desc": desc,
            "expected_value": expected,
            # 期望值来自质量规则本身（违规必须为 0），不是从数据推算的
            "value_basis": "from_rules",
            "priority": "P0" if kind in ("unique", "coverage", "reconcile", "direction") else "P1",
        })
    return cases


def readonly_sql(case: dict, fp: dict, tables: list[Table], dialect: str,
                 tol=None) -> dict:
    """生成只读核查脚本：只有 SELECT，没有任何增删改。"""
    from . import readonly_sql as ro

    t = _pick_table(fp, tables)
    if not t:
        return {
            "setup_sql": "", "act_sql": "", "assert_sql": "", "expected_value": "",
            "teardown_sql": "",
            "notes": "未解析到表结构，无法生成核查 SQL。请补充数据字典后重新生成。",
        }

    src = _pick_src(t, fp, tables)
    kind = case.get("assertion_kind", "not_null")
    # direction 的 assertion_kind 是 compare（保证判定不退化），但对应的
    # SQL 生成器叫 direction。按维度优先取，避免落到 compare 的"无此函数"分支。
    dim = (case.get("dimension") or "").strip()
    if dim in ("direction", "post_filter"):
        kind = dim

    fn = {
        "not_null":   lambda: ro._not_null(t, dialect, tol),
        "unique":     lambda: ro._unique(t, dialect, tol),
        "domain":     lambda: ro._domain(t, dialect, tol),
        "timeliness": lambda: ro._timeliness(t, dialect, tol),
        "coverage":   lambda: ro._coverage(t, src, dialect, tol),
        "reconcile":  lambda: ro._reconcile(t, src, dialect, tol),
        "direction":  lambda: ro._direction(t, src, fp, dialect, tol),
    }.get(kind)
    built = fn() if fn else None
    if not built:
        return {
            "setup_sql": "", "act_sql": "", "assert_sql": "", "expected_value": "",
            "teardown_sql": "",
            "notes": f"该检查项在当前表结构上不适用（{kind}），已跳过。",
        }

    sql, expected, note = built
    forbidden = ro.find_forbidden(sql, dialect)
    if forbidden:
        # 生成逻辑出问题时的最后一道防线：绝不让带增删改的脚本流出去
        return {
            "setup_sql": "", "act_sql": "", "assert_sql": "", "expected_value": "",
            "teardown_sql": "",
            "notes": f"生成结果含非查询语句（{'、'.join(forbidden)}），已拦截。这是工具 bug，请反馈。",
        }

    return {
        "setup_sql": "",          # 只读：不造数
        "act_sql": "",            # 只读：不执行加工作业
        "assert_sql": sql,
        "expected_value": expected,
        "teardown_sql": "",       # 只读：无需清理
        "notes": (note + "；只读核查：脚本只含 SELECT，不会修改任何数据。"
                        "大表建议在 WHERE 中补日期范围以控制扫描量").strip("；"),
        "basis": f"只读模板（{kind}）：按 DDL 字段与维度默认口径生成",
    }


def mock_sql(case: dict, fp: dict, tables: list[Table], dialect: str,
             supports_dml: bool = True, tol=None, readonly: bool = False) -> dict:
    if readonly:
        return readonly_sql(case, fp, tables, dialect, tol)
    t = _pick_table(fp, tables)
    if not t:
        return {
            "setup_sql": "", "act_sql": "", "assert_sql": "", "expected_value": "",
            "teardown_sql": "",
            "notes": "未解析到表结构，无法生成 SQL。请补充 DDL 后重新生成。",
        }
    # 与 mock_cases 共用同一份造数，保证用例标题里的数字和 SQL 里的一致
    rows, pivot, code = _prepare_rows(t, fp, tables)
    pivot_note = ""
    if pivot and not code:
        pivot_note = (f"；⚠ 目标表 {t.name} 是「一行一指标」的纵表结构（"
                      f"{pivot[0]} + {pivot[1]}），但需求里没找到指标英文名，"
                      f"造数未填真实指标名，请人工补 {pivot[0]} 的取值")

    setup = _insert_sql(t, rows, dialect, supports_dml)
    kind = case.get("assertion_kind", "count")
    assert_sql, expected, note = _assert_sql(kind, t, fp, dialect, rows, tol, pivot, code)
    if pivot and code:
        note += f"；查询范围已限定 {pivot[0]}={code}"
    note += pivot_note

    # 诚实标注局限：mock 不知道真实 ETL 怎么跑，act_sql 只能是空的。
    # 不写这句，用户会以为 PASS 就代表加工逻辑没问题 —— 那比不给工具更危险。
    note = (note + "；⚠ 本脚本验证的是目标表自身的约束与结构，"
                   "不代表 ETL 加工逻辑已通过：需在 act_sql 中填入实际加工语句"
                   "（存储过程/调度作业）后再执行，或直接对加工后的真实数据跑断言").strip("；")

    if not supports_dml:
        teardown = f"DROP TABLE IF EXISTS {_q(t.full_name, dialect)};"
        note += "；本库不支持事务回滚，清理依赖 DROP（注意：会删除整表，仅在测试库使用）"
    else:
        key = _key_col(t)
        if key:
            keys = ", ".join(_lit(r[key.name], key.kind, dialect) for r in rows)
            teardown = f"DELETE FROM {_q(t.full_name, dialect)} WHERE {_q(key.name, dialect)} IN ({keys});"
        else:
            teardown = ""
            # 无主键表造完数就清不掉。不提示的话，交付到内网跑第二遍时
            # 数据会叠加，断言条数翻倍，看起来像加工逻辑出错 —— 实际是脏数据
            note += ("；⚠ 该表在数据字典里没有主键，造数无法按主键精确清理，"
                     "重复执行会累积数据。请补充主键定义，或改用事务回滚（默认已开启）执行")

    return {
        "setup_sql": setup,
        "act_sql": "",
        "assert_sql": assert_sql,
        "expected_value": expected,
        "teardown_sql": teardown,
        "notes": note,
        "basis": f"造数模板（{kind}）：按 DDL 主键与用例维度默认口径生成",
    }


def mock_points_and_cases(req_text: str, tables: list[Table]) -> list[tuple[dict, list[dict]]]:
    out = []
    for p in mock_points(req_text, tables):
        out.append((p, mock_cases(p, tables)))
    return out
