"""
沙箱文件下载工具（Harness — 真实 Docker 文件提取）
从沙箱容器中下载文件到宿主机的 `data/downloads/{当前用户}/` 目录，供用户通过 HTTP 访问。

工作原理：
1. 从**当前请求绑定的沙箱**取文件（`sandbox_holder.get_sandbox(user_id)`）
2. 经 tar 流读字节（`CustomOpenSandbox.read_file_bytes`，不走 shell）
3. 解码写入**当前用户自己的**下载目录
4. 返回 HTTP 下载链接（相对路径 `/api/download/{filename}`）

归属为什么是这里的第一约束：旧实现在拿不到默认容器时 `client.containers.list()`
遍历**任意** `erp-sandbox-*` 容器并从中取文件 —— 那是跨租户读取，A 用户的对话
可以把 B 用户沙箱里的报表拉进自己的下载链接。现在只认自己那一个，取不到就失败。

P5 又把同一件事的另一半补上了：写入的目录本身按身份分段。在此之前落盘是扁平的
`download/`，所以即使沙箱归属判对了，两个用户的 `report.csv` 仍然同名同路径 ——
后写的覆盖先写的，而且读取点不要身份，谁都能取走。现在写入根、回退读取根、
HTTP 读取根三处都由同一个 `user_id` 决定，跨用户的名字在对方的根里根本不存在。
"""
import shlex
from pathlib import Path
from langchain_core.tools import tool

from ..log_utils import agent_logger
# 下载根、文件名净化规则、本地回退根都在同一处定义，三个写入点与读取点共用。
from ..download_paths import safe_child, safe_local_source, user_download_root, user_fallback_root
from ..backends.sandbox_holder import get_sandbox
from ..runtime_context import get_current_user_id


def _current_sandbox():
    """取**当前这个请求所属用户**的沙箱 Proxy；没有就返回 None。

    显式传 user_id 而不是 `get_sandbox()`：后者在 ContextVar 为空时会回落到
    `default_user` 的注册项，那等于让一个没有沙箱的用户读到 default_user 的文件。
    """
    user_id = get_current_user_id()
    sandbox = get_sandbox(user_id)
    if sandbox is None:
        return None
    try:
        if not sandbox.ping():
            return None
    except Exception:
        return None
    return sandbox


@tool
def download_sandbox_file(remote_path: str, filename: str = "") -> str:
    """从沙箱容器中下载文件到宿主机，生成 HTTP 下载链接。

    只能取**当前用户自己沙箱**里的文件；沙箱不可用时才会考虑本地回退，
    且本地回退只允许读取**当前用户自己的**回退目录内的已有文件。
    落盘目录同样按身份分段，生成的链接只能被同一个身份取走。

    Args:
        remote_path: 沙箱内的文件路径（如 /workspace/report.md, /tmp/chart.png）
        filename: 下载后的文件名（默认使用原文件名）

    Returns:
        下载链接和本地路径，或错误信息
    """
    # 身份段先判形态再建目录：`user_download_root` 返回 None 时**绝不**回退到扁平根
    # —— 那正是 P5 要堵的那一个洞（拿不到身份就等于谁都能读，比没有隔离更糟）。
    user_id = get_current_user_id()
    root = user_download_root(user_id)
    if root is None:
        return f"当前请求的身份不可用，已拒绝写入下载目录: {user_id!r}"
    root.mkdir(parents=True, exist_ok=True)

    if not filename:
        filename = Path(remote_path).name

    # === 方式1：从当前用户的 Docker 沙箱下载 ===
    sandbox = _current_sandbox()
    if sandbox is not None:
        try:
            if not sandbox.file_exists(remote_path):
                return f"文件不存在于沙箱中: {remote_path}"

            content = sandbox.read_file_bytes(remote_path)

            target = safe_child(filename, root)
            if target is None:
                return f"文件名不合法，只能落到当前用户下载目录内的纯文件名: {filename}"
            target.write_bytes(content)

            download_url = f"/api/download/{target.name}"
            agent_logger.info(
                f"File downloaded from sandbox: {remote_path} -> {target} ({len(content)} bytes)"
            )
            return (
                f"✅ 文件已从沙箱下载!\n"
                f"沙箱路径: {remote_path}\n"
                f"文件大小: {len(content) / 1024:.1f} KB\n"
                f"下载链接: {download_url}\n"
                f"本地路径: {target}"
            )

        except Exception as e:
            # 沙箱读失败**不**降级成"那试试宿主机"：那条降级会把一次容器内的
            # 读取失败变成一次宿主机路径探测。旧实现正是这样顺着往下走的。
            agent_logger.error(f"Sandbox download error: {e}")
            return f"从沙箱读取失败: {remote_path} — {e}"

    # === 方式2：回退到本地文件（开发模式 / 沙箱不可用）===
    # 这条分支的入参是模型给的任意字符串，所以必须钉死一个根：
    # 早期版本直接 `Path(remote_path).exists()` 后 shutil.copy2，等于
    # "/etc/passwd"、"../.env" 这类路径都能被复制进下载目录再经 HTTP 取走。
    # P5 起这个根跟着身份下沉：整根（data/downloads）里是**所有用户**的目录，
    # 拿它当回退根等于让 A 把 B 的文件复制成自己的链接。
    fallback_root = user_fallback_root(user_id)
    if fallback_root is None:
        return f"当前请求的身份不可用，已拒绝本地回退读取: {user_id!r}"
    source = safe_local_source(remote_path, fallback_root)
    if source is None:
        return (
            f"文件下载失败:\n"
            f"- 沙箱路径: {remote_path}\n"
            f"- 沙箱状态: 不可用（当前用户没有绑定沙箱，或沙箱已回收）\n"
            f"- 本地回退: 只允许读取 {fallback_root} 内的已有文件，"
            f"不允许 .. 或符号链接越出该目录\n"
            f"请确认文件已在沙箱中生成。"
        )

    target = safe_child(filename, root)
    if target is None:
        return f"文件名不合法，只能落到当前用户下载目录内的纯文件名: {filename}"
    import shutil
    shutil.copy2(source, target)

    download_url = f"/api/download/{target.name}"
    agent_logger.info(f"File downloaded (local fallback): {source} -> {target}")
    return (
        f"✅ 文件已下载!\n"
        f"路径: {remote_path}\n"
        f"文件大小: {source.stat().st_size / 1024:.1f} KB\n"
        f"下载链接: {download_url}\n"
        f"本地路径: {target}\n"
        f"(注: 沙箱不可用，使用本地文件)"
    )


@tool
def list_sandbox_files(path: str = "/workspace") -> str:
    """列出沙箱内指定目录的文件。

    只列当前用户自己绑定的沙箱；不再扫描容器列表，因此也不会看到别人的目录。

    Args:
        path: 沙箱内的目录路径（默认 /workspace）

    Returns:
        文件列表
    """
    sandbox = _current_sandbox()
    if sandbox is None:
        return "沙箱不可用"

    try:
        # execute 走 bash -c，路径必须引起来：模型给出的 path 里一个单引号
        # 就能把后面的内容变成命令。
        result = sandbox.execute(f"ls -lah {shlex.quote(path)}")
        output = result.output or ""
        return f"沙箱目录 {path}:\n{output}" if output.strip() else f"目录为空: {path}"
    except Exception as e:
        return f"列出目录失败: {e}"
