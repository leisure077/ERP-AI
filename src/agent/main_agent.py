"""
主入口：create_main_agent() + precompute_agent_context()
主 Agent 组装 —— 基于 deepagents 框架，遵循 Harness Engineering 四阶段架构
"""
import io
import tarfile
import fnmatch
from typing import Optional
from pathlib import Path

from deepagents import create_deep_agent, RubricMiddleware
# 刻意不 import LocalShellBackend：它曾经是沙箱失败时的降级出口，
# 会把模型生成的代码放到宿主机上执行（10.13）。没有它，就没有这个后门。
from deepagents.backends import CompositeBackend, StoreBackend
from langchain.agents.middleware import (
    ModelCallLimitMiddleware,
    ToolCallLimitMiddleware,
)

from .config import (
    get_llm,
    INTERRUPT_ON_TOOLS, skills_store_namespace,
    MAX_MODEL_CALLS, MAX_TOOL_CALLS,
    SANDBOX_HEALTH_CHECK_INTERVAL_SECONDS,
)
from .schema import ProcurementContext
from .log_utils import agent_logger
from .memory.config import DEFAULT_MEMORY_CONFIG
from .memory.keeper import MemoryKeeper
from .memory.prompts import MAIN_SYSTEM_PROMPT, MEMORY_USAGE_PROMPT

# 项目路径
PROJECT_ROOT = Path(__file__).parent.parent.parent
SKILLS_DIR = PROJECT_ROOT / "src" / "skills"
MEMORY_DIR = Path(__file__).parent / "memory"


def _upload_project_to_sandbox(sandbox) -> bool:
    """
    将项目文件上传到沙箱 /workspace/src/ 目录，搭建 1:1 开发环境。
    跳过 node_modules / .git / __pycache__ / .next 等无关目录。
    """
    skip_patterns = [
        ".git", "__pycache__", "node_modules", ".next", ".venv",
        ".env", ".env.*", "*.pem", "*.key",
        ".eggs", "*.pyc", "*.pyo", ".DS_Store", ".docker",
        "*.png", "*.jpg", "*.jpeg", "*.gif",  # 生成物不传
        # `.tmp` 是探针/对照脚本与日志的落点（gitignored，见 .gitignore:57）。
        # 漏掉它的时候实测：整包 81.5 MB 里 **78.4 MB 是 `.tmp`**（10-23 遗留的
        # Chrome profile + 一次性日志），上传直接超时 → `_upload_project_to_sandbox`
        # 返回 False → 整个沙箱降级成 LocalShell（在**宿主机**跑模型生成的代码）。
        # 调试产物一律不进沙箱，和 node_modules 同类。
        ".tmp",
    ]

    def _should_skip(rel_path: str) -> bool:
        for pattern in skip_patterns:
            if fnmatch.fnmatch(rel_path, pattern):
                return True
            parts = rel_path.replace("\\", "/").split("/")
            for part in parts:
                if fnmatch.fnmatch(part, pattern):
                    return True
        return False

    remote_dir = "/workspace/src"
    try:
        sandbox.execute(f"mkdir -p '{remote_dir}'")

        tar_stream = io.BytesIO()
        with tarfile.open(fileobj=tar_stream, mode="w:gz") as tar:
            for file_path in sorted(PROJECT_ROOT.rglob("*")):
                if not file_path.is_file():
                    continue
                rel = str(file_path.relative_to(PROJECT_ROOT)).replace("\\", "/")
                if _should_skip(rel):
                    continue
                tar.add(str(file_path), arcname=rel)

        tar_stream.seek(0)
        data = tar_stream.read()

        # 用 exec + 分块 base64 写进去，而不是 `upload_files`（→ `put_archive`）：
        # 加固容器的 rootfs 是只读的，`put_archive` 经 daemon 的 graphdriver 落盘、
        # 不穿 tmpfs 挂载，必然 400 `container rootfs is marked read-only`。
        # 函数在 main_agent 里 import，避免模块级循环依赖。
        from .backends.custom_opensandbox import write_bytes_via_exec

        archive_path = "/tmp/erp-agent-project.tar.gz"
        write_bytes_via_exec(sandbox, archive_path, data)

        unpack = sandbox.execute(
            f"tar -xzf '{archive_path}' -C '{remote_dir}' && rm -f '{archive_path}'",
            timeout=180,
        )
        if unpack.exit_code != 0:
            raise RuntimeError(f"archive extraction failed: {unpack.output}")

        # 获取文件数量和总大小
        count_result = sandbox.execute(
            f"find {remote_dir} -type f 2>/dev/null | wc -l"
        )
        size_result = sandbox.execute(
            f"du -sh {remote_dir} 2>/dev/null | cut -f1"
        )
        file_count = count_result.output.strip() if count_result.exit_code == 0 else "?"
        total_size = size_result.output.strip() if size_result.exit_code == 0 else "?"

        agent_logger.info(
            f"Project uploaded to sandbox: {remote_dir} "
            f"({file_count} files, {total_size})"
        )
        return True
    except Exception as e:
        # 这里不再叫 "non-fatal"：`bootstrap_sandbox` 会把它变成一次可见的失败，
        # 而 `_acquire_managed_sandbox` 会拒绝在没有沙箱的情况下建 Agent。
        agent_logger.error(f"Project upload to sandbox failed: {e}")
        return False


