"""四段流水线编排：需求 → 功能点 → 用例 → SQL → 执行。

为什么不把逻辑写进路由：
路由只该负责 HTTP，编排要能被脚本、测试、未来的定时任务直接调用。
另外这里集中做**输出归一化**——模型给的 dtu_type / assertion_kind / dimension
经常越出枚举（写中文、写近义词、写自造词），归一化后前端才能稳定分类统计。
"""
from __future__ import annotations

import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from difflib import SequenceMatcher

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import ddl as ddlmod
from . import dialect as diat
from . import knowledge, rules, slots, sqllex, tasks
from .config import settings
from . import mock_engine
from .labels import SCOPE_LABELS, label
from .llm import LLMClient, LLMError
from .models import FunctionPoint, ModelProfile, Project, SqlScript, TestCase
from .prompts import extract_points as p_points
from .prompts import gen_cases as p_cases
from .prompts import gen_sql as p_sql
from .tolerance import Tolerance, default_for as tol_default_for, parse as parse_tol
from .writing import tidy


@dataclass
class StepResult:
    ok: bool = True
    message: str = ""
    count: int = 0
    warnings: list[str] = field(default_factory=list)
    # 依据审计的硬错误数。>0 时项目状态进入 needs_review，不允许被当成"已完成"。
    integrity_errors: int = 0


# 读超时/连接抖动是瞬时错误，重试大概率成功；一次超时就放弃会白白丢用例 SQL。
# 只重试这类错误，业务错误（JSON 解析失败、截断）不重试，避免掩盖真问题。
_TRANSIENT_KEYS = ("timed out", "timeout", "connection", "reset", "temporarily", "unavailable")


def _cache_notice(client) -> str | None:
    n = getattr(client, "cache_hits", 0)
    if not n:
        return None
    return (f"本次有 {n} 次模型响应来自缓存（DG_LLM_CACHE），"
            "结果不代表模型本次现场输出；稳定性验证请关闭缓存后重跑")


def _chat_json_retry(client: LLMClient, system: str, user: str, tries: int = 3,
                     deadline: float | None = None,
                     temperature: float = 0.0) -> dict:
    last: LLMError | None = None
    for i in range(tries):
        if deadline is not None and time.monotonic() > deadline:
            raise LLMError(
                f"生成超时：本阶段已超过 {settings.gen_deadline} 秒预算，已停止重试；"
                "请把需求拆小或调大 DG_GEN_DEADLINE")
        try:
            return client.chat_json(system, user, temperature=temperature)
        except LLMError as e:
            last = e
            if not any(k in str(e).lower() for k in _TRANSIENT_KEYS):
                raise
            if i < tries - 1:      # 最后一次失败后不再空睡，直接抛出
                time.sleep(1.5 * (i + 1))
    raise last  # type: ignore[misc]


# ---------------------------------------------------------------- 归一化
_DTU_ALIASES = {
    "清洗": "clean", "clean": "clean", "cleaning": "clean", "标准化": "clean", "转换": "clean",
    "去重": "dedup", "dedup": "dedup", "deduplicate": "dedup", "unique": "dedup", "排重": "dedup",
    "关联": "join", "join": "join", "补全": "join", "整合": "join", "merge": "join",
    "汇总": "aggregate", "aggregate": "aggregate", "聚合": "aggregate", "sum": "aggregate",
    "过滤": "filter", "filter": "filter", "剔除": "filter",
    "衍生": "derive", "derive": "derive", "计算": "derive", "派生": "derive",
    "拉链": "scd", "scd": "scd", "scd2": "scd", "历史": "scd", "版本": "scd",
    "质量": "quality", "quality": "quality", "校验": "quality", "检查": "quality",
    "装载": "load", "load": "load", "入库": "load", "同步": "load",
}

_KIND_ALIASES = {
    "count": "count", "条数": "count", "数量": "count", "行数": "count",
    "unique": "unique", "唯一": "unique", "唯一性": "unique",
    "not_null": "not_null", "非空": "not_null", "空值": "not_null",
    "reconcile": "reconcile", "勾稽": "reconcile", "对账": "reconcile", "核对": "reconcile",
    "domain": "domain", "值域": "domain", "枚举": "domain",
    "compare": "compare", "比对": "compare", "一致": "compare",
    "idempotent": "idempotent", "幂等": "idempotent",
    "numeric": "numeric", "精度": "numeric", "数值": "numeric",
    "timeliness": "timeliness", "时效": "timeliness", "时序": "timeliness", "日期": "timeliness",
    # 只读核查专有：加工完整性。漏了这条映射就会退化成 count，
    # 断言跟着变成"条数应为 N"，而只读模式下压根不知道该是 N
    "coverage": "coverage", "完整性": "coverage", "覆盖": "coverage",
}

# 期望值来源。默认落到 model_inferred —— 没说清来源的，一律当成推断，
# 这是保守方向：宁可多标几个"需确认"，也不要让推断值冒充需求规定。
_BASIS_ALIASES = {
    "derived_from_data": "derived_from_data", "造数": "derived_from_data", "data": "derived_from_data",
    "from_requirement": "from_requirement", "需求": "from_requirement", "requirement": "from_requirement",
    "from_rules": "from_rules", "约束": "from_rules", "rules": "from_rules",
    "from_dictionary": "from_dictionary", "字典": "from_dictionary", "dictionary": "from_dictionary",
    "model_inferred": "model_inferred", "推断": "model_inferred", "inferred": "model_inferred",
}

_DIM_ALIASES = {
    "normal": "normal", "正常": "normal", "正向": "normal",
    "boundary": "boundary", "边界": "boundary", "边界值": "boundary",
    "exception": "exception", "异常": "exception", "脏数据": "exception",
    "reconcile": "reconcile", "勾稽": "reconcile", "对账": "reconcile",
    "idempotent": "idempotent", "幂等": "idempotent",
    "timeliness": "timeliness", "时效": "timeliness", "时序": "timeliness",
    "numeric": "numeric", "精度": "numeric",
    # 只读核查维度
    "not_null": "not_null", "非空": "not_null",
    "unique": "unique", "唯一": "unique", "唯一性": "unique",
    "domain": "domain", "值域": "domain", "码值": "domain",
    "coverage": "coverage", "完整性": "coverage", "覆盖": "coverage",
    "post_filter": "post_filter", "过滤后": "post_filter", "过滤结果": "post_filter",
    "direction": "direction", "打标方向": "direction", "方向一致": "direction",
}


_ASCII_KEY_RE = re.compile(r"^[a-z][a-z0-9_]*$")


def _alias(value: str, table: dict[str, str], default: str) -> str:
    """把模型/人工写的近义词收敛到封闭枚举。

    匹配顺序：精确 → 最长包含 → 位置更靠后（"先清洗后去重"应归为去重）。
    英文键要求字母边界：否则 download 会命中 load、consume 会命中 sum、
    data_dictionary 会命中 data 而不是 dictionary。
    """
    v = (value or "").strip().lower()
    if not v:
        return default
    if v in table:
        return table[v]

    hits: list[tuple[int, int, str]] = []
    for k, out in table.items():
        if not k:
            continue
        idx = v.find(k)
        if idx < 0:
            continue
        if _ASCII_KEY_RE.match(k):
            # 只把"字母"当作词内字符：下划线/连字符允许作为分隔（from_data_dictionary）
            if not re.search(rf"(?<![a-z]){re.escape(k)}(?![a-z])", v):
                continue
        hits.append((len(k), idx, out))
    if hits:
        hits.sort(reverse=True)   # 长度优先，其次出现位置靠后
        return hits[0][2]
    return default


def _norm_table_name(name: str) -> str:
    return (name or "").strip().strip('"`[]').upper()


def ensure_default_model(db: Session, project: Project) -> None:
    """项目还没选模型时，自动挂上模型库里的默认模型。

    模型是全局配置，用户把某个模型设为默认，意思就是"以后都用它"。
    新建项目已经会继承默认，但老项目会停在"未配置"上 —— 每次打开都要手动点一次，
    和"配一次不用再配"是矛盾的。

    两种情况不覆盖：
      · 项目已经选了模型
      · 项目自己填了 llm_base_url（模型库之前的历史配置，尊重原样）
    """
    if project.model_profile_id:
        return
    if (project.llm_base_url or "").strip():
        return

    d = db.scalars(
        select(ModelProfile).where(ModelProfile.is_default.is_(True))
    ).first()
    if d is not None:
        project.model_profile_id = d.id
        db.flush()


def build_client(project: Project) -> LLMClient:
    """解析这个项目该用哪个模型。

    优先级（从高到低）：
      1. 项目选中的全局模型配置（model_profile）—— 常态路径，配一次各项目共用
      2. 项目内自己的 llm_* 字段 —— 老数据兼容，没迁到模型库的项目仍能跑
      3. 环境变量里的全局配置 —— 容器化部署时由平台注入的兜底

    为什么按这个顺序：模型库是用户显式选择的结果，最该被尊重；
    项目内字段是历史遗留；环境变量是运维兜底，不该盖过用户的选择。
    """
    from .config import secret_box

    prof = getattr(project, "model_profile", None)
    if prof is not None:
        return LLMClient(
            mode=prof.mode or None,
            base_url=(prof.base_url or "").strip() or None,
            api_key=secret_box.decrypt(prof.api_key_enc or "") or None,
            model=(prof.model or "").strip() or None,
        )

    api_key = secret_box.decrypt(project.llm_api_key_enc or "")
    return LLMClient(
        mode=project.llm_mode or None,
        base_url=(project.llm_base_url or "").strip() or None,
        api_key=api_key or None,
        model=(project.llm_model or "").strip() or None,
    )


#: 需求正文里出现的表名候选。只认带分层前缀的命名 —— 裸词（如 CUST）
#: 太容易误判成表名，会把正常描述当成表引用
_REQ_TABLE_RE = re.compile(
    r"\b((?:ODS|DWD|DWS|DWB|ADM|IDM|FDM|DIM|TMP|APP|ADS)_[A-Za-z0-9_]{2,})\b",
    re.IGNORECASE,
)


