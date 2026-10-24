"""鉴权 P1 的 HTTP 层：cookie 签发、客户端声明身份失效、越权一律 404。

数据层语义在 test_thread_ownership.py 里测；这个文件只回答"路由真的接上了吗"：
归属判定写在 loader 里而路由忘了调，等于没写 —— 本轮之前的 history 三个接口
就是这种状态（有 owner 字段，没人校验）。

这一层同样跑在假 Mongo 上（复用 test_thread_ownership 的 FakeDB），
为的是守住项目那条约束：离线回归不能依赖数据库在跑。

一个容易踩的实现细节：TestClient 内部是 requests.Session，会自动记住 cookie，
所以"第二个身份"必须显式清 jar，否则测出来的从来只有一个身份。
"""
from __future__ import annotations

import hashlib
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from src.api_view import agent_loader as agent_loader_module
from src.api_view.agent_loader import (
    ALREADY_OWNER,
    CLAIM_OK,
    CLAIMED_NEW,
    CONFLICT,
    DELETED,
)
from src.api_view.api import chat as chat_module
from src.api_view.api import citations as citations_module
from src.api_view.auth import COOKIE_NAME
from src.api_view.web_main import app

from .test_thread_ownership import FakeDB, FakeMotorDB

LOADER = agent_loader_module.agent_loader


def _fake_stream(recorder: list):
    """替身流：只用来证明"归属放行之后才开始生成回复"。

    返回的是普通异步生成器函数而不是 Mock —— StreamingResponse 需要可迭代的
    对象，AsyncMock 返回协程，贴上去会直接把响应体搞坏。所以调用与否用
    recorder 记账。
    """

    async def gen(*args, **kwargs):
        recorder.append(kwargs or args)
        yield "event: done\ndata: {}\n\n"

    return gen


class ApiTestCase(unittest.TestCase):
    """公共脚手架：真实路由 + 真实归属逻辑 + 假数据库。"""

    def setUp(self):
        self.client = TestClient(app)
        self.db = FakeDB()
        for p in (
            patch.object(agent_loader_module, "get_db", lambda: FakeMotorDB(self.db)),
            patch.object(LOADER, "_ensure_resources", AsyncMock()),
            patch.object(LOADER, "_checkpointer", None),
            patch.object(LOADER, "_store", None),
        ):
            p.start()
            self.addCleanup(p.stop)

    # ---- 身份工具 ----

    def new_identity(self) -> tuple[str, str]:
        """清 jar 后换一个新身份，返回 (session token, user_id)。"""
        self.client.cookies.clear()
        resp = self.client.get("/api/history")
        token = self._token_from(resp)
        self.assertTrue(token, "首次请求应当签发 cookie")
        user_id = self.db.auth_sessions.docs[self._hash(token)]["user_id"]
        return token, user_id

    def use_identity(self, token: str) -> None:
        self.client.cookies.clear()
        self.client.cookies.set(COOKIE_NAME, token)

    @staticmethod
    def _hash(token: str) -> str:
        return hashlib.sha256(token.encode("utf-8")).hexdigest()

    @staticmethod
    def _token_from(response) -> str:
        raw = response.headers.get("set-cookie", "")
        for part in raw.split(";")[0].split(","):
            part = part.strip()
            if part.startswith(f"{COOKIE_NAME}="):
                return part.split("=", 1)[1]
        return ""

    def seed_thread(self, thread_id: str, owner: str) -> None:
        self.db.conversations.put({"thread_id": thread_id, "user_id": owner, "updated_at": "2026-10-20"})


