"""报告生成：把执行结果落成「人能直接看」的文档。

设计前提（来自使用场景）：领导只看报告，不看工具。所以报告必须回答四个问题：
  1. 这次过没过？—— 顶部一句话结论 + 通过率
  2. 缺陷集中在哪？—— 统计表 + 饼图：按检查类别 / 模块 / 研发人员聚合
  3. 该怎么整改？—— 整改问题分析：每类缺陷给 manifestation + 排查方向 + 关联案例
  4. 个案长什么样？—— 附录「案例总览」按案例模板列展示，不再铺执行明细

缺陷率口径（用户指定）：某类缺陷数 / 本次执行总案例数。
例：主键唯一缺陷 3、总案例 40 → 7.5%；逻辑检查缺陷 6、总案例 40 → 15.0%。
研发缺陷密度口径不同：该研发的缺陷数 / 该研发的案例数，表头单独注明。

输出两份：
- HTML：单文件内嵌样式与 SVG 饼图，可直接发邮件、浏览器打印成 PDF
- Excel：多 sheet + 原生饼图，测试留档与二次筛选用
批量报告（跨项目）复用同一套统计/图表/分析/总览构建器，另加研发维度。
"""
from __future__ import annotations

import html
import logging
import math
import re
import uuid
from collections import Counter
from datetime import datetime
from pathlib import Path

from sqlalchemy.orm import Session

from . import case_rules, coverage, kinds, outcome, slots
from .labels import ASSERTION_LABELS, DTU_LABELS, label
from .models import CaseResult, FunctionPoint, Project, Run, SqlScript, TestCase

REPORT_DIR = Path(__file__).resolve().parent.parent / "reports"
#: 报告格式版本。4 = 目标表字段覆盖项目级按唯一表去重 + 新增 SDM 标准数据字典对账。
#: 下载旧版本快照时按当前格式重生成（执行事实与 SQL 快照不变）。
REPORT_FORMAT = 4

logger = logging.getLogger(__name__)

#: Excel 不允许的控制字符（openpyxl 遇到会直接抛 IllegalCharacterError）
_ILLEGAL_CELL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def _safe_cell(v):
    """写 Excel 前的清洗：控制字符替换、长度截断、公式注入前缀转义。

    目标库里的值是不可信输入：以 = + - @ 开头的字符串会被 openpyxl 当公式，
    打开报告时可能执行 HYPERLINK/DDE；一个 \x00 则会让整份 Excel 生成失败。
    """
    if v is None:
        return ""
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return v
    text = _ILLEGAL_CELL_RE.sub(" ", str(v))[:32767]
    if text[:1] in ("=", "+", "-", "@"):
        text = "'" + text
    return text


_VERDICT_LABEL = {"pass": "通过", "fail": "失败", "error": "异常", "skip": "跳过"}

#: 饼图色板：与工具界面同一套设计语言（蓝/红/琥珀/绿/紫/青…）
_PIE_COLORS = ["#1f57d6", "#c0271f", "#9a5b00", "#0f7a45", "#7048c6",
               "#0e7490", "#b8860b", "#5b6270", "#d6611f", "#2f9e8f"]


def _esc(v) -> str:
    return html.escape("" if v is None else str(v))


def _pct(a: int, b: int) -> str:
    return f"{(a / b * 100):.1f}%" if b else "—"


def _transaction_label(run: Run) -> str:
    if run.trigger == "offline":
        return "离线回填（事务状态不适用）"
    return "已回滚" if run.rolled_back else "未回滚或状态未确认"


def _conclusion(run: Run, project: Project) -> tuple[str, str]:
    """生成一句话结论 + 严重程度（ok / warn / bad）。

    关键规则：只有 pass/fail/error 三种结果算"已验证"，skip 不算通过。
    全部用例都 skip 时必须明确说"不构成有效验收"，不能输出绿色结论 ——
    报告是验收依据，零证据的 PASS 比没有报告更危险。
    """
    if run.total == 0:
        return "本次没有可执行的用例，请先生成 SQL 脚本。", "warn"
    if run.errored == run.total:
        return "全部用例执行异常，通常是连接、权限或 SQL 语法问题，先看异常明细。", "bad"

    incomplete = not outcome.is_complete(
        run.total, run.passed, run.failed, run.errored, run.skipped)

    parts = []
    if run.failed:
        parts.append(f"{run.failed} 条结果超出容差")
    if run.errored:
        parts.append(f"{run.errored} 条执行异常")
    if parts:
        head = f"{run.total} 条用例中 {run.passed} 条通过，" + "、".join(parts)
        if run.failed:
            head += "。建议优先检查下方失败用例涉及的表与加工环节"
        if incomplete:
            head += f"。另有 {max(0, run.total - run.passed - run.failed - run.errored)} 条未执行，" \
                    "本次结论不完整"
        return head + "。", "bad"

    if incomplete:
        return (outcome.incomplete_note(
            run.total, run.passed, run.failed, run.errored, run.skipped) + "。",
            "warn")

    return (f"全部 {run.total} 条用例通过，加工结果符合预期。"
            + ("（数据已回滚，未落库）" if run.rolled_back else ""), "ok")


def _group_by_point(db: Session, project_id: int, results: list[CaseResult]) -> list[dict]:
    """按功能点聚合，让人看出是哪个加工环节出的问题。"""
    cases = {
        c.id: c for c in db.query(TestCase).filter(TestCase.project_id == project_id).all()
    }
    points = {
        p.id: p for p in db.query(FunctionPoint).filter(FunctionPoint.project_id == project_id).all()
    }
    agg: dict[int, dict] = {}
    for r in results:
        tc = cases.get(r.case_id)
        pid = tc.point_id if tc else 0
        fp = points.get(pid)
        row = agg.setdefault(pid, {
            "seq": fp.seq if fp else 0,
            "name": fp.name if fp else "（已删除的功能点）",
            "dtu_type": fp.dtu_type if fp else "",
            "total": 0, "passed": 0, "failed": 0, "errored": 0, "skipped": 0,
        })
        row["total"] += 1
        if r.verdict == "pass":
            row["passed"] += 1
        elif r.verdict == "fail":
            row["failed"] += 1
        elif r.verdict == "error":
            row["errored"] += 1
        elif r.verdict == "skip":
            row["skipped"] += 1
    return sorted(agg.values(), key=lambda x: x["seq"])


# ---------------------------------------------------------------- 统计口径
def _collect_rows(db: Session, project: Project, run: Run,
                  results: list[CaseResult]) -> list[dict]:
    """把一次执行的结果摊平成统计/总览共用的行。

    测试 SQL 优先取执行时的脚本快照：用例后来重新生成过，
    报告仍要回答"当时跑的是哪条 SQL"。
    """
    cases = {c.id: c for c in db.query(TestCase)
             .filter(TestCase.project_id == project.id).all()}
    points = {p.id: p for p in db.query(FunctionPoint)
              .filter(FunctionPoint.project_id == project.id).all()}
    snap = {s.get("case_id"): s for s in (run.script_snapshot or [])
            if isinstance(s, dict)}
    scripts = {s.case_id: s for s in db.query(SqlScript)
               .filter(SqlScript.project_id == project.id).all()}
    rows = []
    for r in results:
        tc = cases.get(r.case_id)
        fp = points.get(tc.point_id) if tc else None
        sn = snap.get(r.case_id) or {}
        sc = scripts.get(r.case_id)
        rows.append({
            "report": f"R{run.id:06d}",
            "project": project.name,
            "developer": (getattr(project, "developer", "") or "").strip() or "未注明",
            "task": project.name,
            "case_code": r.case_code,
            "title": r.title,
            "verdict": r.verdict,
            "kind": (r.assertion_kind or "").strip().lower(),
            "module": ((fp.module if fp else "") or "").strip() or "未注明模块",
            "point": fp.name if fp else "（已删除的功能点）",
            # 测试点 = 这条用例在查什么（检查项），不是所属加工步骤；
            # 功能点名称另列"所属功能点"保留追溯
            "test_point": (case_rules.group_label(tc.slot if tc else "")
                           or slots.label_for_key(
                               tc.slot if tc else "",
                               tc.assertion_kind if tc else "",
                               tc.dimension if tc else "")
                           or (fp.name if fp else "（已删除的功能点）")),
            "sql": sn.get("assert_sql") or (sc.assert_sql if sc else ""),
            "expected": r.expected,
            "tol": r.tolerance_desc,
            "actual": r.actual,
            "diff": r.diff,
            "message": r.message,
        })
    return rows


