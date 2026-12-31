"""平台接入：取任务走测试管理接口，查数走库连接（两条腿分开）。

取任务清单 / 拉任务建项目：平台测试管理接口（platform_api 表，全局只配一次），
契约见《测试管理接口文档》；接口未提供的需求原文 / 口径 / 目标方言留空并提示。
查数验证 / 单条查数：仍走 platform_conn 库连接（连接1），只允许 SELECT；
接口文档未提供代跑只读 SQL 的能力，故库连接保留但不再承担取任务。
连接2（执行库，project.db_conn）跑生成的 SQL、出报告，仍按项目配置。
"""
from __future__ import annotations

import hashlib
from datetime import datetime
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import Session

from .. import dbconn, ddl as ddlmod, dialect as diat, knowledge, sqlguard
from .. import platform_api as papi
from ..api_common import DbConnIn, PullTaskIn
from ..config import (platform_host_allowed, platform_host_denied_message,
                      secret_box, settings)
from ..db import get_db
from ..locks import ProjectBusy, project_lock
from ..models import ModelProfile, PlatformConn, Project

router = APIRouter()


class ApiConfIn(BaseModel):
    base_url: str = ""
    corpo_id: str = ""
    tst_env: str = "sit"
    system_type: str = "02"
    default_dialect: str = "oracle"
    verify_tls: bool = True
    login_code: Optional[str] = None   # None=不修改；空串=清除（py3.8 兼容写法）


def get_platform(db: Session) -> PlatformConn:
    row = db.get(PlatformConn, 1)
    if row is None:
        row = PlatformConn(id=1)
        db.add(row)
        db.commit()
        db.refresh(row)
    return row


def platform_dsn(db: Session) -> tuple[str, str]:
    """查数库连接 DSN：必须已配全局连接，绝不回退到执行库或演示库。"""
    cfg = get_platform(db).conn
    cfg = cfg if isinstance(cfg, dict) else {}
    if not (cfg.get("host") or "").strip():
        raise HTTPException(400, "查数已下线：平台接口未提供代跑只读 SQL，库连接配置已撤除；待接口补充后恢复")
    dsn = dbconn.build_dsn(cfg, secret_box.decrypt(get_platform(db).password_enc or ""))
    if not dsn:
        missing = "、".join(dbconn.missing_fields(cfg)) or "连接类型或库名"
        raise HTTPException(400, f"查数连接不完整（缺少：{missing}），请先补全")
    ok, why = sqlguard.check_dsn_host(dsn, settings.allowed_hosts)
    if not ok:
        raise HTTPException(400, f"{why}（若确需连接，请设置 DG_ALLOWED_HOSTS）")
    return dsn, (cfg.get("type") or "ansi").lower()


@router.get("/api/platform/api")
def get_platform_api(db: Session = Depends(get_db)):
    """接口接入状态：loginCode 只给"是否已保存"，绝不回显。"""
    row = papi.get_api(db)
    conf = papi.api_conf(row)
    return {
        "ok": True,
        "configured": papi.configured(row),
        "base_url": conf["base_url"],
        "corpo_id": conf["corpo_id"],
        "tst_env": conf["tst_env"],
        "system_type": conf["system_type"],
        "default_dialect": conf["default_dialect"],
        "verify_tls": conf["verify_tls"],
        "login_code_set": bool(row.login_code_enc),
        "desc": papi.masked_base(conf) if conf["base_url"] else "",
    }


