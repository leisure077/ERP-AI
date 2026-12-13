"""
全局配置模块
LLM、Store、Checkpointer、沙箱连接参数
"""
import os
from langchain_deepseek import ChatDeepSeek
from .env_utils import get_env, get_env_int

# ============ LLM 配置 ============
LLM_MODEL = get_env("LLM_MODEL", "deepseek-flash")
LLM_BASE_URL = get_env("LLM_BASE_URL", "https://api.deepseek.com")
LLM_API_KEY = get_env("DEEPSEEK_API_KEY", "")
LLM_TEMPERATURE = 0.1
LLM_MAX_TOKENS = 4096
LLM_REASONING_EFFORT = get_env("LLM_REASONING_EFFORT", "high")


def get_llm(*, thinking: bool = True, timeout: float | None = None,
            max_retries: int = 2, max_tokens: int = LLM_MAX_TOKENS) -> ChatDeepSeek:
    """获取 DeepSeek 模型实例。

    主 Agent 使用思考模式；需要强制结构化输出的内部评审器使用
    非思考模式，避免 DeepSeek 拒绝 ``tool_choice`` 参数。
    """
    common_kwargs = {
        "model": LLM_MODEL,
        "base_url": LLM_BASE_URL,
        "api_key": LLM_API_KEY,
        "max_tokens": max_tokens,
        "max_retries": max_retries,
    }
    if timeout is not None:
        common_kwargs["timeout"] = timeout
    if thinking:
        return ChatDeepSeek(
            **common_kwargs,
            reasoning_effort=LLM_REASONING_EFFORT,
            extra_body={"thinking": {"type": "enabled"}},
        )
    return ChatDeepSeek(
        **common_kwargs,
        temperature=LLM_TEMPERATURE,
        extra_body={"thinking": {"type": "disabled"}},
    )


# ============ MongoDB 配置 ============
MONGODB_URI = get_env("MONGODB_URI", "mongodb://localhost:27017")
MONGODB_DB_NAME = get_env("MONGODB_DB_NAME", "erp_agent")

# ============ MCP Server 配置 ============
# 用 127.0.0.1 而不是 localhost：MCP Server 只监听 IPv4 回环，localhost 若被解析成
# ::1 就会连接失败，表现为 agent 起不来但没有任何后端日志。与 next.config.ts 同理。
MCP_SERVER_URL = get_env("MCP_SERVER_URL", "http://127.0.0.1:9000")
MCP_SSE_URL = f"{MCP_SERVER_URL}/sse"

# ============ 沙箱配置 ============
SANDBOX_IMAGE = get_env("SANDBOX_IMAGE", "python:3.11-slim")#Docker 镜像名称，具体是 Python 3.11 的 slim（精简）版本
SANDBOX_WORK_DIR = "/workspace"
SANDBOX_SKILLS_DIR = "/skills"
SANDBOX_MEMORIES_DIR = "/memories"
SANDBOX_WARM_POOL_SIZE = get_env_int("SANDBOX_WARM_POOL_SIZE", 1)
SANDBOX_IDLE_TIMEOUT_MINUTES = get_env_int("SANDBOX_IDLE_TIMEOUT_MINUTES", 30)
SANDBOX_MAINTENANCE_INTERVAL_SECONDS = get_env_int(
    "SANDBOX_MAINTENANCE_INTERVAL_SECONDS", 60
)
SANDBOX_HEALTH_CHECK_INTERVAL_SECONDS = get_env_int(
    "SANDBOX_HEALTH_CHECK_INTERVAL_SECONDS", 30
)

# ============ Store 命名空间 ============
SKILLS_STORE_NAMESPACE = ("persisted-skills",)
PREFERENCES_STORE_NAMESPACE = ("user-preferences",)


def skills_store_namespace(user_id: str) -> tuple[str, str]:
    """Return the isolated Store namespace for one user's custom Skills."""
    return (*SKILLS_STORE_NAMESPACE, user_id)

