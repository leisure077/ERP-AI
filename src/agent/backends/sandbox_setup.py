"""
沙箱创建 + 安全防护 + 多语言运行时初始化

Harness 核心思想：
1. 文件系统只读 (--read-only) + tmpfs 可写区域
2. 内存/CPU 资源限制
3. 网络隔离 (--network none 或受限网络)
4. Linux Capability 全部移除
5. seccomp 系统调用白名单
6. 可扩展多语言运行时（Python / Go / Node.js）

沙箱由 SandboxManager 统一管理，不直接暴露给 Agent。
"""
import json
import docker
from pathlib import Path
from dataclasses import dataclass, field
from typing import Optional

from .custom_opensandbox import CustomOpenSandbox
from ..log_utils import sandbox_logger
from ..config import SANDBOX_WORK_DIR, SANDBOX_IMAGE

# 项目根目录（用于定位本地文件同步到沙箱）
PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent.parent

#: 预装数据分析包（matplotlib / pandas / numpy）的预算。
#:
#: **必须显式传，不能靠实例默认值。** `execute()` 的 `timeout` 从 P6 收口第四项起
#: 真的生效（`docs/AUTH_DESIGN.md` 10.11），不传就吃 `DEFAULT_EXECUTE_TIMEOUT`（120s）。
#:
#: 实测（2026-10-26，真容器 `erp-sandbox-warm-63ad44678743`，镜像 Python 3.11.17 / pip 24.0）：
#: 冷装 **81.4s**（空 `--target`，真下载）、同一 target 再来一次 **74.4s**（`--no-cache-dir`
#: 下仍要解析依赖，并不便宜）。装完 263 MB，三个包 import 均通过。
#:
#: 取 180 = 2.2 倍实测：给"网速慢一半"留余量，同时也是本文件 java/rust 的既有取值，
#: 不引入第二套阈值。**不要改回"不传"**；真撞上超时（日志会有一条 `install FAILED`）
#: 就把这个数往上调，别只删掉这行。
RUNTIME_PIP_INSTALL_TIMEOUT_SECONDS = 180


# ============================================================
# 加固失败异常
# ============================================================

class SandboxHardeningError(RuntimeError):
    """安全参数无法生效时抛出。

    存在这条异常的原因就是本轮实测到的事故（`docs/AUTH_DESIGN.md` 10.1.6）：
    seccomp 参数被当成文件路径传给 Docker → 容器 start 返回 500 → 旧代码在
    `except Exception` 里静默改建一台**没有任何防护**的容器并照常返回。调用方
    看不出区别，于是"代码在沙箱里执行"这句话在整个预热池上都不成立。

    现在加固失败必须是**一次可见的失败**，而不是一次无声的降级。

    **没有降级开关。** 曾经存在过 `SANDBOX_ALLOW_BASIC_FALLBACK=1`，它把"裸奔"变成
    了一个运维可以随手拨动的全局状态：一旦拨上去，这台机器上所有后续容器都无防护，
    而调用方、日志、异常全都照常返回"沙箱已就绪"。安全沙箱不该有这种出口，所以那条
    分支连同读环境变量的 helper 一起删掉了（`docs/AUTH_DESIGN.md` 10.9）。

    确实需要一台防护更弱的容器时，唯一路径是**调用方自己构造 `SandboxConfig`**
    （`use_seccomp=False` / `read_only=False` / `drop_all_caps=False`）：它出现在调用点
    的代码里，可检索、可评审、可按用例钉住（见 `test_use_seccomp_false_is_an_explicit_choice`），
    和"全局环境变量默默改变所有容器的形状"是两类东西。
    """


# ============================================================
# 沙箱配置数据类
# ============================================================

@dataclass
class SandboxConfig:
    """沙箱创建配置（可扩展）"""

    # --- 基础 ---
    image: str = SANDBOX_IMAGE
    name: str = "erp-sandbox"
    work_dir: str = SANDBOX_WORK_DIR

    # --- 安全防护 ---
    read_only: bool = True
    memory_limit: str = "512m"
    cpu_limit: float = 1.0
    network_mode: str = "bridge"          # "none" = 完全隔离, "bridge" = 受限
    tmpfs_size: str = "128m"
    drop_all_caps: bool = True
    use_seccomp: bool = True
    seccomp_path: str = ""                # 空则使用内置 seccomp.json

    # --- 多语言运行时 ---
    # 指定需要安装的运行时列表: ["python", "go", "node"]
    runtimes: list[str] = field(default_factory=lambda: ["python"])

    # --- 环境变量注入 ---
    env_vars: dict[str, str] = field(default_factory=dict)


