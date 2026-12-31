"""平台测试管理接口客户端（取任务清单 / 拉任务建项目走接口，不再连平台库）。

契约来源：开发提供的《测试管理接口文档》（2026-12，微信附件归档见 docs/）。
统一响应 {code,message,data,total}：code="0" 成功、"500" 失败、"999" 警告。
接口未提供的字段（需求原文 / 口径 / 目标方言）一律留空并产出 warning，
绝不编造内容冒充平台原文；DDL 走 作业列表→测试流水→报告 三段链，无流水则留空。
查数验证 / 单条查数仍走 platform_conn 库连接（接口文档未提供代跑只读 SQL 的能力）。
"""
from __future__ import annotations

from datetime import datetime
from typing import Optional
from urllib.parse import urlsplit

import httpx
from sqlalchemy import JSON, DateTime, Text
from sqlalchemy.orm import Mapped, Session, mapped_column

from .config import (platform_host_allowed, platform_host_denied_message,
                     secret_box)
from .models import Base


class PlatformApi(Base):
    """平台测试管理接口接入配置（取任务清单 / 拉任务走接口，单行 id=1）。

    与 platform_conn（查数库连接）分离：接口文档未提供代跑只读 SQL 的能力，
    查数验证 / 单条查数仍走库连接。loginCode 属凭据，密文单独存、永不回显。
    定义放在本模块而非 models.py：models.py 有并行任务在途改动，不混入。
    """
    __tablename__ = "platform_api"

    id: Mapped[int] = mapped_column(primary_key=True)
    conn: Mapped[dict] = mapped_column(JSON, default=dict)
    login_code_enc: Mapped[str] = mapped_column(Text, default="")
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.now, onupdate=datetime.now
    )

# 文档「任务列表」status 枚举：快照落库存中文标签，筛选选项才可读
STATUS_LABELS = {
    "04": "SIT未分配", "05": "SIT测试中", "06": "SIT测试完成",
    "07": "UAT未分配", "08": "UAT测试中", "09": "UAT测试完成",
    "10": "调度测试待分配", "11": "调度测试中", "12": "调度测试完成",
}
PAGE_SIZE = 100
TASK_CAP = 200          # 与旧库路径同口径：清单最多 200 条 + truncated 提示
JOB_CAP = 20            # 单任务最多取 20 个作业的 DDL，超出提示截断
FLOW_PAGE_SIZE = 50
FLOW_CAP = 200           # 避免流水异常多时无界读取


class PlatformApiError(Exception):
    """接口业务失败 / 网络失败 / 响应结构不符，统一带可读消息。"""


def get_api(db: Session) -> PlatformApi:
    row = db.get(PlatformApi, 1)
    if row is None:
        row = PlatformApi(id=1)
        db.add(row)
        db.commit()
        db.refresh(row)
    return row


def api_conf(row: PlatformApi) -> dict:
    cfg = row.conn if isinstance(row.conn, dict) else {}
    return {
        "base_url": (cfg.get("base_url") or "").strip(),
        "corpo_id": (cfg.get("corpo_id") or "").strip(),
        "tst_env": (cfg.get("tst_env") or "sit").strip(),
        "system_type": (cfg.get("system_type") or "02").strip(),
        "default_dialect": (cfg.get("default_dialect") or "oracle").strip(),
        "verify_tls": bool(cfg.get("verify_tls", True)),
        "login_code": secret_box.decrypt(row.login_code_enc or ""),
    }


def configured(row: PlatformApi) -> bool:
    return bool(api_conf(row)["base_url"])


def masked_base(conf: dict) -> str:
    p = urlsplit(conf["base_url"])
    return f"{p.scheme}://{p.netloc}" if p.netloc else conf["base_url"]