def bootstrap_sandbox(sandbox) -> None:
    """填充一个新领取或重建后的沙箱，使其可立即继续 Agent 工作。

    这个函数只使用稳定 Proxy 暴露的公开能力，因此健康检查重建后的同一个
    Agent、CompositeBackend 和工具对象都能继续复用。
    """
    setup = sandbox.execute(
        "mkdir -p /workspace/charts /workspace/output /workspace/data "
        "/workspace/python-packages /skills"
    )
    if setup.exit_code != 0:
        raise RuntimeError(f"sandbox directory setup failed: {setup.output}")

    if not _upload_project_to_sandbox(sandbox):
        raise RuntimeError("project bootstrap upload failed")

    skills_copy = sandbox.execute(
        "mkdir -p /skills && "
        "cp -r /workspace/src/src/skills/. /skills/ 2>/dev/null || true"
    )
    if skills_copy.exit_code != 0:
        raise RuntimeError(f"core Skills bootstrap failed: {skills_copy.output}")

    agent_logger.info("Sandbox bootstrap complete: project + core Skills restored")


def _agents_md_prompt() -> str:
    """把 `AGENTS.md` 的内容读出来，作为系统提示词的一段。

    为什么不给 `create_deep_agent(memory=[...])`：那个参数由框架的 MemoryMiddleware
    经 **backend 的 archive API** 读文件，而加固容器的可写面全是 tmpfs，
    `get_archive` 只认 rootfs —— 实测 `/workspace/AGENTS.md` 直接 404、
    `get_archive("/workspace")` 只回一个空挂载点。宿主机绝对路径更不行（沙箱里没有 C:）。
    所以改成宿主侧读、拼提示词：语义相同（MemoryMiddleware 本来也是把内容注入上下文），
    但不再依赖一个在 tmpfs 上必然失败的能力。`docs/AUTH_DESIGN.md` 10.13。

    读不到不算致命：没有这段守则，Agent 仍然能用工具，只是少了行为约束；
    这种情况必须留一条 WARNING，别让它静默消失。
    """
    path = MEMORY_DIR / "AGENTS.md"
    try:
        text = path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        agent_logger.warning(f"AGENTS.md 读不到，跳过记忆守则注入：{exc}")
        return ""
    if not text:
        agent_logger.warning(f"AGENTS.md 是空文件，跳过记忆守则注入：{path}")
        return ""
    return text


def _load_skills_prompt(skills_dir: Path) -> str:
    """
    兼容入口：仅返回基础技能元数据，不读取正文注入提示词。
    """
    from .progressive_skills import SkillCatalog
    return SkillCatalog(skills_dir).index()