# ============================================================
# 内置 seccomp 路径
# ============================================================

_BUILTIN_SECCOMP = str(Path(__file__).parent / "seccomp.json")


# ============================================================
# seccomp 档案加载
# ============================================================

def _load_seccomp_profile(config: SandboxConfig) -> str | None:
    """读取 seccomp 档案内容并在**送进 Docker 之前**验它是合法 JSON。

    这里必须是"内容"而不是"路径"：Docker API 的 `HostConfig.SecurityOpt` 里
    `seccomp=` 后面直接跟档案 JSON（`docker run --security-opt seccomp=<file>` 那个
    形态是 CLI 在本地读完再发出去的）。旧代码传了路径，daemon 把它当 JSON 解析，
    于是报 `invalid character 'C'`（`C:\\Users\\...` 的首字符）—— 见 10.1.6。

    `use_seccomp=True` 而档案缺失或非法时**抛错**而不是"就当没开"：后者会让
    seccomp 这一层静默消失，与它要防的事故同类。
    """
    if not config.use_seccomp:
        return None

    path = Path(config.seccomp_path or _BUILTIN_SECCOMP)
    if not path.exists():
        raise SandboxHardeningError(f"seccomp 档案不存在：{path}")
    try:
        raw = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise SandboxHardeningError(f"seccomp 档案读取失败：{path}（{exc}）") from exc
    try:
        parsed = json.loads(raw)
    except ValueError as exc:
        raise SandboxHardeningError(f"seccomp 档案不是合法 JSON：{path}（{exc}）") from exc
    if not isinstance(parsed, dict) or "defaultAction" not in parsed:
        raise SandboxHardeningError(
            f"seccomp 档案缺少 defaultAction，Docker 会拒：{path}"
        )
    return raw


def _discard_partially_created(client, name: str) -> None:
    """清掉本次创建但没起来的**同名**容器。

    只按 `name` 精确取一台，绝不按镜像/前缀批量清理 —— 本机常驻着别人的在制工作。
    """
    try:
        existing = client.containers.get(name)
    except docker.errors.NotFound:
        return
    try:
        existing.stop(timeout=3)
    except Exception:
        pass
    try:
        existing.remove(force=True)
    except Exception as exc:
        sandbox_logger.warning(f"Could not discard partial container {name}: {exc}")


# ============================================================
# 安全沙箱创建（Docker SDK）
# ============================================================