def _client(conf: dict) -> httpx.Client:
    """出站前校验平台接口主机白名单，避免 loginCode 被送往任意地址。"""
    if not platform_host_allowed(conf.get("base_url", "")):
        raise PlatformApiError(platform_host_denied_message())
    return httpx.Client(base_url=conf["base_url"].rstrip("/"),
                        timeout=20, verify=conf["verify_tls"])


def _post(conf: dict, path: str, payload: dict,
          client: Optional[httpx.Client] = None) -> dict:
    if not platform_host_allowed(conf.get("base_url", "")):
        raise PlatformApiError(platform_host_denied_message())
    body = dict(payload)
    if conf["corpo_id"]:
        body.setdefault("corpoId", conf["corpo_id"])
    if conf["login_code"]:
        body.setdefault("loginCode", conf["login_code"])
    try:
        if client is not None:
            return _read_response(client.post(path, json=body), path)
        with _client(conf) as own_client:
            return _read_response(own_client.post(path, json=body), path)
    except Exception as e:
        if isinstance(e, PlatformApiError):
            raise
        raise PlatformApiError(f"接口请求失败 {path}：{' '.join(str(e).split())[:200]}") from e


def _read_response(response: httpx.Response, path: str) -> dict:
    response.raise_for_status()
    j = response.json()
    if not isinstance(j, dict) or str(j.get("code")) != "0":
        msg = (j or {}).get("message") or f"code={(j or {}).get('code')}"
        raise PlatformApiError(f"接口返回失败 {path}：{msg}")
    return j


def map_task(r: dict) -> dict:
    """接口行 → 旧清单同形 dict，前端卡片/分组/筛选零改动。

    命名沿用「层级_需求名_任务名」约定，但改为结构化字段拼装，不再靠下划线猜。
    """
    layer = (r.get("subtaskLayer") or "").strip() or "未分层"
    demand = (r.get("subDemandName") or r.get("demandName") or "").strip() or "未命名需求"
    task = (r.get("subTaskName") or r.get("taskName") or "").strip() or f"任务{r.get('subTaskId')}"
    code = str(r.get("status") or "").strip()
    return {
        "TASK_ID": str(r.get("subTaskId") or ""),
        "TASK_NAME": f"{layer}_{demand}_{task}",
        "DEVELOPER": (r.get("developerName") or "").strip(),
        "DEV_TEAM": "",                      # 接口未提供开发团队
        "TARGET_DIALECT": "",                # 接口未提供目标方言，拉取时按配置默认
        "STATUS": STATUS_LABELS.get(code, code),
        "STATUS_CODE": code,
        "SUBTASK_LAYER": (r.get("subtaskLayer") or "").strip(),
        "UPDATE_TIME": str(r.get("updateTime") or ""),
    }


def list_tasks(conf: dict, cap: int = TASK_CAP) -> tuple[list[dict], bool, int]:
    out: list[dict] = []
    page, total = 1, 0
    with _client(conf) as client:
        while len(out) < cap + 1:
            j = _post(conf, "/api/tbsubtask/queryTstTaskPage",
                      {"page": page, "size": PAGE_SIZE}, client)
            rows = j.get("data") or []
            total = int(j.get("total") or 0)
            out.extend(map_task(r) for r in rows)
            if len(rows) < PAGE_SIZE or len(out) >= total:
                break
            page += 1
    return out[:cap], (total > cap or len(out) > cap), total


def fetch_task(conf: dict, tid: str) -> dict | None:
    if not tid.isdigit():
        raise PlatformApiError(f"任务号 {tid} 不是数字：接口 subTaskId 为 Long")
    j = _post(conf, "/api/tbsubtask/queryTstTaskPage",
              {"page": 1, "size": 1, "subTaskId": int(tid)})
    rows = j.get("data") or []
    return map_task(rows[0]) if rows else None


def _parse_timestamp(value: object) -> Optional[datetime]:
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None


