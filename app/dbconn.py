"""数据库连接配置：把"账号密码填在哪"从一条 URL 变成可管理的结构化配置。

原来的做法是让人手写完整 DSN：
    oracle+oracledb://user:pwd@10.1.2.3:1521/?service_name=ORCL
问题有三个：
  1. 密码明文摆在输入框里，截图、录屏、日志都会带出去；
  2. 记不住各库的 URL 格式，填错一个字符报错信息还很难懂；
  3. 每次执行都要重填，没有"这个项目连这个库"的概念。

所以拆成字段存、密码单独加密、执行时再拼。拼接逻辑收敛在这里，
API、CLI、前端预览共用一套，避免三处拼出三种格式。
"""
from __future__ import annotations

import re
from urllib.parse import quote

# 各库的默认端口与 URL 模板
_DRIVERS = {
    "oracle": ("oracle+oracledb", 1521),
    "mysql": ("mysql+pymysql", 3306),
    "postgresql": ("postgresql+psycopg2", 5432),
    "dm": ("dm+dmPython", 5236),
    "hive": ("hive+pyhive", 10000),
    # sqlite 的"主机"字段填文件路径；供离线验证查数链路用
    "sqlite": ("sqlite", 0),
}


def mask_dsn(dsn: str) -> str:
    """连接串脱敏。

    不能只用正则遮第一个 @：密码里含 @ 时（手工 DSN 未转义）会留下密码残片。
    这里从右边找最后一个 @，把 auth 段里冒号后的内容整段替换成 ***。
    """
    if not dsn:
        return ""
    if "://" not in dsn or "@" not in dsn:
        return dsn[:300]
    scheme, rest = dsn.split("://", 1)
    auth, host = rest.rsplit("@", 1)
    if ":" in auth:
        user = auth.split(":", 1)[0]
        auth = f"{user}:***"
    else:
        auth = "***"
    return f"{scheme}://{auth}@{host}"[:300]


def parse_host(dsn: str) -> str:
    """从连接串取主机名（支持 IPv6 的 [::1] 写法）。取不到返回空串。"""
    if not dsn:
        return ""
    try:
        from sqlalchemy.engine import make_url
        return (make_url(dsn).host or "").lower()
    except Exception:
        return ""


def default_port(db_type: str) -> int:
    return _DRIVERS.get((db_type or "").lower(), ("", 0))[1]


# 各驱动的"连接超时"参数名不一致：sqlite3 叫 timeout，PyMySQL / psycopg2 叫
# connect_timeout，python-oracledb 叫 tcp_connect_timeout。参数名传错时驱动会直接
# 抛 TypeError/InterfaceError，看起来像配置错，实际是代码错。
CONNECT_TIMEOUT_KEYS = {
    "mysql": "connect_timeout",
    "postgresql": "connect_timeout",
    "oracle": "tcp_connect_timeout",
}


def build_dsn(conn: dict, password: str) -> str:
    """按类型拼 SQLAlchemy 连接串。缺关键字段时返回空串，由调用方兜底。

    安全约束：host 只允许主机名/IP（拒绝 ?#/@ 与空白），port 必须是数字，
    dbname 整体转义 —— 否则 `db?host=10.x` 会注入驱动连接参数，
    让主机白名单校验的 host 和驱动实际连的 host 不是同一个。
    """
    if not conn:
        return ""
    t = (conn.get("type") or "oracle").lower()
    if t not in _DRIVERS:
        return ""
    driver, dport = _DRIVERS[t]
    host = (conn.get("host") or "").strip()
    if not host:
        return ""
    if t == "sqlite":
        return f"sqlite:///{host}"
    if re.search(r"[?#/@\s]", host):
        return ""
    port = str(conn.get("port") or dport)
    if not port.isdigit():
        return ""
    user = (conn.get("user") or "").strip()
    # 密码必须转义：含 @ / : ? 的密码不转义会把 URL 解析歪，报错信息还指不到密码上
    pwd = quote(password or "", safe="")
    dbname = quote((conn.get("dbname") or "").strip(), safe="")

    auth = f"{quote(user, safe='')}:{pwd}@" if user else ""
    if t == "oracle":
        tail = f"/?service_name={dbname}" if dbname else "/"
        return f"{driver}://{auth}{host}:{port}{tail}"
    if t in ("mysql", "postgresql"):
        return f"{driver}://{auth}{host}:{port}/{dbname}"
    if t == "hive":
        return f"{driver}://{host}:{port}/{dbname}"
    return f"{driver}://{auth}{host}:{port}"


def describe(conn: dict, has_password: bool) -> str:
    """给界面看的一句话描述，绝不回显密码。"""
    if not conn or not conn.get("host"):
        return "未配置"
    t = conn.get("type", "")
    host = conn.get("host", "")
    dbname = conn.get("dbname") or ""
    user = conn.get("user") or ""
    if t == "sqlite":
        parts = [f"sqlite://{host}"]
    else:
        port = conn.get("port") or default_port(t)
        parts = [f"{t}://{host}:{port}"]
    # sqlite 的库名不参与连接串（host 就是文件路径），描述里也不显示
    if dbname and t != "sqlite":
        parts.append(f"/{dbname}")
    if user:
        parts.append(f"　用户 {user}")
    parts.append("　密码已保存" if has_password else "　无密码")
    return "".join(parts)


def missing_fields(conn: dict) -> list[str]:
    """执行前自检：哪些必填项还缺。返回中文名称列表。"""
    if not conn:
        return ["数据库类型", "主机"]
    miss = []
    if not (conn.get("type") or "").strip():
        miss.append("数据库类型")
    if not (conn.get("host") or "").strip():
        miss.append("主机")
    if (conn.get("type") or "") in ("mysql", "postgresql", "oracle", "hive") \
            and not (conn.get("dbname") or "").strip():
        miss.append("服务名 / 库名")
    return miss