def _aggregate(rows: list[dict]) -> dict:
    """缺陷 = 失败 + 异常；缺陷率分母统一为总案例数（用户口径）。"""
    total = len(rows)
    passed = sum(1 for r in rows if r["verdict"] == "pass")
    failed = sum(1 for r in rows if r["verdict"] == "fail")
    errored = sum(1 for r in rows if r["verdict"] == "error")
    skipped = sum(1 for r in rows if r["verdict"] == "skip")

    def _bucket(key: str, labeller) -> list[dict]:
        acc: dict[str, dict] = {}
        for r in rows:
            k = r[key]
            b = acc.setdefault(k, {"key": k, "label": labeller(k),
                                   "total": 0, "defects": 0})
            b["total"] += 1
            if r["verdict"] in ("fail", "error"):
                b["defects"] += 1
        return sorted(acc.values(),
                      key=lambda b: (-b["defects"], -b["total"], b["label"]))

    by_kind = _bucket("kind", lambda k: label(ASSERTION_LABELS, k) or "未注明")
    by_module = _bucket("module", lambda k: k)
    by_dev = _bucket("developer", lambda k: k)
    for b in by_dev:
        b["density"] = (b["defects"] / b["total"] * 100) if b["total"] else 0.0
    return {"total": total, "passed": passed, "failed": failed,
            "errored": errored, "skipped": skipped,
            "defects": failed + errored,
            "by_kind": by_kind, "by_module": by_module, "by_dev": by_dev}


def _manifest(r: dict) -> str:
    """一条缺陷的"主要表现"：差多少 / 报什么错，截断到可读长度。"""
    if r["verdict"] == "fail":
        t = f"期望 {r['expected'] or '—'}、实际 {r['actual'] or '—'}"
        if r["diff"]:
            t += f"、差额 {r['diff']}"
        return t
    return (r["message"] or "执行异常").splitlines()[0][:80]


def _analysis(rows: list[dict], key: str, labeller, total: int) -> list[dict]:
    """整改问题分析：按维度聚合缺陷，给表现 / 排查方向 / 关联案例。"""
    acc: dict[str, dict] = {}
    for r in rows:
        if r["verdict"] not in ("fail", "error"):
            continue
        k = r[key]
        a = acc.setdefault(k, {"label": labeller(k), "defects": 0,
                               "manifests": Counter(), "kinds": Counter(),
                               "cases": []})
        a["defects"] += 1
        a["manifests"][_manifest(r)] += 1
        a["kinds"][r["kind"]] += 1
        a["cases"].append(r["case_code"])
    out = []
    for a in acc.values():
        top_code = a["kinds"].most_common(1)[0][0]
        cases = a["cases"]
        shown = "、".join(cases[:12]) + (f" 等 {len(cases)} 条" if len(cases) > 12 else "")
        out.append({
            "label": a["label"], "defects": a["defects"],
            "rate": _pct(a["defects"], total),
            "manifest": "；".join(m for m, _ in a["manifests"].most_common(2)),
            "focus": "、".join(label(ASSERTION_LABELS, c) or "未注明"
                              for c, _ in a["kinds"].most_common(3)),
            "suggest": kinds.suggestion(top_code), "cases": shown,
        })
    return sorted(out, key=lambda x: -x["defects"])


def _exec_desc(r: dict) -> str:
    """案例总览「执行情况说明」列：结论 + 差多少 / 报什么错。"""
    v = r["verdict"]
    if v == "pass":
        return f"通过，实际 {r['actual'] or '—'}"
    if v == "fail":
        t = f"失败：实际 {r['actual'] or '—'}"
        if r["diff"]:
            t += f"，差额 {r['diff']}"
        if r["tol"]:
            t += f"（容差 {r['tol']}）"
        return t
    if v == "error":
        return "异常：" + (r["message"] or "").splitlines()[0][:120]
    return "未执行（跳过）"


# ---------------------------------------------------------------- HTML
# 样式与 web/styles.css 同一套设计语言：同色板、同圆角、同字体度量。
# 报告是发给领导/留档的单文件，不能依赖外部样式表，所以这里内联一份，
# 但取值必须和工具界面一致 —— 两边各写各的会很快长出两套视觉。
_CSS = """
*{box-sizing:border-box}
body{margin:0;padding:0;background:#f6f7f9;color:#1c1f23;
 font-family:-apple-system,BlinkMacSystemFont,"PingFang SC","Hiragino Sans GB","Microsoft YaHei",sans-serif;
 font-size:13.5px;line-height:1.6;-webkit-font-smoothing:antialiased}
.wrap{max-width:1120px;margin:0 auto;padding:0 20px 56px}
.topbar{background:#fff;border-bottom:1px solid #e4e6eb;padding:10px 2px;margin-bottom:16px;
 display:flex;align-items:center;gap:10px;flex-wrap:wrap}
.brand{display:flex;align-items:center;gap:8px;font-size:14px;font-weight:650;letter-spacing:-.01em}
.brand .dot{width:8px;height:8px;border-radius:2px;background:#1f57d6;flex:0 0 auto}
.brand small{display:block;font-weight:400;font-size:11px;color:#8b93a1;letter-spacing:0}
.rid{margin-left:auto;font-family:ui-monospace,"SF Mono",Menlo,Consolas,monospace;
 font-size:11.5px;color:#8b93a1;white-space:nowrap}
.head{background:#fff;border:1px solid #e4e6eb;border-radius:8px;padding:16px 18px;margin-bottom:14px;
 box-shadow:0 1px 2px rgba(16,24,40,.04),0 1px 3px rgba(16,24,40,.06)}
.head h1{margin:0;font-size:18px;font-weight:650;letter-spacing:-.01em}
.head .meta{color:#5b6270;font-size:12px;margin-top:8px;display:flex;flex-wrap:wrap;gap:4px 18px}
.head .meta span{white-space:nowrap}
.head .meta .long{white-space:normal;overflow-wrap:anywhere;word-break:break-all;flex:1 1 100%}
.verdict{border-radius:8px;padding:16px 18px;margin-bottom:14px;border:1px solid}
.verdict.ok{background:#f2f7f4;border-color:#cfe4d8}
.verdict.warn{background:#fdf3e2;border-color:#f0e0bc}
.verdict.bad{background:#fdf3f2;border-color:#f2cdc9}
.verdict .big{font-size:32px;font-weight:650;letter-spacing:-.02em;line-height:1.15}
.verdict.ok .big{color:#0f7a45}
.verdict.warn .big{color:#9a5b00}
.verdict.bad .big{color:#c0271f}
.verdict .big small{font-size:13px;font-weight:500;color:#8b93a1;margin-left:8px}
.verdict .line{margin-top:6px;font-size:13px;color:#5b6270}
.stats{display:flex;background:#fff;border:1px solid #e4e6eb;border-radius:8px;
 overflow:hidden;margin-bottom:14px;box-shadow:0 1px 2px rgba(16,24,40,.04)}
.stats .s{flex:1;min-width:80px;padding:12px 14px;border-right:1px solid #eef0f3;background:#fcfcfd}
.stats .s:last-child{border-right:none}
.stats .v{font-size:18px;font-weight:650;letter-spacing:-.02em}
.stats .k{font-size:10.5px;color:#8b93a1;margin-top:1px}
.stats .s.p .v{color:#0f7a45}.stats .s.f .v{color:#c0271f}.stats .s.e .v{color:#9a5b00}
.card{background:#fff;border:1px solid #e4e6eb;border-radius:8px;margin-bottom:14px;overflow:hidden;
 box-shadow:0 1px 2px rgba(16,24,40,.04),0 1px 3px rgba(16,24,40,.06)}
.card h2{margin:0;padding:11px 14px;font-size:12.5px;font-weight:650;
 border-bottom:1px solid #e4e6eb;background:#fcfcfd}
.card h2 .n{color:#8b93a1;font-weight:400;margin-left:6px;font-size:11.5px}
.card h3.sub{margin:0;padding:10px 14px 4px;font-size:12px;font-weight:650;color:#5b6270}
table{width:100%;border-collapse:collapse;font-size:12.5px}
th{text-align:left;font-weight:600;color:#5b6270;background:#fafbfc;padding:7px 10px;
 border-bottom:1px solid #e4e6eb;white-space:nowrap;font-size:11.5px}
td{padding:7px 10px;border-bottom:1px solid #f0f1f4;vertical-align:top}
tr:last-child td{border-bottom:none}
.tag{display:inline-block;padding:1px 6px;border-radius:4px;font-size:11px;font-weight:550;
 white-space:nowrap;background:#eef0f3;color:#5b6270}
.tag.pass{background:#e8f6ee;color:#0f7a45}
.tag.fail{background:#fdeceb;color:#c0271f}
.tag.err{background:#fdf3e2;color:#9a5b00}
.tag.skip{background:#f1f2f5;color:#8b93a1}
.tag.kind{background:#eef2ff;color:#1f57d6;font-weight:500}
.mono{font-family:ui-monospace,"SF Mono",Menlo,Consolas,monospace;font-size:11.5px;white-space:nowrap}
.muted{color:#8b93a1}
.empty{padding:26px;text-align:center;color:#8b93a1;font-size:12.5px}
.scroll{overflow-x:auto}
.scroll>table{min-width:880px}
td.wrap{white-space:normal}
td.sql{white-space:pre-wrap;font-family:ui-monospace,"SF Mono",Menlo,Consolas,monospace;
 font-size:11px;min-width:280px;max-width:420px}
.caliber{padding:8px 14px;font-size:11.5px;color:#8b93a1;border-top:1px solid #f0f1f4}
.pies{display:flex;gap:20px;flex-wrap:wrap;padding:14px}
.pie{flex:1 1 260px;min-width:240px}
.pie-t{font-size:12px;font-weight:650;color:#5b6270;margin-bottom:8px}
.legend{margin-top:8px;font-size:11.5px;color:#5b6270;display:flex;flex-direction:column;gap:3px}
.lg i{display:inline-block;width:9px;height:9px;border-radius:2px;margin-right:6px}
.lg b{font-family:ui-monospace,Menlo,monospace;font-weight:600}
.foot{color:#8b93a1;font-size:11.5px;text-align:center;margin-top:24px;line-height:1.9}
.trace{border:1px solid #f0e0bc;background:#fdf3e2;border-radius:8px;padding:12px 16px;margin-bottom:14px}
.trace h3{margin:0 0 6px;font-size:12.5px;color:#9a5b00}
.trace p{margin:0 0 6px;font-size:12.5px;color:#6b4a12}
.trace ul{margin:6px 0 0;padding-left:18px;font-size:11.5px;color:#6b4a12;line-height:1.8}
@media print{
 body{background:#fff}
 .wrap{max-width:none;padding:0}
 .topbar{padding-left:0;padding-right:0}
 .card,.verdict,.stats,.head{break-inside:avoid;box-shadow:none}
 .head,.card,.stats{border-color:#ddd}
}
"""


