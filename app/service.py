"""执行服务：把「跑一遍 + 落库 + 出报告」封装成一处。

为什么不在 API 和 CLI 各写一遍：
这两条路径必须产出完全相同的 Run 记录和报告，否则"页面跑通了、定时任务却算错"
这类问题会非常难查。命令行的存在意义就是替代人工点击，行为不一致等于白做。
"""
from __future__ import annotations

import logging
import traceback
from datetime import datetime
from pathlib import Path

from sqlalchemy.orm import Session

from . import dbconn, demo, report, tasks
from .executor import ExecutionBlocked, RunSummary, run_scripts
from .policy import ExecutionPolicy
from .labels import SCOPE_LABELS, label
from .models import CaseResult, Project, Run

logger = logging.getLogger(__name__)


def collect_items(project: Project, case_ids: list[int] | None = None) -> list[dict]:
    """把项目里的用例摊平成执行器要的结构。"""
    items: list[dict] = []
    for fp in project.points:
        for c in fp.cases:
            if case_ids and c.id not in case_ids:
                continue
            if not c.script:
                continue
            items.append({
                "case_id": c.id,
                "case_code": c.case_code,
                "title": c.title,
                "setup_sql": c.script.setup_sql,
                "act_sql": c.script.act_sql,
                "assert_sql": c.script.assert_sql,
                "teardown_sql": c.script.teardown_sql,
                "expected_value": c.script.expected_value,
                "tolerance_type": c.tolerance_type,
                "tolerance_value": c.tolerance_value,
                "assertion_kind": c.assertion_kind,
            })
    return items


def execute_project(
    db: Session,
    project: Project,
    *,
    dsn: str = "",
    rollback: bool = True,
    run_setup: bool = True,
    trigger: str = "manual",
    case_ids: list[int] | None = None,
    report_dir: Path | None = None,
    assert_only: bool = False,
) -> dict:
    """执行一个项目的全部（或指定）用例。

    抛出 ExecutionBlocked 表示被安全闸门拦下，此时不会写入任何 Run 结果数据。
    返回 dict：run_id / 统计 / 报告路径 / 明细。
    """
    items = collect_items(project, case_ids)
    if not items:
        raise ValueError("没有可执行的脚本，请先生成 SQL")

    dsn = (dsn or "").strip()
    # 没显式给 DSN 时，先看项目里存的连接配置（结构化字段 + 加密密码），
    # 再退到内置演示库 —— 演示库是兜底体验，不该盖过用户配的真实库
    if not dsn:
        from .config import secret_box
        conn_cfg = project.db_conn if isinstance(project.db_conn, dict) else {}
        if (conn_cfg.get("host") or "").strip():
            dsn = dbconn.build_dsn(conn_cfg,
                                   secret_box.decrypt(project.db_password_enc or ""))
            if not dsn:
                # 配了主机却拼不出 DSN，说明类型/库名等字段不完整。
                # 此时绝不能退回演示库：用户以为在验真实库，报告的 PASS 却是演示数据。
                missing = "、".join(dbconn.missing_fields(conn_cfg)) or "连接类型或库名"
                raise ValueError(
                    f"项目已配置主机 {conn_cfg.get('host')}，但连接串无法生成"
                    f"（缺少：{missing}）。已停止执行，请先补全连接设置 —— "
                    "工具不会静默改连演示库。"
                )
    is_demo = not dsn
    if is_demo:
        dsn = demo.db_url()
        demo.ensure_demo_db()
    # 查数验证等路径会显式传 DSN：指向内置演示库时同样按演示库处理，
    # 否则 Oracle 写法的演示 SQL 在 SQLite 上会整批报错
    if dsn == demo.db_url():
        is_demo = True
        demo.ensure_demo_db()

    # 服务端强制回滚优先于请求参数：这是保护内网真实库的最后一闸，
    # 不能让页面上的一个勾选把它绕过去
    from .config import settings
    forced_note = ""
    if settings.force_rollback and not rollback:
        rollback = True
        forced_note = ("⚠ 请求要求允许落库，但服务端启用了强制回滚（DG_FORCE_ROLLBACK），"
                       "本次仍按回滚执行，数据未提交。\n")

    # 演示库是 Oracle 写法跑在 SQLite 上，需要做一次语法兜底。
    # 真实库绝不能走这里 —— 那会把 Oracle 语法改坏。
    if is_demo:
        for it in items:
            for k in ("setup_sql", "act_sql", "assert_sql", "teardown_sql"):
                it[k] = demo.sqlite_compat(it[k])

    # 执行策略在这里一次性构造，执行器只认它。只读校验、DML/DDL 开关、
    # 回滚与超时都收敛到 policy，避免"某个调用路径忘了传参数"。
    # readonly_mode 为 NULL 时按只读处理（默认安全）。
    readonly = getattr(project, "readonly_mode", True) is not False
    policy = ExecutionPolicy(
        rollback=rollback,
        run_setup=run_setup,
        readonly=readonly,
        allow_dml=not readonly,
        allow_ddl=(not readonly) and settings.allow_ddl,
        allow_drop_table=(not readonly) and settings.allow_ddl and settings.allow_drop_table,
        assert_only=assert_only,
        statement_timeout=settings.statement_timeout,
        max_statements=settings.max_statements,
    )

    # 执行前先看一眼依据情况：如果用例本身是编的，跑出来的 PASS 没有意义，
    # 报告里必须标出来，否则就是拿假结论去做验收
    # 审计失败时绝不能默认 1.0：那会在报告里伪造"100% 可追溯"。
    evidence_ratio, untraced = 0.0, "审计未完成，本次结论可信度未知"
    try:
        from .audit import audit_project
        ar = audit_project(project, db=db)
        evidence_ratio = ar.evidence_ratio
        notes = [f"{label(SCOPE_LABELS, f.scope)}/{f.ref}：{f.message}" for f in ar.errors][:10]
        notes += [f"{label(SCOPE_LABELS, f.scope)}/{f.ref}：{f.message}" for f in ar.warns][:10]
        untraced = "\n".join(notes)
    except Exception:
        logger.exception("执行前审计失败（项目 %s）", project.id)

    # 执行快照：用例重新生成后，历史执行仍能回答"当时跑的是哪条 SQL"。
    snapshot = [{
        "case_id": it.get("case_id"),
        "case_code": it.get("case_code"),
        "assert_sql": it.get("assert_sql"),
        "expected_value": it.get("expected_value"),
        "tolerance_type": it.get("tolerance_type"),
        "tolerance_value": it.get("tolerance_value"),
        "assertion_kind": it.get("assertion_kind"),
    } for it in items]

    run = Run(
        project_id=project.id,
        dialect=project.dialect,
        is_demo=is_demo,
        # 演示库不落真实路径：报告要发给别人，本机目录结构没必要暴露
        dsn_masked="演示库（SQLite 内置示例数据）" if is_demo else dbconn.mask_dsn(dsn),
        total=len(items),
        trigger=trigger,
        evidence_ratio=evidence_ratio,
        untraced_notes=untraced,
        script_snapshot=snapshot,
        status="running",
    )
    db.add(run)
    db.flush()
    # 先提交一条 running 记录：进程在长任务中被重启时，至少能查到"这次跑过"，
    # 启动清理会把它标成 interrupted，而不是什么都没有。
    db.commit()

    try:
        tasks.report(20, f"连库执行 {len(items)} 条用例（{'演示库' if is_demo else dbconn.mask_dsn(dsn)}）")
        summary: RunSummary = run_scripts(dsn, project.dialect, items, policy=policy)
    except ExecutionBlocked as e:
        run.status = "blocked"
        run.log = f"安全拦截：{e}"
        run.finished_at = datetime.now()
        db.commit()
        raise
    except Exception as e:
        # 编程错误/连接中断也要留痕，否则"最该查的一次执行"反而无记录
        run.status = "error"
        run.log = f"[执行异常] {type(e).__name__}: {e}\n" + traceback.format_exc(limit=8)
        run.finished_at = datetime.now()
        db.commit()
        logger.exception("执行失败（项目 %s）", project.id)
        raise

    summary.log = forced_note + _explain_all_error(project, summary) + summary.log

    run.status = "done"
    run.rolled_back = summary.rolled_back
    run.passed = summary.passed
    run.failed = summary.failed
    run.errored = summary.errored
    run.skipped = summary.skipped
    run.log = summary.log
    run.finished_at = datetime.now()

    db_results: list[CaseResult] = []
    for r in summary.results:
        cr = CaseResult(
            run_id=run.id, case_id=r.case_id, case_code=r.case_code, title=r.title,
            verdict=r.verdict, actual=r.actual, expected=r.expected,
            diff=r.diff, tolerance_desc=r.tolerance_desc, assertion_kind=r.assertion_kind,
            message=r.message, elapsed_ms=r.elapsed_ms,
        )
        db.add(cr)
        db_results.append(cr)
    db.flush()

    # 报告失败不能影响执行结果的落库：报告是附加产物，不是主链路
    tasks.report(90, "执行完成，生成报告")
    html_path = xlsx_path = ""
    try:
        html_path, xlsx_path = report.generate(db, project, run, db_results, report_dir)
        run.report_html = html_path
        run.report_xlsx = xlsx_path
    except Exception as e:
        run.log += f"\n[报告生成失败] {type(e).__name__}: {e}"
        logger.exception("报告生成失败（run %s）", run.id)

    db.commit()

    return {
        "ok": True,
        "run_id": run.id,
        "is_demo": is_demo,
        "total": summary.total,
        "passed": summary.passed,
        "failed": summary.failed,
        "errored": summary.errored,
        "skipped": summary.skipped,
        "rolled_back": summary.rolled_back,
        "results": [r.__dict__ for r in summary.results],
        "log": summary.log,
        "report_html": html_path,
        "report_xlsx": xlsx_path,
    }


