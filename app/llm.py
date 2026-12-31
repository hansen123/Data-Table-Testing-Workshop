"""LLM 客户端：OpenAI 兼容端点 + 完全离线的 mock 引擎。

为什么要 mock 而不是"没配模型就报错"：
内网模型地址尚未确认（用户 2026-11-21 明确反馈），如果必须配好模型才能用，
这个工具在能演示之前就死了。mock 让整条链路先跑通、结构先定死、前端先做完，
模型接上后只换 provider，产出物格式完全一致。

JSON 解析做了三层兜底：直接解析 → 剥 ``` 代码围栏 → 截取首尾大括号。
模型返回带解释文字、带 markdown 围栏是常态，不能因为这点事让整批生成失败。
"""
from __future__ import annotations

import json
import re
import threading
from dataclasses import dataclass

import httpx

from . import llm_cache
from .config import llm_host_allowed, llm_host_denied_message, settings

# 进程内共享的连接池：生成会连发很多请求，每次新建 Client 会重复 TLS/TCP 握手。
# httpx.Client 是线程安全的，超时按请求传入即可。
_SHARED_CLIENT: httpx.Client | None = None
_CLIENT_LOCK = threading.Lock()


def _shared_client() -> httpx.Client:
    global _SHARED_CLIENT
    with _CLIENT_LOCK:
        if _SHARED_CLIENT is None:
            _SHARED_CLIENT = httpx.Client()
        return _SHARED_CLIENT


def _reset_shared_client(old: httpx.Client | None = None) -> None:
    """丢弃共享 Client，下次 _shared_client() 重建时会重新读取系统代理。

    只在当前共享对象仍是 old（或未指定）时重置，避免并发请求里
    一个线程把另一个线程刚建好的新 Client 关掉。
    """
    global _SHARED_CLIENT
    with _CLIENT_LOCK:
        if _SHARED_CLIENT is None:
            return
        if old is not None and _SHARED_CLIENT is not old:
            return
        stale = _SHARED_CLIENT
        _SHARED_CLIENT = None
    try:
        stale.close()
    except Exception:
        pass


class LLMError(RuntimeError):
    pass


class LLMTruncatedError(LLMError):
    """输出撞到 max_tokens 上限被截断，正文可能只写了一半。"""


@dataclass
class LLMResult:
    data: dict
    raw: str = ""
    mode: str = "mock"


def extract_json(text: str) -> dict:
    """从模型输出里抠出 JSON 对象。"""
    if not text:
        raise LLMError("模型返回为空")
    t = text.strip()
    # 1) 直接是 JSON
    try:
        v = json.loads(t)
        if isinstance(v, dict):
            return v
    except json.JSONDecodeError:
        pass
    # 2) 剥代码围栏
    m = re.search(r"```(?:json)?\s*\n?(.*?)```", t, re.S)
    if m:
        try:
            v = json.loads(m.group(1).strip())
            if isinstance(v, dict):
                return v
        except json.JSONDecodeError:
            pass
    # 3) 截取首尾大括号（最外层的）
    start, end = t.find("{"), t.rfind("}")
    if start >= 0 and end > start:
        frag = t[start:end + 1]
        try:
            v = json.loads(frag)
            if isinstance(v, dict):
                return v
        except json.JSONDecodeError:
            # 常见毛病：末尾多余逗号
            frag2 = re.sub(r",\s*([}\]])", r"\1", frag)
            try:
                v = json.loads(frag2)
                if isinstance(v, dict):
                    return v
            except json.JSONDecodeError:
                pass
    raise LLMError(
        f"无法从模型输出解析 JSON（共 {len(t)} 字）。"
        f"开头：{t[:120]}；结尾：{t[-120:]}"
    )