def _pct_ratio(v) -> str:
    try:
        return f"{float(v) * 100:.0f}%"
    except (TypeError, ValueError):
        return "—"


def _trace_block(run: Run) -> str:
    """可追溯性提示。

    只在不完美时才显示 —— 100% 的情况下再挂一块黄框，只会让人对警告麻木。
    但只要有编造或推断，就必须写在结论旁边：一份"全部通过"的报告，
    如果底层用例本身是编的，这个通过率毫无意义。
    """
    ratio = getattr(run, "evidence_ratio", 1.0)
    notes = (getattr(run, "untraced_notes", "") or "").strip()
    try:
        bad = float(ratio) < 0.999
    except (TypeError, ValueError):
        bad = False
    if not bad and not notes:
        return ""
    items = ""
    if notes:
        lines = [ln for ln in notes.splitlines() if ln.strip()][:8]
        items = "<ul>" + "".join(f"<li>{_esc(x)}</li>" for x in lines) + "</ul>"
    # 100% 时不能挂「可追溯性 100%」的黄框：notes 可能来自用例/SQL 层，
    # 百分比只覆盖功能点，配在一起会让人以为提示自相矛盾
    title = (f"结论可信度提示：可追溯性 {_pct_ratio(ratio)}" if bad
             else "结论可信度提示：存在无法自动核实的条目")
    return f"""<div class="trace">
  <h3>{title}</h3>
  <p>先确认这些用例的依据，再看通过率。</p>
  {items}
</div>"""


def _pie_svg(items: list[tuple[str, float]], title: str) -> str:
    """内联 SVG 饼图：单文件报告不能依赖外部图表库。"""
    vals = [(lab, v) for lab, v in items if v > 0]
    total = sum(v for _, v in vals)
    head = f'<div class="pie-t">{_esc(title)}</div>'
    if not total:
        return f'<div class="pie">{head}<div class="empty">无缺陷</div></div>'
    cx = cy = 90
    r = 80
    a0 = -math.pi / 2
    paths = []
    legend = []
    for i, (lab, v) in enumerate(vals):
        color = _PIE_COLORS[i % len(_PIE_COLORS)]
        if len(vals) == 1:
            paths.append(f'<circle cx="{cx}" cy="{cy}" r="{r}" fill="{color}"/>')
        else:
            a1 = a0 + 2 * math.pi * v / total
            x0, y0 = cx + r * math.cos(a0), cy + r * math.sin(a0)
            x1, y1 = cx + r * math.cos(a1), cy + r * math.sin(a1)
            large = 1 if (a1 - a0) > math.pi else 0
            paths.append(
                f'<path d="M{cx},{cy} L{x0:.2f},{y0:.2f} '
                f'A{r},{r} 0 {large} 1 {x1:.2f},{y1:.2f} Z" fill="{color}">'
                f'<title>{_esc(lab)}：{v:g}</title></path>')
            a0 = a1
        legend.append(f'<div class="lg"><i style="background:{color}"></i>'
                      f'{_esc(lab)} <b>{v:g}</b>（{v / total * 100:.1f}%）</div>')
    return (f'<div class="pie">{head}'
            f'<svg viewBox="0 0 180 180" width="180" height="180" role="img" '
            f'aria-label="{_esc(title)}">{"".join(paths)}</svg>'
            f'<div class="legend">{"".join(legend)}</div></div>')


def _stats_tables_html(agg: dict, include_dev: bool) -> str:
    def _table(title: str, buckets: list[dict], name_hdr: str,
               rate_hdr: str, rate_of) -> str:
        if not buckets:
            return ""
        rows = "".join(
            f"<tr><td>{_esc(b['label'])}</td><td class='mono'>{b['total']}</td>"
            f"<td class='mono'>{b['defects']}</td>"
            f"<td class='mono'>{rate_of(b)}</td></tr>"
            for b in buckets)
        return (f"<h3 class='sub'>{_esc(title)}</h3><table>"
                f"<thead><tr><th>{_esc(name_hdr)}</th><th style='width:80px'>案例数</th>"
                f"<th style='width:110px'>缺陷数(失败+异常)</th>"
                f"<th style='width:90px'>{_esc(rate_hdr)}</th></tr></thead>"
                f"<tbody>{rows}</tbody></table>")

    rate = lambda b: _pct(b["defects"], agg["total"])
    parts = [
        _table("按检查类别", agg["by_kind"], "检查类别", "缺陷率", rate),
        _table("按模块", agg["by_module"], "模块", "缺陷率", rate),
    ]
    if include_dev:
        parts.append(_table(
            "按研发人员", agg["by_dev"], "研发人员", "缺陷密度",
            lambda b: f"{b['density']:.1f}%"))
    caliber = (f"缺陷率 = 该类缺陷数 / 总案例数（本次 {agg['total']} 条）；"
               "缺陷 = 失败 + 异常。")
    if include_dev:
        caliber += "研发缺陷密度 = 该研发缺陷数 / 该研发案例数。"
    return "".join(parts) + f'<div class="caliber">{_esc(caliber)}</div>'


def _pies_html(agg: dict, include_dev: bool) -> str:
    pies = [
        _pie_svg([(b["label"], b["defects"]) for b in agg["by_module"]],
                 "模块缺陷饼图"),
        _pie_svg([(b["label"], b["defects"]) for b in agg["by_kind"]],
                 "检查类别缺陷饼图"),
    ]
    if include_dev:
        pies.append(_pie_svg(
            [(b["label"], round(b["density"], 1)) for b in agg["by_dev"]],
            "开发人员缺陷密度饼图"))
    return f'<div class="pies">{"".join(pies)}</div>'


def _analysis_html(agg: dict, rows: list[dict], include_dev: bool) -> str:
    kind_rows = _analysis(rows, "kind",
                          lambda k: label(ASSERTION_LABELS, k) or "未注明",
                          agg["total"])
    if not kind_rows and not include_dev:
        return '<div class="empty">本次没有缺陷，无需整改。</div>'

    def _table(items: list[dict], name_hdr: str, rate_hdr: str,
               focus_hdr: str) -> str:
        body = "".join(
            f"<tr><td>{_esc(a['label'])}</td><td class='mono'>{a['defects']}</td>"
            f"<td class='mono'>{a['rate']}</td>"
            + (f"<td class='wrap'>{_esc(a['focus'])}</td>" if focus_hdr else "")
            + f"<td class='wrap'>{_esc(a['manifest'])}</td>"
            f"<td class='wrap'>{_esc(a['suggest'])}</td>"
            f"<td class='wrap mono'>{_esc(a['cases'])}</td></tr>"
            for a in items)
        focus_th = f"<th>{_esc(focus_hdr)}</th>" if focus_hdr else ""
        return (f"<table><thead><tr><th>{_esc(name_hdr)}</th>"
                f"<th style='width:70px'>缺陷数</th><th style='width:80px'>{_esc(rate_hdr)}</th>"
                f"{focus_th}<th>主要表现</th><th>整改建议</th>"
                f"<th style='width:180px'>关联案例</th></tr></thead>"
                f"<tbody>{body}</tbody></table>")

    parts = []
    if kind_rows:
        parts.append("<h3 class='sub'>按检查类别</h3>"
                     + _table(kind_rows, "检查类别", "缺陷率", ""))
    else:
        parts.append('<div class="empty">本次没有缺陷，无需整改。</div>')
    if include_dev:
        dev_rows = _analysis(rows, "developer", lambda k: k, agg["total"])
        for a in dev_rows:
            a["rate"] = next((f"{b['density']:.1f}%" for b in agg["by_dev"]
                              if b["label"] == a["label"]), a["rate"])
        if dev_rows:
            parts.append("<h3 class='sub'>按研发人员</h3>"
                         + _table(dev_rows, "研发人员", "缺陷密度", "主要问题类别"))
    return "".join(parts)