@router.put("/api/platform/api")
def set_platform_api(body: ApiConfIn, db: Session = Depends(get_db)):
    row = papi.get_api(db)
    old_url = (papi.api_conf(row)["base_url"] or "").strip().rstrip("/")
    new_url = (body.base_url or "").strip()
    if new_url and not platform_host_allowed(new_url):
        raise HTTPException(400, platform_host_denied_message())
    # 与模型地址同一规则：已保存的 loginCode 只能发往原地址。换址必须同时提供新
    # loginCode（或显式传空串清除），否则可借改地址把凭据外送到任意主机。
    if (new_url.rstrip("/") != old_url and new_url
            and row.login_code_enc and not (body.login_code or "").strip()):
        raise HTTPException(400, "更换平台接口地址时必须同时提供新的 loginCode（或传空串清除）："
                                 "已保存的 loginCode 只能发往原来配置的地址")
    row.conn = {
        "base_url": new_url,
        "corpo_id": body.corpo_id.strip(),
        "tst_env": body.tst_env.strip() or "sit",
        "system_type": body.system_type.strip() or "02",
        "default_dialect": body.default_dialect.strip() or "oracle",
        "verify_tls": bool(body.verify_tls),
    }
    if body.login_code is not None:
        row.login_code_enc = secret_box.encrypt(body.login_code) if body.login_code else ""
    db.commit()
    return {"ok": True, "configured": papi.configured(row),
            "desc": papi.masked_base(papi.api_conf(row))}


@router.post("/api/platform/api/test")
def test_platform_api(db: Session = Depends(get_db), body: Optional[ApiConfIn] = None):
    # 不调用会创建记录的 get_api。旧客户端不传表单时仍测试已保存配置。
    row = db.get(papi.PlatformApi, 1)
    conf = papi.api_conf(row or papi.PlatformApi(conn={}, login_code_enc=""))
    if body is not None:
        address = body.base_url.strip()
        changed = address.rstrip("/") != conf["base_url"].rstrip("/")
        if changed and row and row.login_code_enc and not (body.login_code or "").strip():
            raise HTTPException(400, "更换接口地址后请填写新的登录码再试连，原配置未修改")
        draft = body.model_dump(exclude={"login_code"})
        draft["base_url"] = address
        saved_code = conf["login_code"] if not changed else ""
        conf = papi.api_conf(papi.PlatformApi(conn=draft, login_code_enc=""))
        conf["login_code"] = saved_code if body.login_code is None else body.login_code
    if not conf["base_url"]:
        return {"ok": False, "message": "还未填写接口地址"}
    if not platform_host_allowed(conf["base_url"]):
        return {"ok": False, "message": platform_host_denied_message()}
    return papi.test_api(conf)


@router.get("/api/platform/conn")
def get_platform_conn(db: Session = Depends(get_db)):
    """全局平台连接状态：密码只给"是否已保存"，绝不回显。"""
    row = get_platform(db)
    cfg = row.conn if isinstance(row.conn, dict) else {}
    return {
        "ok": True,
        "configured": bool((cfg.get("host") or "").strip()),
        "conn": {k: (cfg.get(k) if cfg.get(k) is not None else "")
                 for k in ("type", "host", "port", "dbname", "user")},
        "password_set": bool(row.password_enc),
        "desc": dbconn.describe(cfg, bool(row.password_enc)),
        "missing": dbconn.missing_fields(cfg),
    }


@router.put("/api/platform/conn")
def set_platform_conn(body: DbConnIn, db: Session = Depends(get_db)):
    row = get_platform(db)
    row.conn = {
        "type": body.type, "host": body.host.strip(),
        "port": body.port, "dbname": body.dbname.strip(), "user": body.user.strip(),
    }
    if body.password is not None:
        row.password_enc = secret_box.encrypt(body.password)
    db.commit()
    return {
        "ok": True,
        "desc": dbconn.describe(row.conn, bool(row.password_enc)),
        "missing": dbconn.missing_fields(row.conn),
    }