class LLMClient:
    def __init__(self, mode: str | None = None, base_url: str | None = None,
                 api_key: str | None = None, model: str | None = None,
                 timeout: int | None = None, max_tokens: int | None = None,
                 seed: int | None = None):
        self.mode = (mode or settings.llm_mode).lower()
        self.base_url = (base_url or settings.llm_base_url).rstrip("/")
        self.api_key = api_key or settings.llm_api_key
        self.model = model or settings.llm_model
        self.timeout = timeout or settings.llm_timeout
        self.max_tokens = max_tokens or settings.llm_max_tokens
        self.seed = settings.llm_seed if seed is None else seed
        # 本次调用命中缓存的次数；上层据此提示"这次结果不是模型现场输出"
        self.cache_hits = 0
        # 本次调用是否因为输出超长而降级关掉了深度思考。
        # 上层可以据此提示"结果可能不如完整思考全面"，而不是静默降级。
        self.used_no_thinking = False

    @property
    def is_mock(self) -> bool:
        # 只有明确选了 openai_compat 才走模型。选了却没配地址时**不能**静默退回 mock：
        # 那会让用户以为产出的功能点/用例是模型生成的，实际是规则模板，
        # 拿去评审就是错的。宁可报错，让人去补配置。
        return self.mode != "openai_compat"

    def _post(self, url: str, headers: dict, payload: dict, *, json_mode: bool) -> dict:
        # 兜底：无论调用方是路由还是直接构造 LLMClient，出站前都再校验一次主机白名单，
        # 避免绕过路由层校验把请求（含 Authorization 里的 Key）发往任意地址。
        if not llm_host_allowed(self.base_url):
            raise LLMError(llm_host_denied_message())
        try:
            c = _shared_client()

            def send(body: dict):
                nonlocal c
                try:
                    return c.post(url, headers=headers, json=body, timeout=self.timeout)
                except httpx.ConnectError:
                    # 换代理软件后，共享 Client 仍固连着构造时的旧代理端口（立即 Errno 61）。
                    # 重建客户端重新读取当前系统代理后重试一次，仍失败由外层转成 LLMError。
                    _reset_shared_client(c)
                    c = _shared_client()
                    return c.post(url, headers=headers, json=body, timeout=self.timeout)

            r = send(payload)
            # 部分自建端点不认 response_format，退一步重试
            if r.status_code >= 400 and json_mode and "response_format" in payload:
                payload = {k: v for k, v in payload.items() if k != "response_format"}
                r = send(payload)
            # 模型库里的端点输出上限各不相同。提取步骤会要求 16000，
            # 遇到只支持 8k 的模型时退回 8k，而不是让整个调用报"参数错误"。
            if r.status_code >= 400 and int(payload.get("max_tokens") or 0) > 8192:
                low = (r.text or "").lower()
                if any(k in low for k in
                       ("max_tokens", "max tokens", "max output", "maximum", "too large")):
                    payload = dict(payload, max_tokens=8192)
                    r = send(payload)
            if r.status_code >= 400:
                raise LLMError(f"模型接口 {r.status_code}：{r.text[:300]}")
            return r.json()
        except httpx.HTTPError as e:
            raise LLMError(f"调用模型失败：{e}") from e
        except ValueError as e:
            raise LLMError(f"模型响应不是合法 JSON：{str(e)[:200]}") from e

    @staticmethod
    def _message(body: dict) -> tuple[str, str, str, dict]:
        """取 (正文, finish_reason, reasoning_content, usage)。"""
        try:
            choice = body["choices"][0]
        except (KeyError, IndexError) as e:
            raise LLMError(f"模型返回结构异常：{str(body)[:300]}") from e
        msg = choice.get("message") or {}
        content = msg.get("content") or ""
        return (content, (choice.get("finish_reason") or "").lower(),
                msg.get("reasoning_content") or "", body.get("usage") or {})

    def chat(self, system: str, user: str, *, json_mode: bool = True,
             temperature: float = 0.0, max_tokens: int | None = None) -> str:
        """直接调用模型（不缓存）。结构化输出的缓存在 chat_json 里做。"""
        return self._chat_uncached(system, user, json_mode=json_mode,
                                   temperature=temperature, max_tokens=max_tokens)

    def _chat_uncached(self, system: str, user: str, *, json_mode: bool = True,
                       temperature: float = 0.0,
                       max_tokens: int | None = None) -> str:
        if self.is_mock:
            raise LLMError("mock 模式不提供自由对话，请走 mock_engine")
        if not self.base_url:
            raise LLMError("未配置模型地址（DG_LLM_BASE_URL）")
        if not llm_host_allowed(self.base_url):
            raise LLMError(llm_host_denied_message())
        url = f"{self.base_url}/chat/completions"
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        budget = max_tokens or self.max_tokens
        payload = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "temperature": temperature,
            "max_tokens": budget,
        }
        if self.seed is not None:
            payload["seed"] = self.seed
        if json_mode:
            payload["response_format"] = {"type": "json_object"}

        # 已知该模型是"深度思考型"时，后续请求直接关掉思考：
        # 否则每次都要先把 max_tokens 烧在 reasoning 上，正文永远为空。
        cached = _NO_THINKING.get(self._model_key())
        if cached:
            payload.update(_NO_THINKING_OPTIONS[cached])

        body = self._post(url, headers, payload, json_mode=json_mode)
        content, finish, reasoning, usage = self._message(body)
        if content and finish != "length":
            return content

        # 正文为空或被截断，本质上都是"输出预算被思考吃掉了"。
        # 实测 deepseek-flash 拆 15 个功能点：思考 6184 token + 正文 2374 token，
        # 8000 的预算会在 JSON 写到一半时耗尽（finish_reason=length，正文非空）。
        # 不能因为"有正文"就把半截 JSON 当成功交给 extract_json。
        last_finish, last_usage, last_budget = finish, usage, budget
        reasoning_tokens = (usage.get("completion_tokens_details") or {}).get("reasoning_tokens")

        if reasoning or finish == "length" or reasoning_tokens:
            # 第一步：先放宽输出预算，保留深度思考。拆功能点这类任务里，
            # 思考直接影响覆盖度（实测同一份需求：思考版 15 个点，关思考版 12 个），
            # 所以不能一上来就降级，先给足预算。
            retry_payload = payload
            if last_budget < _MAX_OUTPUT_BUDGET:
                trial_budget = _MAX_OUTPUT_BUDGET
                trial = dict(payload, max_tokens=trial_budget)
                try:
                    body2 = self._post(url, headers, trial, json_mode=json_mode)
                except LLMError:
                    body2 = None
                if body2:
                    content2, finish2, _, usage2 = self._message(body2)
                    last_finish, last_usage, last_budget = finish2, usage2, trial_budget
                    if content2 and finish2 != "length":
                        return content2
                    retry_payload = trial

            # 第二步：预算也用尽了，再关掉思考试一次。
            # 只有"完全没正文"才记住关思考这个选择；截断属于预算问题，
            # 不能因此让这个模型以后所有请求都降级成无思考。
            tried = {cached} if cached else set()
            for name, option in _NO_THINKING_OPTIONS.items():
                if name in tried:
                    continue
                trial = dict(retry_payload)
                trial.update(option)
                try:
                    body3 = self._post(url, headers, trial, json_mode=json_mode)
                except LLMError:
                    continue
                content3, finish3, _, usage3 = self._message(body3)
                last_finish, last_usage = finish3, usage3
                if content3 and finish3 != "length":
                    if not content:
                        _NO_THINKING[self._model_key()] = name
                    self.used_no_thinking = True
                    return content3

            if last_finish == "length":
                used = last_usage.get("completion_tokens") or 0
                used_reason = (last_usage.get("completion_tokens_details") or {}).get(
                    "reasoning_tokens") or 0
                detail = f"已用 {used}/{last_budget} token"
                if used_reason:
                    detail += f"，其中思考 {used_reason} token"
                raise LLMTruncatedError(
                    f"模型输出被截断（finish_reason=length，{detail}）。"
                    "不是 JSON 格式问题，而是输出预算不够："
                    "请把需求按章节拆小后重试，或换用输出上限更大的模型。"
                )

            used = (last_usage.get("completion_tokens_details") or {}).get("reasoning_tokens")
            detail = f"思考消耗 {used} token" if used else "思考内容为空"
            raise LLMError(
                f"模型没有产出正文（finish_reason={last_finish or '未知'}，{detail}，"
                f"max_tokens={last_budget}）。已尝试关闭深度思考仍失败："
                "请改用非推理模型（如 deepseek-chat），或换用输出上限更大的模型。"
            )
        raise LLMError(f"模型返回为空（finish_reason={finish or '未知'}）")

    def _model_key(self) -> tuple[str, str]:
        return (self.base_url, self.model)

    def chat_json(self, system: str, user: str, *, temperature: float = 0.0,
                  max_tokens: int | None = None) -> dict:
        """结构化输出：只有 JSON 解析成功的响应才写缓存。

        缓存放在这一层而不是 chat()：模型偶尔返回半截/非法 JSON，
        如果按原始文本缓存，后续重试会一直命中坏结果。
        """
        budget = max_tokens or self.max_tokens
        key = None
        if settings.llm_cache:
            key = llm_cache.make_key(
                base_url=self.base_url, model=self.model,
                temperature=temperature, max_tokens=budget,
                seed=self.seed, system=system, user=user)
            hit = llm_cache.get(key)
            if hit is not None:
                try:
                    self.cache_hits += 1
                    return extract_json(hit)
                except LLMError:
                    pass      # 坏缓存：忽略，重新请求并覆盖
        raw = self.chat(system, user, json_mode=True, temperature=temperature,
                        max_tokens=max_tokens)
        data = extract_json(raw)
        if key:
            llm_cache.put(key, model=self.model, base_url=self.base_url,
                          temperature=temperature, seed=self.seed, response=raw)
        return data


# 输出被截断时允许单次放宽到的上限。deepseek-flash 支持 128k，
# 设 32k 足够容纳"思考 + 完整 JSON"，又不会把普通模型推得太远。
_MAX_OUTPUT_BUDGET = 32000

# 不同厂商关闭思考的参数不一样，按兼容性从高到低尝试。
# 只在"正文为空或被截断"时触发，不会干扰正常模型。
_NO_THINKING_OPTIONS: dict[str, dict] = {
    "thinking": {"thinking": {"type": "disabled"}},   # DeepSeek 新一代 / 部分网关
    "reasoning_effort": {"reasoning_effort": "none"},  # OpenAI 风格
}
# 进程内记住"这个模型需要关思考"，后续请求直接带上，不再多花一次 60 秒
_NO_THINKING: dict[tuple[str, str], str] = {}
