"""全局配置。

设计取舍：
- 不引入 pydantic-settings / .env 体系，配置项少，用 dataclass + 环境变量覆盖足够，
  少一层依赖，内网离线部署时也少一个踩坑点。
- LLM 默认 mock：内网模型地址未确认前，整条链路必须能跑通、能演示、能产出结构正确的
  功能点/用例/SQL。等地址确认，改一个配置项即可切真实模型，代码零改动。
"""
from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data"
# 不用 mkdir(exist_ok=True)：部分沙箱环境对 exist_ok 的转发有缺陷，会误报 FileExistsError
if not DATA_DIR.is_dir():
    DATA_DIR.mkdir(parents=True, exist_ok=True)


def _load_local_env(path: Path) -> None:
    """读取本机部署配置（.env.local）。

    只做 KEY=VALUE，不覆盖进程已有的环境变量。
    为什么不引 python-dotenv：内网离线部署少一个依赖，这里也只需要几行。
    典型用途是把内网模型主机、目标库主机写进本机配置，而不是每次改 launchd plist。
    """
    if not path.is_file():
        return
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        key = key.strip()
        val = val.strip().strip('"').strip("'")
        if key:
            os.environ.setdefault(key, val)


_load_local_env(BASE_DIR / ".env.local")


@dataclass
class Settings:
    app_name: str = "数据表处理测试工坊"
    version: str = "0.1.0"

    # ---- 本地存储 ----
    db_path: str = str(DATA_DIR / "app.db")

    # ---- LLM ----
    # mock = 内置规则引擎，完全离线；openai_compat = 任意 OpenAI 兼容端点
    llm_mode: str = os.getenv("DG_LLM_MODE", "mock")
    llm_base_url: str = os.getenv("DG_LLM_BASE_URL", "")
    llm_api_key: str = os.getenv("DG_LLM_API_KEY", "")
    llm_model: str = os.getenv("DG_LLM_MODEL", "qwen2.5-72b-instruct")
    llm_timeout: int = int(os.getenv("DG_LLM_TIMEOUT", "180"))
    llm_max_tokens: int = int(os.getenv("DG_LLM_MAX_TOKENS", "8000"))
    # 一整个生成阶段的预算上限（秒）。单请求超时之外还要有总预算，
    # 否则"瞬时重试 × 表名重试 × 预算升级"叠起来可能跑几十分钟。
    gen_deadline: int = int(os.getenv("DG_GEN_DEADLINE", "900"))
    # 固定采样种子（可选）。仅在服务端支持 seed 时设置，避免不兼容端点报错。
    llm_seed: int | None = (int(os.environ["DG_LLM_SEED"])
                            if os.getenv("DG_LLM_SEED", "").strip().isdigit() else None)
    # 模型输出缓存：默认关闭。它只用于离线复现/排查/省钱，不能当成"模型稳定"的证据。
    # 需要时显式 DG_LLM_CACHE=on；缓存命中会在生成 warnings 里标出来。
    llm_cache: bool = os.getenv("DG_LLM_CACHE", "false").lower() in ("1", "true", "on", "yes")

    # ---- 执行安全 ----
    # 允许连接的主机（逗号分隔）。空 = 只允许 localhost / sqlite。
    # 银行场景下这是硬约束：工具不该成为任意库的万能客户端。
    allowed_hosts: list[str] = field(default_factory=lambda: [
        h.strip() for h in os.getenv("DG_ALLOWED_HOSTS", "localhost,127.0.0.1").split(",") if h.strip()
    ])
    # 模型端点白名单，与数据库白名单分开。
    # 数据面和模型面是两个授权域：放行 api.deepseek.com 不等于允许去连它的数据库端口，
    # 反过来也一样。混在一起会让"加一个模型地址"顺手放宽了执行安全边界。
    llm_allowed_hosts: list[str] = field(default_factory=lambda: [
        h.strip() for h in os.getenv("DG_LLM_ALLOWED_HOSTS", "").split(",") if h.strip()
    ])
    # 平台测试管理接口（取任务/拉 DDL）出站白名单。空 = 不额外限制，兼容既有部署；
    # 配置后只允许列出的主机与 localhost。
    platform_allowed_hosts: list[str] = field(default_factory=lambda: [
        h.strip() for h in os.getenv("DG_PLATFORM_ALLOWED_HOSTS", "").split(",") if h.strip()
    ])
    # 可选 API Token：设置后所有 /api/* 请求必须携带 X-API-Token 或 Authorization: Bearer。
    # 默认空 = 保持本机单机使用方式；对局域网开放时（HOST 非回环）必须设置。
    api_token: str = os.getenv("DG_API_TOKEN", "").strip()
    # 默认执行完必须回滚；置 false 才能落库（需前端二次确认）
    force_rollback: bool = os.getenv("DG_FORCE_ROLLBACK", "true").lower() != "false"
    # 单条语句超时（秒）
    statement_timeout: int = int(os.getenv("DG_STATEMENT_TIMEOUT", "60"))
    # 一次执行最多跑多少语句，防失控脚本
    max_statements: int = int(os.getenv("DG_MAX_STATEMENTS", "200"))
    # DDL / DROP TABLE 默认禁止。造数模式确实需要建表/清表时，由运维显式开启，
    # 而不是靠函数默认参数悄悄放行。
    allow_ddl: bool = os.getenv("DG_ALLOW_DDL", "false").lower() == "true"
    allow_drop_table: bool = os.getenv("DG_ALLOW_DROP_TABLE", "false").lower() == "true"

    # ---- 文档上传 ----
    # 需求文档一般几百 KB，20MB 足够；再大基本是扫描件或塞了图片，解析不出东西
    max_upload_mb: int = int(os.getenv("DG_MAX_UPLOAD_MB", "20"))
    # 标准数据字典报送表通常比需求文档大，单独配置上限
    std_dict_max_mb: int = int(os.getenv("DG_STD_DICT_MAX_MB", "50"))
    # 多文件上传总闸：单次文件数、总大小，以及 docx/xlsx 解压后体积（防压缩炸弹）
    max_upload_files: int = max(1, int(os.getenv("DG_MAX_UPLOAD_FILES", "20")))
    max_upload_total_mb: int = int(os.getenv("DG_MAX_UPLOAD_TOTAL_MB", "60"))
    max_unzip_mb: int = int(os.getenv("DG_MAX_UNZIP_MB", "200"))

    # ---- 并发与查数 ----
    # 同时执行的后台任务数（跨项目并发；同一项目仍由生成锁串行）
    task_workers: int = max(1, int(os.getenv("DG_TASK_WORKERS", "3")))
    # 查数验证单次查询最多返回的行数
    query_max_rows: int = max(1, int(os.getenv("DG_QUERY_MAX_ROWS", "200")))