async def precompute_agent_context(
    user_id: str = "default_user",
    username: str = "用户",
    store=None,
) -> ProcurementContext:
    """
    预计算 Agent 上下文

    从 Store 加载用户历史偏好与 WARM 层记忆摘要，构造完整的 ProcurementContext。
    如果 Store 不可用则使用默认值。
    """
    preferences = {}
    warm_memory = ""

    if store is not None:
        try:
            namespace = ("user-preferences", user_id)
            items = store.search(namespace)
            for item in items:
                if item.key == "preferences" and isinstance(item.value, dict):
                    preferences.update(item.value)
            if preferences:
                agent_logger.info(f"Loaded preferences for {user_id}: {list(preferences.keys())}")
        except Exception as e:
            agent_logger.warning(f"Failed to load preferences: {e}")

        # WARM 层：语义记忆（偏好）+ 近期情节摘要，常驻注入系统提示词
        try:
            keeper = MemoryKeeper(store, user_id, DEFAULT_MEMORY_CONFIG)
            keeper.migrate_legacy_preferences()
            warm_memory = keeper.build_warm_brief()
            if not preferences:
                preferences.update(keeper.load_preferences())
        except Exception as e:
            agent_logger.warning(f"Failed to build warm memory: {e}")

    return ProcurementContext(
        user_id=user_id,
        username=username,
        preferences=preferences,
        warm_memory=warm_memory,
    )


def _grader_model(model):
    """让评审器改用"工具调用式"结构化输出，而不是 provider 原生 json_schema。

    背景：DeepSeek 的模型档案标了 ``structured_output: True``，但它的
    /chat/completions 只接受 ``response_format={"type": "json_object"}``；
    传 ``json_schema`` 会直接 400（"This response_format type is unavailable now"）。
    LangChain 的 agent factory 正是按 ``model.profile`` 决定走哪条路的，
    所以把这项能力标记改成 False，它会退回 ToolStrategy —— 而工具调用是该模型
    明确支持的。

    不做这一步的后果不是报错，而是**评审器静默失效**：RubricMiddleware 吞掉异常，
    review_decision 恒为 None，看上去"跑完了"，实际 Review 阶段从未执行。
    """
    profile = getattr(model, "profile", None)
    if not isinstance(profile, dict) or not profile.get("structured_output"):
        return model

    downgraded = {**profile, "structured_output": False}
    try:
        return model.model_copy(update={"profile": downgraded})
    except Exception:  # 不同版本可能不支持 model_copy，退化为就地修改
        try:
            object.__setattr__(model, "profile", downgraded)
        except Exception:
            agent_logger.warning("无法调整 grader 的 structured_output 能力标记")
        return model


def _acquire_managed_sandbox(user_context):
    """领取一个**可用的** Docker 沙箱；拿不到就抛，绝不降级到宿主机。

    返回 `(proxy, manager)`。Proxy 是稳定句柄（容器重建后仍可用），注册进
    `sandbox_holder` 供工具侧按身份取用。

    为什么这里必须抛（`docs/AUTH_DESIGN.md` 10.13）：以前失败会退成
    `LocalShellBackend(virtual_mode=True)`，于是"代码在沙箱里执行"这句承诺在
    Docker 一有毛病时不成立，而调用方只看到一条 WARNING。这个项目已经因为
    "静默降级"栽过一次（seccomp 回退 basic），不该再留第二个出口。
    """
    from .backends.sandbox_holder import set_sandbox
    from .backends.sandbox_manager import sandbox_manager
    from .backends.sandbox_proxy import SandboxBackendProxy

    try:
        raw_sandbox = sandbox_manager.get_sandbox(user_context.user_id)
        sandbox_backend = SandboxBackendProxy(raw_sandbox)
        bootstrap_sandbox(sandbox_backend)
    except Exception as e:
        raise RuntimeError(
            "沙箱不可用，拒绝在宿主机执行模型生成的代码（LocalShell 回退已移除）。"
            f"请确认 Docker Desktop 在运行且 warm pool 能建容器。原始错误：{e}"
        ) from e

    set_sandbox(sandbox_backend, user_context.user_id)
    agent_logger.info(
        f"Using managed Docker sandbox for {user_context.user_id}: "
        f"{sandbox_backend.container_name}"
    )
    return sandbox_backend, sandbox_manager