def _overview_html(rows: list[dict], with_report: bool) -> str:
    if not rows:
        return '<div class="empty">没有用例。</div>'
    rep_th = "<th style='width:80px'>报告编号</th>" if with_report else ""
    body = []
    for r in rows:
        v = r["verdict"]
        cls = {"pass": "pass", "fail": "fail", "error": "err"}.get(v, "skip")
        rep_td = f"<td class='mono'>{_esc(r['report'])}</td>" if with_report else ""
        body.append(
            f"<tr><td class='mono'>{_esc(r['case_code'])}</td>"
            f"<td class='wrap'>{_esc(r['task'])}</td>"
            f"<td class='wrap'>{_esc(r['title'])}</td>"
            f"<td class='wrap'>{_esc(r['test_point'])}</td>"
            f"<td class='wrap'>{_esc(r['point'])}</td>"
            f"<td class='sql'>{_esc(r['sql'])}</td>"
            f"<td class='wrap mono'>{_esc(r['expected']) or '—'}"
            + (f"<br><span class='muted'>{_esc(r['tol'])}</span>" if r["tol"] else "")
            + f"</td><td class='wrap'><span class='tag {cls}'>"
            f"{_VERDICT_LABEL.get(v, v)}</span> {_esc(_exec_desc(r))}</td>"
            f"{rep_td}</tr>")
    return (f"<div class='scroll'><table><thead><tr>"
            f"<th style='width:70px'>案例编号</th><th style='width:140px'>任务名称</th>"
            f"<th>用例标题</th><th style='width:150px'>测试点</th>"
            f"<th style='width:140px'>所属功能点</th><th>测试sql</th>"
            f"<th style='width:110px'>预期结果</th><th>执行情况说明</th>{rep_th}"
            f"</tr></thead><tbody>{''.join(body)}</tbody></table></div>")


def _stats_bar(agg: dict) -> str:
    return f"""<div class="stats">
  <div class="s"><div class="v">{agg['total']}</div><div class="k">执行用例</div></div>
  <div class="s p"><div class="v">{agg['passed']}</div><div class="k">通过</div></div>
  <div class="s f"><div class="v">{agg['failed']}</div><div class="k">失败</div></div>
  <div class="s e"><div class="v">{agg['errored']}</div><div class="k">执行异常</div></div>
  <div class="s"><div class="v">{agg['skipped']}</div><div class="k">跳过</div></div>
</div>"""


def _report_sections(agg: dict, rows: list[dict], include_dev: bool,
                     with_report: bool) -> str:
    dev_line = ""
    if not include_dev and agg["by_dev"]:
        b = agg["by_dev"][0]
        dev_line = (f'<div class="caliber">研发缺陷密度：{_esc(b["label"])} '
                    f'{b["defects"]}/{b["total"]} = {b["density"]:.1f}%</div>')
    return f"""<div class="card">
  <h2>缺陷统计<span class="n">{agg['defects']} 条缺陷 / {agg['total']} 条案例</span></h2>
  <div class="body">{_stats_tables_html(agg, include_dev)}{dev_line}</div>
</div>

<div class="card">
  <h2>统计图</h2>
  <div class="body">{_pies_html(agg, include_dev)}</div>
</div>

<div class="card">
  <h2>整改问题分析</h2>
  <div class="body">{_analysis_html(agg, rows, include_dev)}</div>
</div>"""


_COV_TAG_CLS = {
    "covered": "pass",
    "suspect": "err",
    "case_only": "err",
    "missing": "fail",
    "manual": "skip",
}


def _coverage_html(proof: dict) -> str:
    s = proof.get("summary") or {}
    pts = proof.get("points") or []
    if not pts:
        return ""

    rule_rows = []
    for pt in pts:
        fp_head = f"#{pt['seq']} {pt['name']}"
        layer_txt = pt.get("layer_label") or "未识别分层"
        for r in pt.get("auto_rules") or []:
            ids = "、".join(f"rule#{i}" for i in r.get("rule_ids", [])[:6]) or "—"
            cases = "、".join(r.get("case_codes") or []) or "—"
            cls = _COV_TAG_CLS.get(r["status"], "skip")
            rule_rows.append(
                f"<tr><td class='wrap'>{_esc(fp_head)}</td>"
                f"<td><span class='tag kind'>{_esc(layer_txt)}</span></td>"
                f"<td class='wrap'>{_esc(r['label'])}<br><span class='muted mono'>{_esc(r['slot'])}</span></td>"
                f"<td class='wrap mono'>{_esc(ids)}</td>"
                f"<td><span class='tag {cls}'>{_esc(r['status_label'])}</span></td>"
                f"<td class='wrap mono'>{_esc(cases)}</td>"
                f"<td class='wrap'>{_esc(r.get('note') or '—')}</td></tr>"
            )
        for m in pt.get("manual_rules") or []:
            rule_rows.append(
                f"<tr><td class='wrap'>{_esc(fp_head)}</td>"
                f"<td><span class='tag kind'>{_esc(layer_txt)}</span></td>"
                f"<td class='wrap'>{_esc(m['label'])}</td>"
                f"<td class='mono'>rule#{m['rule_id']}</td>"
                f"<td><span class='tag skip'>{_esc(m['status_label'])}</span></td>"
                f"<td class='mono'>—</td>"
                f"<td class='wrap muted'>{_esc(m.get('rule_desc') or m.get('reason') or '')}</td></tr>"
            )
        if not pt.get("auto_rules") and not pt.get("manual_rules"):
            rule_rows.append(
                f"<tr><td class='wrap'>{_esc(fp_head)}</td>"
                f"<td><span class='tag skip'>{_esc(layer_txt)}</span></td>"
                f"<td colspan='5' class='muted'>未识别出对应数据分层或无启用规则</td></tr>"
            )

    col_rows = []
    for pt in pts:
        fp_head = f"#{pt['seq']} {pt['name']}"
        tbl = pt.get("target_table") or "—"
        cs = pt.get("column_stats") or {}
        if not pt.get("target_table_found"):
            col_rows.append(
                f"<tr><td class='wrap'>{_esc(fp_head)}</td>"
                f"<td class='mono'>{_esc(tbl)}</td>"
                f"<td class='mono'>—</td>"
                f"<td colspan='2' class='muted'>DDL 中未找到该目标表字段定义</td></tr>"
            )
            continue
        cov_bits = [
            f"{c['name']}（{'、'.join(x['code'] for x in c['cases'])}）"
            for c in pt.get("columns") or [] if c.get("covered")
        ]
        unc = pt.get("uncovered_columns") or []
        unc_html = (
            " ".join(f"<span class='tag err mono'>{_esc(x)}</span>" for x in unc)
            if unc else "<span class='tag pass'>无</span>"
        )
        col_rows.append(
            f"<tr><td class='wrap'>{_esc(fp_head)}</td>"
            f"<td class='mono'>{_esc(tbl)}</td>"
            f"<td class='mono'>{cs.get('covered', 0)}/{cs.get('total', 0)}（{_pct(cs.get('covered', 0), cs.get('total', 0))}）</td>"
            f"<td class='wrap mono'>{_esc('；'.join(cov_bits)) or '—'}</td>"
            f"<td class='wrap'>{unc_html}</td></tr>"
        )

    std_block = ""
    sd = s.get("std_dict") or {}
    if sd.get("sdm_tables"):
        if not sd.get("loaded"):
            std_block = (
                "<h3 class='sub'>三、SDM 标准数据字典对账</h3>"
                "<div class='caliber'>检测到 SDM 目标表，但尚未导入全局标准数据字典（请在「配置 → 数据字典」上传报送工作簿）。</div>"
            )
        else:
            sd_cls_map = {
                "code_ok": "pass", "field_ok": "pass",
                "code_std_missing": "fail", "code_table_missing": "fail",
                "field_missing": "err",
            }
            sem_lbl_map = {
                "checked_ok": "语义一致", "mismatch": "语义冲突",
                "available": "代码表有语义", "skipped": "无语义已跳过",
            }
            sd_rows = []
            for tbl_item in sd.get("tables") or []:
                tname = tbl_item.get("table_name") or "—"
                for col in tbl_item.get("columns") or []:
                    st = col.get("status") or ""
                    cls = sd_cls_map.get(st, "skip")
                    cat_txt = (
                        f"{col['code_category']}（{col['code_count']}项）"
                        if col.get("code_category") else "—"
                    )
                    sem_txt = sem_lbl_map.get(col.get("semantic_status") or "", "—") if col.get("is_code_col") else "—"
                    sd_rows.append(
                        f"<tr><td class='mono'>{_esc(tname)}</td>"
                        f"<td class='mono'>{_esc(col['name'])}</td>"
                        f"<td class='wrap'>{_esc(col.get('std_cn') or '—')}</td>"
                        f"<td>{_esc(col.get('std_type') or col.get('std_format') or '—')}</td>"
                        f"<td class='wrap'>{_esc(cat_txt)}</td>"
                        f"<td><span class='tag {cls}'>{_esc(col.get('status_label') or '—')}</span></td>"
                        f"<td>{_esc(sem_txt)}</td>"
                        f"<td class='wrap'>{_esc(col.get('std_note') or col.get('note') or '—')}</td></tr>"
                    )
            std_block = (
                f"<h3 class='sub'>三、SDM 标准数据字典对账（{_esc(sd.get('text', '').strip('（）'))}）</h3>"
                "<div class='scroll'><table><thead><tr>"
                "<th style='width:140px'>SDM 目标表</th><th style='width:140px'>字段英文名</th>"
                "<th style='width:120px'>标准中文名</th><th style='width:86px'>类型</th>"
                "<th style='width:140px'>代码分类</th><th style='width:110px'>字典状态</th>"
                "<th style='width:96px'>语义校验</th><th>核对说明 / 越界预警</th>"
                f"</tr></thead><tbody>{''.join(sd_rows)}</tbody></table></div>"
            )

    mode_note = (f"<div class='caliber'>模式说明：{_esc(s['mode_note'])}</div>"
                 if s.get("mode_note") else "")
    return f"""<div class="card">
  <h2>遍历覆盖证明<span class="n">{_esc(s.get('headline') or '')}</span></h2>
  <div class="body">
    <h3 class="sub">一、功能点 × 规则库遍历对账</h3>
    <div class="scroll"><table>
      <thead><tr><th style="width:150px">功能点</th><th style="width:96px">识别分层</th>
      <th style="width:150px">规则槽位 / 检查项</th><th style="width:110px">规则行</th>
      <th style="width:100px">状态</th><th style="width:110px">关联用例</th>
      <th>说明 / SQL语义核对</th></tr></thead>
      <tbody>{''.join(rule_rows)}</tbody>
    </table></div>
    <h3 class="sub">二、目标表字段覆盖矩阵</h3>
    <div class="scroll"><table>
      <thead><tr><th style="width:150px">功能点</th><th style="width:140px">目标表</th>
      <th style="width:110px">覆盖列数</th><th>已覆盖字段及关联用例</th>
      <th style="width:200px">0覆盖字段（待确认）</th></tr></thead>
      <tbody>{''.join(col_rows)}</tbody>
    </table></div>
    {std_block}
    {mode_note}
    <div class="caliber">口径说明：规则遍历分母仅含适用分层下的自动规则槽位，人工核查项单独计列不混入分母；目标表字段覆盖在项目级按唯一物理目标表去重统计（表级 COUNT(*) 不计为全列覆盖），0覆盖字段客观呈现供结合业务口径确认。</div>
  </div>
</div>"""