def check_input_consistency(project: Project, tables: list) -> list[str]:
    """需求与表结构是不是同一批东西。

    真实踩过：需求正文说的是 ODS_ACCT，表结构却换成了另一批 FDM/IDM 表，
    工具照样生成了 6 个功能点、7 条用例，目标表全指向不相干的表 —— 全程没有报错。
    这种"输入错配"生成出来的东西比不生成更危险：看起来完整，实际上全是错的。
    """
    req = project.req_text or ""
    cand = {m.group(1).upper() for m in _REQ_TABLE_RE.finditer(req)}
    if not cand:
        return []
    have = {t.name.upper() for t in tables}
    if not have:
        return ["⚠ 表结构为空，但需求里提到了表："
                + "、".join(sorted(cand)[:5]) + "。请先补充数据字典"]
    hit = cand & have
    if hit:
        return []
    return [
        "⚠ 需求里提到的表（" + "、".join(sorted(cand)[:5]) + "）"
        "在表结构里一个都找不到，两者可能不是同一批材料。"
        "请核对「需求与表结构」页的内容后再生成 —— 否则功能点和用例会指向错误的表。"
    ]


def _tables(project: Project) -> list[ddlmod.Table]:
    return ddlmod.parse_ddl(project.ddl_text or "")


def _known_names(tables: list[ddlmod.Table]) -> set[str]:
    s: set[str] = set()
    for t in tables:
        s.add(t.name.upper())
        s.add(t.full_name.upper())
    return s


def _canon_table(name: str, known: set[str]) -> str:
    """把模型给的表名对齐到 DDL 原名。

    模型很爱自作主张加 schema 前缀（DDL 写 FDM_DEMO_AGMT_...，它输出 FDM.FDM_DEMO_AGMT_...；
    目标表甚至会拼一个环境 schema）。如果去掉前缀后能在 DDL 里找到，就按 DDL 原名存，
    否则 SQL 阶段会拿一个不存在的表名去生成，执行必挂。
    只有"原样找不到、去前缀后找得到"才改，避免误伤 DDL 里真实存在的多 schema 同名表。
    """
    if not name:
        return ""
    upper = name.upper()
    if not known or upper in known:
        return upper
    bare = upper.rsplit(".", 1)[-1]
    if bare in known:
        return bare
    return upper


# ---------------------------------------------------------------- 拆点归一化
#: 需求里没有这些动作时，装载/写入只是打标点内部的落表步骤，不应单独拆成 load 点。
_METRIC_CODE_RE = re.compile(r"指标英文名[称]*\s*[：:]\s*([A-Za-z][A-Za-z0-9_]{3,})")


def _table_key(name: str) -> str:
    return _norm_table_name(name).rsplit(".", 1)[-1]


def _point_source_keys(rp: dict) -> set[str]:
    return {_table_key(x) for x in (rp.get("source_tables") or []) if x}


def _metric_codes(text: str) -> set[str]:
    return {m.group(1).upper() for m in _METRIC_CODE_RE.finditer(text or "")}


def _has_write_evidence(quote: str) -> bool:
    return any(k in (quote or "") for k in rules.LOAD_EVIDENCE)


#: 需求里明确要求"去重/唯一/重复/主键/一行一客"的口径。
#: unique 用例是否生成由这段文本决定，而不是由模型这次写没写 hint 决定。
_DEDUP_TEXT_RE = re.compile(
    r"去重|唯一|重复|主键|一行一客|一客一行|distinct|dedup|unique", re.I)


def _canonical_hints(dtu: str, hints: list[str], text: str) -> tuple[list[str], bool]:
    """把模型给的断言提示收敛成覆盖规则。

    只处理 derive：需求里明确写去重的点补 unique，没写的一律去掉 unique。
    aggregate 的 unique 由维度计划固定提供，不依赖 hint；其他类型不参与。
    返回 (hints, 是否发生变化)。
    """
    out: list[str] = []
    for h in hints or []:
        h = _alias(h, _KIND_ALIASES, "")
        if h and h not in out:
            out.append(h)
    changed = False
    if dtu == "derive":
        need = bool(_DEDUP_TEXT_RE.search(text or ""))
        has = "unique" in out
        if need and not has:
            # unique 必须保留在前 4 个里：hints 会截断到 4 项，
            # 追加到末尾会被截掉，等于规则没生效
            out = (["unique"] + out)[:4]
            changed = True
        elif not need and has:
            out.remove("unique")
            changed = True
    if not out:
        out = ["count"]
    return out[:4], changed


def _add_unique_hint(rp: dict) -> None:
    hints = [h for h in (rp.get("assertion_hints") or []) if h]
    if not any(_alias(h, _KIND_ALIASES, "") == "unique" for h in hints):
        hints = (["unique"] + hints)[:4]
    rp["assertion_hints"] = hints[:4]


def _unique_point_name(base: str, used: set[str]) -> str:
    name = tidy(base)[:200] or "未命名功能点"
    i = 2
    while name in used:
        name = f"{name[:190]}{i}"
        i += 1
    used.add(name)
    return name


def _chinese_table_hint(req: str, table: str) -> str:
    """从需求里的「来源模型表英文…；来源模型表中文：…」反查中文表名。

    同一句「按客户编号去重统计，存在记录则标记为是」在需求里会出现多次，
    只按引文定位会串到别的指标上，必须再用表名消歧。
    """
    bare = _table_key(table)
    if not bare:
        return ""
    m = re.search(
        rf"来源模型表英文[^：:\n]*[：:]\s*{re.escape(bare)}\s*[；;]\s*"
        rf"来源模型表中文[：:]\s*([^；;\n]+)",
        req or "", re.I,
    )
    if not m:
        m = re.search(
            rf"{re.escape(bare)}[^\n]*?来源模型表中文[：:]\s*([^；;\n]+)",
            req or "", re.I,
        )
    return tidy(m.group(1)) if m else ""


def _date_quote_near(req: str, quote: str, cn_hint: str = "") -> str:
    """在功能点引文附近找「取 etl_Date 为统计当日」的原文。

    去重点的引文通常只有「按客户编号去重统计…」，日期过滤在它前面；
    直接拿引文做 filter 点的 source_quote 会缺依据，需要把前一句一起摘出来。
    """
    quote = (quote or "").strip()
    if not quote:
        return ""
    found: list[str] = []
    # 模型引用时经常改大小写（需求写 etl_date，它写成 etl_Date），
    # 精确匹配会找不到，去重转过滤就退化成「模型漏拆」。
    for m in re.finditer(re.escape(quote), req or "", re.I):
        # 每个指标是一行，先在当前行里找日期过滤，避免串到上一行指标。
        line_start = req.rfind("\n", 0, m.start()) + 1
        line_end = req.find("\n", m.end())
        if line_end < 0:
            line_end = len(req)
        window = req[line_start:line_end]
        win_start = line_start
        rel_start, rel_end = m.start() - line_start, m.end() - line_start
        cands = list(rules.DATE_FILTER_RE.finditer(window))
        if not cands:
            # 引文跨行或日期写在上一行时，退回引文前的窗口。
            win_start = max(0, m.start() - 320)
            window = req[win_start:m.end()]
            rel_start, rel_end = m.start() - win_start, m.end() - win_start
            cands = list(rules.DATE_FILTER_RE.finditer(window))
        if cn_hint and cn_hint not in window:
            continue
        # 同一行里也可能有多个日期短语，取离引文最近的一个。
        chosen = None
        for cand in sorted(cands, key=lambda c: 0 if rel_start <= c.start() and c.end() <= rel_end
                           else min(abs(c.start() - rel_end), abs(rel_start - c.end()))):
            near = window[max(0, cand.start() - 80):min(len(window), cand.end() + 80)]
            if cn_hint and cn_hint not in near:
                continue
            chosen = cand
            break
        if chosen is None:
            continue
        q_start = win_start + chosen.start()
        # 把前面的《表名》带上，引文能单独说明说的是哪张表
        prefix = req[max(0, q_start - 120):q_start]
        k = prefix.rfind("《")
        if k >= 0 and "；" not in prefix[k:] and "\n" not in prefix[k:]:
            q_start = max(0, q_start - 120) + k
        q = req[q_start:win_start + chosen.end()]
        if q and q not in found:
            found.append(q)
    if not found:
        return ""
    if cn_hint:
        for q in found:
            if cn_hint in q:
                return q
    return found[0]


def _matching_derive(dedup: dict, derives: list[dict]) -> dict | None:
    src = _point_source_keys(dedup)
    if not src:
        return None
    cands = [p for p in derives if src & _point_source_keys(p)]
    if not cands:
        return None
    codes = _metric_codes(
        (dedup.get("logic_summary") or "") + "\n" + (dedup.get("source_quote") or "")
    )
    if codes:
        exact = [
            p for p in cands
            if codes & _metric_codes(
                (p.get("logic_summary") or "") + "\n" + (p.get("source_quote") or "")
            )
        ]
        if exact:
            return exact[0]
    if len(cands) == 1:
        return cands[0]
    tgt = _table_key(dedup.get("target_table") or "")
    if tgt:
        exact = [p for p in cands if _table_key(p.get("target_table") or "") == tgt]
        if len(exact) == 1:
            return exact[0]
    return None


def _filter_point_from_dedup(rp: dict, date_quote: str, cn_hint: str) -> dict:
    src = list(rp.get("source_tables") or [])
    table = src[0] if src else ""
    label = cn_hint or table or "源表"
    if cn_hint:
        name = f"{cn_hint}按统计日期筛选"
    else:
        raw = rp.get("name") or ""
        name = re.sub(r"按.*?去重", "按统计日期筛选", raw)
        if name == raw:
            name = f"{table}按统计日期筛选" if table else "统计日期过滤"
    module = (rp.get("module") or "").strip()
    new_module = re.sub(r"去重|清洗|打标|汇总|衍生", "过滤", module) if module else ""
    if not new_module:
        new_module = "数据加工/过滤"
    elif "/" in module and new_module == module:
        new_module = module.split("/")[0] + "/过滤"
    return {
        "name": tidy(name)[:200],
        "module": new_module[:200],
        "dtu_type": "filter",
        "source_tables": src,
        "target_table": "",
        "logic_summary": f"从 {label} 读取 ETL_DATE 等于数据统计当日的记录，其余日期剔除。",
        "assertion_hints": ["count"],
        "priority": rp.get("priority") or "P1",
        "source_quote": (date_quote or "")[:500],
    }