def create_secure_sandbox(config: SandboxConfig | None = None) -> CustomOpenSandbox:
    """
    创建安全加固的 Docker 沙箱容器

    七层安全防护：
    1. --read-only           文件系统只读
    2. --tmpfs /tmp          可写区域限制大小
    3. --memory / --cpus     资源上限
    4. --network none        网络隔离（或受限）
    5. --cap-drop ALL        移除所有 Linux Capability
    6. --security-opt seccomp  系统调用白名单
    7. --pids-limit          进程数上限

    Returns:
        CustomOpenSandbox 实例（已连接到新建容器）

    Raises:
        SandboxHardeningError: 任一安全参数无法落地（seccomp 档案缺失/非法、
            容器创建失败）。**不存在退回路径** —— 以前那个读环境变量的降级分支已删除，
            见该异常的文档。
    """
    if config is None:
        config = SandboxConfig()

    seccomp_profile = _load_seccomp_profile(config)

    client = docker.from_env()

    # 检查容器是否已存在，存在则先移除
    try:
        existing = client.containers.get(config.name)
        sandbox_logger.info(f"Removing existing container: {config.name}")
        existing.stop(timeout=3)
        existing.remove(force=True)
    except docker.errors.NotFound:
        pass

    # 构建安全参数
    host_config_kwargs = {
        "read_only": config.read_only,
        "mem_limit": config.memory_limit,
        "nano_cpus": int(config.cpu_limit * 1e9),
        "pids_limit": 256,
        "tmpfs": {
            "/tmp": f"rw,noexec,nosuid,size={config.tmpfs_size}",
            "/workspace": f"rw,noexec,nosuid,size=256m",
            # ``--read-only`` 会让根目录下的 /skills 不可写；Skills 同步、
            # 用户 Skills 恢复都必须在独立的可写挂载点完成。
            "/skills": "rw,nosuid,nodev,size=128m",
        },
    }

    # 网络模式
    if config.network_mode == "none":
        host_config_kwargs["network_mode"] = "none"
    else:
        host_config_kwargs["network_mode"] = config.network_mode

    # Capability 安全
    if config.drop_all_caps:
        host_config_kwargs["cap_drop"] = ["ALL"]
        # 仅添加运行必需的最小 Capability
        host_config_kwargs["cap_add"] = ["CHOWN", "SETUID", "SETGID", "DAC_OVERRIDE"]

    # seccomp 安全策略
    security_opts = []
    if seccomp_profile:
        # 传**档案内容**，不是路径。见 `_load_seccomp_profile` 的成因说明。
        security_opts.append(f"seccomp={seccomp_profile}")
    security_opts.append("no-new-privileges:true")
    host_config_kwargs["security_opt"] = security_opts

    # 环境变量
    environment = {
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONUNBUFFERED": "1",
        # 根文件系统保持只读时，第三方依赖安装到工作区而非 /usr/local。
        "PIP_TARGET": "/workspace/python-packages",
        "PYTHONPATH": "/workspace/python-packages",
    }
    environment.update(config.env_vars)

    try:
        sandbox_logger.info(
            f"Creating secure sandbox: {config.name} "
            f"(image={config.image}, memory={config.memory_limit}, "
            f"cpu={config.cpu_limit}, network={config.network_mode})"
        )

        container = client.containers.run(
            image=config.image,
            name=config.name,
            command="sleep infinity",
            detach=True,
            working_dir=config.work_dir,
            environment=environment,
            **host_config_kwargs,
        )

        sandbox_logger.info(
            f"Secure sandbox created: {config.name} ({container.id[:12]})"
        )

    except Exception as e:
        # 先把这次没起来的同名容器清掉（`docker` 在 start 失败时仍会留下 Created 状态的对象）。
        # 这是本函数既有行为，不是本轮新增的删除面 —— 见 10.6 的披露。
        _discard_partially_created(client, config.name)

        client.close()
        # 这里**只有这一条出口**：曾经跟着一个读 `SANDBOX_ALLOW_BASIC_FALLBACK` 的
        # 降级分支，那等于给整套加固留了一个全局后门（拨上之后每台后续容器都无防护，
        # 而调用方拿到的仍是"沙箱已就绪"）。删掉它的理由见 `SandboxHardeningError`。
        raise SandboxHardeningError(
            f"加固沙箱创建失败：{e}. 已拒绝回退到无防护容器 —— "
            f"read-only / cap_drop / seccomp / tmpfs 配额 / 资源上限只要有一项没落地，"
            f"『代码跑在沙箱里』就不能再当成风险隔离来引用"
            f"（实测 uid 0 且 / 可写的容器见 docs/AUTH_DESIGN.md 10.1.6）。"
            f"需要更弱的容器请在调用点显式构造 SandboxConfig，不要指望全局开关。"
        ) from e

    client.close()

    # 创建 CustomOpenSandbox 实例连接到新容器
    sandbox = CustomOpenSandbox(container_name=config.name)

    # 初始化运行时环境
    _init_runtimes(sandbox, config.runtimes)

    return sandbox


# ============================================================
# 多语言运行时初始化
# ============================================================

def _init_runtimes(sandbox: CustomOpenSandbox, runtimes: list[str]):
    """
    根据配置初始化多语言运行时

    支持的运行时：
    - python: 预装在 python:3.11-slim 镜像中
    - go:     通过二进制包安装（轻量）
    - node:   通过 NodeSource 安装
    - java:   通过 OpenJDK 安装
    - rust:   通过 rustup 安装
    """
    for runtime in runtimes:
        try:
            if runtime == "python":
                _init_python_runtime(sandbox)
            elif runtime == "go":
                _init_go_runtime(sandbox)
            elif runtime == "node":
                _init_node_runtime(sandbox)
            elif runtime == "java":
                _init_java_runtime(sandbox)
            elif runtime == "rust":
                _init_rust_runtime(sandbox)
            else:
                sandbox_logger.warning(f"Unknown runtime: {runtime}")
        except Exception as e:
            sandbox_logger.error(f"Failed to init runtime '{runtime}': {e}")


