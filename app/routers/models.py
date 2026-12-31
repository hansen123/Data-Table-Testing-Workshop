"""模型库、项目模型测试、数据库连接路由。"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import create_engine, func, select, text
from sqlalchemy.orm import Session
from typing import Optional

from .. import dbconn, dialect as diat, llm_cache, readonly_sql, sqlguard
from ..api_common import (DbConnIn, LlmTestIn, ModelIn, QueryIn,
                          _llm_host_allowed, _model_dict, _probe_credentials,
                          _require_project, _set_default, llm_host_denied_message)
from ..config import secret_box, settings
from ..db import get_db
from ..llm import LLMClient, LLMError
from ..models import ModelProfile, Project
from ..pipeline import build_client
from .task_source import platform_dsn

router = APIRouter()


def _llm_host_denied_message() -> str:
    # 统一走 api_common / config 的实现，避免多处提示文案漂移
    return llm_host_denied_message()


@router.put("/api/projects/{pid}/dbconn")
def api_set_dbconn(pid: int, body: DbConnIn, db: Session = Depends(get_db)):
    """保存数据库连接配置。密码加密后落库，不回显。"""
    p = _require_project(db, pid)
    old_dialect = p.dialect
    p.db_conn = {
        "type": body.type, "host": body.host.strip(),
        "port": body.port, "dbname": body.dbname.strip(), "user": body.user.strip(),
    }
    # 方言由目标库类型驱动：一处配置、一个真相源。
    # 以前顶栏单独选方言，会出现"选 Oracle 但连 MySQL"的矛盾配置，
    # 生成的 SQL 语法和执行环境对不上，跑起来必挂。
    if body.type in diat.DIALECTS:
        p.dialect = body.type
    if body.password is not None:
        p.db_password_enc = secret_box.encrypt(body.password)
    db.commit()
    return {
        "ok": True,
        "desc": dbconn.describe(p.db_conn, bool(p.db_password_enc)),
        "missing": dbconn.missing_fields(p.db_conn),
        "dialect": p.dialect,
        "dialect_label": diat.get(p.dialect).label,
        "dialect_changed": p.dialect != old_dialect,
    }


@router.post("/api/projects/{pid}/dbconn/test")
def api_test_dbconn(pid: int, body: DbConnIn, db: Session = Depends(get_db)):
    """试连一次。外网连不到内网库是常态，失败信息要能指出是网络、账号还是库名的问题。"""
    p = _require_project(db, pid)

    saved = p.db_conn or {}
    # 没填主机就试已保存的配置 —— 前端点"测试连接"时若没改过任何字段，
    # 传上来的就是空表单，不该因此报"还缺主机"
    if not (body.host or "").strip() and saved.get("host"):
        conn = dict(saved)
    else:
        conn = {
            "type": body.type, "host": body.host.strip(), "port": body.port,
            "dbname": body.dbname.strip(), "user": body.user.strip(),
        }
    pwd = body.password if body.password is not None else \
        secret_box.decrypt(p.db_password_enc or "")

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
        return {"ok": True, "message": f"已连通 {conn['host']}:{conn.get('port') or ''}，可以执行"}
    except Exception as e:
        msg = " ".join(str(getattr(e, "orig", e)).split())[:200]
        return {"ok": False, "message": msg}


# ---------------------------------------------------------------- 只读查数
# 走全局任务来源库（platform_conn）：执行库跑测试脚本，任务来源库供人工/AI
# 只读查询开发 SQL 涉及的真实表数据。查数连接不改项目方言（方言仍由执行库类型驱动）。


@router.post("/api/projects/{pid}/query")
def api_query(pid: int, body: QueryIn, db: Session = Depends(get_db)):
    """在任务来源库上跑一条只读 SELECT，返回限行结果。

    用途：核对开发 SQL 涉及的真实表数据 / 验证期望值。只读，不改任何数据，
    也不会把查询结果写回用例期望值 —— 真实数据可能本身有错，改期望值要人来定。
    """
    # 查数下线：接口未提供代跑只读 SQL；下方实现休眠保留待接口补充
    raise HTTPException(400, "查数已下线：平台接口未提供代跑只读 SQL，待接口补充后恢复")
    p = _require_project(db, pid)
    sql = (body.sql or "").strip().rstrip(";").strip()
    if not sql:
        raise HTTPException(400, "SQL 不能为空")
    low = sql.lstrip().lower()
    if not low.startswith(("select", "with")):
        raise HTTPException(400, "查数只允许单条 SELECT / WITH 查询")
    if ";" in sql:
        raise HTTPException(400, "查数只允许单条语句，请去掉多余的分号")
    dsn, dialect_code = platform_dsn(db)
    hits = readonly_sql.find_forbidden(sql, dialect_code)
    if hits:
        raise HTTPException(400, f"SQL 含非查询关键字：{'、'.join(hits)}，已拒绝")
    limit = min(body.limit or settings.query_max_rows, settings.query_max_rows)

    from ..executor import _apply_statement_timeout, _engine_for
    eng = _engine_for(dsn, dialect_code)
    try:
        with eng.connect() as c:
            _apply_statement_timeout(c, dialect_code, settings.statement_timeout)
            res = c.execute(text(sql))
            cols = list(res.keys())
            rows = res.fetchmany(limit + 1)
        truncated = len(rows) > limit
        data = [[("" if v is None else str(v))[:500] for v in row]
                for row in rows[:limit]]
        return {"ok": True, "columns": cols, "rows": data,
                "row_count": len(data), "truncated": truncated, "limit": limit,
                "dsn_masked": dbconn.mask_dsn(dsn)}
    except Exception as e:
        msg = " ".join(str(getattr(e, "orig", e)).split())[:300]
        raise HTTPException(400, f"查询失败：{msg}")
    finally:
        eng.dispose()


@router.get("/api/llm/cache")
def cache_stats():
    """模型输出缓存状态。生成可复现的配套信息。"""
    return llm_cache.stats()


@router.post("/api/llm/cache/clear")
def cache_clear():
    """清空模型输出缓存。改提示词/换模型后想强制重新生成时用。"""
    n = llm_cache.clear()
    return {"ok": True, "cleared": n, **llm_cache.stats()}


@router.get("/api/models")
def list_models(db: Session = Depends(get_db)):
    rows = db.scalars(
        select(ModelProfile).order_by(ModelProfile.is_default.desc(), ModelProfile.id)
    ).all()
    usage = {m.id: 0 for m in rows}
    for p in db.scalars(select(Project)).all():
        if p.model_profile_id in usage:
            usage[p.model_profile_id] += 1
    out = []
    for m in rows:
        d = _model_dict(m)
        d["used_by_projects"] = usage.get(m.id, 0)
        out.append(d)
    return out


@router.post("/api/models")
def create_model(body: ModelIn, db: Session = Depends(get_db)):
    name = (body.name or "").strip()
    if not name:
        raise HTTPException(400, "给这个模型配置起个名字，方便后面选")
    if body.mode == "openai_compat" and not (body.base_url or "").strip():
        raise HTTPException(400, "大模型模式必须填地址（Base URL）")
    # 只要填了地址就校验主机白名单（不论当前 mode）：否则可以先用 mock 存下任意地址，
    # 后续只改 mode 不改地址就绕过校验
    if (body.base_url or "").strip() and not _llm_host_allowed(body.base_url):
        raise HTTPException(400, _llm_host_denied_message())

    m = ModelProfile(
        name=name,
        mode=body.mode or "openai_compat",
        base_url=(body.base_url or "").strip(),
        model=(body.model or "").strip(),
        api_key_enc=secret_box.encrypt(body.api_key or ""),
        note=body.note or "",
        is_default=False,
    )
    db.add(m)
    db.flush()

    # 第一个模型自动设为默认，省得用户还要多点一次
    first = db.scalar(select(func.count()).select_from(ModelProfile)) == 1
    if body.is_default or first:
        _set_default(db, m.id)
    db.commit()
    return _model_dict(m)


@router.patch("/api/models/{mid}")
def update_model(mid: int, body: ModelIn, db: Session = Depends(get_db)):
    """只更新请求里显式给出的字段。

    ModelIn 的默认值会把"没传"伪装成"传了空串"，以前无条件覆盖
    base_url/model/note —— 只改名字的请求会把地址和 Key 的配套关系打散。
    """
    m = db.get(ModelProfile, mid)
    if not m:
        raise HTTPException(404, "模型配置不存在")

    fields = body.model_fields_set
    if "name" in fields and body.name.strip():
        m.name = body.name.strip()
    new_mode = body.mode if ("mode" in fields and body.mode) else m.mode

    raw = (body.api_key or "").strip()
    if "base_url" in fields:
        new_url = (body.base_url or "").strip()
        if new_url != (m.base_url or "").strip():
            # 已保存的 Key 只能发往原地址：换址必须同时给新 Key（或显式清除），
            # 否则任何本机进程都能把 Key 转送到任意主机。
            if not raw:
                raise HTTPException(400, "更换模型地址时必须同时提供 API Key（或填 - 清除）："
                                         "已保存的 Key 只能发往原来配置的地址")
            m.base_url = new_url
    final_url = (m.base_url or "").strip()
    # 校验"最终生效"的组合：先存 mock + 任意地址、再只改 mode 的路径也要挡住
    if final_url and not _llm_host_allowed(final_url):
        raise HTTPException(400, _llm_host_denied_message())
    if new_mode == "openai_compat" and not final_url:
        raise HTTPException(400, "大模型模式必须填地址（Base URL）")
    m.mode = new_mode
    if "model" in fields:
        m.model = (body.model or "").strip()
    if "note" in fields:
        m.note = body.note or ""

    if raw == "-":
        m.api_key_enc = ""          # 显式清除
    elif raw:
        m.api_key_enc = secret_box.encrypt(raw)

    if body.is_default:
        _set_default(db, mid)
        m.is_default = True
    db.commit()
    return _model_dict(m)


@router.delete("/api/models/{mid}")
def delete_model(mid: int, db: Session = Depends(get_db)):
    m = db.get(ModelProfile, mid)
    if not m:
        raise HTTPException(404, "模型配置不存在")

    # 有项目在用时，先解绑再删。让项目回退到"未选模型"，
    # 而不是把配置一删了之留下悬空外键
    affected = [p for p in db.scalars(select(Project)).all()
                if p.model_profile_id == mid]
    for p in affected:
        p.model_profile_id = None
    db.delete(m)
    db.commit()
    return {
        "ok": True,
        "unbound_projects": [p.name for p in affected],
        "message": (f"已删除。{len(affected)} 个项目解除绑定，需重新选择模型"
                    if affected else "已删除"),
    }


@router.post("/api/models/{mid}/test")
def test_model(mid: int, body: Optional[ModelIn] = None, db: Session = Depends(get_db)):
    """用模型库里保存的配置做一次真实调用。

    允许传入覆盖值：用户改了地址还没保存就想先试试，不该强迫他先存。
    """
    m = db.get(ModelProfile, mid)
    if not m:
        raise HTTPException(404, "模型配置不存在")

    body_url = ((body.base_url if body else "") or "").strip()
    saved_url = (m.base_url or settings.llm_base_url or "").strip()
    base_url = body_url or saved_url
    model = ((body.model if body else "") or m.model or settings.llm_model).strip()
    api_key, key_err = _probe_credentials(
        saved_url, body_url, (body.api_key if body else ""),
        secret_box.decrypt(m.api_key_enc or "") or settings.llm_api_key)
    if key_err:
        return {"ok": False, "message": key_err}

    if m.mode == "mock":
        return {"ok": True, "message": "离线规则引擎不需要连接，可直接使用", "model": "mock"}

    if not base_url:
        return {"ok": False, "message": "还没填模型地址（Base URL），例如 http://10.1.2.3:8000/v1"}
    # 白名单校验实际要连的地址（含已保存的），不只是请求里新填的
    if not _llm_host_allowed(base_url):
        return {"ok": False, "message": _llm_host_denied_message()}

    client = LLMClient(mode="openai_compat", base_url=base_url,
                       api_key=api_key, model=model, timeout=30)
    try:
        reply = client.chat("你是连通性检测助手，只按要求回答。", "只回复两个字：可用",
                            json_mode=False, temperature=0)
    except LLMError as e:
        return {"ok": False, "message": str(e)}

    return {
        "ok": True,
        "message": f"连接成功，模型返回：{reply.strip()[:40]}",
        "reply": reply[:300],
        "model": model,
        "base_url": base_url,
        "key_used": bool(api_key),
    }


@router.post("/api/projects/{pid}/llm/test")
def test_llm(pid: int, body: LlmTestIn, db: Session = Depends(get_db)):
    """测试模型连通性。

    直接做一次极简真实调用，而不是只 ping 域名 —— OpenAI 兼容端点的坑大多在
    "地址通但路径错、Key 无效、模型名不存在"，只有真发一次请求才验得出来。
    """
    p = _require_project(db, pid)

    resolved = build_client(p)
    body_url = (body.base_url or "").strip()
    saved_url = (resolved.base_url or "").strip()
    base_url = body_url or saved_url
    model = (body.model or resolved.model or settings.llm_model).strip()
    api_key, key_err = _probe_credentials(
        saved_url, body_url, body.api_key, resolved.api_key)
    if key_err:
        return {"ok": False, "message": key_err}
    if resolved.is_mock and not body_url:
        return {"ok": True, "message": "当前项目使用离线规则引擎，无需连接", "model": "mock"}

    if not base_url:
        return {"ok": False, "message": "还没填模型地址（Base URL），例如 http://10.1.2.3:8000/v1"}
    if not _llm_host_allowed(base_url):
        return {"ok": False, "message": _llm_host_denied_message()}

    client = LLMClient(mode="openai_compat", base_url=base_url,
                       api_key=api_key, model=model, timeout=30)
    try:
        reply = client.chat("你是连通性检测助手，只按要求回答。", "只回复两个字：可用",
                            json_mode=False, temperature=0)
    except LLMError as e:
        return {"ok": False, "message": str(e)}

    return {
        "ok": True,
        "message": f"连接成功，模型返回：{reply.strip()[:40]}",
        "reply": reply[:300],
        "model": model,
        "base_url": base_url,
        "key_used": bool(api_key),
    }