class TestCookieIssuance(ApiTestCase):
    """零登录 UX：没 cookie 就签一个，但签的是服务端身份，不是客户端给的那个。"""

    def test_first_request_gets_httponly_cookie(self):
        resp = self.client.get("/api/history")
        self.assertEqual(resp.status_code, 200)
        raw = resp.headers.get("set-cookie", "")
        self.assertIn(f"{COOKIE_NAME}=", raw)
        self.assertIn("HttpOnly", raw)
        self.assertIn("samesite=lax", raw.lower())
        # 本机交付只有 http://localhost:3000，Secure 会让 cookie 当场存不下。
        # 这条断言同时也是提醒：上了 HTTPS 就得改回 True —— 到那时
        # "只有本机能连 8000"这个前提本身也已经不成立了。
        self.assertNotIn("Secure", raw)

    def test_only_token_digest_is_stored(self):
        resp = self.client.get("/api/history")
        token = self._token_from(resp)
        self.assertTrue(token)
        self.assertEqual(set(self.db.auth_sessions.docs), {self._hash(token)})
        self.assertNotIn(token, self.db.auth_sessions.docs)

    def test_valid_cookie_is_reused_and_not_reissued(self):
        _, user_id = self.new_identity()
        with patch.object(LOADER, "get_conversations", AsyncMock(return_value=[])) as list_mock:
            resp = self.client.get("/api/history")
        self.assertEqual(list_mock.await_args.args, (user_id,))
        # 已经持有有效身份就不该再签一个：每次请求换身份等于历史会话每刷一次就没
        self.assertEqual(resp.headers.get("set-cookie"), None)
        sessions_before = len(self.db.auth_sessions.docs)
        self.client.get("/api/chat/t-x/history")
        self.assertEqual(len(self.db.auth_sessions.docs), sessions_before)

    def test_unknown_cookie_is_treated_as_new_visitor(self):
        """伪造/过期的 cookie 不回 401 —— 零登录场景里没有"重新登录"这个动作可给。"""
        self.use_identity("forged-token")
        resp = self.client.get("/api/history")
        self.assertEqual(resp.status_code, 200)
        self.assertIn(f"{COOKIE_NAME}=", resp.headers.get("set-cookie", ""))


class TestPublicPathsStayOpen(ApiTestCase):
    """/health 与 / 不签身份：探针和容器健康检查不该往库里写 session。"""

    def test_health_and_root_create_no_session(self):
        for path in ("/health", "/"):
            with self.subTest(path=path):
                resp = self.client.get(path)
                self.assertEqual(resp.status_code, 200)
                self.assertEqual(resp.headers.get("set-cookie"), None)
        self.assertEqual(self.db.auth_sessions.docs, {})


class TestClientDeclaredIdentityIsIgnored(ApiTestCase):
    """旧接口把 user_id 交给客户端填。现在这个值不再参与任何判定。"""

    def test_history_query_param_is_ignored(self):
        _, user_id = self.new_identity()
        with patch.object(LOADER, "get_conversations", AsyncMock(return_value=[])) as list_mock:
            self.client.get("/api/history?user_id=victim-001")
        self.assertEqual(list_mock.await_args.args, (user_id,))

    def test_chat_stream_body_user_id_is_ignored(self):
        """body 里声明 `user_id: victim` 拿不到任何权限：认领用的是 cookie 身份。"""
        _, user_id = self.new_identity()
        with (
            patch.object(chat_module, "stream_chat_response", _fake_stream([])),
            patch.object(
                LOADER, "claim_conversation", AsyncMock(return_value=ALREADY_OWNER)
            ) as claim,
        ):
            resp = self.client.post(
                "/api/chat/stream",
                json={"message": "查库存", "thread_id": "t-1", "user_id": "victim-001"},
            )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(claim.await_args.args[:2], ("t-1", user_id))