@router.post("/api/platform/conn/test")
def test_platform_conn(body: DbConnIn, db: Session = Depends(get_db)):
    """试连一次。没填主机就试已保存的全局配置。"""
    saved = get_platform(db).conn or {}
    if not (body.host or "").strip() and saved.get("host"):
        conn = dict(saved)
        pwd = body.password if body.password is not None else \
            secret_box.decrypt(get_platform(db).password_enc or "")
    else:
        conn = {
            "type": body.type, "host": body.host.strip(), "port": body.port,
            "dbname": body.dbname.strip(), "user": body.user.strip(),
        }
        pwd = body.password or ""
    miss = dbconn.missing_fields(conn)
    if miss:
        return {"ok": False, "message": "还缺：" + "、".join(miss)}
    dsn = dbconn.build_dsn(conn, pwd)
    if not dsn:
        return {"ok": False, "message": "连接串拼装失败，请检查类型与主机"}
    ok, why = sqlguard.check_dsn_host(dsn, settings.allowed_hosts)
    if not ok:
        return {"ok": False, "message": f"{why}（若确需连接，请设置 DG_ALLOWED_HOSTS）"}
    cto = dbconn.CONNECT_TIMEOUT_KEYS.get((conn.get("type") or "").lower())
    try:
        eng = create_engine(dsn, pool_pre_ping=True,
                            connect_args={cto: 8} if cto else {})
        with eng.connect() as c:
            c.execute(text("SELECT 1"))
        eng.dispose()
        return {"ok": True, "message": f"已连通 {conn['host']}:{conn.get('port') or ''}，可以查数（取任务走接口）"}
    except Exception as e:
        msg = " ".join(str(getattr(e, "orig", e)).split())[:200]
        return {"ok": False, "message": msg}


def _existing_projects(db: Session, tid: str) -> list[dict]:
    """同一平台任务已建过的未删除项目（新→旧），供清单去重提示与 409 兜底共用。"""
    ps = db.scalars(
        select(Project).where(Project.source_task_id == tid,
                              Project.deleted_at.is_(None))
        .order_by(Project.id.desc())).all()
    return [{"id": p.id, "name": p.name, "is_rehearsal": p.is_rehearsal,
             "created_at": p.created_at.strftime("%Y-%m-%d %H:%M") if p.created_at else ""}
            for p in ps]


@router.get("/api/platform/tasks")
def list_platform_tasks(db: Session = Depends(get_db)):
    """从平台测试管理接口分页拉任务清单（最多 200 条），不再连平台库。"""
    row = papi.get_api(db)
    conf = papi.api_conf(row)
    if not conf["base_url"]:
        raise HTTPException(400, "还未配置平台接口地址，请先点左侧导航「平台接入」配置取任务接口")
    try:
        tasks, truncated, total = papi.list_tasks(conf)
    except papi.PlatformApiError as e:
        raise HTTPException(400, f"拉取任务清单失败：{e}") from e
    for t in tasks:
        t["existing"] = _existing_projects(db, t["TASK_ID"])
    return {"ok": True, "tasks": tasks, "count": len(tasks),
            "truncated": truncated, "total": total,
            "source_desc": papi.masked_base(conf)}


@router.post("/api/platform/pull-task")
def pull_task(body: PullTaskIn, db: Session = Depends(get_db)):
    """选一条平台任务直接建项目：走测试管理接口，不再连平台库。

    接口能给的：任务名/层级/研发/状态快照/表结构（作业→流水→报告链）。
    接口没给的：需求原文/口径/目标方言 —— 留空或按配置默认，并写入 gen_warnings
    在项目横幅明示，绝不编造平台原文。执行库（连接2）仍按项目另行配置。
    """
    tid = (body.task_id or "").strip()
    if not tid:
        raise HTTPException(400, "请先选择要拉取的任务")
    try:
        # 去重是 check-then-act：不串行化时两个并发请求都能通过 409 检查。
        # project_id=0 的全局锁只串行化拉取，不影响各项目自己的生成/执行锁。
        with project_lock(0, "pull-task"):
            return _pull_task(body, db, tid)
    except ProjectBusy as e:
        raise HTTPException(409, "正在拉取其他任务，请稍后重试") from e