def _point_text(p: dict) -> str:
    return " ".join(str(p.get(k) or "") for k in ("name", "logic_summary", "source_quote"))


def _quote_span(req: str, quote: str) -> tuple[int, int] | None:
    q = (quote or "").strip()
    if not q or not req:
        return None
    pos = req.lower().find(q.lower())
    return (pos, pos + len(q)) if pos >= 0 else None


def _merge_quote_text(req: str, quotes: list[str]) -> str:
    """把同一需求行上的多段引文合并成一段原文。

    直接 "A；B" 拼接会造出原文里不存在的句子，审计会判 FAKE_QUOTE；
    这里取所有引文在原文中的最小起点到最大终点，结果仍是原文子串。
    """
    cleaned = [q.strip() for q in quotes if (q or "").strip()]
    spans = [_quote_span(req, q) for q in cleaned]
    if not cleaned or any(sp is None for sp in spans):
        return max(cleaned, key=len) if cleaned else ""
    lines = {req.count("\n", 0, sp[0]) for sp in spans}
    if len(lines) != 1:
        return max(cleaned, key=len)
    return req[min(sp[0] for sp in spans):max(sp[1] for sp in spans)].strip()[:500]


def _merge_filter_group(group: list[dict], req: str, warnings: list[str]) -> dict:
    base = next((p for p in group if rules.DATE_FILTER_RE.search(_point_text(p))), group[0])
    merged = dict(base)
    merged["dtu_type"] = "filter"

    logic: list[str] = []
    for p in group:
        text = tidy(p.get("logic_summary") or "")
        if text and text not in logic:
            logic.append(text)
    merged["logic_summary"] = "；".join(logic)

    tables: list[str] = []
    for p in group:
        for t in (p.get("source_tables") or []):
            if t and t not in tables:
                tables.append(t)
    merged["source_tables"] = tables
    merged["source_quote"] = _merge_quote_text(
        req, [p.get("source_quote") or "" for p in group]) or (base.get("source_quote") or "")

    hints: list[str] = []
    for p in group:
        for h in (p.get("assertion_hints") or []):
            h = _alias(h, _KIND_ALIASES, "")
            if h and h not in hints:
                hints.append(h)
    merged["assertion_hints"] = hints[:4] or ["count"]
    rank = {"P0": 0, "P1": 1, "P2": 2}
    merged["priority"] = min(
        (str(p.get("priority") or "P1").upper() for p in group),
        key=lambda x: rank.get(x, 9))
    if not (merged.get("target_table") or "").strip():
        merged["target_table"] = next(
            (p.get("target_table") for p in group if (p.get("target_table") or "").strip()), "")

    names = "」「".join(tidy(p.get("name") or "")[:24] for p in group)
    warnings.append(
        f"同一需求行/同一源表的 {len(group)} 个过滤点已合并为「{merged.get('name', '')}」："
        f"「{names}」；避免模型这次拆分、下次合并导致功能点数量波动"
    )
    return merged


def _merge_filter_points(points: list[dict], req: str,
                         warnings: list[str]) -> list[dict]:
    """同表 + 同需求行的多个 filter 点合并为一个。

    模型有时把"统计日期"和"对公/额度状态"拆成两个 filter 点，有时合成一个。
    粒度过点会让功能点数与用例数随模型波动，这里统一为「一个需求行一个 filter 点」；
    日期口径仍保留在合并后的逻辑与引文中（引文取原文区间，不拼接）。
    """
    groups: dict[tuple[tuple[str, ...], int], list[int]] = {}
    for i, p in enumerate(points):
        if _alias(p.get("dtu_type") or "", _DTU_ALIASES, "") != "filter":
            continue
        keys = tuple(sorted(_point_source_keys(p)))
        if not keys:
            continue
        span = _quote_span(req, p.get("source_quote") or "")
        if span is None:
            continue
        groups.setdefault((keys, req.count("\n", 0, span[0])), []).append(i)

    group_of: dict[int, tuple] = {}
    for g, idxs in groups.items():
        if len(idxs) > 1:
            for i in idxs:
                group_of[i] = g
    if not group_of:
        return points

    out: list[dict] = []
    emitted: set[tuple] = set()
    for i, p in enumerate(points):
        g = group_of.get(i)
        if g is None:
            out.append(p)
            continue
        if g in emitted:
            continue
        emitted.add(g)
        out.append(_merge_filter_group([points[j] for j in groups[g]], req, warnings))
    return out


def _ensure_date_filters(points: list[dict], req: str, known: set[str],
                         warnings: list[str]) -> list[dict]:
    """模型偶尔会把日期过滤和去重二选一。这里按需求原文补回过滤点。

    只在同一张源表还没有 filter 点时补，避免重复拆点；补点的引文也必须是原文子串。
    """
    existing = {
        k for p in points
        if _alias(p.get("dtu_type") or "", _DTU_ALIASES, "") == "filter"
        for k in _point_source_keys(p)
    }
    used_names = {p.get("name") for p in points}
    out: list[dict] = []
    for p in points:
        dtu = _alias(p.get("dtu_type") or "", _DTU_ALIASES, "")
        if dtu not in ("derive", "aggregate"):
            out.append(p)
            continue
        src_keys = _point_source_keys(p)
        if not src_keys or (src_keys & existing):
            out.append(p)
            continue
        table = next(
            (x for x in (p.get("source_tables") or []) if not known or _table_key(x) in known),
            "",
        )
        if not table:
            out.append(p)
            continue
        cn = _chinese_table_hint(req, table)
        quote = _date_quote_near(req, p.get("source_quote") or "", cn)
        if not quote:
            out.append(p)
            continue
        fp = _filter_point_from_dedup(p, quote, cn)
        fp["name"] = _unique_point_name(fp["name"], used_names)
        out.append(fp)
        out.append(p)
        existing |= _point_source_keys(fp)
        warnings.append(
            f"模型漏拆了「{fp['name']}」：已按需求里的统计日期口径补回过滤点"
        )
    return out


def _normalize_raw_points(raw_points: list[dict], req: str, known: set[str],
                          warnings: list[str]) -> list[dict]:
    """把模型拆出来的点收敛到「过滤 + 打标」的稳定粒度。

    三类多拆要在这里挡住：
      1. 没有写入/落表依据的 load 点（只是结果表元数据）
      2. 把去重当独立变换（它属于打标点内部的步骤）
      3. 为了去重把统计日期过滤点挤掉（日期过滤必须保留）
    """
    points: list[dict] = []
    for rp in raw_points:
        if not isinstance(rp, dict):
            continue
        rp = dict(rp)
        dtu = _alias(rp.get("dtu_type") or "", _DTU_ALIASES, "derive")
        if dtu == "load" and not _has_write_evidence(rp.get("source_quote") or ""):
            name = tidy(rp.get("name") or "")[:40]
            warnings.append(
                f"已剔除推断出的装载点「{name}」：依据引用里没有写入/落表/装载描述"
            )
            continue
        rp["dtu_type"] = dtu
        points.append(rp)

    derives = [p for p in points if p["dtu_type"] == "derive"]
    filters = [p for p in points if p["dtu_type"] == "filter"]
    filter_keys = set().union(*(_point_source_keys(p) for p in filters)) if filters else set()
    used_names = {p.get("name") for p in points}
    out: list[dict] = []
    for rp in points:
        if rp["dtu_type"] != "dedup":
            out.append(rp)
            continue
        name = tidy(rp.get("name") or "")[:40]
        match = _matching_derive(rp, derives)
        if match is None:
            out.append(rp)
            warnings.append(f"去重点「{name}」未找到对应的打标点，已保留，请人工确认")
            continue

        _add_unique_hint(match)
        src_keys = _point_source_keys(rp)
        table = next(
            (x for x in (rp.get("source_tables") or []) if not known or _table_key(x) in known),
            "",
        )
        cn = _chinese_table_hint(req, table) if table else ""
        date_quote = _date_quote_near(req, rp.get("source_quote") or "", cn) if table else ""
        target_name = tidy(match.get("name") or "")[:40]

        if date_quote and src_keys and not (src_keys & filter_keys):
            fp = _filter_point_from_dedup(rp, date_quote, cn)
            fp["name"] = _unique_point_name(fp["name"], used_names)
            out.append(fp)
            filter_keys |= _point_source_keys(fp)
            warnings.append(
                f"「{name}」已并入「{target_name}」的唯一性核查；"
                f"原去重点改为统计日期过滤点「{fp['name']}」"
            )
        else:
            warnings.append(
                f"「{name}」已并入「{target_name}」的唯一性核查，不再单独成点"
            )

    out = _merge_filter_points(out, req, warnings)
    return _ensure_date_filters(out, req, known, warnings)


def _candidate_targets(fp: FunctionPoint | None, tables: list[ddlmod.Table]) -> list[str]:
    if fp is None or (fp.target_table or "").strip():
        return []
    return ddlmod.candidate_target_tables(
        tables, fp.source_tables or [], fp.dtu_type or ""
    )


def _point_context(
    project: Project, fp: FunctionPoint, tables: list[ddlmod.Table],
    dict_ctx: str = "", slot: str = "",
) -> tuple[str, list[str]]:
    """给生成环节的表结构上下文。

    目标表为空时不能只发源表 DDL：模型看不到结果表，就只能写源表体检，
    打标方向永远验不到。候选表只作为上下文提示，不写回 target_table。
    dict_ctx 为跨项目字典补充（在主线程预先算好，避免工作线程碰 Session）。
    rule.code_valid 槽位要拿码值字典表核对码值，而字典表常不在功能点自己的
    源表里（如标准层的码值转换表），这里把本项目其余表的 DDL 一并带上。
    """
    names = [n for n in ([fp.target_table] + list(fp.source_tables or [])) if n]
    ctx = (
        ddlmod.extract_for(project.ddl_text or "", names, max_chars=20000)
        if names else (project.ddl_text or "")
    )
    cands = _candidate_targets(fp, tables)
    if cands:
        cand_ctx = ddlmod.extract_for(project.ddl_text or "", cands, max_chars=20000)
        if cand_ctx and cand_ctx not in ctx:
            ctx = (ctx + "\n\n" + cand_ctx).strip()
    if dict_ctx:
        ctx = (ctx + "\n\n" + dict_ctx).strip()
    if slot == "rule.code_valid":
        have = {n.rsplit(".", 1)[-1].upper() for n in names}
        more = [t.full_name for t in tables if t.name.upper() not in have]
        if more:
            extra = ddlmod.extract_for(project.ddl_text or "", more, max_chars=12000)
            if extra:
                ctx = (ctx + "\n\n【本项目其余表 DDL（码值字典核对可能需要）】\n"
                       + extra).strip()
    return ctx, cands