_MISSING_TABLE_HINTS = (
    "no such table", "doesn't exist", "does not exist", "不存在",
    "invalid object", "ora-00942", "unknown table", "undefined table",
)


def _explain_all_error(project: Project, summary) -> str:
    """全部用例都因「表不存在」失败时，把原因说清楚。

    不解释的话，用户看到「31 条全部异常」，第一反应是工具坏了，
    而不是「我连的库里没有这张表」。这两种判断对应的下一步动作完全不同，
    而且前者会让人放弃工具。
    """
    if not summary.total or summary.errored != summary.total:
        return ""
    blob = " ".join((r.message or "") for r in summary.results[:10]).lower()
    if not any(k in blob for k in _MISSING_TABLE_HINTS):
        return ""

    tables: list[str] = []
    for fp in project.points:
        for t in [fp.target_table, *(fp.source_tables or [])]:
            if t and t not in tables:
                tables.append(t)
    shown = "、".join(tables[:6]) + ("…" if len(tables) > 6 else "")
    return (
        f"⚠ 全部 {summary.total} 条用例都因「表不存在」失败 —— 这不是用例写错了。\n"
        f"  当前执行的库里找不到本项目 DDL 中的表：{shown or '（未解析到表名）'}\n"
        "  常见原因：\n"
        "    · 外网连不到内网库 —— 请走「离线回填」：SQL 页导出交付包，内网执行后传回结果\n"
        "    · 执行页的连接指向了别的库 —— 核对页面上「当前目标」那一行\n"
        "    · 目标库里表名大小写或 schema 与 DDL 不一致\n\n"
    )
