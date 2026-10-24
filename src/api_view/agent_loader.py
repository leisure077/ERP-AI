"""
AgentLoader 单例
持有 agent 实例、MongoDB 连接、create_config、save/get_display_messages
"""
import asyncio
import uuid
from dataclasses import dataclass
from typing import Any, Optional
from datetime import datetime, timedelta

from ..agent.citation_render import normalize_history_message
from ..agent.log_utils import web_logger
from ..agent.schema import ProcurementContext
from .web_config import get_db

# ===== 会话归属的判定结果 =====
#
# 用字符串常量而不是布尔：路由要区分"这条会话是本次新建的"和"本来就是我的"，
# 以及"别人的会话 / 已删除 / 还在本机归档里"这三种拒绝情形。
#
# P2.5 之前这里还有第四种放行情形 `ADOPTED_LEGACY`（占位 owner 的旧会话由第一个
# 访问者自动采纳），已删除。理由见 `claim_conversation` 的文档字符串。
CLAIMED_NEW = "claimed_new"
ALREADY_OWNER = "already_owner"
CONFLICT = "conflict"
DELETED = "deleted"

CLAIM_OK = frozenset({CLAIMED_NEW, ALREADY_OWNER})

# 历史遗留的占位归属。前端一直硬编码 user-001，后端各处兜底 default_user，
# 这两值是"客户端自己声明的"，从来不是身份。
#
# P2.5 起它们不再代表"无主、谁先到谁认领"，而是**待迁移标记**：进程启动时
# `archive_legacy_conversations` 会把带这两个 owner（或缺 owner）的会话一次性
# 挂到 `LOCAL_ARCHIVE_OWNER` 名下，之后任何身份都不能自动看到它们，
# 只能由用户在前端点"认领本机旧会话"走一次显式转移。
# 之所以还留着这个列表而不是删掉：库里可能已经有这些值，迁移必须认得它们。
LEGACY_OWNERS = ("default_user", "user-001")

# 本机归档身份。它**不是**一个可登录的身份，也没有对应的 session：
# 它只是一个"谁都没自动拿到"的存放处，作用是让旧的演示数据既不至于被
# 任意一个无痕窗口无声继承，也不至于在加鉴权后凭空消失。
LOCAL_ARCHIVE_OWNER = "local_archive"

