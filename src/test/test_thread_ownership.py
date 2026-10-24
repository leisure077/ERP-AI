"""鉴权 P1：身份签发、会话归属原子认领、删除级联。

覆盖三件实测过的事情（成因见 docs/AUTH_DESIGN.md）：

1. 归属以前是客户端自己声明的 —— `?user_id=` 与 body 里的 `user_id` 谁都能填，
   而且 `save_conversation` 用 `$set: {user_id: ...}` upsert，任何拿同一
   thread_id 发过请求的人都能把 owner 改成自己（"误认领"的真正入口）；
2. `delete_conversation` 只删 `erp_agent` 三个集合，检查点在**另一个库**，
   实测每删一个会话残留 100 条文档；
3. resume / state / messages 全部没有归属校验，任何人都能对任意 thread_id
   提交审批结果。

第 1、2 条必须拿真实的 Mongo 更新语义来测才有意义，所以文件里带了一个
最小假集合：它只实现本项目真正用到的 `$set` / `$setOnInsert` / `$in` / `$lt` /
`update_many` / `count_documents` / upsert 语义，够把"后写覆盖 owner"这类错误
暴露出来，不是拿来糊弄断言的空壳。
"""
from __future__ import annotations

import asyncio
import unittest
from unittest.mock import AsyncMock, patch

from src.api_view import agent_loader as agent_loader_module
from src.api_view.agent_loader import (
    ALREADY_OWNER,
    CLAIM_OK,
    CONFLICT,
    DELETED,
    AgentLoader,
    CLAIMED_NEW,
)


# ============================================================
# 最小假集合：只实现用到的那点 Mongo 语义
# ============================================================


class _Result:
    def __init__(self, *, matched=0, modified=0, deleted=0, upserted_id=None):
        self.matched_count = matched
        self.modified_count = modified
        self.deleted_count = deleted
        self.upserted_id = upserted_id


def _matches(doc: dict, filter_: dict) -> bool:
    for field, condition in filter_.items():
        value = doc.get(field)
        if isinstance(condition, dict):
            unknown = set(condition) - {"$in", "$lt"}
            if unknown:
                raise AssertionError(f"假集合未实现的操作符: {sorted(unknown)}")
            if "$in" in condition:
                # Mongo 的 $in 里放 None 会同时匹配"字段缺失"，老数据正是这种情况
                allowed = condition["$in"]
                if value is not None and value not in allowed:
                    return False
                if value is None and None not in allowed:
                    return False
            if "$lt" in condition:
                # 只用于 auth_sessions.last_seen_at：ISO 字符串字典序 == 时间序。
                # 字段缺失在真 Mongo 里也不满足 $lt，这里保持一致。
                if value is None or not (value < condition["$lt"]):
                    return False
        elif value != condition:
            return False
    return True


class FakeCollection:
    """按 key_field 去重的文档集合（Mongo 的 _id 唯一性等价物）。"""

    def __init__(self, key_field: str):
        self.key_field = key_field
        self.docs: dict[str, dict] = {}

    def put(self, doc: dict) -> None:
        """测试直接塞数据用的入口：和 Mongo 一样保证每份文档都有 _id。"""
        doc = dict(doc)
        doc.setdefault("_id", doc.get(self.key_field, len(self.docs)))
        self.docs[doc[self.key_field]] = doc

    def _apply(self, doc: dict, update: dict, *, insert: bool) -> bool:
        changed = False
        for field, value in update.get("$set", {}).items():
            if doc.get(field) != value:
                doc[field] = value
                changed = True
        if insert:
            for field, value in update.get("$setOnInsert", {}).items():
                doc.setdefault(field, value)
        return changed

    def find_one(self, filter_: dict, projection=None):
        for doc in self.docs.values():
            if _matches(doc, filter_):
                return dict(doc)
        return None

    def update_one(self, filter_: dict, update: dict, upsert: bool = False):
        for doc in self.docs.values():
            if _matches(doc, filter_):
                return _Result(matched=1, modified=1 if self._apply(doc, update, insert=False) else 0)
        if not upsert:
            return _Result()
        key = filter_.get(self.key_field)
        if key is None:
            raise AssertionError(f"upsert 需要 filter 里有 {self.key_field}")
        doc = {self.key_field: key, "_id": key}
        self._apply(doc, update, insert=True)
        self.docs[key] = doc
        return _Result(matched=0, modified=0, upserted_id=key)

    def update_many(self, filter_: dict, update: dict):
        """按条件批量改，`modified_count` 只数真的变了的那些。

        归档迁移与显式认领全靠这个计数：`update_many` 的过滤条件就是"能不能被
        这次转移碰到"，把 owner 改掉之后它不再匹配同一条件 —— 所以点第二次是 0。
        """
        modified = 0
        for doc in self.docs.values():
            if _matches(doc, filter_) and self._apply(doc, update, insert=False):
                modified += 1
        return _Result(matched=modified, modified=modified)

    def count_documents(self, filter_: dict) -> int:
        return sum(1 for doc in self.docs.values() if _matches(doc, filter_))

    def delete_many(self, filter_: dict):
        doomed = [k for k, doc in self.docs.items() if _matches(doc, filter_)]
        for k in doomed:
            del self.docs[k]
        return _Result(deleted=len(doomed))

    delete_one = delete_many

    def all(self) -> list[dict]:
        return [dict(d) for d in self.docs.values()]