def build_html(db: Session, project: Project, run: Run, results: list[CaseResult],
               groups: list[dict]) -> str:
    concl, level = _conclusion(run, project)
    rows = _collect_rows(db, project, run, results)
    agg = _aggregate(rows)
    proof = coverage.build_coverage_proof(project, db=db)
    is_demo = bool(getattr(run, "is_demo", False))

    def _status(g: dict) -> str:
        bits = []
        if g["failed"]:
            bits.append(f"{g['failed']} 条超容差")
        if g["errored"]:
            bits.append(f"{g['errored']} 条异常")
        # 通过数没覆盖全部用例（含 skip）时不能叫「全部通过」：缺行按未执行计
        missing = max(0, g["total"] - g["passed"] - g["failed"] - g["errored"])
        if not bits and not missing:
            return "<span class='tag pass'>全部通过</span>"
        if missing:
            bits.append(f"{missing} 条未验证")
        cls = "fail" if g["failed"] else ("err" if g["errored"] else "skip")
        return f"<span class='tag {cls}'>{'，'.join(bits)}</span>"

    group_rows = "".join(
        f"<tr><td>{g['seq']}</td><td>{_esc(g['name'])}</td>"
        f"<td><span class='tag kind'>{_esc(label(DTU_LABELS, g['dtu_type']))}</span></td>"
        f"<td class='mono'>{g['passed']}/{g['total']}</td>"
        f"<td>{_pct(g['passed'], g['total'])}</td>"
        f"<td>{_status(g)}</td></tr>"
        for g in groups
    )

    started = run.started_at.strftime("%Y-%m-%d %H:%M:%S") if run.started_at else "—"
    finished = run.finished_at.strftime("%H:%M:%S") if run.finished_at else "—"
    trig = {"manual": "页面手动触发", "cli": "命令行", "schedule": "定时任务",
            "offline": "离线回填（内网执行后上传）",
            "query": "查数验证（任务来源库）"}.get(run.trigger or "manual", run.trigger)
    target_label = "演示库（SQLite）" if is_demo else (run.dialect or "—")
    demo_block = ""
    if is_demo:
        demo_block = """<div class="trace">
  <h3>本次连接的是内置演示库（SQLite）</h3>
  <p>演示数据只用于验证「用例、SQL、报告」这条流程，<b>不能作为真实系统的验收依据</b>。
     要验证真实库，请先在项目「连接设置」里配置目标库，再回到执行页确认「当前目标」。</p>
</div>"""

    return f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>测试执行报告 · {_esc(project.name)}</title>
<style>{_CSS}</style></head>
<body><div class="wrap">

<div class="topbar">
  <div class="brand"><span class="dot"></span>
    <div>数据表处理测试工坊<small>需求 · 功能点 · 用例 · SQL · 执行报告</small></div>
  </div>
  <div class="rid">报告编号 R{run.id:06d}</div>
</div>

<div class="head">
  <h1>{_esc(project.name)} · 测试执行报告</h1>
  <div class="meta">
    <span>执行时间：{started} — {finished}</span>
    <span>目标库：{_esc(target_label)}</span>
    <span>触发方式：{_esc(trig)}</span>
    <span>数据状态：{_transaction_label(run)}</span>
  </div>
  <div class="meta">
    <span class="long">连接：{_esc(run.dsn_masked or '（演示库）')}</span>
  </div>
  <div class="meta">
    <span>来源任务：{_esc(getattr(project, 'source_task_id', '') or '—（手工建项目）')}</span>
    <span>研发人员：{_esc(getattr(project, 'developer', '') or '未注明')}</span>
  </div>
  {f"<div class='meta'><span>平台任务拉取时间：{_esc(project.source_pulled_at.strftime('%Y-%m-%d %H:%M:%S'))}</span></div>" if getattr(project, 'source_pulled_at', None) else ''}
  {f"<div class='meta'><span class='long'>来源指纹（SHA-256）需求 {_esc(project.source_req_sha256)} · 口径 {_esc(project.source_caliber_sha256)} · DDL {_esc(project.source_ddl_sha256)}</span></div>" if getattr(project, 'source_pulled_at', None) else ''}
</div>

{demo_block}

<div class="verdict {level}">
  <div class="big">{_pct(run.passed, run.total)}<small>通过率</small></div>
  <div class="line">{_esc(concl)}</div>
</div>

{_trace_block(run)}

{_stats_bar(agg)}

{_report_sections(agg, rows, include_dev=False, with_report=False)}

<div class="card">
  <h2>功能点通过情况</h2>
  <div class="body"><div class="scroll"><table>
    <thead><tr><th style="width:48px">序号</th><th>功能点</th><th style="width:96px">变换类型</th>
    <th style="width:80px">通过/总数</th><th style="width:66px">通过率</th><th style="width:126px">状态</th></tr></thead>
    <tbody>{group_rows}</tbody>
  </table></div></div>
</div>

{_coverage_html(proof)}

<div class="card">
  <h2>附录 · 案例总览<span class="n">{len(rows)} 条 · 按案例模板列展示</span></h2>
  <div class="body">{_overview_html(rows, with_report=False)}</div>
</div>

<div class="foot">
  容差规则：条数 / 唯一性 / 非空 / 值域 / 时序类为精确匹配；勾稽 / 精度类按各用例设定的容差判定，具体数值见案例总览「预期结果」列下的容差标注。<br>
  本报告由数据表处理测试工坊自动生成 · {datetime.now():%Y-%m-%d %H:%M:%S}
</div>