class TestOwnershipGating(ApiTestCase):
    """require_thread_member 接在每一条按 thread_id 取数的路由上，拒绝一律 404。"""

    def test_outsider_gets_404_on_every_thread_route(self):
        token, _ = self.new_identity()
        self.seed_thread("t-victim", "u_somebody_else")
        self.use_identity(token)
        with patch.object(LOADER, "get_display_messages", AsyncMock(return_value=[])):
            routes = [
                ("get", "/api/history/t-victim/messages"),
                ("get", "/api/chat/t-victim/state"),
                ("get", "/api/chat/t-victim/history"),
                ("delete", "/api/history/t-victim"),
                ("post", "/api/chat/t-victim/resume"),
            ]
            for method, path in routes:
                with self.subTest(path=path):
                    kwargs = {}
                    if method == "post":
                        kwargs["json"] = {"resume_data": {"decision": "approve"}}
                    resp = getattr(self.client, method)(path, **kwargs)
                    self.assertEqual(resp.status_code, 404, f"{path} 对非拥有者仍然放行")
        # 拒绝的同时不能顺手把别人的数据删掉
        self.assertIn("t-victim", self.db.conversations.docs)

    def test_outsider_cannot_read_another_identitys_thread(self):
        """完整走一遍：A 建会话 → B 拿同一个 thread_id 读，必须 404。"""
        a_token, _ = self.new_identity()
        with patch.object(chat_module, "stream_chat_response", _fake_stream([])):
            self.use_identity(a_token)
            resp = self.client.post(
                "/api/chat/stream",
                json={"message": "查一下 R0103 的库存", "thread_id": "t-a"},
            )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(self.db.conversations.docs["t-a"]["user_id"][:2], "u_")

        b_token, _ = self.new_identity()
        self.use_identity(b_token)
        with patch.object(LOADER, "get_display_messages", AsyncMock(return_value=[])):
            resp = self.client.get("/api/history/t-a/messages")
        self.assertEqual(resp.status_code, 404)

    def test_owner_reads_own_thread(self):
        token, _ = self.new_identity()
        self.use_identity(token)
        with patch.object(
            LOADER, "get_display_messages", AsyncMock(return_value=[{"role": "user"}])
        ):
            resp = self.client.get("/api/history/t-mine/messages")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["messages"], [{"role": "user"}])
        self.assertEqual(self.db.conversations.docs["t-mine"]["user_id"][:2], "u_")

    def test_deleted_thread_is_not_resurrectable(self):
        token, _ = self.new_identity()
        self.db.deleted_threads.put({"thread_id": "t-gone"})
        self.use_identity(token)
        resp = self.client.get("/api/history/t-gone/messages")
        self.assertEqual(resp.status_code, 404)
        self.assertNotIn("t-gone", self.db.conversations.docs)

    def test_legacy_thread_is_not_adopted_by_first_read(self):
        """P2.5：带旧 thread_id 来读就是 404，读取动作不再改 owner。

        这条替代了原来的"旧演示数据首次读取由该身份认领"。自动采纳之所以要拆：
        cookie 一丢就签新身份，而"打开旧会话"这一个动作等于整台机器的历史易主。
        """
        token, user_id = self.new_identity()
        self.seed_thread("t-old", "user-001")
        self.use_identity(token)
        with patch.object(LOADER, "get_display_messages", AsyncMock(return_value=[])):
            resp = self.client.get("/api/history/t-old/messages")
        self.assertEqual(resp.status_code, 404)
        self.assertEqual(self.db.conversations.docs["t-old"]["user_id"], "user-001")

    def test_legacy_thread_still_rejected_after_a_previous_visitor(self):
        """反向对照的形状：不管之前有没有别人访问过，占位 owner 都不是"谁先来谁的所有权"。"""
        first_token, _ = self.new_identity()
        self.seed_thread("t-old2", "default_user")
        self.use_identity(first_token)
        with patch.object(LOADER, "get_display_messages", AsyncMock(return_value=[])):
            self.assertEqual(self.client.get("/api/history/t-old2/messages").status_code, 404)
            second_token, _ = self.new_identity()
            self.use_identity(second_token)
            resp = self.client.get("/api/history/t-old2/messages")
        self.assertEqual(resp.status_code, 404)
        self.assertEqual(self.db.conversations.docs["t-old2"]["user_id"], "default_user")

    def test_the_same_routes_are_reachable_for_the_owner(self):
        """反向对照：上面那批 404 是"拒绝"造成的，不是路由压根没接上。

        没有这条，"路径写错也返回 404"和"越权被挡"在测试里长得一模一样。
        """
        token, user_id = self.new_identity()
        self.seed_thread("t-ok", user_id)
        self.use_identity(token)

        session = SimpleNamespace(
            agent=SimpleNamespace(aget_state=AsyncMock(return_value=SimpleNamespace(next=None)))
        )
        with (
            patch.object(LOADER, "get_display_messages", AsyncMock(return_value=[])),
            patch.object(LOADER, "delete_conversation", AsyncMock(return_value={})),
            patch.object(LOADER, "get_session", AsyncMock(return_value=session)),
            patch.object(chat_module, "stream_chat_response", _fake_stream([])),
        ):
            checked = {
                "get /api/history/t-ok/messages": self.client.get(
                    "/api/history/t-ok/messages"
                ).status_code,
                "get /api/chat/t-ok/state": self.client.get(
                    "/api/chat/t-ok/state"
                ).status_code,
                "get /api/chat/t-ok/history": self.client.get(
                    "/api/chat/t-ok/history"
                ).status_code,
                "delete /api/history/t-ok": self.client.delete(
                    "/api/history/t-ok"
                ).status_code,
                "post /api/chat/t-ok/resume": self.client.post(
                    "/api/chat/t-ok/resume", json={"resume_data": {"decision": "approve"}}
                ).status_code,
            }
        for label, status in checked.items():
            with self.subTest(route=label):
                self.assertEqual(status, 200, f"{label} 对拥有者也返回了 {status}，路径没接上")

    def test_claim_result_vocabulary_matches_the_gate(self):
        """放行集合与拒绝值必须成对更新：加新状态时这条会红，提醒同时改判定。

        P2.5 的验收点在第二、三行：`ADOPTED_LEGACY` 这个**放行情形**必须整个不存在，
        而不是"还存在但没进 CLAIM_OK"——留着它，任何一处忘记更新的调用点
        （比如以后新增的第三个流式路由）就会重新把自动抢占带回放行路径。
        """
        self.assertEqual(CLAIM_OK, frozenset({CLAIMED_NEW, ALREADY_OWNER}))
        self.assertEqual(CLAIM_OK.isdisjoint({CONFLICT, DELETED}), True)
        self.assertFalse(
            hasattr(agent_loader_module, "ADOPTED_LEGACY"),
            "自动采纳旧会话的放行情形又回来了",
        )