class FakeCursor:
    def __init__(self, docs):
        self._docs = docs

    def sort(self, field, direction=-1):
        self._docs = sorted(self._docs, key=lambda d: d.get(field) or "", reverse=direction != 1)
        return self

    def __aiter__(self):
        async def _gen():
            for doc in self._docs:
                yield dict(doc)

        return _gen()


class FakeDB:
    def __init__(self):
        self.conversations = FakeCollection("thread_id")
        self.display_messages = FakeCollection("thread_id")
        self.harness_traces = FakeCollection("thread_id")
        self.deleted_threads = FakeCollection("thread_id")
        self.auth_sessions = FakeCollection("_id")
        self.langgraph_store = FakeCollection("key")

    def find(self, collection: str, filter_: dict):
        return FakeCursor([d for d in getattr(self, collection).docs.values() if _matches(d, filter_)])


class FakeMotorCollection:
    """把同步假集合包成 awaitable，形状对齐 motor 的用法。"""

    def __init__(self, collection: FakeCollection, db: FakeDB, name: str):
        self._c = collection
        self._db = db
        self._name = name

    async def find_one(self, filter_, projection=None):
        return self._c.find_one(filter_, projection)

    async def update_one(self, filter_, update, upsert=False):
        return self._c.update_one(filter_, update, upsert)

    async def update_many(self, filter_, update):
        return self._c.update_many(filter_, update)

    async def count_documents(self, filter_):
        return self._c.count_documents(filter_)

    async def delete_many(self, filter_):
        return self._c.delete_many(filter_)

    async def delete_one(self, filter_):
        return self._c.delete_many(filter_)

    def find(self, filter_, projection=None):
        del projection
        return self._db.find(self._name, filter_)


class FakeMotorDB:
    def __init__(self, fake_db: FakeDB):
        self._fake = fake_db

    def __getattr__(self, name: str) -> FakeMotorCollection:
        collection = getattr(self._fake, name)
        return FakeMotorCollection(collection, self._fake, name)


class FakeCheckpointer:
    """只需要暴露集合句柄 —— 级联清理必须从 checkpointer 上拿，不能写死库名。"""

    def __init__(self):
        self.checkpoint_collection = FakeCollection("thread_id")
        self.writes_collection = FakeCollection("thread_id")

    def seed(self, thread_id: str, checkpoints: int, writes: int):
        for i in range(checkpoints):
            self.checkpoint_collection.docs[f"{thread_id}/{i}"] = {"thread_id": thread_id}
        for i in range(writes):
            self.writes_collection.docs[f"{thread_id}/{i}"] = {"thread_id": thread_id}


class FakeStore:
    def __init__(self):
        self.deleted_keys: list[str] = []

    def delete_key(self, key: str) -> int:
        self.deleted_keys.append(key)
        return 1


def make_loader():
    """造一个只带假依赖的 AgentLoader，绕开真实 Mongo/Docker 初始化。"""
    loader = AgentLoader()
    loader._initialized = True
    loader._checkpointer = FakeCheckpointer()
    loader._store = FakeStore()
    loader._ensure_resources = AsyncMock()
    # 迁移在真实进程里只跑一次；每个用例都得让它可再跑一次，否则
    # 断言"归档后列表为空"的用例会受上一个用例留下的标记影响。
    loader._legacy_archived = False
    return loader


# ============================================================
# 1. 归属：谁能写 user_id
# ============================================================