</div></body></html>"""


# ---------------------------------------------------------------- Excel
def _xl_head(ws, row: int, headers: list[str]):
    from openpyxl.styles import Font, PatternFill
    for j, h in enumerate(headers, start=1):
        c = ws.cell(row, j, h)
        c.font = Font(bold=True, size=10)
        c.fill = PatternFill("solid", fgColor="F2F4F7")


def _xl_stats_sheet(ws, agg: dict) -> dict:
    """缺陷统计 sheet：三张表 stacked，返回饼图数据源位置。"""
    from openpyxl.styles import Font
    row = 1
    refs: dict[str, tuple[int, int]] = {}

    def table(key: str, title: str, buckets: list[dict],
              name_hdr: str, rate_hdr: str, density: bool = False):
        nonlocal row
        ws.cell(row, 1, title).font = Font(bold=True, size=11)
        row += 1
        hdr = row
        _xl_head(ws, hdr, [name_hdr, "案例数", "缺陷数(失败+异常)", rate_hdr])
        row += 1
        for b in buckets:
            ws.cell(row, 1, _safe_cell(b["label"]))
            ws.cell(row, 2, b["total"])
            ws.cell(row, 3, b["defects"])
            if density:
                c = ws.cell(row, 4, round(b["density"], 1))
                c.number_format = '0.0"%"'
            else:
                ws.cell(row, 4, _pct(b["defects"], agg["total"]))
            row += 1
        refs[key] = (hdr, len(buckets))
        row += 1

    table("kind", "检查类别缺陷统计", agg["by_kind"], "检查类别", "缺陷率")
    table("module", "模块缺陷统计", agg["by_module"], "模块", "缺陷率")
    table("dev", "研发人员缺陷密度", agg["by_dev"], "研发人员",
          "缺陷密度(缺陷/该研发案例)", density=True)
    ws.cell(row, 1, f"缺陷率 = 该类缺陷数 / 总案例数（本次 {agg['total']} 条）；"
                    "缺陷 = 失败 + 异常。研发缺陷密度 = 该研发缺陷数 / 该研发案例数。")
    for col, w in zip("ABCD", (30, 10, 20, 26)):
        ws.column_dimensions[col].width = w
    return refs


def _xl_charts_sheet(wb, ws_stats, refs: dict, include_dev: bool):
    from openpyxl.chart import PieChart, Reference
    from openpyxl.chart.label import DataLabelList
    ws = wb.create_sheet("统计图")

    def pie(title: str, key: str, col: int, anchor: str, percent: bool = True):
        hdr, n = refs.get(key, (0, 0))
        if not n:
            return
        ch = PieChart()
        ch.title = title
        ch.style = 10
        ch.add_data(Reference(ws_stats, min_col=col, min_row=hdr, max_row=hdr + n),
                    titles_from_data=True)
        ch.set_categories(Reference(ws_stats, min_col=1,
                                    min_row=hdr + 1, max_row=hdr + n))
        ch.dataLabels = DataLabelList()
        ch.dataLabels.showPercent = percent
        ch.dataLabels.showVal = not percent
        if not percent:
            ch.dataLabels.numFmt = '0.0"%"'
        ch.legend.position = "r"
        ch.width = 12
        ch.height = 8
        ws.add_chart(ch, anchor)

    pie("模块缺陷饼图", "module", 3, "A1")
    pie("检查类别缺陷饼图", "kind", 3, "J1")
    if include_dev:
        pie("开发人员缺陷密度饼图", "dev", 4, "S1", percent=False)


def _xl_analysis_sheet(ws, agg: dict, rows: list[dict], include_dev: bool):
    from openpyxl.styles import Alignment, Font
    wrap = Alignment(wrap_text=True, vertical="top")
    row = 1

    def table(title: str, items: list[dict], name_hdr: str,
              rate_hdr: str, focus_hdr: str):
        nonlocal row
        ws.cell(row, 1, title).font = Font(bold=True, size=11)
        row += 1
        headers = [name_hdr, "缺陷数", rate_hdr]
        if focus_hdr:
            headers.append(focus_hdr)
        headers += ["主要表现", "整改建议", "关联案例"]
        _xl_head(ws, row, headers)
        row += 1
        for a in items:
            vals = [a["label"], a["defects"], a["rate"]]
            if focus_hdr:
                vals.append(a["focus"])
            vals += [a["manifest"], a["suggest"], a["cases"]]
            for j, v in enumerate(vals, start=1):
                ws.cell(row, j, _safe_cell(v)).alignment = wrap
            row += 1
        row += 1

    kind_rows = _analysis(rows, "kind",
                          lambda k: label(ASSERTION_LABELS, k) or "未注明",
                          agg["total"])
    if kind_rows:
        table("按检查类别", kind_rows, "检查类别", "缺陷率", "")
    else:
        ws.cell(row, 1, "本次没有缺陷，无需整改。")
        row += 2
    if include_dev:
        dev_rows = _analysis(rows, "developer", lambda k: k, agg["total"])
        for a in dev_rows:
            a["rate"] = next((f"{b['density']:.1f}%" for b in agg["by_dev"]
                              if b["label"] == a["label"]), a["rate"])
        if dev_rows:
            table("按研发人员", dev_rows, "研发人员", "缺陷密度", "主要问题类别")
    for col, w in zip("ABCDEFG", (24, 8, 10, 22, 44, 56, 30)):
        ws.column_dimensions[col].width = w


def _xl_overview_sheet(ws, rows: list[dict], with_report: bool):
    from openpyxl.styles import Alignment, PatternFill
    wrap = Alignment(wrap_text=True, vertical="top")
    fail_fill = PatternFill("solid", fgColor="FDECEB")
    err_fill = PatternFill("solid", fgColor="FDF3E2")
    headers = ["案例编号", "任务名称", "用例标题", "测试点", "所属功能点", "测试sql",
               "预期结果", "执行情况说明"]
    if with_report:
        headers.append("报告编号")
    _xl_head(ws, 1, headers)
    for i, r in enumerate(rows, start=2):
        expected = r["expected"] or ""
        if r["tol"]:
            expected += f"\n容差 {r['tol']}"
        vals = [r["case_code"], r["task"], r["title"], r["test_point"], r["point"], r["sql"],
                expected, _exec_desc(r)]
        if with_report:
            vals.append(r["report"])
        for j, v in enumerate(vals, start=1):
            c = ws.cell(i, j, _safe_cell(v))
            c.alignment = wrap
            if r["verdict"] == "fail":
                c.fill = fail_fill
            elif r["verdict"] == "error":
                c.fill = err_fill
    widths = (10, 26, 40, 26, 26, 60, 18, 44) + ((10,) if with_report else ())
    for col, w in zip("ABCDEFGHI", widths):
        ws.column_dimensions[col].width = w
    ws.freeze_panes = "A2"
    last = "I" if with_report else "H"
    ws.auto_filter.ref = f"A1:{last}{max(1, len(rows) + 1)}"


def _xl_summary_single(ws, project: Project, run: Run, agg: dict, groups: list[dict],
                       proof: dict | None = None):
    from openpyxl.styles import Alignment, Font
    concl, _level = _conclusion(run, project)
    is_demo = bool(getattr(run, "is_demo", False))
    rows = [
        ("项目名称", project.name),
        ("报告编号", f"R{run.id:06d}"),
        ("来源任务", getattr(project, "source_task_id", "") or "—（手工建项目）"),
        ("研发人员", getattr(project, "developer", "") or "未注明"),
        ("平台任务拉取时间", project.source_pulled_at.strftime("%Y-%m-%d %H:%M:%S")
         if getattr(project, "source_pulled_at", None) else "—"),
        ("来源需求 SHA-256", getattr(project, "source_req_sha256", "") or "—"),
        ("来源口径 SHA-256", getattr(project, "source_caliber_sha256", "") or "—"),
        ("来源 DDL SHA-256", getattr(project, "source_ddl_sha256", "") or "—"),
        ("执行时间", run.started_at.strftime("%Y-%m-%d %H:%M:%S") if run.started_at else ""),
        ("目标库", "演示库（SQLite）" if is_demo else run.dialect),
        ("连接", run.dsn_masked or "（演示库）"),
        ("数据状态", _transaction_label(run)),
    ]
    if is_demo:
        rows.append(("执行环境提示", "内置演示库，示例数据，不能作为真实系统的验收依据"))
    if agg["by_dev"]:
        b = agg["by_dev"][0]
        rows.append(("研发缺陷密度", f"{b['label']} {b['defects']}/{b['total']} "
                                    f"= {b['density']:.1f}%"))
    rows += [
        ("", ""),
        ("结论", concl),
        ("执行用例", run.total),
        ("通过", run.passed),
        ("失败（超容差）", run.failed),
        ("执行异常", run.errored),
        ("跳过", run.skipped),
        ("通过率", _pct(run.passed, run.total)),
        ("可追溯性", _pct_ratio(getattr(run, "evidence_ratio", 1.0))),
    ]
    if proof and proof.get("summary"):
        ps = proof["summary"]
        rows.append(("规则遍历覆盖", ps.get("rule_text", "")))
        rows.append(("目标表字段覆盖", ps.get("column_text", "")))
        sd = ps.get("std_dict") or {}
        if sd.get("sdm_tables"):
            rows.append(("标准数据字典对账", (sd.get("text") or "").strip("（）")))
    for i, (k, v) in enumerate(rows, start=1):
        ws.cell(i, 1, k).font = Font(bold=True, size=10)
        ws.cell(i, 2, _safe_cell(v))
    ws.column_dimensions["A"].width = 16
    ws.column_dimensions["B"].width = 78
    ws.cell(len(rows) + 2, 1, "功能点通过情况").font = Font(bold=True, size=11)
    hdr_row = len(rows) + 3
    _xl_head(ws, hdr_row, ["序号", "功能点", "变换类型", "通过/总数", "失败", "异常", "跳过"])
    for i, g in enumerate(groups, start=hdr_row + 1):
        ws.cell(i, 1, g["seq"])
        ws.cell(i, 2, _safe_cell(g["name"])).alignment = Alignment(
            wrap_text=True, vertical="top")
        ws.cell(i, 3, _safe_cell(label(DTU_LABELS, g["dtu_type"])))
        ws.cell(i, 4, f"{g['passed']}/{g['total']}")
        ws.cell(i, 5, g["failed"])
        ws.cell(i, 6, g["errored"])
        ws.cell(i, 7, g.get("skipped", 0))
    for col, w in zip("ABCDEFG", (6, 46, 12, 12, 8, 8, 8)):
        ws.column_dimensions[col].width = w


def _xl_coverage_sheet(ws, proof: dict) -> None:
    from openpyxl.styles import Alignment, Font, PatternFill
    wrap = Alignment(wrap_text=True, vertical="top")
    miss_fill = PatternFill("solid", fgColor="FDECEB")
    warn_fill = PatternFill("solid", fgColor="FDF3E2")
    manual_fill = PatternFill("solid", fgColor="F2F4F7")
    s = proof.get("summary") or {}
    pts = proof.get("points") or []

    row = 1
    ws.cell(row, 1, "一、功能点 × 规则库遍历对账").font = Font(bold=True, size=11)
    ws.cell(row, 2, _safe_cell(s.get("headline", "")))
    row += 1
    _xl_head(ws, row, ["功能点", "识别分层", "规则槽位 / 检查项", "规则行", "状态", "关联用例", "说明"])
    row += 1
    for pt in pts:
        fp_head = f"#{pt['seq']} {pt['name']}"
        layer_txt = pt.get("layer_label") or "未识别分层"
        for r in pt.get("auto_rules") or []:
            vals = [
                fp_head, layer_txt, f"{r['label']} ({r['slot']})",
                "、".join(f"rule#{i}" for i in r.get("rule_ids", [])[:6]) or "—",
                r["status_label"],
                "、".join(r.get("case_codes") or []) or "—",
                r.get("note") or "",
            ]
            fill = (miss_fill if r["status"] == "missing"
                    else (warn_fill if r["status"] in ("suspect", "case_only") else None))
            for j, v in enumerate(vals, start=1):
                c = ws.cell(row, j, _safe_cell(v))
                c.alignment = wrap
                if fill is not None:
                    c.fill = fill
            row += 1
        for m in pt.get("manual_rules") or []:
            vals = [
                fp_head, layer_txt, m["label"], f"rule#{m['rule_id']}",
                m["status_label"], "—", m.get("rule_desc") or m.get("reason") or "",
            ]
            for j, v in enumerate(vals, start=1):
                c = ws.cell(row, j, _safe_cell(v))
                c.alignment = wrap
                c.fill = manual_fill
            row += 1

    row += 1
    ws.cell(row, 1, "二、目标表字段覆盖矩阵").font = Font(bold=True, size=11)
    row += 1
    _xl_head(ws, row, ["功能点", "目标表", "字段名", "类型", "主键", "覆盖状态", "关联用例"])
    row += 1
    for pt in pts:
        fp_head = f"#{pt['seq']} {pt['name']}"
        tbl = pt.get("target_table") or "—"
        if not pt.get("target_table_found"):
            vals = [fp_head, tbl, "—", "—", "—", "DDL未找到表", "—"]
            for j, v in enumerate(vals, start=1):
                ws.cell(row, j, _safe_cell(v)).alignment = wrap
            row += 1
            continue
        for col in pt.get("columns") or []:
            cases_txt = "、".join(f"{x['code']}({x['label']})" for x in col.get("cases") or []) or "—"
            vals = [
                fp_head, tbl, col["name"], col.get("type_raw") or "",
                "PK" if col.get("is_pk") else "",
                "已覆盖" if col.get("covered") else "0覆盖",
                cases_txt,
            ]
            for j, v in enumerate(vals, start=1):
                c = ws.cell(row, j, _safe_cell(v))
                c.alignment = wrap
                if not col.get("covered"):
                    c.fill = warn_fill
            row += 1

    sd = s.get("std_dict") or {}
    if sd.get("sdm_tables"):
        row += 1
        ws.cell(row, 1, "三、SDM 标准数据字典对账").font = Font(bold=True, size=11)
        ws.cell(row, 2, _safe_cell(sd.get("text") or ""))
        row += 1
        if not sd.get("loaded"):
            ws.cell(row, 1, "尚未导入全局标准数据字典（请在「配置 → 数据字典」上传报送工作簿）")
            row += 1
        else:
            sem_lbl_map = {
                "checked_ok": "语义一致", "mismatch": "语义冲突",
                "available": "代码表有语义", "skipped": "无语义已跳过",
            }
            _xl_head(ws, row, ["SDM 目标表", "字段英文名", "标准中文名", "类型 / 代码分类", "字典状态", "语义校验", "核对说明"])
            row += 1
            for tbl_item in sd.get("tables") or []:
                tname = tbl_item.get("table_name") or "—"
                for col in tbl_item.get("columns") or []:
                    st = col.get("status") or ""
                    cat_txt = (
                        f"{col.get('std_type') or '代码类'}｜{col['code_category']}({col['code_count']}项)"
                        if col.get("code_category") else (col.get("std_type") or col.get("std_format") or "—")
                    )
                    sem_txt = sem_lbl_map.get(col.get("semantic_status") or "", "—") if col.get("is_code_col") else "—"
                    vals = [
                        tname, col["name"], col.get("std_cn") or "—", cat_txt,
                        col.get("status_label") or "—", sem_txt,
                        col.get("note") or col.get("std_note") or "",
                    ]
                    fill = (miss_fill if st in ("code_std_missing", "code_table_missing")
                            else (warn_fill if (st == "field_missing" or col.get("semantic_status") == "mismatch" or col.get("range_issues")) else None))
                    for j, v in enumerate(vals, start=1):
                        c = ws.cell(row, j, _safe_cell(v))
                        c.alignment = wrap
                        if fill is not None:
                            c.fill = fill
                    row += 1

    row += 1
    ws.cell(row, 1, "口径说明：规则遍历分母仅含自动规则槽位，人工核查项单独计列；"
                    "目标表字段覆盖在项目级按唯一物理目标表去重统计，按断言 SQL 显式引用统计。")
    for col, w in zip("ABCDEFG", (28, 18, 26, 22, 16, 16, 48)):
        ws.column_dimensions[col].width = w


def build_excel(db: Session, project: Project, run: Run, results: list[CaseResult],
                groups: list[dict], path: Path) -> None:
    from openpyxl import Workbook
    rows = _collect_rows(db, project, run, results)
    agg = _aggregate(rows)
    proof = coverage.build_coverage_proof(project, db=db)
    wb = Workbook()
    ws = wb.active
    ws.title = "执行汇总"
    _xl_summary_single(ws, project, run, agg, groups, proof=proof)
    refs = _xl_stats_sheet(wb.create_sheet("缺陷统计"), agg)
    _xl_charts_sheet(wb, wb["缺陷统计"], refs, include_dev=False)
    _xl_analysis_sheet(wb.create_sheet("整改问题分析"), agg, rows, include_dev=False)
    _xl_coverage_sheet(wb.create_sheet("遍历覆盖证明"), proof)
    _xl_overview_sheet(wb.create_sheet("案例总览"), rows, with_report=False)
    path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(path)


# ---------------------------------------------------------------- 批量（跨项目）
def _batch_concl(per: list[dict], agg: dict) -> tuple[str, str]:
    n = len(per)
    if agg["total"] == 0:
        return "所选项目没有可执行的用例。", "warn"
    parts = []
    if agg["failed"]:
        parts.append(f"{agg['failed']} 条超出容差")
    if agg["errored"]:
        parts.append(f"{agg['errored']} 条执行异常")
    head = (f"{n} 个项目合计 {agg['total']} 条用例，{agg['passed']} 条通过"
            + ("，" + "、".join(parts) if parts else ""))
    if agg["skipped"]:
        head += f"，另有 {agg['skipped']} 条未执行，结论不完整"
        return head + "。", "warn" if not parts else "bad"
    return head + "。", "bad" if parts else "ok"


def _batch_head_blocks(per: list[dict]) -> str:
    demos = [p["name"] for p in per if p["is_demo"]]
    block = ""
    if demos:
        block += ('<div class="trace"><h3>含演示库执行的项目</h3>'
                  '<p>以下项目本次连的是内置演示库，<b>不能作为真实系统的验收依据</b>：</p>'
                  '<ul>' + "".join(f"<li>{_esc(x)}</li>" for x in demos) + '</ul></div>')
    weak = [p for p in per if p["weak_trace"]]
    if weak:
        block += ('<div class="trace"><h3>结论可信度提示</h3>'
                  '<p>以下项目存在无法自动核实依据的用例，先确认依据再看通过率：</p>'
                  '<ul>' + "".join(
                      f"<li>{_esc(p['name'])}：{_esc(p['weak_trace'])}</li>"
                      for p in weak[:8]) + '</ul></div>')
    return block


def _batch_project_table(per: list[dict]) -> str:
    body = "".join(
        f"<tr><td class='wrap'>{_esc(p['name'])}</td>"
        f"<td class='mono'>{_esc(p['task'] or '—')}</td>"
        f"<td class='wrap mono'>{_esc(p['source_snapshot'])}</td>"
        f"<td>{_esc(p['developer'])}</td>"
        f"<td class='mono'>{_esc(p['report'])}</td>"
        f"<td class='mono'>{_esc(p['started'])}</td>"
        f"<td class='mono'>{p['total']}</td>"
        f"<td class='mono'>{p['passed']}/{p['total']}</td>"
        f"<td class='mono'>{_pct(p['passed'], p['total'])}</td>"
        f"<td class='wrap muted'>{_esc(p['note'])}</td></tr>"
        for p in per)
    return (f"<div class='scroll'><table><thead><tr><th>项目</th><th>来源任务</th><th>来源快照</th>"
            f"<th>研发人员</th><th>报告编号</th><th>执行时间</th><th>案例数</th>"
            f"<th>通过/总数</th><th>通过率</th><th>备注</th></tr></thead>"
            f"<tbody>{body}</tbody></table></div>")


def build_batch_html(per: list[dict], agg: dict, rows: list[dict]) -> str:
    concl, level = _batch_concl(per, agg)
    started = min((p["started"] for p in per if p["started"] != "—"), default="—")
    finished = max((p["finished"] for p in per if p["finished"] != "—"), default="—")
    return f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>批量测试执行报告 · {len(per)} 个项目</title>
<style>{_CSS}</style></head>
<body><div class="wrap">

<div class="topbar">
  <div class="brand"><span class="dot"></span>
    <div>数据表处理测试工坊<small>需求 · 功能点 · 用例 · SQL · 执行报告</small></div>
  </div>
  <div class="rid">批量报告 · {len(per)} 个项目</div>
</div>

<div class="head">
  <h1>批量测试执行报告</h1>
  <div class="meta">
    <span>项目数：{len(per)}</span>
    <span>执行时间范围：{started} — {finished}</span>
    <span>汇总口径：各项目最新一次已完成执行</span>
  </div>
  <div class="meta">
    <span class="long">缺陷率 = 该类缺陷数 / 总案例数；研发缺陷密度 = 该研发缺陷数 / 该研发案例数</span>
  </div>
</div>

{_batch_head_blocks(per)}

<div class="verdict {level}">
  <div class="big">{_pct(agg['passed'], agg['total'])}<small>总通过率</small></div>
  <div class="line">{_esc(concl)}</div>
</div>

{_stats_bar(agg)}

<div class="card">
  <h2>执行汇总（按项目）</h2>
  <div class="body">{_batch_project_table(per)}</div>
</div>

{_report_sections(agg, rows, include_dev=True, with_report=True)}

<div class="card">
  <h2>附录 · 案例总览<span class="n">{len(rows)} 条 · 按案例模板列展示</span></h2>
  <div class="body">{_overview_html(rows, with_report=True)}</div>
</div>

<div class="foot">
  容差规则：条数 / 唯一性 / 非空 / 值域 / 时序类为精确匹配；勾稽 / 精度类按各用例设定的容差判定，具体数值见案例总览「预期结果」列下的容差标注。<br>
  本报告由数据表处理测试工坊自动生成 · {datetime.now():%Y-%m-%d %H:%M:%S}
</div>

</div></body></html>"""