def _dict_context(db: Session, project: Project, tables: list[ddlmod.Table]) -> str:
    """汇总全部功能点引用到的表，一次性算出字典补充上下文。"""
    names: list[str] = []
    for fp in project.points:
        names.extend([fp.target_table] + list(fp.source_tables or []))
        names.extend(_candidate_targets(fp, tables))
    return knowledge.supplement_context(db, tables, [n for n in names if n])


# ---------------------------------------------------------------- 1. 功能点
#: 拆功能点是唯一"整篇需求一次写完"的环节，输出最长。
#: 推理模型会先花数千 token 思考，默认 8000 会在 JSON 写到一半时截断；
#: 实测 15 个功能点约需 8.5k completion token，留足余量给到 16000。
_EXTRACT_MAX_TOKENS = 16000


def extract_points(db: Session, project: Project, *, replace: bool = True) -> StepResult:
    req = (project.req_text or "").strip()
    ddl_raw = (project.ddl_text or "").strip()
    if not req and not ddl_raw:
        return StepResult(ok=False, message="需求原文为空")
    if not req:
        req = f"未提供独立需求正文，请基于以下表结构（DDL）拆分对应的数据入库与治理校验功能点：\n{ddl_raw[:6000]}"
    tasks.report(5, "提取功能点：解析需求与 DDL")

    ensure_default_model(db, project)
    tables = _tables(project)
    known = _known_names(tables)
    client = build_client(project)
    warnings: list[str] = check_input_consistency(project, tables)

    if client.is_mock:
        raw_points = mock_engine.mock_points(req, tables)
        mode = "mock"
    else:
        # 需求可能很长，但这是唯一必须全文送的环节（功能点要从整篇里拆）
        system, user = p_points.build(req[:20000], project.ddl_text or "", project.rule_notes or "")
        try:
            # 拆点必须可复现：同一份需求不能因为采样不同，这次 16 个点、下次 17 个点
            data = client.chat_json(system, user, max_tokens=_EXTRACT_MAX_TOKENS,
                                    temperature=0)
            if client.used_no_thinking:
                warnings.append(
                    "模型输出曾超出预算，已关闭深度思考后重试；"
                    "本次功能点可能不如完整思考全面，请复核是否有遗漏。"
                )
        except LLMError as e:
            return StepResult(ok=False, message=f"模型调用失败：{e}")
        raw_points = data.get("points") or []
        mode = "llm"

    if mode == "llm" and raw_points:
        raw_points = _normalize_raw_points(raw_points, req, known, warnings)
    if not raw_points:
        return StepResult(ok=False, message="未拆出功能点：需求里没有可识别的数据加工描述")

    if replace:
        for p in list(project.points):
            db.delete(p)
        db.flush()

    created = 0
    hint_changed: list[str] = []
    for i, rp in enumerate(raw_points, start=1):
        name = tidy(rp.get("name") or "")
        if not name:
            continue
        src = [_canon_table(_norm_table_name(x), known) for x in (rp.get("source_tables") or []) if x]
        tgt = _canon_table(_norm_table_name(rp.get("target_table") or ""), known)
        if known:
            bad = [x for x in src if x not in known]
            if bad:
                warnings.append(f"「{name}」引用了 DDL 中不存在的表：{', '.join(bad)}")
            if tgt and tgt not in known:
                warnings.append(f"「{name}」的目标表 {tgt} 不在 DDL 中，SQL 生成前需确认")
        dtu = _alias(rp.get("dtu_type", ""), _DTU_ALIASES, "derive")
        logic = tidy(rp.get("logic_summary") or "")
        quote = (rp.get("source_quote") or "")[:500]
        hints, changed = _canonical_hints(
            dtu, list(rp.get("assertion_hints") or []), f"{name} {logic} {quote}")
        if changed:
            hint_changed.append(name[:24])
        fp = FunctionPoint(
            project_id=project.id,
            seq=i,
            name=name[:200],
            module=tidy(rp.get("module") or "")[:200],
            dtu_type=dtu,
            source_tables=src,
            target_table=tgt,
            logic_summary=logic,
            assertion_hints=hints,
            priority=(rp.get("priority") or "P1").upper()[:4],
            source_quote=quote,
        )
        if fp.priority not in ("P0", "P1", "P2"):
            fp.priority = "P1"
        if not tgt and fp.dtu_type in ("derive", "aggregate", "load"):
            cands = ddlmod.candidate_target_tables(tables, src, fp.dtu_type)
            if cands:
                warnings.append(
                    f"「{name}」未识别到目标表；候选结果表：{'、'.join(cands)}，"
                    "生成用例时会带入上下文，请确认"
                )
        db.add(fp)
        created += 1

    notice = _cache_notice(client)
    if notice:
        warnings.insert(0, notice)
    if hint_changed:
        warnings.append(
            f"已按覆盖规则调整 {len(hint_changed)} 个功能点的断言提示（unique 仅由需求中的"
            f"去重/唯一口径决定）：{'、'.join(hint_changed[:8])}"
            + ("…" if len(hint_changed) > 8 else "")
        )
    project.status = "points"
    project.gen_warnings = warnings[:20]
    db.flush()
    # 同一 session 里刚 add 的点不会自动出现在 project.points 的缓存集合中，
    # 不 expire 的话下一步会看到"没有功能点"
    db.expire(project, ["points"])
    msg = f"{mode} 模式拆出 {created} 个功能点"
    return StepResult(ok=True, message=msg, count=created, warnings=warnings[:20])


# ---------------------------------------------------------------- 2. 用例
def _dims_for(fp: FunctionPoint, readonly: bool = False) -> list[str]:
    """选维度。只读模式下换成核查维度 —— 造数维度（normal/boundary/exception）
    在只读场景里没有意义：没有造数，"边界数据"就不存在。"""
    if readonly:
        plan = list(slots.READONLY_PLAN.get(fp.dtu_type) or ["not_null", "domain"])
        # 去重归一化后，唯一性核查会挂到打标点上；维度计划要跟着补 unique，
        # 否则「去重后保留一条」这条需求根本不会被验证。
        hints = {_alias(h, _KIND_ALIASES, "") for h in (fp.assertion_hints or [])}
        text = f"{fp.name or ''} {fp.logic_summary or ''} {fp.source_quote or ''}"
        need_unique = "unique" in hints or bool(_DEDUP_TEXT_RE.search(text))
        if (fp.dtu_type in ("derive", "aggregate") and need_unique
                and "unique" not in plan):
            plan.append("unique")
        return plan[:4]
    base = ["normal"]
    hints = [h for h in (fp.assertion_hints or []) if h]
    mapping = {
        "reconcile": "reconcile", "idempotent": "idempotent",
        "timeliness": "timeliness", "numeric": "numeric",
        "unique": "exception", "not_null": "boundary",
        "domain": "boundary", "compare": "exception", "count": "boundary",
    }
    for h in hints:
        d = mapping.get(h)
        if d and d not in base:
            base.append(d)
    return base[:4]


def _missing_dims(cases: list[dict], dims: list[str]) -> list[str]:
    got = {
        _alias((c.get("dimension") or "").strip(), _DIM_ALIASES, "")
        for c in cases if (c.get("title") or "").strip()
    }
    return [d for d in dims if d not in got]


def _merge_cases(base: list[dict], extra: list[dict]) -> list[dict]:
    """补生成的用例并回原结果，按标题+维度+断言去重。"""
    seen = {
        ((c.get("title") or "").strip(),
         (c.get("dimension") or "").strip(),
         (c.get("assertion_kind") or "").strip())
        for c in base
    }
    out = list(base)
    for c in extra:
        if not (c.get("title") or "").strip():
            continue
        key = ((c.get("title") or "").strip(),
               (c.get("dimension") or "").strip(),
               (c.get("assertion_kind") or "").strip())
        if key not in seen:
            seen.add(key)
            out.append(c)
    return out


_CASE_FIELD_RE = re.compile(r"\b([A-Za-z_][A-Za-z0-9_]{2,})\b")
_CASE_TEXT_NOISE = {
    "SELECT", "FROM", "WHERE", "AND", "OR", "NOT", "NULL", "IS", "IN", "AS", "ON",
    "LEFT", "RIGHT", "INNER", "OUTER", "FULL", "JOIN", "GROUP", "BY", "ORDER",
    "HAVING", "COUNT", "SUM", "AVG", "MIN", "MAX", "CASE", "WHEN", "THEN", "ELSE",
    "END", "DISTINCT", "WITH", "UNION", "ALL", "LIMIT", "OFFSET", "ASC", "DESC",
    "TRIM", "TO_NUMBER", "TO_CHAR", "TO_DATE", "COALESCE", "NVL", "ROUND", "ABS",
    "DIRECTION", "POST_FILTER", "NOT_NULL", "UNIQUE", "DOMAIN", "COVERAGE",
    "RECONCILE", "TIMELINESS", "NORMAL", "BOUNDARY", "EXCEPTION", "IDEMPOTENT",
    "NUMERIC", "INDEX", "ETL", "DATA", "DATE", "SQL",
}
_TABLE_PREFIXES = ("ODS_", "DWD_", "DWS_", "DWB_", "DIM_", "FDM_", "IDM_",
                   "ADM_", "APP_", "ADS_")