def create_main_agent(
    user_context: Optional[ProcurementContext] = None,
    checkpointer=None,
    store=None,
):
    """
    创建主 Agent 实例

    组装顺序（严格遵循文档）：
    1. LLM（DeepSeek）
    2. CompositeBackend 三层路由（default=sandbox, /memories/=Store, /persisted-skills/=Store）
    3. 工具加载（MCP + chart + web_search + hitl）
    4. 子Agent配置（YAML声明式）
    5. 中间件栈（7自定义 + 框架内置）
    6. 创建 Agent

    Args:
        user_context: 用户上下文（含偏好）
        checkpointer: LangGraph checkpointer（会话持久化）
        store: LangGraph store（跨会话存储）

    Returns:
        CompiledStateGraph - 可执行的 Agent 图
    """
    if user_context is None:
        user_context = ProcurementContext()

    agent_logger.info(f"Creating main agent for user: {user_context.user_id}")

    # ===== 1. LLM =====
    llm = get_llm()
    # grader 必须走"工具调用式"结构化输出，理由见 _grader_model 的注释
    grader_llm = _grader_model(get_llm(thinking=False))

    # ===== 2. Backend - Manager + Stable Proxy + CompositeBackend =====
    # Manager 负责用户级领取/恢复/重建；Proxy 保持 Agent 已持有的后端引用稳定。
    # **拿不到就抛**：以前这里会降级成 LocalShellBackend，等于让模型生成的代码
    # 在宿主机上跑（`docs/AUTH_DESIGN.md` 10.13）。隔离失效必须是可见的失败，
    # 不能是一条 WARNING 之后照常开工。
    sandbox_backend, sandbox_manager_instance = _acquire_managed_sandbox(user_context)
    managed_sandbox = True

    # deepagents >= 0.7 要求传入已初始化的 Backend 实例，
    # 不再接受旧版的 backend factory。
    backend_routes = {}
    if store is not None:
        backend_routes["/memories/"] = StoreBackend(
            namespace=lambda _rt: (user_context.user_id,),
        )
        backend_routes["/persisted-skills/"] = StoreBackend(
            namespace=lambda _rt: skills_store_namespace(user_context.user_id),
        )
    composite_backend = CompositeBackend(
        default=sandbox_backend,
        routes=backend_routes,
    )

    # ===== 3. 加载工具 =====
    from .tools.mcp_client import load_mcp_tools_sync
    from .tools.chart_generator import generate_chart
    from .tools.web_search import web_search
    from .tools.web_fetch import web_fetch, install_skill
    from .tools.skill_management import list_user_skills
    from .tools.hitl_tools import request_order_info
    from .tools.download_sandbox_file import download_sandbox_file, list_sandbox_files
    from .tools.document_generator import generate_document, generate_table_report

    mcp_tools = load_mcp_tools_sync()
    custom_tools = [generate_chart, web_search, web_fetch, install_skill, list_user_skills, request_order_info,
                    download_sandbox_file, list_sandbox_files,
                    generate_document, generate_table_report]

    # 三层记忆：COLD 层按需检索 + 显式写入（WARM 层已在系统提示词里常驻注入）
    if DEFAULT_MEMORY_CONFIG.memory_tools_enabled:
        from .tools.memory_tools import read_memory, remember
        custom_tools.extend([read_memory, remember])
    all_tools = mcp_tools + custom_tools

    # Prompt disclosure is independent from physical sandbox file synchronization.
    from .progressive_skills import (
        SkillCatalog, ProgressiveSkillsMiddleware, attach_to_subagents, SLOT,
    )
    skill_catalog = SkillCatalog(SKILLS_DIR, store=store, user_id=user_context.user_id,
                                 sandbox=managed_sandbox)
    skill_read_tools = skill_catalog.tools()
    all_tools.extend(skill_read_tools)

    agent_logger.info(
        f"Tools loaded: {len(mcp_tools)} MCP + {len(custom_tools)} custom + "
        f"{len(skill_read_tools)} skill readers = {len(all_tools)} total"
    )

    # ===== 4. 加载子Agent配置 =====
    from .subagents.loader import load_subagent_configs, resolve_subagent_tools, get_delegation_context_prompt
    subagent_configs = load_subagent_configs()
    subagents = resolve_subagent_tools(subagent_configs, all_tools)
    attach_to_subagents(subagents, skill_catalog, skill_read_tools)
    # 生成委派上下文协议（注入主 Agent 提示词）
    delegation_prompt = get_delegation_context_prompt(subagent_configs)

    # ===== 5. 组装中间件栈 =====
    # 自定义中间件
    from .middlewares.sandbox_health import SandboxHealthMiddleware
    from .middlewares.context_injection import ContextInjectionMiddleware
    from .middlewares.skills_sync import SkillsSyncMiddleware
    from .middlewares.user_skills_restore import UserSkillsRestoreMiddleware
    from .middlewares.tools_summarization import ToolsSummarizationMiddleware
    from .middlewares.memory_update import MemoryUpdateMiddleware
    from .middlewares.memory_consolidation import MemoryConsolidationMiddleware
    from .middlewares.warm_memory import WarmMemoryMiddleware, WARM_MEMORY_SLOT
    from .middlewares.sandbox_breaker import SandboxCircuitBreakerMiddleware
    from .middlewares.business_rules import BusinessRulesMiddleware
    from .middlewares.citations import CitationMiddleware
    # Harness 阶段状态机 + 评审器（真 Harness 架构核心）
    from .harness import HarnessPhaseMiddleware, load_harness_config
    from .middlewares.review_gate import ReviewExecutionGate, SafeRubricMiddleware

    # 读取 Harness DSL 配置中的评审迭代上限
    _harness_config = load_harness_config()
    _review_cfg = _harness_config.get("review", {}) if isinstance(_harness_config, dict) else {}
    _review_max_iterations = _review_cfg.get("max_iterations", 3)
    from .jev_router import build_review_router
    router_llm = build_review_router(_review_cfg)

    # 注意：create_deep_agent 内部已自动添加：
    # - SummarizationMiddleware（自动摘要 + compact_conversation 工具）
    # - FilesystemMiddleware, SkillsMiddleware, SubAgentMiddleware
    # - TodoListMiddleware, PatchToolCallsMiddleware, MemoryMiddleware
    # 我们只需添加自定义中间件 + 调用限制
    # 沙箱重建后不仅替换底层 Docker 连接，还要重新填充项目、基础 Skills 和
    # 用户持久化 Skills。两个中间件持有同一个稳定 Proxy，缓存必须一起失效。
    skills_sync_middleware = SkillsSyncMiddleware(
        skills_dir=SKILLS_DIR,
        sandbox_backend=sandbox_backend if managed_sandbox else None,
    )
    user_skills_restore_middleware = UserSkillsRestoreMiddleware(
        store=store,
        user_id=user_context.user_id,
        sandbox_backend=sandbox_backend if managed_sandbox else None,
    )

    def _rehydrate_after_sandbox_rebuild(_replacement) -> None:
        bootstrap_sandbox(sandbox_backend)
        skills_sync_middleware.invalidate()
        user_skills_restore_middleware.invalidate()
        # 立即回填，避免本次失败后的下一条请求才重新拥有 Skills。
        skills_sync_middleware.sync_now()
        user_skills_restore_middleware.restore_now()

    middlewares = [
        # --- 自定义中间件（执行顺序 1→7）---
        SandboxHealthMiddleware(
            sandbox_manager=sandbox_manager_instance,
            user_id=user_context.user_id,
            sandbox_backend=sandbox_backend if managed_sandbox else None,
            on_rebuild=_rehydrate_after_sandbox_rebuild if managed_sandbox else None,
            check_interval=SANDBOX_HEALTH_CHECK_INTERVAL_SECONDS,
        ),                                                            # 1. 沙箱健康检查 + 重建
        HarnessPhaseMiddleware(router_model=router_llm),               # 2. 混合路由 + rubric 注入
        ContextInjectionMiddleware(user_context=user_context),        # 3. 用户上下文注入
        WarmMemoryMiddleware(store=store, user_id=user_context.user_id),
        ProgressiveSkillsMiddleware(skill_catalog),
        skills_sync_middleware,                                       # 4. 基础 Skills 同步
        user_skills_restore_middleware,                               # 5. 用户 Skills 恢复
        ToolsSummarizationMiddleware(),                               # 6. 摘要监控
        BusinessRulesMiddleware(),                                    # 6.5 业务规则前置校验（拦截工具调用）
        CitationMiddleware(),                                         # 6.6 工具结果打引用标记（[cite:] 依据）
        MemoryUpdateMiddleware(store=store, user_id=user_context.user_id),      # 7. 偏好提取（WARM）
        MemoryConsolidationMiddleware(store=store, user_id=user_context.user_id),   # 7.5 情节归档 + 遗忘（COLD）
        SandboxCircuitBreakerMiddleware(failure_threshold=3, recovery_timeout=60),  # 8. 熔断器
        # --- Harness 评审器（RubricMiddleware）---
        # 收到 rubric 后，grader 子Agent 结构化产出 satisfied/needs_revision/failed，
        # needs_revision 时自动打回模型重做，形成真实 Review 回路（非 prompt 软约束）
        SafeRubricMiddleware(model=grader_llm, max_iterations=_review_max_iterations),
        ReviewExecutionGate(_harness_config),  # after_agent 逆序：先升级，再审查
        # --- 框架内置中间件（调用限制）---
        ModelCallLimitMiddleware(run_limit=MAX_MODEL_CALLS),          # 模型调用上限
        ToolCallLimitMiddleware(run_limit=MAX_TOOL_CALLS),            # 工具调用上限
    ]

    # ===== 6. 构建系统提示词 =====
    system_prompt = MAIN_SYSTEM_PROMPT.format(
        user_id=user_context.user_id,
        username=user_context.username,
        preferences="以本次动态加载的记忆为准",
        warm_memory=WARM_MEMORY_SLOT,
    )
    if DEFAULT_MEMORY_CONFIG.memory_tools_enabled:
        system_prompt += MEMORY_USAGE_PROMPT
    # 记忆层守则（原 `create_deep_agent(memory=[...])`，改由提示词注入，理由见函数注释）
    agents_prompt = _agents_md_prompt()
    if agents_prompt:
        system_prompt += "\n\n" + agents_prompt
    # 注入子Agent委派上下文协议
    if delegation_prompt:
        system_prompt += delegation_prompt

    # ===== 6.5 仅注入动态目录占位符，正文/资源由只读工具按需返回 =====
    system_prompt += "\n" + SLOT

    # ===== 7. 创建 Agent =====
    # 自定义渐进披露支持中文路径；不再把全部 SKILL.md 放入系统提示。
    # skills=None 防止框架与本项目双重加载；文件仍由原同步/恢复中间件准备。
    agent = create_deep_agent(
        model=llm,
        tools=all_tools,
        system_prompt=system_prompt,
        middleware=middlewares,
        subagents=subagents if subagents else None,
        skills=None,
        # 刻意不传 memory=：那条路依赖 archive API，而加固容器的可写面是 tmpfs，
        # get_archive 只认 rootfs（必然 404）。守则改由 system_prompt 注入，见 _agents_md_prompt。
        backend=composite_backend,
        interrupt_on=INTERRUPT_ON_TOOLS,
        checkpointer=checkpointer,
        store=store,
        name="procurement-main-agent",
    )

    agent_logger.info(
        f"Main agent created: {len(all_tools)} tools, "
        f"{len(subagents)} subagents, {len(middlewares)} middlewares"
    )
    return agent