def _pull_task(body: PullTaskIn, db: Session, tid: str) -> dict:
    # 去重兜底：同任务已有项目时默认拒绝（防竞态/绕过 UI）；
    # 前端收到这个 409 会直接打开最新项目，allow_duplicate 留给 CLI 等显式调用方
    existing = _existing_projects(db, tid)
    if existing and not body.allow_duplicate:
        names = "、".join(f"#{p['id']}「{p['name']}」" for p in existing[:5])
        more = f" 等 {len(existing)} 个" if len(existing) > 5 else ""
        raise HTTPException(
            409, f"任务 {tid} 已建过项目：{names}{more}。"
                 "页面会自动打开最新一个；确要再建一份请带 allow_duplicate 重试。")
    conf = papi.api_conf(papi.get_api(db))
    if not conf["base_url"]:
        raise HTTPException(400, "还未配置平台接口地址，请先点左侧导航「平台接入」配置取任务接口")
    try:
        task = papi.fetch_task(conf, tid)
    except papi.PlatformApiError as e:
        raise HTTPException(400, f"读取任务失败：{e}") from e
    if not task:
        raise HTTPException(404, f"平台任务 {tid} 不存在")

    warnings: list[str] = [
        "接口未提供需求原文，请在「需求与表」页手工补充（来源指纹为空）",
        "接口未提供口径文档，请手工补充（来源指纹为空）",
    ]
    try:
        ddl, dw = papi.fetch_ddl(conf, task)
    except papi.PlatformApiError as e:
        ddl, dw = "", [f"接口取表结构失败：{e}；请手工补充"]
    warnings.extend(dw)
    req, cal = "", ""
    dialect = conf["default_dialect"].lower()
    if dialect not in diat.DIALECTS:
        dialect = "oracle"
    warnings.append(f"接口未提供目标方言，按默认 {dialect} 生成，可在项目内改")
    tables = ddlmod.parse_ddl(ddl)
    default_model = db.scalars(
        select(ModelProfile).where(ModelProfile.is_default.is_(True))
    ).first()

    np = Project(
        name=(task["TASK_NAME"] or f"平台任务 {tid}")[:200],
        dialect=dialect,
        req_text=req,
        ddl_text=ddl,
        rule_notes=cal,
        readonly_mode=True,
        is_rehearsal=body.is_rehearsal,
        developer=(task["DEVELOPER"] or "")[:64],
        source_task_id=tid[:64],
        source_status=(task["STATUS"] or "")[:32],
        source_pulled_at=datetime.now(),
        source_req_sha256=hashlib.sha256(req.encode("utf-8")).hexdigest(),
        source_caliber_sha256=hashlib.sha256(cal.encode("utf-8")).hexdigest(),
        source_ddl_sha256=hashlib.sha256(ddl.encode("utf-8")).hexdigest(),
        model_profile_id=default_model.id if default_model else None,
        ddl_parsed={"summary": ddlmod.summarize(tables), "table_count": len(tables)},
        gen_warnings=warnings,
    )
    db.add(np)
    db.commit()
    db.refresh(np)
    # 演练项目（假表）的 DDL 不沉淀进全局字典，knowledge.absorb_ddl 内部按 is_rehearsal 跳过
    knowledge.absorb_ddl(db, tables, np.id, np.name)
    db.commit()

    message = f"已据平台任务 {tid} 建项目「{np.name}」（研发人员：{np.developer or '未注明'}）"
    if warnings:
        message += f"；{len(warnings)} 条提示见项目横幅"
    return {
        "ok": True, "project_id": np.id, "name": np.name,
        "developer": np.developer, "source_task_id": np.source_task_id,
        "source_pulled_at": np.source_pulled_at.strftime("%Y-%m-%d %H:%M:%S"),
        "source_fingerprint": {
            "requirement": np.source_req_sha256,
            "caliber": np.source_caliber_sha256,
            "ddl": np.source_ddl_sha256,
        },
        "dialect": np.dialect, "table_count": len(tables),
        "requirements_available": bool(np.req_text.strip()),
        "summary": ddlmod.summarize(tables),
        "is_rehearsal": np.is_rehearsal,
        "warnings": warnings,
        "message": message,
    }