_BASIS_RANK = {"from_requirement": 4, "from_rules": 3, "from_dictionary": 3,
               "derived_from_data": 2, "model_inferred": 1, "": 0}
_PRIORITY_RANK = {"P0": 2, "P1": 1, "P2": 0}


def _case_title_key(title: str) -> str:
    t = re.sub(r"[\s\u3000，,。.；;：:、（）()「」『』\"'`]+", "", title or "").lower()
    # 只削掉结尾的"条数为 0"，不要把 1000 这类数值的尾零也吃掉
    return re.sub(r"(的)?(条数|记录数|组数|数量|行数|条|个)?"
                  r"(应为|均为|为|等于)?(?<!\d)0+$", "", t)


def _case_fields(rc: dict) -> frozenset[str]:
    text = " ".join(str(rc.get(k) or "") for k in
                    ("title", "test_data_desc", "expected_desc"))
    names = {m.group(1).upper() for m in _CASE_FIELD_RE.finditer(text)}
    return frozenset(
        n for n in names
        if n not in _CASE_TEXT_NOISE and not n.startswith(_TABLE_PREFIXES)
    )


def _case_post_filter_focus(rc: dict) -> str:
    """post_filter 的两类用例不能合并：一类查过滤条件残留，一类查日期分区。"""
    terms = ("日期", "统计日", "统计当日", "数据日期", "批次日期", "etl_date", "data_dt")
    text = str(rc.get("title") or "").lower()
    if not any(t in text for t in terms):
        text = str(rc.get("expected_desc") or "").lower()
    return "date" if any(t in text for t in terms) else "condition"


def _case_duplicate(a: dict, b: dict) -> bool:
    ta, tb = _case_title_key(str(a.get("title") or "")), \
        _case_title_key(str(b.get("title") or ""))
    if not ta or not tb:
        return False
    fa, fb = _case_fields(a), _case_fields(b)
    fj = len(fa & fb) / len(fa | fb) if (fa or fb) else 1.0
    if ta == tb:
        # 标题一样但字段集差得多，可能是两条互补用例，不合并
        return not fa or not fb or fj >= 0.8
    sim = SequenceMatcher(None, ta, tb).ratio()
    if sim >= 0.93 and fj >= 0.8:
        return True
    return fa == fb and sim >= 0.86


def _case_score(rc: dict) -> tuple:
    basis = _alias(str(rc.get("value_basis") or ""), _BASIS_ALIASES, "")
    prio = str(rc.get("priority") or "P1").upper()
    return (
        _BASIS_RANK.get(basis, 0),
        _PRIORITY_RANK.get(prio, 0),
        len(str(rc.get("expected_desc") or "")) + len(str(rc.get("test_data_desc") or "")),
    )


def _fill_case_blanks(keep: dict, drop: dict) -> None:
    for k in ("precondition", "test_data_desc", "expected_desc", "expected_value"):
        if not str(keep.get(k) or "").strip() and str(drop.get(k) or "").strip():
            keep[k] = drop[k]


def _dedupe_cases(cases: list[dict]) -> tuple[list[dict], int]:
    """合并同一功能点内的重复用例。

    direction 是双向核查（源表有/无），任意一条单独看都只验半边，必须成对保留；
    post_filter 的过滤条件用例和日期分区用例也是两种缺陷，不能按标题相似度合并。
    """
    out: list[dict] = []
    merged = 0
    for rc in cases:
        if not isinstance(rc, dict):
            continue
        title = str(rc.get("title") or "").strip()
        if not title:
            out.append(rc)
            continue
        dim = _alias(str(rc.get("dimension") or ""), _DIM_ALIASES, "")
        kind = _alias(str(rc.get("assertion_kind") or ""), _KIND_ALIASES, "")
        if dim == "direction":
            out.append(rc)
            continue
        focus = _case_post_filter_focus(rc) if dim == "post_filter" else ""
        exp = str(rc.get("expected_value") or "").strip()

        hit = None
        for i, kept in enumerate(out):
            if not isinstance(kept, dict) or not str(kept.get("title") or "").strip():
                continue
            kdim = _alias(str(kept.get("dimension") or ""), _DIM_ALIASES, "")
            kkind = _alias(str(kept.get("assertion_kind") or ""), _KIND_ALIASES, "")
            if kdim != dim or kkind != kind:
                continue
            # 期望值不同的两条不能悄悄合并，否则会掩盖口径冲突
            if str(kept.get("expected_value") or "").strip() != exp:
                continue
            kfocus = _case_post_filter_focus(kept) if dim == "post_filter" else ""
            if kfocus != focus:
                continue
            if _case_duplicate(kept, rc):
                hit = i
                break
        if hit is None:
            out.append(rc)
            continue

        old = out[hit]
        better = rc if _case_score(rc) > _case_score(old) else old
        other = old if better is rc else rc
        _fill_case_blanks(better, other)
        out[hit] = better
        merged += 1
    return out, merged


_DIR_MISSING_RE = re.compile(r"源表有|未标记|未打标|漏标|缺失|应标记", re.I)
_DIR_ORPHAN_RE = re.compile(r"源表无|多标|不应|不该|凭空|反向|已标记", re.I)
_DATE_TITLE_RE = re.compile(r"当日|日期|切片|分区|etl", re.I)
_COND_TITLE_RE = re.compile(r"条件|状态|类型|代码|过滤后|且", re.I)


def _slot_for_case(case: dict, slot_list: list, taken: set[str]) -> str | None:
    keys = {s.key for s in slot_list}
    raw = str(case.get("slot") or "").strip()
    if raw in keys and raw not in taken:
        return raw
    dim = _alias(str(case.get("dimension") or ""), _DIM_ALIASES, "")
    same_dim = [s for s in slot_list if s.dimension == dim]
    cands = [s for s in same_dim if s.key not in taken]
    if not cands:
        # 单槽位维度（domain/not_null/unique 等）出现重复用例时允许合并；
        # direction/post_filter 有多槽位，满了之后的额外用例无法判断归属，丢弃。
        return same_dim[0].key if len(same_dim) == 1 else None
    if len(cands) == 1:
        return cands[0].key
    title = str(case.get("title") or "")
    if dim == "direction":
        if _DIR_ORPHAN_RE.search(title):
            pref = "direction.orphan"
        elif _DIR_MISSING_RE.search(title):
            pref = "direction.missing"
        else:
            pref = cands[0].key
    elif dim == "post_filter":
        if _DATE_TITLE_RE.search(title):
            pref = "post_filter.date"
        elif _COND_TITLE_RE.search(title):
            pref = "post_filter.condition"
        else:
            pref = cands[0].key
    else:
        pref = cands[0].key
    return pref if pref in {s.key for s in cands} else cands[0].key


def _fit_slot_cases(cases: list[dict], slot_list: list) -> tuple[list[dict], list, int, int]:
    """把模型用例装进槽位：每槽位一条，多出的丢弃，重复的择优合并。

    返回 (按槽位排序的用例, 缺失槽位, 丢弃条数, 合并条数)。
    """
    chosen: dict[str, dict] = {}
    dropped = merged = 0
    for raw in cases or []:
        if not isinstance(raw, dict):
            continue
        if not str(raw.get("title") or "").strip():
            continue
        c = dict(raw)
        key = _slot_for_case(c, slot_list, set(chosen))
        if key is None:
            dropped += 1
            continue
        slot = next(s for s in slot_list if s.key == key)
        c["slot"] = key
        c["dimension"] = slot.dimension
        c["assertion_kind"] = slot.assertion_kind
        # 规则库槽位的期望值来自命中的规则行，依据来源由代码定死，不信模型自报
        if key.startswith("rule."):
            c["value_basis"] = "from_rules"
        # 槽位级容差由代码定死，模型自己写的容差不能带进用例
        c["tolerance_type"] = slot.tol_type
        c["tolerance_value"] = slot.tol_value
        old = chosen.get(key)
        if old is None:
            chosen[key] = c
            continue
        merged += 1
        if _case_score(c) > _case_score(old):
            _fill_case_blanks(c, old)
            chosen[key] = c
        else:
            _fill_case_blanks(old, c)
    ordered = [chosen[s.key] for s in slot_list if s.key in chosen]
    missing = [s for s in slot_list if s.key not in chosen]
    return ordered, missing, dropped, merged


def _slot_retry_note(missing: list) -> str:
    lines = "\n".join(f"- {s.key}｜{s.label}：{s.hint}" for s in missing)
    return ("\n\n【补充要求】上一次缺少以下用例槽位，请只补这些槽位，"
            "每个槽位一条，slot 字段填对应 key：\n" + lines)


def _case_tolerance(rc: dict, kind: str, proj_tol: Tolerance, readonly: bool) -> Tolerance:
    """用例容差：只读槽位显式指定的容差优先，否则按断言类型默认分档。"""
    tt = str(rc.get("tolerance_type") or "").strip() if readonly else ""
    if tt in ("exact", "abs", "rel"):
        return parse_tol(tt, rc.get("tolerance_value"))
    return tol_default_for(kind, proj_tol)


def _retry_note(missing: list[str]) -> str:
    return (
        "\n\n【补充要求】上一次输出缺少以下维度，每个维度至少补 1 条用例："
        + "、".join(missing)
        + "。已有用例不要重复输出，只补缺失的。"
        + "direction 用 assertion_kind=compare；post_filter 用 domain 或 count。"
    )


def _parallel(work, items: list, stage: str, concurrency: int) -> list:
    """并发执行 work(item)，保持输入顺序返回，并向当前任务上报进度。

    进度上报走线程本地任务句柄：只有发起请求/后台 worker 线程有句柄，
    线程池内部的工作线程没有，所以计数放在主线程的 as_completed 循环里。
    """
    n = len(items)
    if concurrency <= 1 or n <= 1:
        out = []
        for i, it in enumerate(items, 1):
            out.append(work(it))
            tasks.report(int(i * 100 / n), f"{stage} {i}/{n}")
        return out
    results: list = [None] * n
    done = 0
    with ThreadPoolExecutor(max_workers=min(concurrency, 4)) as ex:
        futs = {ex.submit(work, it): i for i, it in enumerate(items)}
        for fut in as_completed(futs):
            results[futs[fut]] = fut.result()
            done += 1
            tasks.report(int(done * 100 / n), f"{stage} {done}/{n}")
    return results