def _xl_summary_batch(ws, per: list[dict], agg: dict):
    from openpyxl.styles import Alignment, Font
    concl, _level = _batch_concl(per, agg)
    rows = [
        ("报告类型", "批量测试执行报告（跨项目）"),
        ("生成时间", datetime.now().strftime("%Y-%m-%d %H:%M:%S")),
        ("项目数", len(per)),
        ("汇总口径", "各项目最新一次已完成执行"),
        ("", ""),
        ("结论", concl),
        ("执行用例", agg["total"]),
        ("通过", agg["passed"]),
        ("失败（超容差）", agg["failed"]),
        ("执行异常", agg["errored"]),
        ("跳过", agg["skipped"]),
        ("总通过率", _pct(agg["passed"], agg["total"])),
    ]
    demos = [p["name"] for p in per if p["is_demo"]]
    if demos:
        rows.append(("执行环境提示", "含演示库执行：" + "、".join(demos)
                     + "；不能作为真实系统的验收依据"))
    for i, (k, v) in enumerate(rows, start=1):
        ws.cell(i, 1, k).font = Font(bold=True, size=10)
        ws.cell(i, 2, _safe_cell(v))
    ws.column_dimensions["A"].width = 16
    ws.column_dimensions["B"].width = 78
    base = len(rows) + 2
    ws.cell(base, 1, "执行汇总（按项目）").font = Font(bold=True, size=11)
    _xl_head(ws, base + 1, ["项目", "来源任务", "来源快照", "研发人员", "报告编号", "执行时间",
                            "案例数", "通过", "失败", "异常", "通过率", "备注"])
    for i, p in enumerate(per, start=base + 2):
        vals = [p["name"], p["task"] or "—", p["source_snapshot"], p["developer"], p["report"],
                p["started"], p["total"], p["passed"], p["failed"], p["errored"],
                _pct(p["passed"], p["total"]), p["note"]]
        for j, v in enumerate(vals, start=1):
            ws.cell(i, j, _safe_cell(v)).alignment = Alignment(
                wrap_text=True, vertical="top")
    for col, w in zip("ABCDEFGHIJKL", (36, 16, 48, 12, 12, 20, 8, 8, 8, 8, 10, 24)):
        ws.column_dimensions[col].width = w