settings = Settings()


def _url_host(url: str) -> str:
    from urllib.parse import urlsplit
    try:
        return (urlsplit(url or "").hostname or "").lower()
    except ValueError:
        return ""


def llm_host_allowed(url: str) -> bool:
    """模型端点主机白名单（与数据库白名单分开）。

    本机始终放行；其余主机必须出现在 DG_LLM_ALLOWED_HOSTS 里。
    LLMClient 发请求前会再校验一次，避免只在路由层校验被绕过。
    """
    host = _url_host(url)
    if not host:
        return False
    if host in ("localhost", "127.0.0.1", "::1"):
        return True
    return host in {h.lower() for h in settings.llm_allowed_hosts}


def llm_host_denied_message() -> str:
    """模型主机不在白名单时的提示。

    数据库白名单与模型白名单是两件事，提示里必须说清，否则用户会去改
    DG_ALLOWED_HOSTS —— 那等于为了让模型连通，顺手放开了数据库执行边界。
    """
    allowed = settings.llm_allowed_hosts
    return ("模型地址主机不在模型白名单内（当前允许："
            + (", ".join(allowed) or "仅本机")
            + "）。内网或第三方模型端点请在 DG_LLM_ALLOWED_HOSTS 中加入该主机后重启服务。"
            "数据库连接白名单 DG_ALLOWED_HOSTS 与模型白名单分开管理，不要混用。")


def platform_host_denied_message() -> str:
    allowed = settings.platform_allowed_hosts
    return ("平台接口地址主机不在白名单内（当前允许："
            + (", ".join(allowed) or "仅本机")
            + "）。请在 DG_PLATFORM_ALLOWED_HOSTS 中加入该主机后重启服务。")


