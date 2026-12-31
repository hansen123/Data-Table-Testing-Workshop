"""LLM 共享 httpx.Client 遇到连接错误时自动重建并重试一次。

背景：httpx.Client 构造时一次性解析系统代理并固化在连接挂载上。
服务长期运行时若更换代理软件（旧代理端口关闭），共享 Client 会一直
对着已失效的旧端口报 Errno 61，必须重启服务才能恢复。
"""
from __future__ import annotations

import unittest
from unittest import mock

import httpx

from app import llm
from app.llm import LLMClient, LLMError


def _ok_response(content: str = "可用"):
    return _FakeResponse(200, {
        "choices": [{"message": {"content": content}, "finish_reason": "stop"}],
        "usage": {},
    })


class _FakeResponse:
    def __init__(self, status_code: int, payload: dict | None = None,
                 text: str = ""):
        self.status_code = status_code
        self._payload = payload or {}
        self.text = text

    def json(self) -> dict:
        return self._payload


class _FakeClient:
    def __init__(self, post_fn):
        self._post_fn = post_fn
        self.calls: list[dict] = []
        self.closed = False

    def post(self, url: str, **kwargs):
        self.calls.append(kwargs)
        return self._post_fn(url, kwargs)

    def close(self) -> None:
        self.closed = True


class LLMReconnectTest(unittest.TestCase):
    def setUp(self):
        self._old_shared = llm._SHARED_CLIENT
        llm._SHARED_CLIENT = None
        self.client = LLMClient(mode="openai_compat",
                                base_url="http://127.0.0.1:9/v1",
                                api_key="k", model="m", timeout=5,
                                max_tokens=1000, seed=0)

    def tearDown(self):
        if llm._SHARED_CLIENT is not None:
            try:
                llm._SHARED_CLIENT.close()
            except Exception:
                pass
        llm._SHARED_CLIENT = self._old_shared

    def test_connect_error_rebuilds_shared_client_and_retries(self):
        stale = _FakeClient(lambda url, kw: (_ for _ in ()).throw(
            httpx.ConnectError("[Errno 61] Connection refused")))
        fresh = _FakeClient(lambda url, kw: _ok_response())
        llm._SHARED_CLIENT = stale

        with mock.patch.object(llm.httpx, "Client", return_value=fresh) as new_cli:
            out = self.client.chat("s", "u", json_mode=False)

        self.assertEqual(out, "可用")
        self.assertTrue(stale.closed)
        self.assertEqual(len(stale.calls), 1)
        self.assertEqual(len(fresh.calls), 1)
        self.assertEqual(new_cli.call_count, 1)
        self.assertIs(llm._SHARED_CLIENT, fresh)

    def test_connect_error_twice_raises_llm_error_without_endless_retry(self):
        stale = _FakeClient(lambda url, kw: (_ for _ in ()).throw(
            httpx.ConnectError("[Errno 61] Connection refused")))
        fresh = _FakeClient(lambda url, kw: (_ for _ in ()).throw(
            httpx.ConnectError("[Errno 61] Connection refused")))
        llm._SHARED_CLIENT = stale

        with mock.patch.object(llm.httpx, "Client", return_value=fresh) as new_cli:
            with self.assertRaises(LLMError) as ctx:
                self.client.chat("s", "u", json_mode=False)

        self.assertIn("调用模型失败", str(ctx.exception))
        self.assertIn("Connection refused", str(ctx.exception))
        self.assertTrue(stale.closed)
        self.assertEqual(len(stale.calls), 1)
        self.assertEqual(len(fresh.calls), 1)
        self.assertEqual(new_cli.call_count, 1)

    def test_http_error_status_does_not_rebuild_client(self):
        stale = _FakeClient(lambda url, kw: _FakeResponse(500, text="boom"))
        llm._SHARED_CLIENT = stale

        with mock.patch.object(llm.httpx, "Client") as new_cli:
            with self.assertRaises(LLMError) as ctx:
                self.client.chat("s", "u", json_mode=False)

        self.assertIn("模型接口 500", str(ctx.exception))
        self.assertFalse(stale.closed)
        new_cli.assert_not_called()
        self.assertIs(llm._SHARED_CLIENT, stale)

    def test_read_timeout_does_not_rebuild_client(self):
        stale = _FakeClient(lambda url, kw: (_ for _ in ()).throw(
            httpx.ReadTimeout("timed out")))
        llm._SHARED_CLIENT = stale

        with mock.patch.object(llm.httpx, "Client") as new_cli:
            with self.assertRaises(LLMError) as ctx:
                self.client.chat("s", "u", json_mode=False)

        self.assertIn("调用模型失败", str(ctx.exception))
        self.assertFalse(stale.closed)
        new_cli.assert_not_called()
        self.assertIs(llm._SHARED_CLIENT, stale)


if __name__ == "__main__":
    unittest.main()