# ============ Agent 配置 ============
MAX_MODEL_CALLS = get_env_int("MAX_MODEL_CALLS", 50)
MAX_TOOL_CALLS = get_env_int("MAX_TOOL_CALLS", 30)
SUMMARIZATION_THRESHOLD = 0.85  # 85% 上下文窗口时触发摘要

# ============ 中断配置 ============
# 写操作审批策略，分两档：
#
#   required —— 默认必须人工确认。判断依据是"操作是否改动账务或产生承诺"：
#               库存台账变动（入库/出库，出库不可逆）、采购单金额、采购单生命周期。
#   optional —— 默认放行，可设置 INTERRUPT_OPTIONAL_WRITE_TOOLS=true 全局开启。
#               都是纯主数据维护，误操作的后果可用配套工具撤销（如 supplier_set_status）。
#
# 已知限制：deepagents 的 interrupt_on 是工具级粒度。若要实现"仅取消操作需审批"
# 这类按参数分级的策略，需要给 InterruptOnConfig 传 when 谓词，或下沉到规则引擎
# 中间件；本轮统一按工具级全量拦截。

INTERRUPT_REQUIRED_TOOLS: dict[str, dict] = {
    "stock_receive": {
        "allowed_decisions": ["approve", "reject"],
        "description": "入库审批：请核对物料编码、数量、批号与效期",
    },
    "stock_issue": {
        "allowed_decisions": ["approve", "reject"],
        "description": "出库审批：库存扣减不可逆，请确认领用物料与数量",
    },
    "order_create": {
        "allowed_decisions": ["approve", "reject"],
        "description": "采购单创建审批：请确认供应商、明细、金额与课题归属",
    },
    "order_update": {
        "allowed_decisions": ["approve", "reject"],
        "description": "采购单修改审批：请确认变更内容",
    },
    "order_set_status": {
        "allowed_decisions": ["approve", "reject"],
        "description": "采购单状态变更审批：状态跃迁影响单据生命周期",
    },
}

INTERRUPT_OPTIONAL_TOOLS: dict[str, dict] = {
    "supplier_create": {
        "allowed_decisions": ["approve", "reject"],
        "description": "新建供应商：请确认名称、信用评级与危化品经营资质",
    },
    "supplier_set_status": {
        "allowed_decisions": ["approve", "reject"],
        "description": "供应商启停：停用后不可下单，可再次启用以撤销",
    },
    "item_create": {
        "allowed_decisions": ["approve", "reject"],
        "description": "新建试剂/耗材主数据：请确认名称、规格与参考单价",
    },
}


def _env_bool(key: str, default: bool = False) -> bool:
    """读取布尔型环境变量，接受 1/true/yes/on。"""
    return os.getenv(key, str(default)).strip().lower() in {"1", "true", "yes", "on"}


# optional 档默认关闭；置 true 后这三类主数据写操作也会弹审批
INTERRUPT_OPTIONAL_ENABLED = _env_bool("INTERRUPT_OPTIONAL_WRITE_TOOLS", False)

INTERRUPT_ON_TOOLS: dict[str, dict | bool] = {
    **INTERRUPT_REQUIRED_TOOLS,
    **{
        name: (config if INTERRUPT_OPTIONAL_ENABLED else False)
        for name, config in INTERRUPT_OPTIONAL_TOOLS.items()
    },
}

# ============ RAG 领域知识库检索配置 ============
# USE_VECTOR_RETRIEVAL=false（默认）：knowledge_search 工具用 BM25 关键词检索，
#   不加载 BGE 模型。MCP server 启动时 knowledge_search 工具仍会注册，
#   只是内部走 BM25 分支。
# USE_VECTOR_RETRIEVAL=true：加载 finetune/my_bge_finetuned/ 微调模型，
#   在 finetune/erp_corpus.json 上做 BGE 向量检索。
#   若模型目录不存在会自动降级 BM25 并打 WARN 日志，不会崩。
USE_VECTOR_RETRIEVAL = _env_bool("USE_VECTOR_RETRIEVAL", False)
VECTOR_CORPUS_RELPATH = "finetune/erp_corpus.json"
VECTOR_MODEL_RELPATH = "finetune/my_bge_finetuned"