class TestCitationsAreTierB(ApiTestCase):
    """B 档：citations 只认身份，不加 ownership —— 业务记录不属于任何一个会话。"""

    def test_resolve_needs_no_prior_identity_and_no_ownership(self):
        payload = {"found": True, "id": "lot:R0103/B1"}
        with (
            patch.object(
                citations_module, "resolve_citation", AsyncMock(return_value=payload)
            ) as resolve,
            patch.object(
                LOADER,
                "claim_conversation",
                AsyncMock(side_effect=AssertionError("citations 不该做 ownership 校验")),
            ) as claim,
        ):
            resp = self.client.get("/api/citations/resolve?id=lot:R0103/B1")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resolve.await_args.args, ("lot:R0103/B1",))
        claim.assert_not_awaited()

    def test_two_identities_resolve_the_same_record(self):
        payload = {"found": True, "id": "order:PO0046#line:2"}
        first_token, _ = self.new_identity()
        second_token, _ = self.new_identity()
        with patch.object(citations_module, "resolve_citation", AsyncMock(return_value=payload)):
            for token in (first_token, second_token):
                with self.subTest(token=token[:6]):
                    self.use_identity(token)
                    resp = self.client.get("/api/citations/resolve?id=order:PO0046#line:2")
                    self.assertEqual(resp.status_code, 200)
                    self.assertEqual(resp.json(), payload)


class TestSseRoutesHandshakeCookieThemselves(ApiTestCase):
    """SSE 路由必须自己贴 cookie：依赖注入的 Response 在这种路由上会被丢掉。"""

    def test_stream_sets_cookie_on_streaming_response(self):
        recorder: list = []
        with patch.object(chat_module, "stream_chat_response", _fake_stream(recorder)):
            resp = self.client.post(
                "/api/chat/stream", json={"message": "你好", "thread_id": "t-new"}
            )
        self.assertEqual(resp.status_code, 200)
        raw = resp.headers.get("set-cookie", "")
        self.assertIn(f"{COOKIE_NAME}=", raw)
        self.assertIn("HttpOnly", raw)
        self.assertEqual(self.db.conversations.docs["t-new"]["user_id"][:2], "u_")

    def test_resume_runs_under_owner_identity(self):
        token, user_id = self.new_identity()
        self.seed_thread("t-r", user_id)
        self.use_identity(token)
        seen = {}

        async def fake_stream(message, thread_id, user_id, username="用户", resume_data=None):
            seen.update({"user_id": user_id, "thread_id": thread_id, "resume_data": resume_data})
            yield "event: done\ndata: {}\n\n"

        with patch.object(chat_module, "stream_chat_response", fake_stream):
            resp = self.client.post(
                "/api/chat/t-r/resume", json={"resume_data": {"decision": "approve"}}
            )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(seen["user_id"], user_id)
        self.assertEqual(seen["resume_data"], {"decision": "approve"})

    def test_resume_rejects_non_owner_before_generating(self):
        token, _ = self.new_identity()
        self.seed_thread("t-other", "u_nobody")
        self.use_identity(token)
        recorder: list = []
        with patch.object(chat_module, "stream_chat_response", _fake_stream(recorder)):
            resp = self.client.post(
                "/api/chat/t-other/resume", json={"resume_data": {"decision": "approve"}}
            )
        self.assertEqual(resp.status_code, 404)
        # 审批恢复被拒绝时，一个字节的生成过程都不该开始
        self.assertEqual(recorder, [])


if __name__ == "__main__":
    unittest.main()
