"""鉴权 P2.5：新身份不再继承本机历史（废除自动抢占 → 归档 + 显式认领）。

要收的洞有两次实测复现（2026-10-24 10:51 与 11:06:25，过程见 docs/AUTH_DESIGN.md）：
P1 里"占位 owner 由第一个通过服务端身份访问它的人原子认领"这条规则，让
**签一个新身份**和**继承整台机器的历史**变成了同一件事。cookie 一旦不在
（无痕窗口、清缓存、换个浏览器、session 表被清）后端就签一个新 `u_xxx`，
而这个新身份只要打开侧栏，`get_conversations` 的采纳扫描就把 6 条旧会话
全部改 owner 成它自己。

这个文件钉住收口后的四条不变量：

1. 旧数据既不"无主漂浮"也不被自动采纳 —— 启动时一次性挂到 `local_archive` 名下；
2. 任何 thread 路由对归档态会话一律 404，读取列表这个动作本身不写库；
3. 转移只能由一次显式 POST 完成，且转移后再点第二次就是 0 条；
4. `auth_sessions` 只在"签发新身份"这一步顺手回收过期行，TTL 与 cookie 同值。

数据层与 HTTP 层都用 test_thread_ownership 里那个最小假 Mongo：离线回归
不能依赖数据库在跑（项目约束），真库复验另做。
"""
from __future__ import annotations

import ast
import unittest
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from src.api_view import agent_loader as agent_loader_module
from src.api_view.agent_loader import (
    AUTH_SESSION_TTL_SECONDS,
    CONFLICT,
    LEGACY_OWNERS,
    LOCAL_ARCHIVE_OWNER,
    AgentLoader,
)
from src.api_view.auth import COOKIE_MAX_AGE_SECONDS
from src.api_view.web_main import app

from .test_thread_ownership import FakeDB, FakeMotorDB, _matches

LOADER = agent_loader_module.agent_loader


def _db_patch(db: FakeDB):
    return patch.object(agent_loader_module, "get_db", lambda: FakeMotorDB(db))


class LoaderTestCase(unittest.IsolatedAsyncioTestCase):
    """公共脚手架：假库 + 绕开真实资源初始化 + 让迁移可重复跑。"""

    async def asyncSetUp(self):
        self.loader: AgentLoader = AgentLoader()
        self.db = FakeDB()
        self.patcher = _db_patch(self.db)
        self.patcher.start()
        self.addCleanup(self.patcher.stop)
        self._patches = [
            patch.object(self.loader, "_ensure_resources", AsyncMock()),
        ]
        for p in self._patches:
            p.start()
            self.addCleanup(p.stop)
        self.loader._legacy_archived = False

    def seed(self, thread_id: str, owner: str | None, **extra) -> dict:
        doc = {"thread_id": thread_id, "updated_at": "2026-10-20T00:00:00"}
        if owner is not None:
            doc["user_id"] = owner
        doc.update(extra)
        self.db.conversations.put(doc)
        return doc


# ============================================================
# 1. 一次性归档：旧数据不再"漂浮"
# ============================================================