def platform_host_allowed(url: str) -> bool:
    """平台接口主机白名单。未配置 DG_PLATFORM_ALLOWED_HOSTS 时放行（兼容旧部署）。"""
    allowed = [h.lower() for h in settings.platform_allowed_hosts]
    if not allowed:
        return True
    host = _url_host(url)
    if not host:
        return False
    if host in ("localhost", "127.0.0.1", "::1"):
        return True
    return host in allowed


# ---------------------------------------------------------------- 密钥保管
class SecretStorageUnavailable(RuntimeError):
    """缺 cryptography 时拒绝把密钥/密码落库，由 API 层转成 400 提示安装依赖。"""


class SecretBox:
    """API Key / 密码的落库加密，支持密钥轮换。

    为什么不能明文存：数据库文件（data/app.db）很容易被复制、备份、发群。
    Key 明文躺在里面，等于把内网模型的调用权限一起发出去了。

    做法：Fernet（AES128-CBC + HMAC）对称加密，密钥放在独立密钥环文件里并设 0600，
    与数据库分开保管。这样单拿到 db 解不出 Key。
    局限要说清：密钥文件和 db 在同一台机器上，能同时拿到两者的人仍然解得开 ——
    这是本地单机工具的固有边界，不假装它是 KMS。

    轮换：密钥环是有序列表（主钥在首位）。MultiFernet 解密依次试环内各钥，
    因此"加新主钥、旧钥留作回退"的双钥窗口内旧密文仍可读；重加密用 rotate
    把旧钥密文转成主钥密文；确认无仅旧钥可解的密文后才退役旧钥。
    密文格式（enc:: 前缀）不变，轮换不需要 DB schema 迁移。

    缺 cryptography 时**拒绝写入**而不是降级明文：告警会被忽略，
    明文 Key 一旦进了备份就收不回来。历史 plain:: 旧值仍可读，便于装回依赖后迁移。
    """

    _PREFIX = "enc::"
    _PLAIN_PREFIX = "plain::"

    def __init__(self, ring_path: Path, legacy_path: Path | None = None):
        self.ring_path = ring_path
        self._legacy_path = legacy_path
        self._keys: list[bytes] = []
        self._multi = None
        self.ring_error = ""
        try:
            from cryptography.fernet import Fernet, MultiFernet
        except ImportError:
            # 没装 cryptography：encrypt 会拒绝写入，decrypt 仍兼容历史 plain:: 值
            return
        try:
            self._keys = self._load_ring()
        except SecretStorageUnavailable as e:
            # 启动阶段不因密钥环损坏直接崩：记下原因，等保存/加密时明确报出来
            self.ring_error = str(e)
            self._keys = []
            return
        if self._keys:
            self._multi = MultiFernet([Fernet(k) for k in self._keys])

    @property
    def available(self) -> bool:
        return self._multi is not None

    # ---- 密钥环 ----
    def _save_ring(self, keys: list[bytes]) -> None:
        """原子写密钥环：临时文件（0600）→ fsync → os.replace。

        先写后 chmod 有两个问题：截断写入时崩溃会留下空/半截 JSON（所有密文失联），
        且创建到 chmod 之间受 umask 影响可能是 0644，同机其他用户能读到密钥。
        """
        self.ring_path.parent.mkdir(parents=True, exist_ok=True)
        data = json.dumps([k.decode() for k in keys])
        fd, tmp_name = tempfile.mkstemp(prefix=".ring-", dir=str(self.ring_path.parent))
        tmp = Path(tmp_name)
        try:
            os.fchmod(fd, 0o600)
        except (OSError, AttributeError):
            pass
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.ring_path)
        except BaseException:
            try:
                tmp.unlink()
            except OSError:
                pass
            raise

    def _load_ring(self) -> list[bytes]:
        from cryptography.fernet import Fernet
        if self.ring_path.exists():
            try:
                raw = json.loads(self.ring_path.read_text(encoding="utf-8") or "[]")
            except (OSError, ValueError) as e:
                raise SecretStorageUnavailable(
                    f"密钥环文件损坏或不可读：{self.ring_path}（{type(e).__name__}）。"
                    "请从备份恢复该文件；不要直接删除，否则已保存的 API Key/密码将无法解密。"
                ) from e
            if not isinstance(raw, list):
                raise SecretStorageUnavailable(
                    f"密钥环文件格式异常：{self.ring_path}（应为 JSON 数组）。"
                    "请从备份恢复该文件；不要直接删除。")
            keys = [k.encode() if isinstance(k, str) else k for k in raw]
            if keys:
                return keys
        # 首次启用密钥环：迁移旧单钥文件；都没有则新生成
        if self._legacy_path is not None and self._legacy_path.exists():
            keys = [self._legacy_path.read_bytes().strip()]
        else:
            keys = [Fernet.generate_key()]
        self._save_ring(keys)
        if self._legacy_path is not None and self._legacy_path.exists():
            try:
                self._legacy_path.rename(
                    self._legacy_path.with_name(self._legacy_path.name + ".migrated"))
            except OSError:
                pass
        return keys

    def _rebuild(self) -> None:
        from cryptography.fernet import Fernet, MultiFernet
        self._multi = MultiFernet([Fernet(k) for k in self._keys]) if self._keys else None

    def add_key(self) -> None:
        """轮换阶段①：生成新主钥插到环首位，旧钥保留作回退（双钥窗口）。"""
        from cryptography.fernet import Fernet
        self._keys.insert(0, Fernet.generate_key())
        self._save_ring(self._keys)
        self._rebuild()

    def retire_old(self) -> int:
        """轮换阶段③：移除主钥以外的旧钥。调用方须先确认无仅旧钥可解的密文。"""
        removed = len(self._keys) - 1
        self._keys = self._keys[:1]
        self._save_ring(self._keys)
        self._rebuild()
        return removed

    # ---- 加解密 ----
    def encrypt(self, plain: str) -> str:
        if not plain:
            return ""
        if self._multi is None:
            raise SecretStorageUnavailable(
                self.ring_error
                or ("未安装 cryptography，无法加密保存密钥/密码，本次未保存。"
                    "请执行 pip install cryptography 并重启服务后重试"))
        return self._PREFIX + self._multi.encrypt(plain.encode()).decode()

    def decrypt(self, token: str) -> str:
        if not token:
            return ""
        if token.startswith(self._PLAIN_PREFIX):
            return token[len(self._PLAIN_PREFIX):]
        if token.startswith(self._PREFIX):
            if self._multi is None:
                return ""
            try:
                return self._multi.decrypt(token[len(self._PREFIX):].encode()).decode()
            except Exception:
                # 密钥环被换过或数据损坏，当作没配，不要把异常抛到业务链路上
                return ""
        return token

    def mask(self, token: str) -> str:
        """给界面看的脱敏串：只露后 4 位，让人能确认"是不是这把 Key"。"""
        plain = self.decrypt(token)
        if not plain:
            return ""
        if len(plain) <= 8:
            return "****"
        return f"{plain[:3]}****{plain[-4:]}"

    # ---- 轮换辅助 ----
    def rotate_token(self, token: str) -> str:
        """轮换阶段②：把任意环内钥加密的密文重加密为主钥密文。"""
        if not token.startswith(self._PREFIX) or self._multi is None:
            return token
        return self._PREFIX + self._multi.rotate(token[len(self._PREFIX):].encode()).decode()

    def primary_ok(self, token: str) -> bool:
        """是否仅用主钥就能解（退役旧钥的前置判据）。"""
        if not token.startswith(self._PREFIX) or not self._keys:
            return False
        from cryptography.fernet import Fernet
        try:
            Fernet(self._keys[0]).decrypt(token[len(self._PREFIX):].encode())
            return True
        except Exception:
            return False

    def needs_rotation(self, token: str) -> bool:
        return token.startswith(self._PREFIX) and not self.primary_ok(token)

    def undecryptable(self, tokens) -> int:
        """环内无钥可解的密文条数：轮换窗口期失配要可见，不能藏成"没配"。"""
        n = 0
        for t in tokens:
            if not t or not t.startswith(self._PREFIX):
                continue
            if self._multi is None:
                n += 1
                continue
            try:
                self._multi.decrypt(t[len(self._PREFIX):].encode())
            except Exception:
                n += 1
        return n


secret_box = SecretBox(DATA_DIR / ".secret_keys", legacy_path=DATA_DIR / ".llm_key")