def build_batch_excel(per: list[dict], agg: dict, rows: list[dict], path: Path) -> None:
    from openpyxl import Workbook
    wb = Workbook()
    ws = wb.active
    ws.title = "执行汇总"
    _xl_summary_batch(ws, per, agg)
    refs = _xl_stats_sheet(wb.create_sheet("缺陷统计"), agg)
    _xl_charts_sheet(wb, wb["缺陷统计"], refs, include_dev=True)
    _xl_analysis_sheet(wb.create_sheet("整改问题分析"), agg, rows, include_dev=True)
    _xl_overview_sheet(wb.create_sheet("案例总览"), rows, with_report=True)
    path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(path)


def generate_batch(db: Session, entries: list[tuple[Project, Run]],
                   out_dir: Path | None = None) -> tuple[str, str, str]:
    """跨项目批量报告：返回 (batch_id, html_path, xlsx_path)。"""
    out_dir = out_dir or REPORT_DIR
    out_dir.mkdir(parents=True, exist_ok=True)
    rows: list[dict] = []
    per: list[dict] = []
    for p, r in entries:
        results = list(r.results)
        rows += _collect_rows(db, p, r, results)
        ratio = getattr(r, "evidence_ratio", 1.0)
        try:
            weak = float(ratio) < 0.999
        except (TypeError, ValueError):
            weak = False
        notes = (getattr(r, "untraced_notes", "") or "").strip()
        weak_trace = ""
        if weak:
            weak_trace = f"可追溯性 {_pct_ratio(ratio)}"
        elif notes:
            weak_trace = notes.splitlines()[0][:60]
        note_bits = []
        if getattr(p, "is_rehearsal", False):
            note_bits.append("演练项目")
        if getattr(r, "is_demo", False):
            note_bits.append("演示库执行")
        per.append({
            "id": p.id, "name": p.name,
            "task": getattr(p, "source_task_id", "") or "",
            "source_snapshot": (
                f"{p.source_pulled_at.strftime('%Y-%m-%d %H:%M')} · "
                f"REQ {p.source_req_sha256[:12]} / CAL {p.source_caliber_sha256[:12]} / "
                f"DDL {p.source_ddl_sha256[:12]}"
                if getattr(p, "source_pulled_at", None) else "手工项目 / 未记录"
            ),
            "developer": (getattr(p, "developer", "") or "").strip() or "未注明",
            "report": f"R{r.id:06d}",
            "started": r.started_at.strftime("%Y-%m-%d %H:%M") if r.started_at else "—",
            "finished": r.finished_at.strftime("%Y-%m-%d %H:%M") if r.finished_at else "—",
            "total": r.total, "passed": r.passed, "failed": r.failed,
            "errored": r.errored, "skipped": r.skipped,
            "is_demo": bool(getattr(r, "is_demo", False)),
            "weak_trace": weak_trace,
            "note": "、".join(note_bits),
        })
    agg = _aggregate(rows)
    bid = uuid.uuid4().hex[:12]
    html_path = out_dir / f"batch_{bid}.html"
    html_path.write_text(build_batch_html(per, agg, rows), encoding="utf-8")
    xlsx_path = out_dir / f"batch_{bid}.xlsx"
    try:
        build_batch_excel(per, agg, rows, xlsx_path)
        xlsx = str(xlsx_path)
    except Exception as e:
        logger.exception("批量 Excel 报告生成失败")
        xlsx = ""
    return bid, str(html_path), xlsx


# ---------------------------------------------------------------- 入口
def generate(db: Session, project: Project, run: Run, results: list[CaseResult],
             out_dir: Path | None = None) -> tuple[str, str]:
    """生成 HTML + Excel 报告，返回 (html_path, xlsx_path)。"""
    out_dir = out_dir or REPORT_DIR
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = (run.started_at or datetime.now()).strftime("%Y%m%d_%H%M%S")
    safe = "".join(ch for ch in project.name if ch not in r'\/:*?"<>|')[:40] or "report"
    base = f"{stamp}_{safe}_R{run.id:04d}"

    groups = _group_by_point(db, project.id, results)
    run.report_format = REPORT_FORMAT

    html_path = out_dir / f"{base}.html"
    html_path.write_text(build_html(db, project, run, results, groups), encoding="utf-8")

    xlsx_path = out_dir / f"{base}.xlsx"
    try:
        build_excel(db, project, run, results, groups, xlsx_path)
        xlsx = str(xlsx_path)
    except Exception as e:      # openpyxl 没装或写失败，不影响 HTML 报告，但要留痕
        logger.exception("Excel 报告生成失败（run %s）", run.id)
        run.log = (run.log or "") + f"\n[Excel 生成失败] {type(e).__name__}: {e}"
        xlsx = ""

    return str(html_path), xlsx