class TestLegacyArchiveMigration(LoaderTestCase):
    async def test_placeholder_and_missing_owner_are_archived(self):
        self.seed("t-a", "default_user")
        self.seed("t-b", "user-001")
        self.seed("t-c", None)  # 缺 owner 的脏数据

        moved = await self.loader.archive_legacy_conversations()

        self.assertEqual(moved, 3)
        for tid in ("t-a", "t-b", "t-c"):
            self.assertEqual(self.db.conversations.docs[tid]["user_id"], LOCAL_ARCHIVE_OWNER)

    async def test_real_owners_are_never_moved(self):
        """已经属于某个身份的会话一律不碰。

        两个探针 owner（review_probe_user / write_probe_user）就是这里的不碰对象：
        它们不是占位值，迁移不能顺手把别人的数据改名 —— 这条同时守住了
        "归档只针对 LEGACY_OWNERS + 缺字段"这个范围。
        """
        self.seed("t-server", "u_93543cbff01a")
        self.seed("t-probe1", "review_probe_user")
        self.seed("t-probe2", "write_probe_user")

        moved = await self.loader.archive_legacy_conversations()

        self.assertEqual(moved, 0)
        self.assertEqual(self.db.conversations.docs["t-server"]["user_id"], "u_93543cbff01a")
        self.assertEqual(self.db.conversations.docs["t-probe1"]["user_id"], "review_probe_user")
        self.assertEqual(self.db.conversations.docs["t-probe2"]["user_id"], "write_probe_user")

    async def test_migration_is_idempotent(self):
        self.seed("t-a", "default_user")
        first = await self.loader.archive_legacy_conversations()
        # 显式绕开 `_legacy_archived` 短路：幂等必须由过滤条件保证，
        # 而不是只靠"进程里只跑过一次"这个内存标记。
        self.loader._legacy_archived = False
        second = await self.loader.archive_legacy_conversations()
        self.assertEqual((first, second), (1, 0))

    async def test_no_placeholder_owner_survives_migration(self):
        """反向对照的主体：迁移跑完后库里不该还留有任何可被抢占的形态。"""
        for owner in (*LEGACY_OWNERS, None):
            self.seed(f"t-{owner or 'bare'}", owner)
        await self.loader.archive_legacy_conversations()
        leftovers = [
            d["thread_id"]
            for d in self.db.conversations.all()
            if _matches(d, {"user_id": {"$in": [*LEGACY_OWNERS, None]}})
        ]
        self.assertEqual(leftovers, [])

    async def test_resources_init_runs_migration(self):
        """迁移挂在共享资源初始化上：漏掉这一步，第一条聊天请求会先于迁移被处理。

        这里用 `object.__new__` 造一个**干净实例**而不是拿单例：单例的
        `_ensure_resources` 在本文件几乎所有用例里都被替身挡住了，直接在它上面测
        "真实初始化流程会不会跑迁移"测不到任何东西。
        """
        loader = object.__new__(AgentLoader)
        loader._initialized = True
        loader._store = None
        loader._sessions = {}
        loader._resources_lock = None
        loader._legacy_archived = False
        seeded = FakeDB()
        seeded.conversations.put({"thread_id": "t-x", "user_id": "user-001"})
        with (
            _db_patch(seeded),
            patch.object(
                AgentLoader,
                "_initialize_resources_sync",
                lambda self: setattr(self, "_store", object()),
            ),
            patch.object(
                AgentLoader, "archive_legacy_conversations", AsyncMock(return_value=1)
            ) as archive,
        ):
            await loader._ensure_resources()
        archive.assert_awaited_once()


# ============================================================
# 2. 归档之后：谁都看不到，读取不写库
# ============================================================