def _init_python_runtime(sandbox: CustomOpenSandbox):
    """初始化 Python 运行时（预装常用包）"""
    resp = sandbox.execute("python3 --version")
    if resp.exit_code == 0:
        sandbox_logger.info(f"Python runtime: {resp.output.strip()}")
    else:
        sandbox_logger.warning("Python not available in sandbox")

    # 安装常用数据分析包
    resp = sandbox.execute(
        "mkdir -p /workspace/python-packages && "
        "python3 -m pip install --no-cache-dir --target /workspace/python-packages "
        "matplotlib pandas numpy -q 2>&1 | tail -5",
        timeout=RUNTIME_PIP_INSTALL_TIMEOUT_SECONDS,
    )
    if resp.exit_code == 0:
        sandbox_logger.info("Python packages installed: matplotlib, pandas, numpy")
    else:
        # 没有这个 else 的时候，这条失败是**半静默**的：超时/断网/装不上都只会在
        # `execute()` 那层留一条 WARNING 与返回值里的 `[已超时]`，而调用方不看返回值，
        # 于是沙箱照常"就绪"，错误推迟到第一次画图时才以 `No module named matplotlib`
        # 的形状出现，排查成本全落在别人身上（`docs/AUTH_DESIGN.md` 10.11.7）。
        sandbox_logger.warning(
            f"Python packages install FAILED (exit={resp.exit_code}): {resp.output.strip()[:300]}"
        )


def _init_go_runtime(sandbox: CustomOpenSandbox):
    """安装 Go 运行时"""
    resp = sandbox.execute("go version 2>/dev/null || echo NOT_INSTALLED")
    if "NOT_INSTALLED" not in resp.output:
        sandbox_logger.info(f"Go runtime: {resp.output.strip()}")
        return

    sandbox_logger.info("Installing Go runtime...")
    resp = sandbox.execute(
        "wget -q https://go.dev/dl/go1.22.4.linux-amd64.tar.gz -O /tmp/go.tar.gz "
        "&& tar -C /usr/local -xzf /tmp/go.tar.gz "
        "&& rm /tmp/go.tar.gz "
        "&& export PATH=$PATH:/usr/local/go/bin "
        "&& go version",
        timeout=120,
    )
    if resp.exit_code == 0:
        sandbox_logger.info(f"Go installed: {resp.output.strip()}")
    else:
        sandbox_logger.warning(f"Go install failed: {resp.output}")


def _init_node_runtime(sandbox: CustomOpenSandbox):
    """安装 Node.js 运行时"""
    resp = sandbox.execute("node --version 2>/dev/null || echo NOT_INSTALLED")
    if "NOT_INSTALLED" not in resp.output:
        sandbox_logger.info(f"Node runtime: {resp.output.strip()}")
        return

    sandbox_logger.info("Installing Node.js runtime...")
    resp = sandbox.execute(
        "apt-get update -qq && apt-get install -y -qq nodejs npm 2>&1 | tail -3 "
        "&& node --version",
        timeout=120,
    )
    if resp.exit_code == 0:
        sandbox_logger.info(f"Node installed: {resp.output.strip()}")
    else:
        sandbox_logger.warning(f"Node install failed: {resp.output}")


def _init_java_runtime(sandbox: CustomOpenSandbox):
    """安装 Java (OpenJDK) 运行时"""
    resp = sandbox.execute("java --version 2>/dev/null || echo NOT_INSTALLED")
    if "NOT_INSTALLED" not in resp.output:
        sandbox_logger.info(f"Java runtime: {resp.output.strip()}")
        return

    sandbox_logger.info("Installing Java runtime...")
    resp = sandbox.execute(
        "apt-get update -qq && apt-get install -y -qq default-jdk-headless 2>&1 | tail -3 "
        "&& java --version",
        timeout=180,
    )
    if resp.exit_code == 0:
        sandbox_logger.info(f"Java installed: {resp.output.strip()}")
    else:
        # 与 pip 那条同一个理由：安装失败不许静默（go/node 早就有 else，java/rust 漏了）。
        sandbox_logger.warning(f"Java install failed: {resp.output}")