def fetch_ddl(conf: dict, task: dict) -> tuple[str, list[str]]:
    """作业列表 → 每作业最新测试流水 → 报告里的 ddlSql；缺哪段留空并说明。"""
    warnings: list[str] = []
    tid = task["TASK_ID"]
    stale_flows = 0
    unknown_flow_times = 0
    truncated_flows = 0
    with _client(conf) as client:
        jobs = (_post(conf, "/api/tbsubtask/jobListPage",
                      {"page": 1, "size": JOB_CAP + 1, "subTaskId": int(tid),
                       "tstEnv": conf["tst_env"]}, client).get("data")) or []
        if not jobs:
            return "", [f"接口未返回任务 {tid} 的作业列表（环境 {conf['tst_env']}），表结构留空，请手工补充"]
        if len(jobs) > JOB_CAP:
            warnings.append(f"作业超过 {JOB_CAP} 个，仅取前 {JOB_CAP} 个的表结构")
        parts: list[str] = []
        no_flow = 0
        for job in jobs[:JOB_CAP]:
            jname = (job.get("jobName") or "").strip()
            if not jname:
                continue
            flows: list[dict] = []
            page, total = 1, 0
            while len(flows) < FLOW_CAP:
                page_result = _post(conf, "/api/tbtstinfo/tstInfoListPage",
                                    {"page": page, "size": FLOW_PAGE_SIZE,
                                     "subTaskId": int(tid), "jobName": jname,
                                     "tstEnv": conf["tst_env"]}, client)
                page_rows = page_result.get("data") or []
                total = int(page_result.get("total") or 0)
                flows.extend(page_rows)
                if len(page_rows) < FLOW_PAGE_SIZE or len(flows) >= total:
                    break
                page += 1
            if total > len(flows):
                truncated_flows += 1
            if not flows:
                no_flow += 1
                continue
            latest = max(flows, key=lambda f: str(f.get("tstStartTime") or ""))
            task_updated = _parse_timestamp(task.get("UPDATE_TIME"))
            flow_started = _parse_timestamp(latest.get("tstStartTime"))
            if task_updated and flow_started:
                try:
                    if flow_started < task_updated:
                        stale_flows += 1
                except TypeError:
                    unknown_flow_times += 1
            elif task_updated and not flow_started:
                unknown_flow_times += 1
            rpt = (_post(conf, "/api/tbtstinfo/queryTstFinRpt",
                         {"systemType": conf["system_type"], "subTaskId": int(tid),
                          "tstEnv": conf["tst_env"], "jobName": jname,
                          "subtaskLayer": task.get("SUBTASK_LAYER") or "",
                          "tstId": str(latest.get("tstId") or "")}, client).get("data")) or {}
            ddl = ((rpt.get("ddlEtlSqlReq") or {}).get("ddlSql") or "").strip()
            if ddl:
                parts.append(ddl)
            else:
                no_flow += 1
    if no_flow:
        warnings.append(f"{no_flow} 个作业无测试流水或流水无 DDL 脚本，对应表结构缺失，请手工补充")
    if truncated_flows:
        warnings.append(f"{truncated_flows} 个作业的测试流水超过 {FLOW_CAP} 条，已按已读取流水选最新记录")
    if stale_flows:
        warnings.append(f"{stale_flows} 个作业选中的测试流水早于任务更新时间，取得的 DDL 可能不是当前版本，请核对")
    if unknown_flow_times:
        warnings.append(f"{unknown_flow_times} 个作业缺少可解析的测试流水时间，无法确认 DDL 是否对应任务当前版本")
    if not parts:
        warnings.append("接口未取到任何 DDL 脚本，表结构留空")
    return "\n\n".join(parts), warnings


def test_api(conf: dict) -> dict:
    try:
        j = _post(conf, "/api/tbsubtask/queryTstTaskPage", {"page": 1, "size": 1})
        return {"ok": True,
                "message": f"任务列表接口连通，共 {int(j.get('total') or 0)} 条；作业、流水和报告接口权限尚未验证"}
    except PlatformApiError as e:
        return {"ok": False, "message": str(e)}