class TestClaimConversation(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.loader = make_loader()
        self.db = FakeDB()
        self.patcher = patch.object(
            agent_loader_module, "get_db", lambda: FakeMotorDB(self.db)
        )
        self.patcher.start()
        self.addCleanup(self.patcher.stop)

    async def test_first_caller_becomes_owner(self):
        claim = await self.loader.claim_conversation("t-1", "u_alice")
        self.assertEqual(claim, CLAIMED_NEW)
        self.assertEqual(self.db.conversations.docs["t-1"]["user_id"], "u_alice")

    async def test_second_caller_cannot_overwrite_owner(self):
        """这一条钉的就是旧实现那个洞：`$set: {user_id: ...}` 让任何人改 owner。"""
        await self.loader.claim_conversation("t-1", "u_alice")
        claim = await self.loader.claim_conversation("t-1", "u_mallory")
        self.assertEqual(claim, CONFLICT)
        self.assertEqual(self.db.conversations.docs["t-1"]["user_id"], "u_alice")

    async def test_title_update_never_touches_owner(self):
        await self.loader.claim_conversation("t-1", "u_alice")
        await self.loader.save_conversation("t-1", "u_mallory", "改个标题顺便夺权")
        self.assertEqual(self.db.conversations.docs["t-1"]["user_id"], "u_alice")
        self.assertEqual(self.db.conversations.docs["t-1"]["title"], "改个标题顺便夺权")

    async def test_legacy_placeholder_is_not_adopted_anymore(self):
        """P2.5：owner=user-001 的旧会话不再被第一个访问者抢走。

        这条是"废除自动抢占"的正向断言 —— 拆掉守卫（把 claim_conversation 里的
        占位分支加回来）它会立刻变红。旧数据该走的是归档 + 显式认领，
        见 test_identity_allocation.py。
        """
        self.db.conversations.put({
            "thread_id": "t-old",
            "user_id": "user-001",
            "updated_at": "2026-10-01T00:00:00",
        })
        first = await self.loader.claim_conversation("t-old", "u_alice")
        self.assertEqual(first, CONFLICT)
        self.assertEqual(self.db.conversations.docs["t-old"]["user_id"], "user-001")

    async def test_missing_owner_field_is_not_claimable(self):
        """缺 owner 的脏数据同样拒绝：没有"字段为空所以算无主"的捷径。"""
        self.db.conversations.docs["t-bare"] = {"thread_id": "t-bare"}
        claim = await self.loader.claim_conversation("t-bare", "u_alice")
        self.assertEqual(claim, CONFLICT)
        self.assertNotIn("user_id", self.db.conversations.docs["t-bare"])

    async def test_repeated_claim_by_owner_is_not_conflict(self):
        await self.loader.claim_conversation("t-1", "u_alice")
        self.assertEqual(
            await self.loader.claim_conversation("t-1", "u_alice"), ALREADY_OWNER
        )

    async def test_deleted_thread_cannot_be_resurrected(self):
        """没有墓碑时，删掉的 thread_id 会被下一次请求重新插入并认领，历史"复活"。"""
        self.db.deleted_threads.docs["t-gone"] = {"thread_id": "t-gone"}
        claim = await self.loader.claim_conversation("t-gone", "u_alice")
        self.assertEqual(claim, DELETED)
        self.assertNotIn("t-gone", self.db.conversations.docs)

    async def test_concurrent_claim_only_one_winner(self):
        """两个身份同时打同一个新 thread_id：唯一性 + $setOnInsert 只放行一个。"""
        results = await asyncio.gather(
            self.loader.claim_conversation("t-race", "u_alice"),
            self.loader.claim_conversation("t-race", "u_mallory"),
        )
        self.assertEqual(
            self.db.conversations.docs["t-race"]["user_id"], "u_alice"
        )
        self.assertEqual(sorted(results), sorted([CLAIMED_NEW, CONFLICT]))
        # 放行的只有一个，另一个必须被明确拒绝，不能被当成"自己的会话"
        self.assertEqual(sum(r in CLAIM_OK for r in results), 1)

    async def test_empty_identifiers_are_rejected(self):
        self.assertEqual(await self.loader.claim_conversation("", "u_alice"), CONFLICT)
        self.assertEqual(await self.loader.claim_conversation("t-1", ""), CONFLICT)


class TestConversationListIsolation(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.loader = make_loader()
        self.db = FakeDB()
        self.patcher = patch.object(
            agent_loader_module, "get_db", lambda: FakeMotorDB(self.db)
        )
        self.patcher.start()
        self.addCleanup(self.patcher.stop)
        for i, owner in enumerate(["user-001", "default_user", "user-001"]):
            self.db.conversations.put({
                "thread_id": f"t-{i}",
                "user_id": owner,
                "updated_at": f"2026-10-0{i}",
            })
        self.db.conversations.put({
            "thread_id": "t-owned",
            "user_id": "u_bob",
            "updated_at": "2026-10-20",
        })

    async def test_legacy_rows_are_invisible_to_a_new_identity(self):
        """P2.5：列表接口不再扫占位 owner —— 新身份打开侧栏就该是空的。

        旧断言是 `{t-0,t-1,t-2}`（"第一个看到的人认领"），把它反过来写才是这次的
        验收点：守卫一旦被拆回自动采纳，这个集合会重新变非空。
        """
        rows = await self.loader.get_conversations("u_alice")
        self.assertEqual(rows, [])

    async def test_listing_does_not_write_owner(self):
        """读列表这个动作本身必须不改数据：以前它每读一次就 claim 一次。"""
        before = {
            t: d["user_id"] for t, d in self.db.conversations.docs.items()
        }
        await self.loader.get_conversations("u_alice")
        await self.loader.get_conversations("u_mallory")
        after = {t: d["user_id"] for t, d in self.db.conversations.docs.items()}
        self.assertEqual(before, after)

    async def test_owner_still_sees_only_their_own_rows(self):
        rows = await self.loader.get_conversations("u_bob")
        self.assertEqual({r["thread_id"] for r in rows}, {"t-owned"})

    async def test_list_strips_object_id_for_json(self):
        self.db.conversations.put({
            "thread_id": "t-x",
            "user_id": "u_alice",
            "updated_at": "2026-10-22",
            "_id": 12345,
        })
        rows = await self.loader.get_conversations("u_alice")
        self.assertEqual(rows[0]["_id"], "12345")


# ============================================================
# 2. 删除级联：跨库残留
# ============================================================


class TestDeleteCascade(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.loader = make_loader()
        self.db = FakeDB()
        self.patcher = patch.object(
            agent_loader_module, "get_db", lambda: FakeMotorDB(self.db)
        )
        self.patcher.start()
        self.addCleanup(self.patcher.stop)
        self.checkpointer = self.loader._checkpointer
        self.store = self.loader._store
        await self.loader.claim_conversation("t-1", "u_alice")
        self.db.display_messages.put({"thread_id": "t-1"})
        self.db.harness_traces.put({"thread_id": "t-1"})
        self.checkpointer.seed("t-1", checkpoints=32, writes=67)

    async def test_checkpoints_are_removed_from_the_other_database(self):
        """旧实现删的是 erp_agent 句柄，checkpoints 一条都动不了（实测残留 32+67）。"""
        removed = await self.loader.delete_conversation("t-1", "u_alice")
        self.assertEqual(removed["checkpoints"], 32)
        self.assertEqual(removed["checkpoint_writes"], 67)
        self.assertEqual(self.checkpointer.checkpoint_collection.docs, {})
        self.assertEqual(self.checkpointer.writes_collection.docs, {})

    async def test_episodic_archive_is_removed(self):
        await self.loader.delete_conversation("t-1", "u_alice")
        self.assertEqual(self.store.deleted_keys, ["ep_t-1"])

    async def test_tombstone_is_written(self):
        await self.loader.delete_conversation("t-1", "u_alice")
        tomb = self.db.deleted_threads.docs["t-1"]
        self.assertEqual(tomb["deleted_by"], "u_alice")
        self.assertIn("deleted_at", tomb)
        self.assertIn("removed", tomb)

    async def test_non_owner_cannot_delete(self):
        """归属过滤写在删除条件里，不只是路由层挡一下。"""
        removed = await self.loader.delete_conversation("t-1", "u_mallory")
        self.assertEqual(removed["conversations"], 0)
        self.assertIn("t-1", self.db.conversations.docs)
        self.assertEqual(len(self.checkpointer.checkpoint_collection.docs), 32)

    async def test_delete_is_idempotent_for_missing_thread(self):
        removed = await self.loader.delete_conversation("t-nope", "u_alice")
        self.assertEqual(removed["conversations"], 0)
        self.assertEqual(removed["checkpoints"], 0)


    async def test_deletion_never_needs_a_named_database_handle(self):
        """跨库靠的是 checkpointer 交出的集合句柄，不是自己拼库名。

        `make_loader()` 里 `_mongo_client` 始终是 None：如果实现改回
        `client["checkpointing_db"]` 这种写法，这条测试会当场失败 ——
        而那正是旧代码残留 100 条文档的成因形状。
        """
        self.assertIsNone(self.loader._mongo_client)
        removed = await self.loader.delete_conversation("t-1", "u_alice")
        self.assertEqual(removed["checkpoints"], 32)
        self.assertEqual(removed["checkpoint_writes"], 67)


if __name__ == "__main__":
    unittest.main()