def _init_rust_runtime(sandbox: CustomOpenSandbox):
    """安装 Rust 运行时"""
    resp = sandbox.execute("rustc --version 2>/dev/null || echo NOT_INSTALLED")
    if "NOT_INSTALLED" not in resp.output:
        sandbox_logger.info(f"Rust runtime: {resp.output.strip()}")
        return

    sandbox_logger.info("Installing Rust runtime...")
    resp = sandbox.execute(
        "curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs | sh -s -- -y 2>&1 | tail -5 "
        "&& source $HOME/.cargo/env && rustc --version",
        timeout=180,
    )
    if resp.exit_code == 0:
        sandbox_logger.info(f"Rust installed: {resp.output.strip()}")
    else:
        # 同 java：`curl | sh` 这种一步到位的安装最容易"看起来成功"，失败必须留痕。
        sandbox_logger.warning(f"Rust install failed: {resp.output}")


# ============================================================
# 向后兼容的便捷函数
# ============================================================

def create_and_setup_sandbox(
    user_id: str = "default",
    runtimes: list[str] | None = None,
) -> CustomOpenSandbox:
    """
    创建沙箱并初始化环境（向后兼容接口）

    Args:
        user_id: 用户ID（用于容器命名）
        runtimes: 运行时列表，默认 ["python"]

    Returns:
        CustomOpenSandbox 实例
    """
    sandbox_logger.info(f"Creating sandbox for user: {user_id}")

    # 生成用户隔离的容器名
    safe_user_id = "".join(c if c.isalnum() else "_" for c in user_id)
    container_name = f"erp-sandbox-{safe_user_id}"

    config = SandboxConfig(
        name=container_name,
        runtimes=runtimes or ["python"],
    )

    sandbox = create_secure_sandbox(config)

    # 初始化标准目录结构
    sandbox.execute(
        "mkdir -p /workspace /workspace/data /workspace/analysis "
        "/workspace/output /skills"
    )

    # === 关键：将项目文件同步到沙箱（实现真正的隔离测试）===
    _sync_project_files(sandbox)

    sandbox_logger.info(f"Sandbox created and initialized for user: {user_id}")
    return sandbox


# ============================================================
# 项目文件同步到沙箱（Harness 隔离性核心）
# ============================================================

def _sync_project_files(sandbox: CustomOpenSandbox):
    """
    将项目关键文件同步到沙箱内，确保沙箱内可以独立测试和运行代码。

    同步内容：
    1. src/skills/       → /skills/       （技能文件）
    2. requirements.txt  → /workspace/requirements.txt （依赖）
    3. src/mcp_server/   → /workspace/mcp_server/ （MCP 工具，可测试调用）
    4. src/agent/tools/  → /workspace/agent_tools/ （Agent 工具脚本）

    不复制 .env、私钥或生产配置，避免将宿主机凭据暴露给可执行代码。

    这样沙箱内不仅有工作空间，还有完整的测试环境。
    """
    sync_map = [
        # (本地路径, 沙箱目标路径, 描述)
        (PROJECT_ROOT / "src" / "skills", "/skills", "Skills"),
        (PROJECT_ROOT / "requirements.txt", "/workspace/requirements.txt", "requirements.txt"),
        (PROJECT_ROOT / "src" / "mcp_server", "/workspace/mcp_server", "MCP Server"),
        (PROJECT_ROOT / "src" / "agent" / "tools", "/workspace/agent_tools", "Agent Tools"),
        (PROJECT_ROOT / "src" / "agent" / "schema.py", "/workspace/schema.py", "Schema"),
    ]

    synced = 0
    for local_path, remote_path, desc in sync_map:
        try:
            if local_path.is_dir():
                # 目录：tar 打包上传
                result = sandbox.upload_directory(str(local_path), remote_path)
                if result.startswith("OK"):
                    sandbox_logger.info(f"Synced {desc}: {local_path} -> {remote_path}")
                    synced += 1
                else:
                    sandbox_logger.warning(f"Sync {desc} failed: {result}")
            elif local_path.is_file():
                # 单文件：走 exec 通道（只读 rootfs 上 `put_archive` 必然 400）。
                # 以前这里不看返回值就记 "Synced"，于是失败也照样报成功 —— 假绿。
                content = local_path.read_bytes()
                sandbox.upload_bytes_via_exec(remote_path, content)
                sandbox_logger.info(f"Synced {desc}: {local_path} -> {remote_path}")
                synced += 1
            else:
                sandbox_logger.debug(f"Skip sync {desc}: {local_path} not found")
        except Exception as e:
            sandbox_logger.warning(f"Sync {desc} error: {e}")

    sandbox_logger.info(f"Project files synced: {synced}/{len(sync_map)} items")