# session 存活期，与 cookie 的 Max-Age 同值（auth.py 从这里取，避免两处各写一个 400 天）。
# 超期行在**签发新身份前**顺手删除，见 `purge_expired_auth_sessions`。
AUTH_SESSION_TTL_SECONDS = 60 * 60 * 24 * 400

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
        # 旧占位 owner 的一次性迁移是否已经跑过（见 archive_legacy_conversations）。
        self._legacy_archived = False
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
            # 放在锁内、store 就绪之后：归属判定（claim / 列表 / 删除）全都依赖
            # "占位 owner 已经不再漂浮"这个前提，迁移没跑完就放行等于让第一个
            # 无痕窗口自动继承整台机器的历史。
            await self.archive_legacy_conversations()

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
        """建立"归属/会话相关"的索引。

        `conversations.thread_id` 唯一是原子认领的前提：没有唯一索引时
        `update_one(..., upsert=True)` 在并发下会插入出两条同 thread_id 的记录，
        后一次的归属判定就会读到随机一条 —— 认领看起来成功，实际可以两个人都认为自己拥有。
        索引建不出来（库里已有重复 thread_id 的脏数据）时只告警不抛：
        那属于既有数据问题，不该顺带把整个服务启动不了。

        `auth_sessions.last_seen_at` 非唯一：P2.5 起签发新身份前会按这个字段删过期
        session，没索引就是每次签发一次全表扫。本机表很小，但这条路径是"陌生人来一次
        就打一次"，不该跟着访客数线性变慢。
        """
        from .web_config import MONGODB_DB_NAME

        try:
            mongo_client[MONGODB_DB_NAME]["conversations"].create_index(
                "thread_id", unique=True
            )
        except Exception as exc:
            web_logger.warning(f"conversations.thread_id unique index unavailable: {exc}")

        try:
            mongo_client[MONGODB_DB_NAME]["auth_sessions"].create_index("last_seen_at")
        except Exception as exc:
            web_logger.warning(f"auth_sessions.last_seen_at index unavailable: {exc}")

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
        """原子认领会话归属，返回 CLAIMED_NEW / ALREADY_OWNER / CONFLICT / DELETED 之一。

        两步都在服务端判定，客户端声明的 user_id 在这条路径上完全不被信任：

        1. 已删除过的 thread 一律拒绝（墓碑），否则删掉的会话能被重新认领复活；
        2. `$setOnInsert` 写 owner —— 只有文档第一次插入时才写，插入后任何调用方
           都改不动（配合 thread_id 唯一索引，并发下只有一个赢家）。

        **P2.5 删掉了第三步**：owner 是占位值/缺失时"谁先来谁抢走"的条件更新。
        那一步在加鉴权当天是有用的（旧演示会话不至于凭空消失），但它让
        "一个新访客"和"一次请求"等价：cookie 一丢（无痕窗口、清缓存、换浏览器、
        容器重建 session 表）就会签出一个全新身份，而这个身份只要打开旧会话
        ——哪怕只是列表里点一下、甚至只是带着 thread_id 发一个请求——
        就把那台机器上的历史整片继承走。实测两次复现见 docs/AUTH_DESIGN.md。
        现在旧数据一律先落在 `LOCAL_ARCHIVE_OWNER` 名下，`claim_conversation`
        对它的判定和别人的一样：CONFLICT。转移只能由 `claim_archive_conversations`
        这个显式动作完成。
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
        # 注意这里没有"owner 是占位值就放行"的分支：归档身份与缺失 owner 走的是
        # 和"别人的会话"完全同一条拒绝路径，路由层因此不需要区分这两种情况。
        return ALREADY_OWNER if owner == user_id else CONFLICT

    async def get_conversations(self, user_id: str) -> list:
        """获取当前身份自己名下的会话列表。

        P2.5 起这里**不再**扫描占位 owner：新身份看到的就是空列表，
        旧会话只能通过前端的显式认领动作进入。
        """
        db = get_db()
        cursor = db.conversations.find({"user_id": user_id}).sort("updated_at", -1)
        conversations = []
        async for doc in cursor:
            doc["_id"] = str(doc["_id"])
            conversations.append(doc)
        return conversations

    async def archive_legacy_conversations(self) -> int:
        """把占位 owner / 缺 owner 的旧会话一次性挂到本机归档身份下，返回转移条数。

        幂等：第二次跑匹配不到任何文档，直接返回 0，所以可以放在每次资源初始化后。
        只碰 `LEGACY_OWNERS` 与缺失 owner 两类 —— 已经属于某个服务端签发身份
        （`u_xxx`）或某个探针身份的会话一律不动，避免把别人已经认领好的数据搬家。
        """
        if self._legacy_archived:
            return 0
        db = get_db()
        now = datetime.now().isoformat()
        moved = 0
        # 分两条 filter 而不是 $or：假集合和真 Mongo 都对单字段条件更直白，
        # 而 `{"user_id": None}` 在两边都表示"缺失或显式为 null"。
        for legacy_filter in (
            {"user_id": {"$in": list(LEGACY_OWNERS)}},
            {"user_id": None},
        ):
            result = await db.conversations.update_many(
                legacy_filter,
                {"$set": {"user_id": LOCAL_ARCHIVE_OWNER, "archived_at": now}},
            )
            moved += result.modified_count
        self._legacy_archived = True
        if moved:
            web_logger.info(f"Archived {moved} legacy conversations under {LOCAL_ARCHIVE_OWNER}")
        return moved

    async def count_archive_conversations(self) -> int:
        """本机归档里还有多少条未归属会话（只给数量，不给标题）。

        刻意不返回标题列表：这正是 P2.5 要收掉的那件事 —— 一个没有任何凭据的
        请求不该看到"这台机器上都聊过什么"。前端只需要知道该不该显示认领入口。
        """
        db = get_db()
        return await db.conversations.count_documents({"user_id": LOCAL_ARCHIVE_OWNER})

    async def claim_archive_conversations(self, user_id: str) -> dict:
        """把本机归档**整体**转给当前身份。只有用户显式点击才会走到这里。

        与旧的自动采纳区别在两处：这条路径需要一次 POST（不是"顺带访问一下"），
        且过滤条件写死 `user_id == LOCAL_ARCHIVE_OWNER` —— 已经归属任何身份的会话
        都不在可转移范围内，转移后的文档也不再匹配，所以按钮点第二次就是 0 条。
        """
        if not user_id or user_id == LOCAL_ARCHIVE_OWNER:
            return {"claimed": 0}
        db = get_db()
        now = datetime.now().isoformat()
        result = await db.conversations.update_many(
            {"user_id": LOCAL_ARCHIVE_OWNER},
            {"$set": {"user_id": user_id, "claimed_at": now}},
        )
        web_logger.info(
            f"Archive claimed by {user_id}: {result.modified_count} conversations"
        )
        return {"claimed": result.modified_count}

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

    async def purge_expired_auth_sessions(self) -> int:
        """删掉 `last_seen_at` 早于 TTL 的 session 行，返回删除条数。

        为什么必须有：零登录 UX 下**每个没有有效 cookie 的请求都会插一行** ——
        无痕窗口、清缓存、换浏览器、另一台设备上的浏览器插件都能造一个新身份，
        而这套 UX 里没有"退出登录"这个动作去删它们。实测本机一天内就已经攒下
        过没人用的行。TTL 取 `AUTH_SESSION_TTL_SECONDS`，与 cookie 的 Max-Age 同值：
        超过这个天数 cookie 本身也不会再被浏览器带上，那行记录已经是死数据。

        调用点只有一个：`resolve_identity` 在**签发新身份之前**顺手清一次。
        已持有有效身份的请求不会走到这里，所以成本随访客数而不是请求数增长。

        时间比较走 ISO 字符串：全库这一列都由 `datetime.now().isoformat()` 写，
        同一时区、同一格式下字典序与时间序一致，不引入第二个时间表示。
        缺 `last_seen_at` 的行不会被删 —— `create_auth_session` 一定会写这个字段，
        缺字段说明是别处插进来的，宁可留着也不要在清理路径上猜。
        """
        cutoff = (datetime.now() - timedelta(seconds=AUTH_SESSION_TTL_SECONDS)).isoformat()
        db = get_db()
        result = await db.auth_sessions.delete_many({"last_seen_at": {"$lt": cutoff}})
        if result.deleted_count:
            web_logger.info(f"Purged {result.deleted_count} expired auth sessions")
        return result.deleted_count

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