def gen_cases(db: Session, project: Project, point_ids: list[int] | None = None,
              concurrency: int = 3) -> StepResult:
    points = [p for p in project.points if (not point_ids or p.id in point_ids)]
    if not points:
        return StepResult(ok=False, message="没有功能点，请先生成功能点")

    ensure_default_model(db, project)
    tables = _tables(project)
    client = build_client(project)
    warnings: list[str] = check_input_consistency(project, tables)
    proj_tol = Tolerance(project.default_tol_type or "rel", project.default_tol_value or 0.001)
    dict_ctx = _dict_context(db, project, tables)

    # 规则匹配与标准数据字典对账均在主线程查库：Session 不能带进 ThreadPoolExecutor 的工作线程
    from . import case_rules, std_dict
    matched_map: dict[int, list] = {}
    std_ctx_map: dict[int, str] = {}
    if not client.is_mock and project.readonly_mode is not False:
        matched_map = {fp.id: case_rules.match_rules(db, fp) for fp in points}
        hit_fps = [fp for fp in points if matched_map.get(fp.id)]
        if hit_fps:
            warnings.append(
                f"内置规则库命中：{len(hit_fps)} 个功能点按表层级匹配到规则，"
                "已并入覆盖槽位（rule.*）；规则明细见「规则库」页")
    # SDM 标准数据字典上下文与缺标准提示
    sdm_seen_tables: set[str] = set()
    sd_loaded = std_dict.has_entries(db)
    for fp in points:
        if case_rules.detect_layer(fp) != "sdm":
            continue
        tname = (fp.target_table or "").strip()
        if not tname:
            continue
        if sd_loaded:
            sc = std_dict.prompt_context(db, tables, tname, logic_text=project.req_text or "")
            if sc:
                std_ctx_map[fp.id] = sc
            tkey = tname.strip('"`').upper()
            if tkey not in sdm_seen_tables:
                sdm_seen_tables.add(tkey)
                tgt = next((t for t in tables if t.full_name.upper() == tkey or t.name.upper() == tkey.rsplit(".", 1)[-1]), None)
                if tgt and tgt.columns:
                    tm = std_dict.match_table_columns(db, tgt, logic_text=project.req_text or "")
                    code_miss = [c["name"] for c in tm["columns"] if c["status"] in ("code_std_missing", "code_table_missing")]
                    field_miss = [c["name"] for c in tm["columns"] if c["status"] == "field_missing"]
                    if code_miss:
                        warnings.append(
                            f"标准数据字典校验：{tgt.full_name} 有 {len(code_miss)} 个码值字段「码值标准不存在」："
                            + "、".join(code_miss[:8])
                        )
                    if field_miss:
                        warnings.append(
                            f"标准数据字典校验：{tgt.full_name} 有 {len(field_miss)} 个普通字段在标准数据字典未命中："
                            + "、".join(field_miss[:8])
                        )
        elif not sdm_seen_tables:
            sdm_seen_tables.add("__EMPTY__")
            warnings.append("提示：检测到 SDM 目标表，但尚未导入全局标准数据字典（可在左侧「配置 → 数据字典」导入报送表）")

    deadline = time.monotonic() + settings.gen_deadline

    def work(fp: FunctionPoint) -> tuple[FunctionPoint, list[dict], str, list[str]]:
        ro = project.readonly_mode is not False
        dims = _dims_for(fp, readonly=ro)
        matched = matched_map.get(fp.id) or []
        case_slots = (slots.build_slots(fp, readonly=True,
                                        rule_slots=case_rules.rule_slots(matched))
                      if (ro and not client.is_mock) else [])
        cands = _candidate_targets(fp, tables)
        fp_dict = {
            "name": fp.name, "dtu_type": fp.dtu_type, "module": fp.module,
            "source_tables": fp.source_tables, "target_table": fp.target_table,
            "logic_summary": fp.logic_summary, "assertion_hints": fp.assertion_hints,
            "target_candidates": cands,
        }
        if client.is_mock:
            cases, merged = _dedupe_cases(mock_engine.mock_cases(
                fp_dict, tables, readonly=(project.readonly_mode is not False)))
            note = [f"「{fp.name}」已合并 {merged} 条重复用例"] if merged else []
            return fp, cases, "", note
        ctx, _ = _point_context(project, fp, tables, dict_ctx)
        std_block = std_ctx_map.get(fp.id, "")
        if std_block:
            ctx = ctx + "\n\n" + std_block
        system, user = p_cases.build(fp_dict, ctx, dims, project.rule_notes or "",
                                     readonly=ro, slots=case_slots or None,
                                     builtin_rules=case_rules.rules_prompt(matched))
        try:
            data = _chat_json_retry(client, system, user, deadline=deadline)
        except LLMError as e:
            return fp, [], f"「{fp.name}」用例生成失败：{e}", []

        cases = data.get("cases") or []
        local_warnings: list[str] = []
        if case_slots:
            cases, missing, dropped, merged = _fit_slot_cases(cases, case_slots)
            if missing:
                try:
                    data2 = _chat_json_retry(
                        client, system, user + _slot_retry_note(missing),
                        deadline=deadline)
                    cases, missing, dropped2, merged2 = _fit_slot_cases(
                        cases + (data2.get("cases") or []), case_slots)
                    dropped += dropped2
                    merged += merged2
                except LLMError as e:
                    local_warnings.append(f"「{fp.name}」补充槽位失败：{e}")
            if missing:
                for s in missing:
                    cases.append(slots.fallback_case(fp, s))
                local_warnings.append(
                    f"「{fp.name}」{len(missing)} 个槽位模型未生成，已补占位用例："
                    + "、".join(s.key for s in missing)
                )
            if dropped:
                local_warnings.append(
                    f"「{fp.name}」有 {dropped} 条用例未匹配到槽位，已丢弃（避免条数漂移）")
            if merged:
                local_warnings.append(
                    f"「{fp.name}」同一槽位有 {merged} 条重复候选，已择优保留一条")
        else:
            if ro:
                missing = _missing_dims(cases, dims)
                if missing:
                    try:
                        data2 = _chat_json_retry(client, system, user + _retry_note(missing),
                                                 deadline=deadline)
                        cases = _merge_cases(cases, data2.get("cases") or [])
                    except LLMError as e:
                        local_warnings.append(f"「{fp.name}」补充用例失败：{e}")
            cases, merged = _dedupe_cases(cases)
            if merged:
                local_warnings.append(f"「{fp.name}」已合并 {merged} 条重复用例")
            if ro:
                missing = _missing_dims(cases, dims)
                if missing:
                    local_warnings.append(
                        f"「{fp.name}」用例未覆盖必要维度：{'、'.join(missing)}"
                    )
        return fp, cases, "", local_warnings

    outcomes = _parallel(work, points, "用例生成（功能点）",
                         1 if client.is_mock else concurrency)

    seq = 0
    # 部分功能点失败时旧用例会保留。新用例若仍从 TC-001 开始，会和保留的旧编号
    # 撞车；回填按用例编号匹配，重号会错配。从现有最大编号往后排，保证唯一。
    for fp0 in project.points:
        for c0 in fp0.cases:
            m = re.fullmatch(r"TC-(\d+)", (c0.case_code or "").strip(), re.I)
            if m:
                seq = max(seq, int(m.group(1)))
    total = 0
    kept: list[str] = []
    replaced: list[FunctionPoint] = []
    for fp, cases, err, local_warnings in outcomes:
        warnings.extend(local_warnings)
        if not (fp.target_table or "").strip():
            cands = _candidate_targets(fp, tables)
            if cands:
                warnings.append(
                    f"「{fp.name}」目标表为空，已用候选结果表带入上下文："
                    f"{'、'.join(cands)}，请确认"
                )
        if err:
            warnings.append(err)
            kept.append(fp.name)
            continue

        valid = [rc for rc in cases if (rc.get("title") or "").strip()]
        if not valid:
            warnings.append(f"「{fp.name}」未生成任何可用用例，已保留原有用例")
            kept.append(fp.name)
            continue

        # 生成成功才替换这个功能点的旧用例。先拿到全部新用例再删旧数据：
        # 模型在最后一个功能点失败时，前面的旧用例不能已经没了。
        for c in list(fp.cases):
            db.delete(c)
        db.flush()
        replaced.append(fp)

        for rc in valid:
            title = tidy(rc.get("title") or "")
            seq += 1
            kind = _alias(rc.get("assertion_kind", ""), _KIND_ALIASES, "count")
            dim = _alias(rc.get("dimension", ""), _DIM_ALIASES, "normal")
            if project.readonly_mode is not False:
                # 维度语义不能被模型写偏：direction 退化成 count 就只数目标表行数，
                # 打反了照样 PASS；post_filter 用别的断言类型也验不到过滤结果。
                if dim == "direction":
                    kind = "compare"
                elif dim == "post_filter" and kind not in ("domain", "count"):
                    kind = "count"
            # 容差按断言类型分档：条数类恒为精确，勾稽/精度类才放宽；
            # 只读槽位显式指定了容差的（如数据量核对 abs 1）以槽位为准
            tol = _case_tolerance(rc, kind, proj_tol, project.readonly_mode is not False)
            exp_value = str(rc.get("expected_value") or "")[:200]
            # 勾稽比对的是目标表与源表的实时合计，任何固定期望值都是错的；
            # 模型常顺手写 "0"，这里强制清空，执行后由 SQL 返回的 expected 带上
            if project.readonly_mode is not False and kind == "reconcile":
                exp_value = ""
            db.add(TestCase(
                project_id=project.id,
                point_id=fp.id,
                seq=seq,
                case_code=f"TC-{seq:03d}",
                title=title[:300],
                dimension=dim,
                assertion_kind=kind,
                precondition=tidy(rc.get("precondition") or ""),
                test_data_desc=tidy(rc.get("test_data_desc") or ""),
                expected_desc=tidy(rc.get("expected_desc") or ""),
                expected_value=exp_value,
                value_basis=_alias(rc.get("value_basis", ""), _BASIS_ALIASES, "model_inferred"),
                priority=(rc.get("priority") or "P1"),
                slot=str(rc.get("slot") or "")[:60],
                tolerance_type=tol.type,
                tolerance_value=tol.value,
            ))
            total += 1

    if kept:
        warnings.append(
            f"{len(kept)} 个功能点本次生成失败或无结果，旧用例已保留："
            + "、".join(kept[:8]) + ("…" if len(kept) > 8 else "")
        )

    db.flush()
    # 新加的用例要能被下一步的 gen_sql 看到
    for fp in replaced:
        db.expire(fp, ["cases"])
    notice = _cache_notice(client)
    if notice:
        warnings.insert(0, notice)
    if total == 0:
        # 一条新用例都没生成：不碰旧数据，也不把状态改成 cases
        return StepResult(ok=False, message="未生成任何用例，原有用例已保留",
                          warnings=warnings[:20])
    project.status = "cases"
    project.gen_warnings = warnings[:20]
    db.flush()
    return StepResult(ok=True, message=f"生成 {total} 条用例", count=total, warnings=warnings[:20])


