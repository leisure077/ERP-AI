"""
AgentLoader 单例
持有 agent 实例、MongoDB 连接、create_config、save/get_display_messages
"""
import asyncio
import uuid
from dataclasses import dataclass
from typing import Any, Optional
from datetime import datetime

from ..agent.citation_render import normalize_history_message
from ..agent.log_utils import web_logger
from ..agent.schema import ProcurementContext
from .web_config import get_db

# ===== 会话归属的判定结果 =====
#
# 用字符串常量而不是布尔：路由要区分"新认领 / 本来就是我的 / 认领了无主的老数据"
# 这三种放行情形，和"别人的会话 / 已删除"这两种拒绝情形。前三种行为一样，
# 但测试要能钉住"无主老数据只会被认领一次"这件事，光一个 bool 表达不了。
CLAIMED_NEW = "claimed_new"
ALREADY_OWNER = "already_owner"
ADOPTED_LEGACY = "adopted_legacy"
CONFLICT = "conflict"
DELETED = "deleted"

CLAIM_OK = frozenset({CLAIMED_NEW, ALREADY_OWNER, ADOPTED_LEGACY})

# 历史遗留的占位归属。前端一直硬编码 user-001，后端各处兜底 default_user，
# 这两值是"客户端自己声明的"，从来不是身份 —— 所以库里带这两个 owner 的会话
# 一律按**无主**对待，由第一个通过服务端身份访问它的人原子认领。
# 不做这件事的后果很具体：加了鉴权之后旧的演示会话在列表里全部消失。
LEGACY_OWNERS = ("default_user", "user-001")
_UNOWNED_FILTER = {"$in": (None, *LEGACY_OWNERS)}

# 情节记忆在 Store 里的 key 规则（见 src/agent/memory/types.py 的 store_key）：
# 一次会话一条，id 恒为 ep_<thread_id>。删除会话时按这个键回收，
# 否则被删会话的摘要会永久留在库里，还带着 owner 字段。
EPISODIC_KEY_PREFIX = "ep_"


@dataclass
class AgentSession:
    """一个用户独享的 Agent、稳定沙箱 Proxy 与串行运行锁。"""

    user_id: str
    username: str
    agent: Any
    run_lock: asyncio.Lock


