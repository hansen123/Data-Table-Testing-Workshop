"""FastAPI 应用装配层。

只负责：应用创建、生命周期、统一错误形状、请求上下文、静态页与元信息。
业务路由按领域拆在 app/routers/ 下：
  · projects：项目、导入、生成、编辑、导出、交付
  · models：模型库、项目模型试连、数据库连接
  · runs：执行、执行记录、报告下载、任务查询
共享的请求模型与跨路由动作（读项目、证据门、只读门、任务包装）在 app/api_common.py。
"""
from __future__ import annotations

import hmac
import logging
import os
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import (FileResponse, HTMLResponse, JSONResponse,
                               RedirectResponse)
from fastapi.staticfiles import StaticFiles

from . import demo
from . import kinds
from . import dialect as diat
from .labels import DTU_LABELS
from .config import SecretStorageUnavailable, secret_box, settings
from .db import init_db, mark_interrupted

logger = logging.getLogger("dg.api")


@asynccontextmanager
async def lifespan(_app: FastAPI):
    logging.basicConfig(
        level=os.getenv("DG_LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s - %(message)s",
    )
    init_db()
    mark_interrupted()
    demo.ensure_demo_db()
    from . import case_rules
    from .db import SessionLocal
    with SessionLocal() as s:
        n = case_rules.ensure_seed(s)
        s.commit()
    if n:
        logger.info("内置用例规则库：写入种子 %s 条", n)
    if not settings.api_token:
        logger.info("未设置 DG_API_TOKEN：按本机单机模式运行（仅回环 Host 可访问）")
    else:
        logger.info("已启用 DG_API_TOKEN：非回环来源的 /api 请求需携带 Token")
    if not secret_box.available:
        logger.warning("未安装 cryptography：密钥/密码将拒绝保存（不再明文落库），"
                       "安装依赖并重启后恢复")
    logger.info("服务启动：%s %s", settings.app_name, settings.version)
    yield


app = FastAPI(title=settings.app_name, version=settings.version, lifespan=lifespan)

# 路由按领域拆分；main 只保留应用装配、静态页与元信息。
from .routers import models as models_router, projects as projects_router, runs as runs_router
from .routers import case_rules as case_rules_router
from .routers import std_dict as std_dict_router
from .routers import task_source as task_source_router
app.include_router(projects_router.router)
app.include_router(models_router.router)
app.include_router(runs_router.router)
app.include_router(case_rules_router.router)
app.include_router(std_dict_router.router)
app.include_router(task_source_router.router)


@app.exception_handler(HTTPException)
async def _http_error(request: Request, exc: HTTPException):
    """统一错误形状：{code, message}。前端不再需要猜 detail 是字符串还是数组。"""
    return JSONResponse(
        status_code=exc.status_code,
        content={"code": exc.status_code, "message": str(exc.detail)},
        headers=getattr(exc, "headers", None),
    )


@app.exception_handler(SecretStorageUnavailable)
async def _secret_unavailable(request: Request, exc: SecretStorageUnavailable):
    """缺 cryptography 时保存密钥/密码被拒：400 + 明确的安装指引，而不是明文落库。"""
    return JSONResponse(status_code=400, content={"code": "secret_storage_unavailable",
                                                  "message": str(exc)})


@app.exception_handler(RequestValidationError)
async def _validation_error(request: Request, exc: RequestValidationError):
    parts = []
    for e in exc.errors()[:5]:
        loc = ".".join(str(x) for x in (e.get("loc") or []) if x != "body")
        parts.append(f"{loc}: {e.get('msg')}" if loc else str(e.get("msg")))
    return JSONResponse(status_code=422, content={
        "code": "validation_error",
        "message": "参数不合法：" + "；".join(parts),
    })


@app.exception_handler(Exception)
async def _unhandled_error(request: Request, exc: Exception):
    rid = getattr(request.state, "rid", "")
    logger.exception("未处理异常 rid=%s %s %s", rid, request.method, request.url.path)
    return JSONResponse(status_code=500, content={
        "code": "internal_error",
        "message": f"服务器内部错误（request-id={rid or '-'}），请查看服务日志",
    })


WEB_DIR = Path(__file__).resolve().parent.parent / "web"


# ---------------------------------------------------------------- 元信息
def _web_build() -> int:
    """前端构建号 = 前端文件里最新的修改时间。

    只用来做两件事：给静态资源加 ?v= 打穿浏览器缓存；在侧栏显示出来，
    让"我看到的是不是最新代码"这个问题有一眼可查的答案。
    之前遇到过服务端已是新代码、浏览器还在跑旧 app.js，排查绕了很多弯。
    """
    try:
        return int(max((WEB_DIR / f).stat().st_mtime
                       for f in ("index.html", "app.js", "batch.js", "styles.css")))
    except OSError:
        return 0


@app.get("/", include_in_schema=False)
def index_page():
    """首页直接下发，并把静态资源 URL 带上构建号。

    为什么不交给 StaticFiles：它返回的 index.html 里写死 `app.js`，
    URL 不变就可能命中旧缓存。加上 ?v=<mtime> 后，改动一旦发生，
    资源 URL 就变了，浏览器不可能再拿旧文件。
    """
    html = (WEB_DIR / "index.html").read_text(encoding="utf-8")
    stamp = _web_build()
    html = html.replace('href="styles.css"', f'href="styles.css?v={stamp}"')
    html = html.replace('src="app.js"', f'src="app.js?v={stamp}"')
    html = html.replace('src="batch.js"', f'src="batch.js?v={stamp}"')
    return HTMLResponse(html, headers={
        "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
        "Pragma": "no-cache",
    })


@app.get("/app.js", include_in_schema=False)
@app.get("/batch.js", include_in_schema=False)
@app.get("/styles.css", include_in_schema=False)
def _asset_to_versioned(request: Request):
    """裸路径重定向到带构建号的地址，版本号正确时直接下发文件。

    兜住最坏情况：浏览器里存着**旧 HTML**，它引用的是不带 ?v= 的 app.js。
    这时如果旧 app.js 还在缓存里，页面就永远是老的。重定向让请求落到一个新 URL 上，
    旧缓存无从命中。

    注意：路由按路径匹配、不看查询串，所以带 ?v= 的请求也会进来 ——
    必须先判断版本号是否已经正确，否则会把自己重定向到死循环。
    """
    name = request.url.path.lstrip("/")
    stamp = str(_web_build())
    if request.query_params.get("v") != stamp:
        return RedirectResponse(f"/{name}?v={stamp}", status_code=307)

    media = ("text/javascript; charset=utf-8" if name.endswith(".js")
             else "text/css; charset=utf-8")
    return FileResponse(
        WEB_DIR / name, media_type=media,
        headers={"Cache-Control": "no-store, no-cache, must-revalidate, max-age=0"},
    )


@app.get("/api/meta")
def meta():
    import datetime as _dt
    build = _web_build()
    return {
        "app": settings.app_name,
        "version": settings.version,
        "web_build": _dt.datetime.fromtimestamp(build).strftime("%m-%d %H:%M") if build else "",
        "dialects": [
            {"code": d.code, "label": d.label, "supports_dml": d.supports_dml,
             "supports_transaction": d.supports_transaction}
            for d in diat.DIALECTS.values()
        ],
        "default_dialect": "oracle",
        "llm": {
            "mode": settings.llm_mode,
            "model": settings.llm_model,
            "base_url_configured": bool(settings.llm_base_url),
            "key_encryption": secret_box.available,
            "key_plaintext": not secret_box.available,
        },
        "allowed_hosts": settings.allowed_hosts,
        "llm_allowed_hosts": settings.llm_allowed_hosts,
        "force_rollback": settings.force_rollback,
        "dtu_types": [{"code": k, "label": v} for k, v in DTU_LABELS.items()],
        "assertion_kinds": [
            {"code": k, "label": v.label, "exact": v.exact, "readonly": v.readonly}
            for k, v in kinds.KINDS.items()
        ],
    }


@app.get("/api/demo")
def demo_info():
    return {
        "ddl": demo.DEMO_DDL,
        "requirement": demo.DEMO_REQUIREMENT,
        "db_url": demo.db_url(),
        "db_path": str(demo.DEMO_DB),
    }


@app.post("/api/demo/reset")
def demo_reset():
    """重置内置演示三张表。只清 ODS_CUST/ODS_ACCT/DWD_CUST_ACCT_SUM，
    演示库里其他表（演练假表、用户自建表）不受影响。"""
    try:
        demo.reset_builtin()
        return {"ok": True, "message": "内置演示表已重置（其他表未动）"}
    except OSError as e:
        raise HTTPException(500, f"重置失败：{e}")


_LOCAL_HOSTS = ("localhost", "127.0.0.1", "::1")


def _api_token_ok(request: Request) -> bool:
    """校验可选 API Token（X-API-Token 或 Authorization: Bearer）。"""
    token = settings.api_token
    if not token:
        return True
    got = (request.headers.get("x-api-token") or "").strip()
    if not got:
        auth = request.headers.get("authorization") or ""
        if auth.lower().startswith("bearer "):
            got = auth[7:].strip()
    return bool(got) and hmac.compare_digest(got, token)


@app.middleware("http")
async def _local_only(request: Request, call_next):
    """默认只服务本机；局域网共享必须显式开启并带 Token。

    服务默认没有账号体系，绑定 127.0.0.1 只挡住了外部直连；
    浏览器里任意网页都能向 127.0.0.1 发跨站请求（CSRF），
    DNS rebinding 还能把外部域名解析到本机绕过 Host 直觉。
    这里把 Host 与 Origin 都钉死在回环地址上。

    如需局域网共享：必须同时设置 DG_API_TOKEN（非空）与 DG_ALLOW_LAN=true，
    非回环来源的 /api 请求一律校验 Token；缺任一项仍按只服务本机处理。
    """
    host = (request.headers.get("host") or "").rsplit(":", 1)[0].strip("[]").lower()
    local = _LOCAL_HOSTS
    allow_lan = (os.getenv("DG_ALLOW_LAN", "").lower() == "true"
                 and bool(settings.api_token))
    if host not in local and not (allow_lan and host):
        return JSONResponse(status_code=403, content={
            "code": "forbidden", "message": "本工具只服务本机访问"})
    origin = request.headers.get("origin")
    if origin:
        try:
            oh = (urlsplit(origin).hostname or "").lower()
        except ValueError:
            oh = ""
        # 局域网模式下同源请求（Origin 主机 == Host）放行；跨站仍拒绝
        if oh not in local and not (allow_lan and oh == host):
            return JSONResponse(status_code=403, content={
                "code": "forbidden", "message": "拒绝跨站请求：本工具只服务本机页面"})
    client_host = ((request.client.host if request.client else "") or "").strip("[]").lower()
    if (settings.api_token and request.url.path.startswith("/api")
            and client_host not in local and not _api_token_ok(request)):
        return JSONResponse(status_code=401, content={
            "code": 401,
            "message": "需要 API Token：请通过请求头 X-API-Token 或 Authorization: Bearer 提供"})
    return await call_next(request)


@app.middleware("http")
async def _request_context(request: Request, call_next):
    """给每个请求一个 request-id，并记录 API 耗时，便于把日志与报错对上。"""
    rid = request.headers.get("X-Request-ID") or uuid.uuid4().hex[:12]
    request.state.rid = rid
    t0 = time.perf_counter()
    response = await call_next(request)
    response.headers["X-Request-ID"] = rid
    if request.url.path.startswith("/api"):
        logger.info("%s %s -> %s %.0fms rid=%s", request.method,
                    request.url.path, response.status_code,
                    (time.perf_counter() - t0) * 1000, rid)
    return response


# ---------------------------------------------------------------- 前端
# 前端文件禁用浏览器缓存。
# 这是个本地单机工具，html/js/css 一共几百 KB，禁用缓存的代价可以忽略；
# 而一旦缓存住旧 app.js，用户会看到"代码明明改了、界面还是老行为"——
# 排查时最费时间的就是这种"服务端没问题、客户端是旧的"。
# 只有前端页面脚本与样式禁缓存，图片字体等静态资源照常缓存。
@app.middleware("http")
async def _no_cache_frontend(request, call_next):
    resp = await call_next(request)
    path = request.url.path
    if not path.startswith("/api/") and (
        path in ("/", "/index.html") or path.endswith((".js", ".css", ".html"))
    ):
        resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        resp.headers["Pragma"] = "no-cache"
    return resp


if WEB_DIR.exists():
    app.mount("/", StaticFiles(directory=str(WEB_DIR), html=True), name="web")