class TestArchiveIsInvisible(LoaderTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.seed("t-old-1", "default_user")
        self.seed("t-old-2", "user-001")
        await self.loader.archive_legacy_conversations()

    async def test_new_identity_sees_empty_history(self):
        rows = await self.loader.get_conversations("u_fresh_visitor")
        self.assertEqual(rows, [])

    async def test_archived_thread_cannot_be_claimed_by_reading(self):
        for uid in ("u_a", "u_b"):
            claim = await self.loader.claim_conversation("t-old-1", uid)
            self.assertEqual(claim, CONFLICT)
        self.assertEqual(self.db.conversations.docs["t-old-1"]["user_id"], LOCAL_ARCHIVE_OWNER)

    async def test_archived_threads_stay_untouched_until_claimed(self):
        """反向对照的另一半：可见性为 0，但数据没被删走或改坏，认领仍然可用。"""
        self.assertEqual(await self.loader.count_archive_conversations(), 2)
        self.assertEqual(
            self.db.conversations.docs["t-old-2"]["updated_at"], "2026-10-20T00:00:00"
        )


# ============================================================
# 3. 显式认领：唯一能改变 owner 的那条路
# ============================================================


class TestExplicitClaim(LoaderTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        for i in range(3):
            self.seed(f"t-old-{i}", "default_user" if i else "user-001")
        # 先走一遍真实的前置状态：占位 owner -> 归档，认领才有可能命中。
        await self.loader.archive_legacy_conversations()

    async def test_claim_moves_whole_archive_to_the_caller(self):
        result = await self.loader.claim_archive_conversations("u_owner")
        self.assertEqual(result, {"claimed": 3})
        self.assertEqual(await self.loader.count_archive_conversations(), 0)
        rows = await self.loader.get_conversations("u_owner")
        self.assertEqual({r["thread_id"] for r in rows}, {"t-old-0", "t-old-1", "t-old-2"})

    async def test_second_claim_is_a_no_op(self):
        await self.loader.claim_archive_conversations("u_owner")
        later = await self.loader.claim_archive_conversations("u_other")
        self.assertEqual(later, {"claimed": 0})
        self.assertEqual(await self.loader.get_conversations("u_other"), [])

    async def test_claim_never_touches_non_archive_rows(self):
        self.seed("t-someone", "u_already_owner")
        self.seed("t-probe", "review_probe_user")
        await self.loader.claim_archive_conversations("u_owner")
        self.assertEqual(self.db.conversations.docs["t-someone"]["user_id"], "u_already_owner")
        self.assertEqual(self.db.conversations.docs["t-probe"]["user_id"], "review_probe_user")

    async def test_placeholder_owner_is_not_the_archive_identity(self):
        """没迁移过的占位 owner 不在认领范围内：认领只认 local_archive。

        这条专门防"把过滤器写回 $in LEGACY_OWNERS"的退化 —— 那样迁移没跑成的
        环境里，一个 POST 就能同时抢走归档和别人的历史。
        """
        self.seed("t-not-migrated", "user-001")
        await self.loader.claim_archive_conversations("u_owner")
        self.assertEqual(self.db.conversations.docs["t-not-migrated"]["user_id"], "user-001")

    async def test_empty_or_archive_identity_cannot_claim(self):
        self.assertEqual(await self.loader.claim_archive_conversations(""), {"claimed": 0})
        self.assertEqual(
            await self.loader.claim_archive_conversations(LOCAL_ARCHIVE_OWNER), {"claimed": 0}
        )


# ============================================================
# 4. HTTP 层：路由真的接上了
# ============================================================


class ArchiveApiTestCase(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(app)
        self.db = FakeDB()
        for p in (
            _db_patch(self.db),
            patch.object(LOADER, "_ensure_resources", AsyncMock()),
            patch.object(LOADER, "get_session", AsyncMock()),
            patch.object(LOADER, "_checkpointer", None),
            patch.object(LOADER, "_store", None),
        ):
            p.start()
            self.addCleanup(p.stop)
        LOADER._legacy_archived = False

    def new_identity(self) -> str:
        self.client.cookies.clear()
        resp = self.client.get("/api/history")
        raw = resp.headers.get("set-cookie", "")
        for part in raw.split(";")[0].split(","):
            part = part.strip()
            if part.startswith("erp_sid="):
                return part.split("=", 1)[1]
        self.fail("归档路由没有签发身份 cookie")

    def use_identity(self, token: str) -> None:
        self.client.cookies.clear()
        self.client.cookies.set("erp_sid", token)

    def seed_legacy(self, count: int = 2) -> None:
        for i in range(count):
            self.db.conversations.put({
                "thread_id": f"t-old-{i}",
                "user_id": "user-001" if i % 2 else "default_user",
                "updated_at": f"2026-10-2{i}",
                "title": f"旧会话 {i}",
            })


class TestArchiveRoutes(ArchiveApiTestCase):
    def test_status_reports_only_a_count(self):
        """状态接口不返回标题：一条没有任何凭据的响应不该暴露"这台机器聊过什么"。"""
        self.seed_legacy(3)
        token = self.new_identity()
        LOADER._legacy_archived = False
        self.use_identity(token)
        resp = self.client.get("/api/history/archive")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json(), {"available": 3})
        body = resp.text
        for i in range(3):
            self.assertNotIn(f"旧会话 {i}", body)
        for tid in ("t-old-0", "t-old-1", "t-old-2"):
            self.assertNotIn(tid, body)

    def test_get_status_does_not_change_ownership(self):
        """反向对照的关键一条：探测归档状态这个动作本身绝不能等于认领。

        快照取在第一次 GET 之后 —— 第一次 GET 会顺带把占位 owner 归档（迁移，
        所有人都碰不到），这一步不该被算进"读接口改了归属"。
        """
        self.seed_legacy(2)
        token = self.new_identity()
        self.use_identity(token)
        self.client.get("/api/history/archive")
        before = {t: d["user_id"] for t, d in self.db.conversations.docs.items()}
        self.assertEqual(set(before.values()), {LOCAL_ARCHIVE_OWNER})
        self.client.get("/api/history/archive")
        self.client.get("/api/history")
        after = {t: d["user_id"] for t, d in self.db.conversations.docs.items()}
        self.assertEqual(before, after)

    def test_claim_requires_explicit_post(self):
        """GET 一律不转移：预取、<img>、地址栏回车都不该改变归属。"""
        self.seed_legacy(1)
        token = self.new_identity()
        self.use_identity(token)
        for method, path in (
            ("get", "/api/history/archive"),
            ("get", "/api/history/archive/claim"),
            ("delete", "/api/history/t-old-0"),
        ):
            getattr(self.client, method)(path)
        self.assertEqual(self.db.conversations.docs["t-old-0"]["user_id"], LOCAL_ARCHIVE_OWNER)

    def test_claim_transfers_and_then_grants_access(self):
        """点完之后必须真的能用：只把 owner 改掉、路由仍然 404，等于把数据锁死。"""
        self.seed_legacy(2)
        token = self.new_identity()
        self.use_identity(token)
        resp = self.client.post("/api/history/archive/claim")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json(), {"success": True, "claimed": 2})
        self.assertEqual(await_count(self.client, self.db), 0)

        listing = self.client.get("/api/history")
        ids = {c["thread_id"] for c in listing.json()["conversations"]}
        self.assertEqual(ids, {"t-old-0", "t-old-1"})
        with patch.object(LOADER, "get_display_messages", AsyncMock(return_value=[])):
            self.assertEqual(self.client.get("/api/history/t-old-0/messages").status_code, 200)

    def test_a_second_identity_gets_nothing(self):
        first = self.new_identity()
        self.seed_legacy(2)
        self.use_identity(first)
        self.client.post("/api/history/archive/claim")

        second = self.new_identity()
        self.use_identity(second)
        self.assertEqual(self.client.get("/api/history/archive").json(), {"available": 0})
        self.assertEqual(self.client.get("/api/history").json()["conversations"], [])
        with patch.object(LOADER, "get_display_messages", AsyncMock(return_value=[])):
            self.assertEqual(self.client.get("/api/history/t-old-0/messages").status_code, 404)

    def test_unmigrated_placeholder_is_not_claimable_over_http(self):
        """迁移没跑过的环境里，POST 认领也碰不到占位 owner 的会话。"""
        self.db.conversations.put({
            "thread_id": "t-untouched",
            "user_id": "user-001",
            "updated_at": "2026-10-20",
        })
        LOADER._legacy_archived = True  # 模拟迁移被短路掉的情形
        token = self.new_identity()
        self.use_identity(token)
        self.assertEqual(self.client.post("/api/history/archive/claim").json()["claimed"], 0)
        self.assertEqual(self.db.conversations.docs["t-untouched"]["user_id"], "user-001")


def await_count(client, db: FakeDB) -> int:
    """同步地读归档计数：TestClient 里没有事件循环，直接用假集合算。"""
    return db.conversations.count_documents({"user_id": LOCAL_ARCHIVE_OWNER})


# ============================================================
# 5. auth_sessions 回收：只在签发时顺手清
# ============================================================


class TestSessionPurge(LoaderTestCase):
    async def test_expired_rows_are_deleted_and_fresh_kept(self):
        now = datetime.now()
        self.db.auth_sessions.put({
            "_id": "h_old",
            "user_id": "u_old",
            "last_seen_at": (now - timedelta(days=500)).isoformat(),
        })
        self.db.auth_sessions.put({
            "_id": "h_recent",
            "user_id": "u_recent",
            "last_seen_at": (now - timedelta(days=30)).isoformat(),
        })
        deleted = await self.loader.purge_expired_auth_sessions()
        self.assertEqual(deleted, 1)
        self.assertNotIn("h_old", self.db.auth_sessions.docs)
        self.assertIn("h_recent", self.db.auth_sessions.docs)

    async def test_ttl_boundary_follows_the_constant(self):
        """边界按 AUTH_SESSION_TTL_SECONDS 判，不写死 400 天：改常量时这条会跟着走。"""
        now = datetime.now()
        just_old = now - timedelta(seconds=AUTH_SESSION_TTL_SECONDS + 60)
        just_fresh = now - timedelta(seconds=AUTH_SESSION_TTL_SECONDS - 60)
        self.db.auth_sessions.put({"_id": "h_out", "user_id": "u1", "last_seen_at": just_old.isoformat()})
        self.db.auth_sessions.put({"_id": "h_in", "user_id": "u2", "last_seen_at": just_fresh.isoformat()})
        await self.loader.purge_expired_auth_sessions()
        self.assertEqual(set(self.db.auth_sessions.docs), {"h_in"})

    async def test_rows_without_last_seen_are_left_alone(self):
        """缺字段不删：清理路径不猜别人的数据形状（$lt 在真 Mongo 里也不匹配缺失字段）。"""
        self.db.auth_sessions.put({"_id": "h_bare", "user_id": "u1"})
        deleted = await self.loader.purge_expired_auth_sessions()
        self.assertEqual(deleted, 0)
        self.assertIn("h_bare", self.db.auth_sessions.docs)

    async def test_cookie_max_age_and_session_ttl_cannot_drift(self):
        """两个 TTL 必须是同一个数：否则要么留死行，要么 cookie 还活着身份已失效。"""
        self.assertEqual(COOKIE_MAX_AGE_SECONDS, AUTH_SESSION_TTL_SECONDS)


class TestPurgeAtIssuance(unittest.TestCase):
    """回收挂在"签发新身份"旁边：有效 cookie 的路径不该每请求全表扫。"""

    def setUp(self):
        self.client = TestClient(app)
        self.db = FakeDB()
        for p in (
            _db_patch(self.db),
            patch.object(LOADER, "_ensure_resources", AsyncMock()),
        ):
            p.start()
            self.addCleanup(p.stop)

    def test_new_visitor_purges_then_gets_a_session(self):
        self.db.auth_sessions.put({
            "_id": "h_old",
            "user_id": "u_old",
            "last_seen_at": (datetime.now() - timedelta(days=900)).isoformat(),
        })
        resp = self.client.get("/api/history")
        self.assertEqual(resp.status_code, 200)
        self.assertNotIn("h_old", self.db.auth_sessions.docs, "签发前顺手清理没生效")
        self.assertEqual(
            len(self.db.auth_sessions.docs), 1, "过期行删了但新 session 没落库"
        )

    def test_valid_cookie_path_does_not_purge(self):
        first = self.client.get("/api/history")
        token = _cookie(first)
        with patch.object(LOADER, "purge_expired_auth_sessions", AsyncMock(return_value=0)) as purge:
            self.use_and_read(token)
        purge.assert_not_awaited()

    def use_and_read(self, token: str) -> None:
        self.client.cookies.clear()
        self.client.cookies.set("erp_sid", token)
        resp = self.client.get("/api/history")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.headers.get("set-cookie"), None)