class AgentLoader:
    """Agent 加载器单例 - 管理 Agent 生命周期."""

    _instance: Optional['AgentLoader'] = None

    def __new__(cls):
        if cls._instance is None:
            cls._instance = super().__new__(cls)
            cls._instance._initialized = False
        return cls._instance

    def __init__(self):
        if self._initialized:
            return
        self._initialized = True
        # ``agent`` 保留为旧代码的兼容字段；新链路一律使用 ``get_session``。
        self.agent = None
        self._checkpointer = None
        self._store = None
        self._mongo_client = None
        self._sessions: dict[str, AgentSession] = {}
        self._resources_lock: asyncio.Lock | None = None
        self._sessions_lock: asyncio.Lock | None = None
        self._session_build_locks: dict[str, asyncio.Lock] = {}
        web_logger.info("AgentLoader initialized")

    async def _ensure_resources(self):
        """初始化所有用户共享的 MongoDB Store / Checkpointer。"""
        if self._store is not None:
            return

        if self._resources_lock is None:
            self._resources_lock = asyncio.Lock()

        async with self._resources_lock:
            if self._store is not None:
                return
            await asyncio.to_thread(self._initialize_resources_sync)

    def _initialize_resources_sync(self):
        """阻塞式资源初始化，调用方须放在线程池中。"""
        web_logger.info("Initializing shared Agent resources...")
        try:
            from langgraph.checkpoint.mongodb import MongoDBSaver
            from .mongodb_store import MongoDBStore
            from .web_config import MONGODB_URI, MONGODB_DB_NAME

            # 生产级存储：MongoDB 持久化
            from pymongo import MongoClient
            mongo_client = MongoClient(MONGODB_URI)
            self._checkpointer = MongoDBSaver(mongo_client)
            self._mongo_client = mongo_client
            self._store = MongoDBStore(
                uri=MONGODB_URI,
                db_name=MONGODB_DB_NAME,
                collection_name="langgraph_store",
            )
            self._ensure_owned_indexes(mongo_client)
            web_logger.info("Shared Agent resources initialized")
        except Exception as e:
            web_logger.error(f"Failed to initialize shared Agent resources: {e}")
            raise

    def _ensure_owned_indexes(self, mongo_client):
        """建立"归属相关"的唯一索引。

        `conversations.thread_id` 唯一是原子认领的前提：没有唯一索引时
        `update_one(..., upsert=True)` 在并发下会插入出两条同 thread_id 的记录，
        后一次的归属判定就会读到随机一条 —— 认领看起来成功，实际可以两个人都认为自己拥有。
        索引建不出来（库里已有重复 thread_id 的脏数据）时只告警不抛：
        那属于既有数据问题，不该顺带把整个服务启动不了。
        """
        from .web_config import MONGODB_DB_NAME

        try:
            mongo_client[MONGODB_DB_NAME]["conversations"].create_index(
                "thread_id", unique=True
            )
        except Exception as exc:
            web_logger.warning(f"conversations.thread_id unique index unavailable: {exc}")

    async def initialize(self, user_id: str | None = None, username: str = "用户"):
        """兼容旧调用：初始化共享资源，可选地预创建一个用户会话。"""
        await self._ensure_resources()
        if user_id is not None:
            await self.get_session(user_id, username)

    async def get_session(self, user_id: str, username: str = "用户") -> AgentSession:
        """获取用户独享的 Agent 会话，避免不同用户共享 Sandbox/中间件状态。"""
        await self._ensure_resources()

        if self._sessions_lock is None:
            self._sessions_lock = asyncio.Lock()
        async with self._sessions_lock:
            existing = self._sessions.get(user_id)
            if existing is not None:
                return existing
            build_lock = self._session_build_locks.setdefault(user_id, asyncio.Lock())

        async with build_lock:
            async with self._sessions_lock:
                existing = self._sessions.get(user_id)
                if existing is not None:
                    return existing

            agent = await asyncio.to_thread(
                self._build_agent_for_user, user_id, username
            )
            session = AgentSession(
                user_id=user_id,
                username=username,
                agent=agent,
                run_lock=asyncio.Lock(),
            )
            async with self._sessions_lock:
                self._sessions[user_id] = session
                self._session_build_locks.pop(user_id, None)
                # 兼容仍读取该字段的调试脚本。
                if user_id == "default_user":
                    self.agent = agent
            web_logger.info(f"Agent session ready for user: {user_id}")
            return session

    def _build_agent_for_user(self, user_id: str, username: str):
        """在线程池中构建 Agent；其中包含 Docker/Mongo 同步 I/O。"""
        from ..agent.main_agent import create_main_agent

        context = ProcurementContext(user_id=user_id, username=username)
        return create_main_agent(
            user_context=context,
            checkpointer=self._checkpointer,
            store=self._store,
        )

    @property
    def store(self):
        """供请求级工具上下文读取的共享 Store。"""
        return self._store

    def create_config(self, thread_id: str, user_id: str = "default_user") -> dict:
        """创建 LangGraph 运行配置"""
        return {
            "configurable": {
                "thread_id": thread_id,
                "user_id": user_id,
            }
        }

    def generate_thread_id(self) -> str:
        """生成新的会话线程ID"""
        return str(uuid.uuid4())

    async def save_display_messages(self, thread_id: str, messages: list):
        """保存前端展示消息到 MongoDB"""
        db = get_db()
        await db.display_messages.update_one(
            {"thread_id": thread_id},
            {"$set": {"messages": messages, "updated_at": datetime.now().isoformat()}},
            upsert=True,
        )

    async def get_display_messages(self, thread_id: str) -> list:
        """获取前端展示消息。

        citations 是 Commit B 才进入持久化的字段，库里必然存在没有它的老消息。
        这里统一补齐为空列表，让前端只需判断长度，不必区分"字段缺失"与"空引用"；
        老消息因此不渲染脚注区（长度 0），正文原样返回。
        """
        db = get_db()
        doc = await db.display_messages.find_one({"thread_id": thread_id})
        messages = doc.get("messages", []) if doc else []
        return [normalize_history_message(m) for m in messages]

    async def save_conversation(self, thread_id: str, user_id: str, title: str = "新对话"):
        """更新会话标题/时间戳。**不碰归属**。

        这里以前是 `$set: {user_id: ...}` —— 任何调用方只要拿同一个 thread_id
        发一次请求，就能把会话的 owner 改成自己，"归属"因此形同虚设。
        写入归属的唯一入口是 `claim_conversation`。
        """
        db = get_db()
        await db.conversations.update_one(
            {"thread_id": thread_id},
            {"$set": {"title": title, "updated_at": datetime.now().isoformat()}},
            upsert=True,
        )

    async def claim_conversation(
        self, thread_id: str, user_id: str, title: str | None = None
    ) -> str:
        """原子认领会话归属，返回 CLAIM_* / CONFLICT / DELETED 之一。

        三步都在服务端判定，客户端声明的 user_id 在这条路径上完全不被信任：

        1. 已删除过的 thread 一律拒绝（墓碑），否则删掉的会话能被重新认领复活；
        2. `$setOnInsert` 写 owner —— 只有文档第一次插入时才写，插入后任何调用方
           都改不动（配合 thread_id 唯一索引，并发下只有一个赢家）；
        3. owner 仍是占位值/缺失时，用带条件的单文档 update 抢一次无主老数据，
           `modified_count` 决定谁认领到 —— 两次并发认领只会成功一次。
        """
        if not thread_id or not user_id:
            return CONFLICT

        db = get_db()
        now = datetime.now().isoformat()

        if await db.deleted_threads.find_one({"thread_id": thread_id}, {"_id": 1}):
            return DELETED

        payload = {"updated_at": now}
        if title:
            payload["title"] = title
        result = await db.conversations.update_one(
            {"thread_id": thread_id},
            {
                "$set": payload,
                "$setOnInsert": {"user_id": user_id, "created_at": now},
            },
            upsert=True,
        )
        if result.upserted_id is not None:
            return CLAIMED_NEW

        owner = await self.get_conversation_user_id(thread_id)
        if owner == user_id:
            return ALREADY_OWNER

        if owner is None or owner in LEGACY_OWNERS:
            takeover = await db.conversations.update_one(
                {"thread_id": thread_id, "user_id": _UNOWNED_FILTER},
                {"$set": {"user_id": user_id, "claimed_at": now}},
            )
            if takeover.modified_count == 1:
                return ADOPTED_LEGACY
            # 抢输了的并发对手：再看一次真实 owner，可能是同一身份自己人
            owner = await self.get_conversation_user_id(thread_id)
            if owner == user_id:
                return ALREADY_OWNER

        return CONFLICT

    async def get_conversations(self, user_id: str) -> list:
        """获取用户名下的会话列表。

        无主（占位 owner）的旧会话按"第一个看到它的人认领"处理：逐个走单文档
        条件更新，只有 `modified_count == 1` 才放进列表，避免两个浏览器都把
        同一条旧会话当成自己的。
        """
        db = get_db()
        owned = []
        legacy_cursor = db.conversations.find(
            {"user_id": _UNOWNED_FILTER}
        ).sort("updated_at", -1)
        async for doc in legacy_cursor:
            thread_id = doc.get("thread_id")
            if not thread_id:
                continue
            claim = await db.conversations.update_one(
                {"thread_id": thread_id, "user_id": _UNOWNED_FILTER},
                {"$set": {"user_id": user_id, "claimed_at": datetime.now().isoformat()}},
            )
            if claim.modified_count == 1:
                owned.append(thread_id)

        # 认领成功的文档此时 user_id 已经是自己，所以列表只需按 owner 查一次；
        # owned 只用于日志，避免"抢到的没显示 / 没抢到的显示出来了"这种错位。
        if owned:
            web_logger.info(f"Adopted {len(owned)} unowned conversations for {user_id}")
        cursor = db.conversations.find({"user_id": user_id}).sort("updated_at", -1)
        conversations = []
        async for doc in cursor:
            doc["_id"] = str(doc["_id"])
            conversations.append(doc)
        return conversations

    async def get_conversation_user_id(self, thread_id: str) -> str | None:
        """查询会话归属，供 resume/state 选择正确的用户 Agent。"""
        db = get_db()
        doc = await db.conversations.find_one({"thread_id": thread_id}, {"user_id": 1})
        return doc.get("user_id") if doc else None

    async def is_thread_deleted(self, thread_id: str) -> bool:
        """墓碑查询：该 thread 是否被显式删除过。"""
        db = get_db()
        return await db.deleted_threads.find_one({"thread_id": thread_id}, {"_id": 1}) is not None

    async def create_auth_session(self, token_hash: str, user_id: str) -> None:
        """落一条 session。库里只存 token 的 SHA-256，不存原值 ——
        备份/误 dump 数据库不应该等于交出可用的登录态。"""
        db = get_db()
        now = datetime.now().isoformat()
        await db.auth_sessions.update_one(
            {"_id": token_hash},
            {"$set": {"user_id": user_id, "last_seen_at": now},
             "$setOnInsert": {"created_at": now}},
            upsert=True,
        )

    async def lookup_auth_session(self, token_hash: str) -> str | None:
        """按 token 摘要查身份；查不到返回 None（调用方重新签发，不给 401）。"""
        db = get_db()
        doc = await db.auth_sessions.find_one({"_id": token_hash}, {"user_id": 1})
        return doc.get("user_id") if doc else None

    async def delete_conversation(self, thread_id: str, user_id: str | None = None) -> dict:
        """删除会话并级联清掉衍生数据，返回各集合删除条数。

        实测（2026-10-23）旧实现每删一个会话残留 **100 条文档**：
        checkpoints 32 + checkpoint_writes 67 在**另一个库**（checkpointing_db），
        旧代码拿的是 `erp_agent` 的句柄，根本没跨库；langgraph_store 里那条
        `ep_<thread_id>` 情节记忆也从来没人管，摘要正文还带着 owner。

        checkpoint 的库名/集合名一律**从 checkpointer 对象上读**，不写死：
        MongoDBSaver 的默认值变了这里就跟着变，写死等于把这次的 bug 再犯一遍。
        """
        await self._ensure_resources()
        db = get_db()
        owner_filter = {"thread_id": thread_id}
        if user_id is not None:
            owner_filter["user_id"] = user_id

        removed: dict[str, int] = {}
        removed["conversations"] = (
            await db.conversations.delete_many(owner_filter)
        ).deleted_count
        if user_id is not None and removed["conversations"] == 0:
            # 归属过滤没命中 => 这不是你的会话（或它压根不存在）。
            # 必须在这里停手：后面的 display_messages / checkpoints 都不带 user_id，
            # 继续删就等于"只要能调到接口就能清空任意 thread 的数据"，
            # 而路由层的校验只要有一处漏掉就会退化成这个形状。
            web_logger.warning(f"Refused delete of {thread_id} for {user_id}: not the owner")
            removed.update({
                "display_messages": 0,
                "harness_traces": 0,
                "store_archive": 0,
                "checkpoints": 0,
                "checkpoint_writes": 0,
            })
            return removed

        removed["display_messages"] = (
            await db.display_messages.delete_many({"thread_id": thread_id})
        ).deleted_count
        removed["harness_traces"] = (
            await db.harness_traces.delete_many({"thread_id": thread_id})
        ).deleted_count

        # 情节记忆归档：Store 的文档 key 恒为 ep_<thread_id>
        removed["store_archive"] = await asyncio.to_thread(
            self._delete_store_archive, thread_id
        )

        # 检查点：走 checkpointer 自己的集合句柄（跨库）
        removed["checkpoints"], removed["checkpoint_writes"] = await asyncio.to_thread(
            self._delete_checkpoints, thread_id
        )

        # 墓碑：让被删的 thread_id 无法被重新认领，也让迟到的 resume 明确失败
        await db.deleted_threads.update_one(
            {"thread_id": thread_id},
            {"$set": {
                "deleted_at": datetime.now().isoformat(),
                "deleted_by": user_id,
                "removed": removed,
            }},
            upsert=True,
        )
        web_logger.info(f"Deleted conversation {thread_id}: {removed}")
        return removed

    def _delete_store_archive(self, thread_id: str) -> int:
        """同步删除 Store 里该会话的情节记忆归档。"""
        delete_key = getattr(self._store, "delete_key", None)
        if delete_key is None:
            return 0
        try:
            return delete_key(f"{EPISODIC_KEY_PREFIX}{thread_id}")
        except Exception as exc:
            web_logger.warning(f"Store archive delete failed for {thread_id}: {exc}")
            return 0

    def _delete_checkpoints(self, thread_id: str) -> tuple[int, int]:
        """同步删除 checkpointing 库里的检查点与写入记录。"""
        checkpoints = 0
        writes = 0
        try:
            collection = getattr(self._checkpointer, "checkpoint_collection", None)
            if collection is not None:
                checkpoints = collection.delete_many({"thread_id": thread_id}).deleted_count
            writes_collection = getattr(self._checkpointer, "writes_collection", None)
            if writes_collection is not None:
                writes = writes_collection.delete_many({"thread_id": thread_id}).deleted_count
        except Exception as exc:
            web_logger.warning(f"Checkpoint delete failed for {thread_id}: {exc}")
        return checkpoints, writes

    async def save_harness_trace(self, thread_id: str, trace: list):
        """保存 Harness 阶段流转 trace 到 MongoDB（可观测/审计）

        记录 Planning → Executing → Review → Result 各阶段的流转时间线，
        以及评审器的结构化判定结果，支持事后审计"哪一步卡住了"。
        """
        db = get_db()
        await db.harness_traces.update_one(
            {"thread_id": thread_id},
            {"$set": {"trace": trace, "updated_at": datetime.now().isoformat()}},
            upsert=True,
        )


# 全局单例
agent_loader = AgentLoader()
