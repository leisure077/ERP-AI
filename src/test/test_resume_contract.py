"""前后端 HTTP 契约测试。

为什么单独立一个文件：审批恢复曾经每次必 422 —— 后端 body 模型要求 `resume`，
前端 `resumeChat` 发的是 `{thread_id, resume_data}`。而所有评测都在进程内直接
`Command(resume=...)`，没有一条测试走 HTTP，所以这个断裂可以静默存在任意久。

这里从两个方向钉住：
1. 直接读前端的 TypeScript 接口，确认后端必填字段在请求体里真的存在；
2. 用 TestClient 打真实路由，确认前端原样发出的 body 拿得到 200。
"""
from __future__ import annotations

import re
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from src.agent.schema import ChatRequest, ResumeRequest

FRONTEND_TYPES = (
    Path(__file__).resolve().parents[2] / "frontend" / "src" / "lib" / "types.ts"
)


def ts_interface_fields(name: str) -> set[str]:
    """取前端接口声明的字段名。只认 `field: 类型` 这种行首声明。"""
    text = FRONTEND_TYPES.read_text(encoding="utf-8")
    block = re.search(rf"export interface {name}\s*\{{(.*?)\n\}}", text, re.S)
    if not block:
        raise AssertionError(f"前端 types.ts 里找不到 export interface {name}")
    return set(re.findall(r"^\s*(\w+)\??\s*:", block.group(1), re.M))


class TestRequestBodyContract(unittest.TestCase):
    """后端必填字段必须出现在前端实际发送的 body 里。"""

    def test_required_fields_exist_in_frontend_body(self):
        for model, interface in ((ResumeRequest, "ResumeRequest"), (ChatRequest, "ChatRequest")):
            with self.subTest(model=model.__name__):
                declared = ts_interface_fields(interface)
                self.assertTrue(declared, f"前端 {interface} 解析结果为空")
                required = {
                    name
                    for name, field in model.model_fields.items()
                    if field.is_required()
                }
                missing = required - declared
                self.assertFalse(
                    missing,
                    f"后端必填 {sorted(missing)} 不在前端 {interface} 里，"
                    f"该接口每次调用必然 422",
                )


class TestResumeEndpoint(unittest.TestCase):
    """真实路由：前端原样发出的审批 body 必须被接受。"""

    def setUp(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from src.api_view.api import chat as chat_mod

        self.chat_mod = chat_mod
        self.captured: dict = {}

        def fake_stream(**kwargs):
            self.captured.update(kwargs)
            return iter(())

        app = FastAPI()
        app.include_router(chat_mod.router)
        self.client = TestClient(app)

        for target, replacement in (
            ("initialize", AsyncMock()),
            ("get_conversation_user_id", AsyncMock(return_value="alice")),
        ):
            cleaner = patch.object(chat_mod.agent_loader, target, replacement)
            cleaner.start()
            self.addCleanup(cleaner.stop)

        cleaner = patch.object(chat_mod, "stream_chat_response", fake_stream)
        cleaner.start()
        self.addCleanup(cleaner.stop)

    def test_frontend_approve_body_returns_200(self):
        body = {
            "thread_id": "t-1",
            "resume_data": {"decisions": [{"type": "approve"}]},
        }
        resp = self.client.post("/api/chat/t-1/resume", json=body)
        self.assertEqual(resp.status_code, 200, resp.text)
        # 恢复数据要真的传到流里，而不是只过了校验
        self.assertEqual(self.captured["resume_data"], body["resume_data"])
        self.assertEqual(self.captured["thread_id"], "t-1")
        # 用户身份取自会话归属，不信客户端
        self.assertEqual(self.captured["user_id"], "alice")

    def test_missing_resume_data_is_422(self):
        """必填性本身也要钉住：靠把字段改成可选来消 422 是另一种坏法。"""
        resp = self.client.post("/api/chat/t-1/resume", json={"thread_id": "t-1"})
        self.assertEqual(resp.status_code, 422)


if __name__ == "__main__":
    unittest.main(verbosity=2)
