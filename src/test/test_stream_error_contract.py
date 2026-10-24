"""带内 SSE 错误事件的线格式契约。

背景（2026-10-24 浏览器实测）：后端在 Agent 抛异常时，**不会**把 HTTP 状态改成 5xx，
而是在同一个 200 的 `text/event-stream` 里发 `event: error` 再发 `event: done`。
前端 `useChat` 的 `switch(event.type)` 当时没有 `case "error"`，事件被 SSEParser
正常解析出来却在 switch 里无声消失，表现是"✅ 完成"配一个永远停在"正在深度思考"
的气泡 —— 用户看到的是卡住，而不是一次失败。

这个文件守住后端这一侧的三条不变量，它们都是前端分支成立的前提：

1. 失败必须产生 `event: error`，且带一个非空 `message` 字段（前端 `SSEErrorEvent` 读它）；
2. `error` 必须排在 `done` **之前**：前端在 done 里把阶段写成"✅ 完成"，
   顺序反了就等于把失败渲染成成功；
3. 异常原文不得整条回显（`chat.py` 截断到 200 字符）。

跑在假 Mongo 上（与 test_thread_ownership / test_identity_http 同一口径），
为的是守住"离线回归不依赖数据库在跑"这条约束。
"""
from __future__ import annotations

import asyncio
import unittest
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from src.api_view import agent_loader as agent_loader_module
from src.api_view import auth as auth_module
from src.api_view.web_main import app
from src.agent.backends import sandbox_manager as sandbox_manager_module

from .test_thread_ownership import FakeDB, FakeMotorDB

LOADER = agent_loader_module.agent_loader

ERROR_BODY = "Error code: 401 - Authentication Fails, Your api key is invalid"


class _FailingAgent:
    """替身 Agent：正常开始流式输出，然后抛出异常。

    `astream` 必须是异步生成器 —— StreamingResponse 要的是可迭代对象，
    用 AsyncMock 返回协程会直接把响应体弄坏。
    """

    def __init__(self, exc: BaseException):
        self._exc = exc
        self.calls = 0

    async def astream(self, *args, **kwargs):
        self.calls += 1
        # 先让生成器真正跑起来（thinking 事件已经发出去了），再炸
        raise self._exc
        yield ()  # pragma: no cover —— 只为把函数变成异步生成器


class _FakeSession:
    def __init__(self, agent):
        self.agent = agent
        self.run_lock = asyncio.Lock()


class StreamErrorContractTest(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(app)
        self.db = FakeDB()
        self.session = _FakeSession(_FailingAgent(RuntimeError(ERROR_BODY)))
        for p in (
            patch.object(agent_loader_module, "get_db", lambda: FakeMotorDB(self.db)),
            patch.object(LOADER, "_ensure_resources", AsyncMock()),
            patch.object(LOADER, "_checkpointer", None),
            patch.object(LOADER, "_store", None),
            patch.object(LOADER, "get_session", AsyncMock(return_value=self.session)),
            patch.object(LOADER, "get_display_messages", AsyncMock(return_value=[])),
            patch.object(LOADER, "save_display_messages", AsyncMock()),
            patch.object(
                sandbox_manager_module.sandbox_manager, "acquire_lease", lambda uid: True
            ),
            patch.object(
                sandbox_manager_module.sandbox_manager, "release_lease", lambda uid: None
            ),
            # bind_sandbox / bind_runtime 不替换：它们只是 ContextVar.set，返回的 token
            # 必须交给配套的 reset 用；换成假 token 会在 finally 里 ValueError。
        ):
            p.start()
            self.addCleanup(p.stop)

    # ---- 工具 ----

    def identity(self) -> str:
        """拿一个服务端签发的身份（零登录：首个无 cookie 请求自动领）。"""
        self.client.cookies.clear()
        resp = self.client.get("/api/history")
        raw = resp.headers.get("set-cookie", "")
        token = raw.split("erp_sid=")[1].split(";")[0]
        self.client.cookies.set(auth_module.COOKIE_NAME, token)
        return token

    @staticmethod
    def events(body: str) -> list[tuple[str, str]]:
        """把 SSE 文本拆成 (event 名, data 原文) 序列。"""
        out = []
        for block in body.split("\n\n"):
            name, data = None, None
            for line in block.splitlines():
                if line.startswith("event:"):
                    name = line[6:].strip()
                elif line.startswith("data:"):
                    data = line[5:].strip()
            if name:
                out.append((name, data or ""))
        return out

    def post_stream(self, thread_id: str = "t-boom"):
        self.identity()
        return self.client.post(
            "/api/chat/stream", json={"message": "你好", "thread_id": thread_id}
        )

    # ---- 断言 ----

    def test_stream_fails_inside_200_not_as_5xx(self):
        """状态码仍是 200：前端只能靠带内 error 事件判断失败，所以那个事件是命门。"""
        resp = self.post_stream()
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.headers["content-type"].startswith("text/event-stream"))
        names = [n for n, _ in self.events(resp.text)]
        self.assertIn("error", names)
        self.assertEqual(self.session.agent.calls, 1, "生成过程确实开始了")

    def test_error_carries_a_message_the_frontend_can_render(self):
        resp = self.post_stream()
        payloads = {n: d for n, d in self.events(resp.text) if n == "error"}
        body = next(iter(payloads.values()))
        # 前端 SSEErrorEvent 读的是 message 字段；改名不报错，只会退回兜底文案
        self.assertIn('"message"', body)
        import json

        parsed = json.loads(body)
        self.assertTrue(str(parsed.get("message", "")).strip(), "message 不能是空串")

    def test_error_precedes_done(self):
        """done 必须排在 error 后面：前端在 done 里写"✅ 完成"，顺序反了就把失败渲染成成功。"""
        names = [n for n, _ in self.events(self.post_stream().text)]
        self.assertIn("error", names)
        self.assertIn("done", names)
        self.assertLess(names.index("error"), names.index("done"))

    def test_exception_text_is_truncated_not_dumped(self):
        long_exc = RuntimeError("X" * 4000)
        self.session.agent = _FailingAgent(long_exc)
        body = next(d for n, d in self.events(self.post_stream().text) if n == "error")
        import json

        message = json.loads(body)["message"]
        self.assertLessEqual(
            len(message), 300, "响应里只该有截断过的摘要，不该有整条堆栈/原文"
        )
        self.assertNotIn("X" * 500, message)

    def test_resume_route_uses_the_same_error_path(self):
        """审批恢复（resume）走同一个生成器：它静默失败的话，用户会以为审批通过了。"""
        self.identity()
        resp = self.client.post(
            "/api/chat/t-resume-boom/resume",
            json={"resume_data": {"decision": "approve"}},
        )
        names = [n for n, _ in self.events(resp.text)]
        self.assertEqual(resp.status_code, 200)
        self.assertLess(names.index("error"), names.index("done"))


if __name__ == "__main__":
    unittest.main()