# ---------------------------------------------------------------- 3. SQL
def _tables_in_sql(sql: str, dialect: str = "") -> set[str]:
    """SQL 的 FROM/JOIN 里读取的真表名（实现统一到 sqllex）。

    刻意只看 FROM / JOIN：CREATE TEMP TABLE、INSERT INTO 的目标可能是脚本内临时对象，
    拿它们做"DDL 中是否存在"的硬校验会误伤；CTE 名、伪表、表函数由 sqllex 排除。
    """
    return sqllex.tables_in_sql(sql, dialect)


def _unknown_tables(sql: str, known: set[str], dialect: str = "") -> list[str]:
    if not known:
        return []
    return sorted(
        t for t in _tables_in_sql(sql, dialect)
        if t not in known and t.rsplit(".", 1)[-1] not in known
    )


def _table_retry_note(bad: list[str], known: set[str]) -> str:
    available = sorted({k for k in known if k and "." not in k}) or sorted(known)
    listed = "、".join(available[:30]) + ("…" if len(available) > 30 else "")
    return (
        "\n\n【表名硬校验失败】上一次输出引用了 DDL 中不存在的表："
        + "、".join(bad)
        + "。只有 DDL 里 CREATE TABLE 定义过的表才算存在；DDL 注释里的"
          "「[关联:XXX]」只是提示，不是可用表，也不能自行补 schema 前缀。"
        + (f"本次可用的表：{listed}。" if listed else "")
        + "请重新输出完整 JSON，断言口径不变，但只能引用上述表。"
    )


def _enforce_readonly(rs: dict, tc: TestCase, case_dict: dict, fp_dict: dict,
                      tables: list, project: Project, d, forced: list[str]) -> dict:
    """只读模式下的第二道闸：不管模型写了什么，落库前一律改成纯查询。

    为什么必须有这一道：提示词只是"请求"，不是"保证"。模型见过大量
    "造数 → 断言 → 清理"的模板，很容易顺手写出 INSERT / DELETE；
    更隐蔽的是它会把清理写成 `DELETE FROM 目标表 WHERE 1=1`。
    这些脚本一旦到了内网，轻则只读账号报错，重则真把数据改了。

    处理原则：
      · setup / act / teardown 全部丢弃（只读核查不需要任何前置动作）
      · assert_sql 里出现非查询关键字 → 整条换成确定性的只读模板，并记一条告警
      · 连模板都给不出断言 → 返回空 assert_sql，由上层跳过，绝不降级放行
    """
    from . import readonly_sql as ro
    from .tolerance import Tolerance

    assert_sql = (rs.get("assert_sql") or "").strip()
    had_side = any((rs.get(k) or "").strip()
                   for k in ("setup_sql", "act_sql", "teardown_sql"))
    hits = ro.find_forbidden(assert_sql, project.dialect)

    if not hits and not had_side:
        return {
            "assert_sql": assert_sql,
            "expected_value": str(rs.get("expected_value") or ""),
            "setup_sql": "", "act_sql": "", "teardown_sql": "",
            "notes": (rs.get("notes") or "").strip(),
            "basis": str(rs.get("basis") or "").strip(),
        }

    if not hits and had_side:
        # 只是多写了造数/清理，断言本身是干净的：丢掉多余部分即可，不必重写
        forced.append(tc.case_code)
        return {
            "assert_sql": assert_sql,
            "expected_value": str(rs.get("expected_value") or ""),
            "setup_sql": "", "act_sql": "", "teardown_sql": "",
            "notes": ((rs.get("notes") or "").strip() +
                      "；已丢弃模型给出的造数/清理语句（只读模式）").strip("；"),
            "basis": str(rs.get("basis") or "").strip(),
        }

    fb = mock_engine.readonly_sql(
        case_dict, fp_dict, tables, project.dialect,
        Tolerance(tc.tolerance_type, tc.tolerance_value))
    forced.append(tc.case_code)
    if fb.get("assert_sql"):
        return {
            "assert_sql": fb["assert_sql"],
            # 勾稽类的期望值是执行时的源表合计，模板里就是空；不要兜底成 0
            "expected_value": str(fb.get("expected_value") or ""),
            "setup_sql": "", "act_sql": "", "teardown_sql": "",
            "notes": (f"模型原始断言含 {'、'.join(hits)}，已替换为内置只读模板。"
                      + (fb.get("notes") or "")).strip(),
            "basis": ("模型断言含非查询语句，已替换为只读模板；"
                      + str(fb.get("basis") or "")).strip("；"),
        }
    return {"assert_sql": "", "expected_value": ""}