def _cookie(response) -> str:
    raw = response.headers.get("set-cookie", "")
    for part in raw.split(";")[0].split(","):
        part = part.strip()
        if part.startswith("erp_sid="):
            return part.split("=", 1)[1]
    return ""


# ============================================================
# 6. 结构守卫：防止"读路径顺手写库"这类退化重新长回来
# ============================================================


class TestNoAutoAdoptionRemains(unittest.TestCase):
    """P1 的自动采纳是从两个地方同时长出来的：claim 的第三步和列表的扫描。

    行为断言已经覆盖这两处，但这类"以后又加一个读接口顺便认领一下"的洞
    最适合用源码结构再兜一层：任何以读为名的 owner 写入都会被这条点名。

    一律走 AST 而不是纯文本 —— 文本匹配会被 docstring 里的说明误伤
    （P2 的沙箱静态守卫就踩过这个坑，docstring 引用了一句 `client.containers.list()`
    就把自己的用例搞红了）。
    """

    @staticmethod
    def _tree(func):
        import inspect
        import textwrap

        return ast.parse(textwrap.dedent(inspect.getsource(func)))

    def test_get_conversations_does_not_write(self):
        tree = self._tree(AgentLoader.get_conversations)
        called = {
            node.func.attr
            for node in ast_walk_calls(tree)
            if isinstance(node.func, ast.Attribute)
        }
        write_sinks = {
            "update_one",
            "update_many",
            "delete_many",
            "delete_one",
            "insert_one",
            "insert_many",
        }
        self.assertEqual(called & write_sinks, set(), f"列表接口里出现了写操作：{called & write_sinks}")

    def test_claim_conversation_has_no_placeholder_branch(self):
        """认领路径的代码里不该再出现"占位 owner / 归档身份"这两种特殊对待。"""
        tree = self._tree(AgentLoader.claim_conversation)
        names = {
            node.id
            for node in ast.walk(tree)
            if isinstance(node, ast.Name)
        }
        self.assertNotIn("LEGACY_OWNERS", names, "认领路径又在特殊对待占位 owner")
        self.assertNotIn("LOCAL_ARCHIVE_OWNER", names, "认领路径不该单独放行归档身份")

    def test_archive_owner_is_not_an_authentic_identity(self):
        """归档身份没有对应的 session：它只是 owner 字段上的一个存放处。"""
        self.assertFalse(LOCAL_ARCHIVE_OWNER.startswith("u_"))
        self.assertNotIn(LOCAL_ARCHIVE_OWNER, LEGACY_OWNERS)


def ast_walk_calls(tree):
    import ast

    return [node for node in ast.walk(tree) if isinstance(node, ast.Call)]


if __name__ == "__main__":
    unittest.main()