def gen_sql(db: Session, project: Project, case_ids: list[int] | None = None,
            concurrency: int = 3) -> StepResult:
    d = diat.get(project.dialect)
    points = {p.id: p for p in project.points}
    cases: list[TestCase] = []
    for p in project.points:
        for c in p.cases:
            if not case_ids or c.id in case_ids:
                cases.append(c)
    if not cases:
        return StepResult(ok=False, message="没有用例，请先生成用例")

    tables = _tables(project)
    known = _known_names(tables)
    client = build_client(project)
    warnings: list[str] = []
    forced: list[str] = []      # 被强制改成只读的用例号
    retried: list[tuple[str, list[str]]] = []   # 首次生成引用了不存在表的用例
    dict_ctx = _dict_context(db, project, tables)

    # rule.* 槽位的用例要带上规则库的 SQL 模板参考；查库同样只在主线程做
    from . import case_rules
    rules_map: dict[int, list] = {}
    fallback_rules: list = []
    if not client.is_mock and project.readonly_mode is not False:
        rules_map = {p.id: case_rules.match_rules(db, p) for p in project.points}
        if any(r.layer == "adm" for rs in rules_map.values() for r in rs):
            fallback_rules = case_rules.fdm_fallback_rules(db)

    from . import coverage as covmod, std_dict
    std_ctx_map: dict[int, str] = {}
    if not client.is_mock and std_dict.has_entries(db):
        for pid, fp in points.items():
            if case_rules.detect_layer(fp) == "sdm" and (fp.target_table or "").strip():
                sc = std_dict.prompt_context(
                    db, tables, fp.target_table, logic_text=project.req_text or ""
                )
                if sc:
                    std_ctx_map[pid] = sc

    # 方言规则卡整批只算一次
    rule_card = d.rule_card()

    deadline = time.monotonic() + settings.gen_deadline

    def work(tc: TestCase) -> tuple[TestCase, dict, str]:
        fp = points.get(tc.point_id)
        cands = _candidate_targets(fp, tables) if fp else []
        fp_dict = {
            "name": fp.name if fp else "", "dtu_type": fp.dtu_type if fp else "",
            "logic_summary": fp.logic_summary if fp else "",
            "source_tables": fp.source_tables if fp else [],
            "target_table": fp.target_table if fp else "",
            "target_candidates": cands,
        }
        case_dict = {
            "title": tc.title, "dimension": tc.dimension,
            "assertion_kind": tc.assertion_kind, "precondition": tc.precondition,
            "test_data_desc": tc.test_data_desc, "expected_desc": tc.expected_desc,
            "expected_value": tc.expected_value,
        }
        def bad_tables(rs: dict) -> list[str]:
            return _unknown_tables(
                "\n".join(str(rs.get(k) or "") for k in
                          ("setup_sql", "act_sql", "assert_sql", "teardown_sql")),
                known, project.dialect,
            )

        if client.is_mock:
            rs = mock_engine.mock_sql(
                case_dict, fp_dict, tables, project.dialect, d.supports_dml,
                Tolerance(tc.tolerance_type, tc.tolerance_value),
                readonly=(project.readonly_mode is not False),
            )
            bad = bad_tables(rs)
            if bad:
                return tc, {}, (f"{tc.case_code} SQL 引用了 DDL 中不存在的表："
                                f"{'、'.join(bad)}，已跳过")
            return tc, rs, ""
        ctx = (_point_context(project, fp, tables, dict_ctx, slot=tc.slot or "")[0]
               if fp else (project.ddl_text or ""))
        std_block = std_ctx_map.get(tc.point_id, "")
        if std_block:
            ctx = ctx + "\n\n" + std_block
        rule_ref = (case_rules.sql_reference(
            rules_map.get(tc.point_id) or [], tc.slot or "", fallback_rules)
            + case_rules.slot_sql_guide(tc.slot or ""))
        system, user = p_sql.build(case_dict, fp_dict, ctx, rule_card,
                                   project.dialect, d.supports_dml,
                                   tol=Tolerance(tc.tolerance_type, tc.tolerance_value),
                                   readonly=(project.readonly_mode is not False),
                                   rule_ref=rule_ref)
        bad_first: list[str] = []
        syn_first = ""
        for attempt in range(2):
            if attempt == 0:
                prompt = user
            else:
                fix_notes = []
                if bad_first:
                    fix_notes.append(_table_retry_note(bad_first, known))
                if syn_first:
                    fix_notes.append(
                        f"\n【语法修复要求】上一次生成的 assert_sql 存在语法缺陷（{syn_first}）。"
                        "请仔细核对所有子查询与函数的圆括号成对闭合，输出合法可执行的完整 SELECT 断言 SQL。\n"
                    )
                prompt = user + "".join(fix_notes)
            try:
                rs = _chat_json_retry(client, system, prompt, deadline=deadline)
            except LLMError as e:
                suffix = (f"（首次生成引用了不存在的表：{'、'.join(bad_first)}）"
                          if bad_first else "")
                return tc, {}, f"{tc.case_code} SQL 生成失败：{e}{suffix}"

            if project.readonly_mode is not False:
                rs = _enforce_readonly(rs, tc, case_dict, fp_dict, tables, project, d, forced)

            bad = bad_tables(rs)
            syn = covmod.check_sql_syntax_balance(str(rs.get("assert_sql") or ""))
            if not bad and not syn:
                if attempt:
                    reasons = []
                    if bad_first:
                        reasons.append(f"引用了不存在的表 {'、'.join(bad_first)}")
                    if syn_first:
                        reasons.append(syn_first)
                    rs["notes"] = (str(rs.get("notes") or "") +
                                   f"；首次生成{'且'.join(reasons)}，已重新生成").strip("；")
                return tc, rs, ""
            if attempt == 0:
                bad_first = bad
                syn_first = syn
                if bad:
                    retried.append((tc.case_code, bad))
                continue
            if bad:
                return tc, {}, (f"{tc.case_code} SQL 仍引用 DDL 中不存在的表："
                                f"{'、'.join(bad)}，已跳过（旧脚本保留）")
            # 表名合法但语法仍有问题：保留稿件并附告警，让遍历覆盖与审计显式标红便于人工复核
            rs["notes"] = (str(rs.get("notes") or "") + f"；重试后仍有语法提示：{syn}").strip("；")
            return tc, rs, ""

    outcomes = _parallel(work, cases, "SQL 生成（用例）",
                         1 if client.is_mock else concurrency)

    count = 0
    seen_cand: set[int] = set()
    for tc, rs, err in outcomes:
        fp0 = points.get(tc.point_id)
        if fp0 and not (fp0.target_table or "").strip() and fp0.id not in seen_cand:
            cands = _candidate_targets(fp0, tables)
            if cands:
                seen_cand.add(fp0.id)
                warnings.append(
                    f"「{fp0.name}」目标表为空，SQL 使用候选结果表："
                    f"{'、'.join(cands)}，请确认"
                )
        if err:
            warnings.append(err)
            continue
        if not rs:
            continue
        assert_sql = (rs.get("assert_sql") or "").strip()
        if not assert_sql:
            warnings.append(f"{tc.case_code} 未生成断言 SQL，已跳过")
            continue

        # 方言体检。表名越界已在生成阶段硬校验（不存在的表直接重新生成/跳过），
        # 这里不再重复报一遍。
        all_sql = "\n".join(str(rs.get(k) or "") for k in ("setup_sql", "act_sql", "assert_sql"))
        lint = diat.lint(all_sql, project.dialect)

        script = tc.script
        if script is None:
            # 必须赋值给 tc.script（而不是只 db.add），否则同一 session 里
            # 这个 uselist=False 的反向关系不会建立，后续读取仍是 None
            script = SqlScript(project_id=project.id)
            tc.script = script
            db.add(script)
        script.dialect = project.dialect
        script.setup_sql = rs.get("setup_sql") or ""
        script.act_sql = rs.get("act_sql") or ""
        script.assert_sql = assert_sql
        script.expected_value = str(rs.get("expected_value") or tc.expected_value or "")[:200]
        script.teardown_sql = rs.get("teardown_sql") or ""
        script.notes = tidy(rs.get("notes") or "")
        # 依据 = 规则行引用（rule.* 槽位由代码按命中规则定死，不信模型）+ 模型写的取值出处
        raw_basis = rs.get("basis")
        raw_basis = tidy(raw_basis) if isinstance(raw_basis, str) else ""
        ref = case_rules.basis_ref(tc.slot or "", rules_map.get(tc.point_id) or [])
        script.basis = "｜".join(x for x in (ref, raw_basis) if x)[:1000]
        script.lint_warnings = lint
        script.validated = not lint
        count += 1
        if lint:
            warnings.append(f"{tc.case_code}：" + "；".join(lint))

    if retried:
        detail = "；".join(f"{code}（{'、'.join(bads)}）" for code, bads in retried[:5])
        warnings.append(
            f"{len(retried)} 条用例首次生成的 SQL 引用了 DDL 中不存在的表，"
            f"已自动重试（仍不合法的已跳过）：{detail}"
            + ("…" if len(retried) > 5 else "")
        )
    integrity_errors = 0
    forced = list(dict.fromkeys(forced))
    if forced:
        warnings.append(
            f"{len(forced)} 条用例的脚本被强制改为只读（模型原本给了造数/清理或含非查询语句）："
            + "、".join(forced[:8]) + ("…" if len(forced) > 8 else "")
        )

    db.flush()
    notice = _cache_notice(client)
    if notice:
        warnings.insert(0, notice)
    if count == 0:
        # 一份 SQL 都没生成：状态不能先推进到 sql
        return StepResult(ok=False, message="未生成任何 SQL", warnings=warnings[:10])
    project.status = "sql"
    db.flush()

    # 生成完立刻做可追溯性审计：把"编造"在交付前就暴露出来，
    # 而不是等执行报错或评审时才发现
    try:
        from .audit import audit_project
        db.expire(project, ["points"])
        ar = audit_project(project, db=db)
        integrity_errors = len(ar.errors)
        for f in ar.errors[:10]:
            warnings.append(f"[无依据] {label(SCOPE_LABELS, f.scope)}/{f.ref}：{f.message}")
        if not ar.errors and not ar.warns:
            warnings.insert(0, f"可追溯性审计通过（依据覆盖率 {ar.evidence_ratio:.0%}）")
        else:
            # 不在告警旁边再报一个百分比：audit 的差错分布在功能点/用例/SQL 三层，
            # 只拿功能点覆盖率去配「N 处无依据」会自相矛盾
            warnings.insert(0, f"可追溯性审计发现 {len(ar.errors)} 处无依据、"
                               f"{len(ar.warns)} 处可疑，详见下方明细")
    except Exception as e:
        warnings.append(f"审计未完成：{type(e).__name__}: {e}")

    project.gen_warnings = warnings[:30]
    return StepResult(ok=True, message=f"生成 {count} 份 SQL 脚本", count=count,
                      warnings=warnings[:30], integrity_errors=integrity_errors)


# ---------------------------------------------------------------- 4. 端到端
def _snapshot_points(project: Project) -> list:
    """逐阶段提交前给旧功能点/用例/SQL 拍内存快照（含原主键）。"""
    snap = []
    for fp in project.points:
        fd = {c.name: getattr(fp, c.name) for c in FunctionPoint.__table__.columns}
        cases = []
        for c in fp.cases:
            cd = {col.name: getattr(c, col.name) for col in TestCase.__table__.columns}
            sd = ({col.name: getattr(c.script, col.name) for col in SqlScript.__table__.columns}
                  if c.script else None)
            cases.append((cd, sd))
        snap.append((fd, cases))
    return snap


def _restore_points(db: Session, project: Project, snap: list) -> None:
    """按快照原样恢复旧产物（保留原 ID，历史执行记录的引用不断）。"""
    db.expire(project)
    for fp in list(project.points):
        db.delete(fp)
    db.flush()
    for fd, cases in snap:
        fp = FunctionPoint(**fd)
        db.add(fp)
        db.flush()
        for cd, sd in cases:
            c = TestCase(**cd)
            db.add(c)
            db.flush()
            if sd:
                db.add(SqlScript(**sd))
    db.flush()
    db.expire(project, ["points"])


def run_pipeline(db: Session, project: Project, *,
                 commit_stages: bool = False) -> StepResult:
    """端到端生成。

    commit_stages：后台任务用。SQLite 同一时刻只有一个写者，整条流水线
    一个事务会把写锁占到结束，其他项目的保存/任务发起全被挡住。
    逐阶段提交让写锁只在落库瞬间持有；代价是取消时已完成阶段会保留。
    功能点阶段一提交旧产物就被级联删掉，所以先拍快照：
    用例阶段失败/异常时把旧功能点/用例/SQL 原样恢复，不留"新的没生成、旧的也没了"。
    """
    snap = _snapshot_points(project) if commit_stages else None
    old_status = project.status
    old_warnings = list(project.gen_warnings or [])

    def _rollback_to_old() -> None:
        db.rollback()
        _restore_points(db, project, snap)
        project.status = old_status
        project.gen_warnings = old_warnings
        db.commit()

    r1 = extract_points(db, project)
    if not r1.ok:
        return r1
    if commit_stages:
        db.commit()
    try:
        r2 = gen_cases(db, project)
    except Exception:
        if snap is not None:
            _rollback_to_old()
        raise
    if not r2.ok:
        if snap is not None:
            _rollback_to_old()
            r2.warnings = list(r2.warnings or []) + [
                "用例生成失败：已恢复上一版功能点/用例/SQL，可直接重试生成"]
        return r2
    if commit_stages:
        db.commit()
    r3 = gen_sql(db, project)
    if not r3.ok:
        # SQL 阶段失败（如一份都没生成）：不能继续标 done / needs_review，
        # 否则旧产物被新功能点覆盖后还显示"已完成"。逐阶段提交时恢复上一版。
        if snap is not None:
            _rollback_to_old()
            r3.warnings = list(r3.warnings or []) + [
                "SQL 生成失败：已恢复上一版功能点/用例/SQL，可直接重试生成"]
        return r3
    warnings = (r1.warnings + r2.warnings + r3.warnings)[:30]
    project.gen_warnings = warnings
    # 依据审计有硬错误时不标 done，进入 needs_review，避免"已完成"掩盖无依据产物
    project.status = "needs_review" if r3.integrity_errors else "done"
    db.flush()
    return StepResult(
        ok=True,
        message=f"功能点 {r1.count} 个，用例 {r2.count} 条，SQL {r3.count} 份",
        count=r3.count,
        warnings=warnings,
    )
