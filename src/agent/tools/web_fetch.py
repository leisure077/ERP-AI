"""
Web 抓取 & Skill 下载工具
- web_fetch: 获取任意 URL 的文本内容（HTML→纯文本 / JSON / Markdown）
- install_skill: 从 URL 下载完整 Skill 文件夹（含 SKILL.md + 脚本 + 依赖）并安装。

Skill 标准结构：
  skill-name/
    SKILL.md          # 技能定义（必须有）
    scraper.py        # 脚本文件（可选）
    requirements.txt  # 依赖（可选）
    assets/           # 资源文件（可选）
"""
import os
import re
import io
import base64
import shlex
import zipfile
import tarfile
import httpx
import shutil
import yaml
from pathlib import Path
from langchain_core.tools import tool

from ..config import skills_store_namespace
from ..download_paths import is_safe_relative_path, safe_nested_child
from ..log_utils import agent_logger
from ..net_guard import (
    GITHUB_ALLOWED_HOSTS,
    MAX_ARCHIVE_MEMBERS,
    MAX_COMPRESSION_RATIO,
    MAX_DOWNLOAD_BYTES,
    MAX_EXTRACTED_TOTAL_BYTES,
    MAX_SINGLE_FILE_BYTES,
    MAX_WEB_FETCH_BYTES,
    DisallowedContentType,
    ResponseTooLarge,
    SsrfBlocked,
    UnsafeArchive,
    archive_signature,
    is_tar_family,
    safe_get,
)
from ..runtime_context import get_current_store, get_current_user_id

# Skills 目录：项目根/src/skills
PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent.parent
SKILLS_DIR = PROJECT_ROOT / "src" / "skills"


def _strip_html(html: str) -> str:
    """简易 HTML → 纯文本（去标签、合并空白）"""
    text = re.sub(r"<(script|style)[^>]*>.*?</\1>", "", html, flags=re.DOTALL | re.IGNORECASE)
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


@tool
def web_fetch(url: str, max_chars: int = 8000) -> str:
    """获取指定 URL 的网页内容（转为纯文本）。

    可用于：
    - 查看技术文档、API 说明
    - 获取 Skill 文件内容
    - 阅读在线资源

    Args:
        url: 完整的 HTTP/HTTPS 地址
        max_chars: 返回内容最大字符数（默认8000）

    Returns:
        网页文本内容或错误信息

    限制（P3 出站守卫，失败会明确返回"被安全策略拒绝"而不是静默降级）：
    只允许 http/https 且端口为 80/443；目标解析后必须是公网地址（本机、内网、
    链路本地元数据地址一律拒，`localhost`/`127.x` 这类字面量在发请求前就挡掉）；
    重定向最多 3 跳且每跳重新校验；单次响应最多 4MB；只有文本类内容
    （`text/*`、JSON/XML/YAML 及 `+json`/`+xml`）可以取回，二进制类型直接拒。
    """
    if not url.startswith(("http://", "https://")):
        return "错误: URL 必须以 http:// 或 https:// 开头"

    try:
        # 唯一的对外出口：逐跳地址校验 + 4MB 上限 + 文本类型白名单 + 总时限。
        # 旧写法是 httpx.get(follow_redirects=True, timeout=20)，实测它能从宿主进程
        # 打到 127.0.0.1:8000（200 / 9101B / 13 条路由），也能被两级 302 绕回内网。
        response = safe_get(
            url,
            max_bytes=MAX_WEB_FETCH_BYTES,
            timeout=20,
            headers={"User-Agent": "ERP-Agent/1.0 (Skill Downloader)"},
            require_text=True,
        )

        if response.status_code != 200:
            return f"请求失败: HTTP {response.status_code}"

        content_type = response.headers.get("content-type", "")
        raw_text = response.text
        text = raw_text

        # HTML → 纯文本
        if "text/html" in content_type:
            text = _strip_html(text)

        # 截断
        if len(text) > max_chars:
            text = text[:max_chars] + f"\n\n... [内容已截断，共 {len(raw_text)} 字符]"

        agent_logger.info(f"web_fetch: {url} ({len(text)} chars)")
        return text

    except httpx.TimeoutException:
        return f"请求超时: {url}"
    except SsrfBlocked as e:
        # 明确拒绝而不是静默降级：这条通道今天打不到内网，是 P3 要证明的那件事。
        agent_logger.warning(f"web_fetch blocked: {url} -> {e}")
        return f"错误: 目标被安全策略拒绝（{e}）"
    except DisallowedContentType as e:
        agent_logger.warning(f"web_fetch content-type rejected: {url} -> {e}")
        return f"错误: 响应类型不合格（{e}）"
    except ResponseTooLarge as e:
        agent_logger.warning(f"web_fetch too large: {url} -> {e}")
        return f"错误: 响应体超过上限（{e}）"
    except Exception as e:
        agent_logger.error(f"web_fetch error: {e}")
        return f"获取失败: {str(e)}"


# ============================================================
# Skill 安装（沙箱安全隔离）
# 流程图：下载 → 沙箱验证 → 通过 → 安装到正式环境
#         ↓ 失败
#       清理沙箱临时文件 + 返回错误
# ============================================================
def _check_archive_budget(member_count: int, declared_total: int, downloaded_bytes: int):
    """解压**之前**的预算判定：成员数、声明的解压总量、压缩比。

    为什么能在解压前判：zip 的中央目录里每个成员都带 `file_size`（`infolist()` 可直接读），
    tar 的 header 里也有 `size`。实测一份 102190B 的包声明解压出 100MB（**1026:1**），
    而旧代码那句"单文件 >10MB 才拒绝"（在整包已下载并解压**之后**）防不住任何东西。
    """
    if member_count > MAX_ARCHIVE_MEMBERS:
        raise UnsafeArchive(
            f"归档成员数 {member_count} 超过上限 {MAX_ARCHIVE_MEMBERS}（合法 skill 实测全仓 17 个文件）"
        )
    if declared_total > MAX_EXTRACTED_TOTAL_BYTES:
        raise UnsafeArchive(
            f"归档声明的解压总量 {declared_total} 超过上限 {MAX_EXTRACTED_TOTAL_BYTES}"
        )
    if downloaded_bytes > 0 and declared_total > downloaded_bytes * MAX_COMPRESSION_RATIO:
        raise UnsafeArchive(
            f"压缩比 {declared_total // max(downloaded_bytes, 1)}:1 超过上限 "
            f"{MAX_COMPRESSION_RATIO}:1（zip 炸弹形态）"
        )


def _read_capped(opened, *, member_name: str) -> bytes:
    """从已打开的成员读字节，**边读边卡**：文件头里声明的 size 可以撒谎。

    所以上一层的预算只是快速拒绝，这一层才是真上限。
    """
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = opened.read(64 * 1024)
        if not chunk:
            break
        total += len(chunk)
        if total > MAX_SINGLE_FILE_BYTES:
            raise UnsafeArchive(
                f"归档内单文件 {member_name} 超过上限 {MAX_SINGLE_FILE_BYTES}"
            )
        chunks.append(chunk)
    return b"".join(chunks)


def _member_rel_path(name: str) -> str | None:
    """校验成员名并剥掉顶层目录；不合格返回 None（调用方**整包拒绝**）。

    两条顺序都很关键：
    1. 必须在解压/落盘**之前**判 —— 旧代码的 `if '..' in f` 看的是已落盘的 listing，
       实测逃逸出去的文件根本不在那个 listing 里，检查天然看不到；
    2. 剥完顶层目录还要再判一次 —— 否则 `..` 可以藏在被剥掉的那段之外。
    """
    if not is_safe_relative_path(name):
        return None
    parts = name.split("/", 1)
    rel = parts[1] if len(parts) > 1 else parts[0]
    if not rel or not is_safe_relative_path(rel):
        return None
    return rel


def _extract_archive_to_memory(data: bytes, url: str, content_type: str) -> dict[str, bytes]:
    """对外口径：不合格一律 `UnsafeArchive`，不把 `BadZipFile`/`TarError` 漏给调用方。

    为什么要这层包装：签名只保证**开头几个字节**像归档，结构坏了（截断、伪造头、
    中央目录错乱）时 zipfile/tarfile 抛的是它们自己的异常。调用方需要的是同一个决定
    —— "这个包不收"，而不是两条不同的异常路径（一条会被 `except Exception` 吞成
    "安装失败"，另一条被显式处理成"归档不合格"）。
    """
    try:
        return _unpack_archive(data)
    except (zipfile.BadZipFile, tarfile.TarError) as exc:
        raise UnsafeArchive(
            f"归档结构不合法（{type(exc).__name__}: {exc}），来源 {url}，"
            f"声明类型 {content_type or '(无)'}"
        ) from exc


def _unpack_archive(data: bytes) -> dict[str, bytes]:
    """
    将压缩包解压到内存字典 {相对路径: 字节内容}。
    支持 ZIP 和 TAR.GZ 格式。

    不合格的归档一律抛 `UnsafeArchive`（**整包拒绝**），不做"跳过坏成员继续装" ——
    理由与 P0 把非法形态统一返回 404 相同：部分接受会让这个接口变成
    "到底哪种写法能过"的探测器。
    """
    # 字节签名优先：Content-Type 是服务器想怎么写就怎么写的，落盘逻辑看的是字节。
    signature = archive_signature(data)
    if signature is None:
        raise UnsafeArchive("归档字节签名不合法（既不是 zip，也不是 tar 的各压缩形态）")

    result: dict[str, bytes] = {}

    if is_tar_family(signature):
        # tar / tar.gz / tar.bz2 / tar.xz —— tarfile 自己会按签名解压
        with tarfile.open(fileobj=io.BytesIO(data)) as tf:
            members = tf.getmembers()
            _check_archive_budget(
                len(members), sum(m.size for m in members), len(data)
            )
            total_read = 0
            for member in members:
                if member.name.endswith("/") or "/__MACOSX/" in member.name:
                    continue
                # **目录成员要放行**：GitHub 的 tar.gz（codeload 上任何仓库的 tarball）
                # 第一个成员就是那个顶层目录本身（`b'5'` = DIRTYPE），一概拒"非普通文件"
                # 等于把整条合法安装路径堵死。这是本轮用真实 tarball 实测出来的，
                # 离线自造包测不到（测试里的包只有普通文件成员）。
                if member.isdir():
                    continue
                # 符号链接、硬链接、设备、FIFO 仍然整包拒：符号链接能穿过
                # "resolve 后仍在根内"的判定，而设备/FIFO 让解压变成等待与提权面。
                if not member.isfile():
                    raise UnsafeArchive(
                        f"归档含非普通文件成员 {member.name!r}（{member.type!r}），拒"
                    )
                rel_path = _member_rel_path(member.name)
                if rel_path is None:
                    raise UnsafeArchive(f"归档成员名越界: {member.name!r}")
                if rel_path.startswith("."):
                    continue
                fobj = tf.extractfile(member)
                if fobj is None:
                    continue
                content = _read_capped(fobj, member_name=member.name)
                total_read += len(content)
                if total_read > MAX_EXTRACTED_TOTAL_BYTES:
                    raise UnsafeArchive(f"解压累计总量超过上限 {MAX_EXTRACTED_TOTAL_BYTES}")
                result[rel_path] = content
        return result

    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        infos = [i for i in zf.infolist() if not i.is_dir()]
        _check_archive_budget(len(infos), sum(i.file_size for i in infos), len(data))
        total_read = 0
        for info in infos:
            if "/__MACOSX/" in info.filename:
                continue
            rel_path = _member_rel_path(info.filename)
            if rel_path is None:
                raise UnsafeArchive(f"归档成员名越界: {info.filename!r}")
            if rel_path.startswith("."):
                continue
            if info.file_size > MAX_SINGLE_FILE_BYTES:
                raise UnsafeArchive(
                    f"归档内单文件 {info.filename} 声明 {info.file_size} 超过上限 {MAX_SINGLE_FILE_BYTES}"
                )
            # 用 zf.open 边读边卡：头部声明的 file_size 只是快速判定，实际字节才算数。
            with zf.open(info, "r") as opened:
                content = _read_capped(opened, member_name=info.filename)
            total_read += len(content)
            if total_read > MAX_EXTRACTED_TOTAL_BYTES:
                raise UnsafeArchive(f"解压累计总量超过上限 {MAX_EXTRACTED_TOTAL_BYTES}")
            result[rel_path] = content
    return result


# 允许的安全导入白名单（方案二：白名单机制）
_ALLOWED_IMPORTS = {
    'json', 're', 'datetime', 'collections', 'itertools',
    'math', 'random', 'typing', 'dataclasses', 'enum',
    'pathlib', 'os', 'io', 'csv',
}

# 危险模式检测列表
_DANGEROUS_PATTERNS = [
    (r'eval\s*\(', "使用了 eval()，可能执行任意代码"),
    (r'exec\s*\(', "使用了 exec()，可能执行任意代码"),
    (r'__import__\s*\(', "使用了动态导入，可能加载恶意模块"),
    (r'subprocess\.(Popen|call|run|check_output|check_call)', "使用了 subprocess，可能执行系统命令"),
    (r'os\.system\s*\(', "使用了 os.system，可能执行系统命令"),
    (r'os\.popen\s*\(', "使用了 os.popen，可能执行系统命令"),
    (r'builtins\s*\.', "访问了内置模块，可能有风险"),
    (r'compile\s*\(', "使用了 compile()，可能执行动态代码"),
    (r'pickle\.(loads|load)', "使用了 pickle 反序列化，可能有远程执行风险"),
    (r'socket\.', "使用了 socket 通信，可能有网络风险"),
    (r'ctypes\.', "使用了 ctypes，可能绕过 Python 安全限制"),
]


def _scan_python_file(content: str, filepath: str) -> list[str]:
    """扫描单个 Python 文件的安全风险（方案二部分）。
    返回: 警告列表（非空即有风险）
    """
    warnings = []

    for pattern, warning in _DANGEROUS_PATTERNS:
        if re.search(pattern, content, re.IGNORECASE):
            warnings.append(f"{filepath}: {warning}")

    return warnings


def _validate_skill_in_sandbox(sandbox, skill_name: str, sandbox_skill_dir: str) -> tuple[bool, str, list[str]]:
    """
    在沙箱中验证技能文件完整性（严格模式：方案一 + 方案二部分）。

    验证项目：
    1. SKILL.md 文件存在性
    2. YAML frontmatter 合法解析
    3. 必需字段 name 的非空校验
    4. 可选字段类型校验 (version, description)
    5. name 字段路径安全性校验
    6. Python 文件危险代码扫描（方案二）
    7. 路径穿越攻击检测
    8. 文件大小 DoS 防护

    返回: (是否通过, 错误信息, 文件列表)
    """
    # 1. 检查 SKILL.md 是否存在
    has_sk = sandbox.execute(
        f"test -f {shlex.quote(f'{sandbox_skill_dir}/SKILL.md')} && echo YES || echo NO"
    )
    if has_sk.exit_code != 0 or "YES" not in has_sk.output:
        return False, "SKILL.md 未找到，技能格式无效", []

    # 2. 读取完整内容
    read_sk = sandbox.execute(f"cat {shlex.quote(f'{sandbox_skill_dir}/SKILL.md')}")
    if read_sk.exit_code != 0:
        return False, "无法读取 SKILL.md", []

    content = read_sk.output

    # 3. 验证 YAML frontmatter 是否存在且格式正确
    frontmatter_pattern = r'^---\s*\n(.*?)\n---\s*\n'
    match = re.search(frontmatter_pattern, content, re.DOTALL)

    if not match:
        return False, "SKILL.md 缺少有效的 YAML frontmatter（必须用 --- 包裹）", []

    # 4. 使用 yaml 库严格解析
    try:
        frontmatter_yaml = match.group(1)
        metadata = yaml.safe_load(frontmatter_yaml)

        if not isinstance(metadata, dict):
            return False, "YAML frontmatter 格式错误（必须是键值对）", []

        if "name" not in metadata:
            return False, "SKILL.md frontmatter 缺少必需的 'name' 字段", []

        if not metadata["name"] or not isinstance(metadata["name"], str):
            return False, "SKILL.md 'name' 字段必须是非空字符串", []

        if "version" in metadata and not isinstance(metadata["version"], str):
            return False, "SKILL.md 'version' 字段必须是字符串", []

        if "description" in metadata and not isinstance(metadata["description"], str):
            return False, "SKILL.md 'description' 字段必须是字符串", []

        if not re.match(r'^[\w\-\.]+$', metadata["name"]):
            return False, f"SKILL.md 'name' 字段包含非法字符: {metadata['name']}", []

        if metadata["name"] != skill_name:
            agent_logger.warning(
                f"Skill name mismatch: SKILL.md name='{metadata['name']}' != URL name='{skill_name}'"
            )

    except yaml.YAMLError as e:
        return False, f"YAML frontmatter 解析失败: {str(e)}", []

    # 5. 安全扫描：检查 Python 文件中的危险模式（方案二部分）
    #    注意 `*.py` 这层引号是**给 find 的字面量**（防 bash 展开通配），不能去；
    #    而 sandbox_skill_dir / py_file / f 这些**值**必须 shlex.quote —— 实测本函数里
    #    `py_file` 与 `f` 来自容器内 `find` 的输出，也就是来自**归档成员名**，是攻击者可控的。
    py_files_result = sandbox.execute(
        f"find {shlex.quote(sandbox_skill_dir)} -name '*.py' -type f 2>/dev/null"
    )
    if py_files_result.exit_code == 0 and py_files_result.output.strip():
        for py_file in py_files_result.output.strip().split('\n'):
            if not py_file.strip():
                continue
            file_content = sandbox.execute(f"cat {shlex.quote(py_file)}")
            if file_content.exit_code != 0:
                continue
            warnings = _scan_python_file(file_content.output, py_file)
            if warnings:
                for w in warnings:
                    agent_logger.warning(f"Security risk in skill: {w}")

    # 6. 路径穿越攻击检测 & 文件大小检查
    #    这一层是**纵深防御**，不是主防线：实测逃逸发生在校验之前，
    #    真正的门在 `_extract_archive_to_memory`（键在进入解压器时就必须是干净的）。
    ls_result = sandbox.execute(f"find {shlex.quote(sandbox_skill_dir)} -type f | sort")
    files = []
    if ls_result.exit_code == 0:
        for f in ls_result.output.strip().split('\n'):
            f = f.strip()
            if not f:
                continue
            if '..' in f:
                return False, f"检测到路径穿越攻击: {f}", []
            files.append(f)

    # 7. 文件大小检查（DoS 防护）—— 与解压器用同一个常量，别再留一个 10MB 的第二口径
    for f in files:
        size_check = sandbox.execute(
            f"stat -c%s {shlex.quote(f)} 2>/dev/null "
            f"|| stat -f%z {shlex.quote(f)} 2>/dev/null"
        )
        if size_check.exit_code == 0 and size_check.output.strip():
            try:
                file_size = int(size_check.output.strip())
                if file_size > MAX_SINGLE_FILE_BYTES:
                    return False, f"文件过大 ({file_size} bytes): {f}", []
            except ValueError:
                pass

    return True, "", files


def _install_from_sandbox_to_host(sandbox, sandbox_skill_dir: str, host_skill_dir: Path, files: list[str]) -> list[str]:
    """
    从沙箱读取验证通过的文件，写入宿主机 skills 目录。
    返回已安装的文件列表。

    这是 zip-slip 的**第二个落点**：`files` 来自容器内 `find` 的输出，
    而 `host_skill_dir / rel` 拼的是宿主机路径 —— 所以在这里按同一个规则再判一次，
    不接受"容器里已经查过了"这个假设（容器是攻击者已经能写的一块盘）。
    """
    # 初始化已安装文件列表
    installed = []
    # 遍历所有需要从沙箱复制的文件
    for remote_path in files:
        try:
            # 从沙箱读取文件内容（字节）
            content = sandbox.read_file_bytes(remote_path)
            # 计算相对于沙箱技能目录的相对路径
            rel = remote_path.replace(sandbox_skill_dir, "").lstrip("/")
            # 宿主机目标路径必须落在 skill 根内（形态 + resolve 双保险，规则收在 download_paths）
            target = safe_nested_child(rel, host_skill_dir)
            if target is None:
                agent_logger.warning(f"Refused to copy out-of-root Skill file to host: {rel!r}")
                continue
            # 创建目标文件所在的目录（如果不存在）
            target.parent.mkdir(parents=True, exist_ok=True)
            # 将内容写入宿主机文件
            target.write_bytes(content)
            # 记录已安装的文件名
            installed.append(rel)
        except Exception as e:
            # 如果复制失败，记录警告日志但继续处理其他文件
            agent_logger.warning(f"Failed to copy {remote_path} from sandbox: {e}")
    return installed


def _persist_installed_skill(
    sandbox,
    sandbox_skill_dir: str,
    skill_name: str,
    files: list[str],
    source_url: str,
) -> int:
    """把已验证的 Skill 文件写入当前用户的 Store，供新沙箱恢复。

    该函数读取请求级 ContextVar，因此同一个 ``install_skill`` 工具对象在不同
    用户并发调用时也不会把文件写到彼此的 namespace。
    """
    store = get_current_store()
    if store is None:
        return 0

    user_id = get_current_user_id()
    persisted = 0
    for rel in files:
        try:
            # 与 P0/解压/回拷三处共用同一套净化规则（download_paths），
            # 不再在这里维护第二份"看起来等价"的判断 —— 旧写法先把 `\` 归一成 `/`
            # 再逐段判，而 `is_safe_relative_path` 是**直接拒反斜杠**：P0 已实测
            # Windows 上归一化路线会被路由放过去，规则必须只有一种口径。
            if not is_safe_relative_path(rel):
                raise ValueError("unsafe relative path")

            content = sandbox.read_file_bytes(f"{sandbox_skill_dir}/{rel}")
            key = f"{skill_name}/{rel}"
            store.put(
                skills_store_namespace(user_id),
                key,
                {
                    "content": base64.b64encode(content).decode("ascii"),
                    "encoding": "base64",
                    "source": source_url,
                },
            )
            persisted += 1
        except Exception as exc:
            # 已通过验证的文件有一条落库失败时仍保留本次安装结果，但明确记录。
            agent_logger.warning(f"Failed to persist Skill file {rel}: {exc}")
    return persisted


@tool
def install_skill(url: str, skill_name: str = "") -> str:
    """从 URL 下载并安装完整 Skill（沙箱安全隔离流程）。

    安全流程：
    1. 下载到内存（走唯一的出站出口 `safe_get`：来源限定在 GitHub 四个主机内，
       逐跳校验公网地址、端口 80/443、最多 3 跳、传输 20MB）
    2. 上传到沙箱 /tmp/ 验证
    3. 在沙箱中解压并校验 SKILL.md 完整性（解压前有预算：成员数 ≤200、
       声明总量 ≤50MB、压缩比 ≤100:1；成员名越界或含符号链接 → 整包拒绝）
    4. 校验通过 → 从沙箱复制到宿主机 src/skills/（落点再判一次归属）
    5. 校验失败 → 清理沙箱临时文件

    支持四种来源：
    1. GitHub 仓库 ZIP（如 https://github.com/user/repo/archive/refs/heads/main.zip）
    2. 任意 ZIP/TAR.GZ 压缩包（包含 SKILL.md 的文件夹）
    3. 单个 SKILL.md 文件 URL
    4. GitHub 仓库页面（自动转换为 ZIP 下载）

    标准 Skill 文件夹结构：
      skill-name/
        SKILL.md          # 技能定义（必须）
        *.py              # 脚本（可选）
        requirements.txt  # 依赖（可选）

    Args:
        url: Skill 的下载地址（ZIP 压缩包、GitHub 仓库、或 .md 文件）
        skill_name: 技能名称。为空则从 URL 自动提取。

    Returns:
        安装结果说明（含安装路径和文件列表）
    """
    # 验证 URL 协议是否合法（只支持 HTTP 和 HTTPS）
    if not url.startswith(("http://", "https://")):
        return "错误: URL 必须以 http:// 或 https:// 开头"

    # 标准化 GitHub URL，将仓库页面转为 ZIP 下载链接
    url = _normalize_github_url(url)
    # 如果未指定技能名称，从 URL 自动提取
    if not skill_name:
        skill_name = _extract_skill_name(url)
    # 将技能名称中的非法字符替换为下划线，确保文件系统安全
    skill_name = re.sub(r"[^\w\-]", "_", skill_name)

    # 获取沙箱实例（安全隔离环境）
    from ..backends.sandbox_holder import get_sandbox
    sandbox = get_sandbox()

    try:
        # Step 1: 下载文件到内存。
        # 旧写法是 `httpx.get(follow_redirects=True)`：实测两级 302 就能从合法的 GitHub
        # 地址一路跳回 `http://127.0.0.1:27017/` 并拿到 200，而 httpx 的超时不累计、
        # 也没有体积上限（实测 73MB/s 的无限 chunked 流能吃进内存）。
        # 现在唯一的出口是 `safe_get`：逐跳过 `assert_public_url` + GitHub 四主机白名单 +
        # 只允许 80/443 + 传输上限。
        try:
            response = safe_get(
                url,
                max_bytes=MAX_DOWNLOAD_BYTES,
                timeout=30,
                headers={"User-Agent": "ERP-Agent/1.0 (Skill Installer)"},
                allowed_hosts=GITHUB_ALLOWED_HOSTS,
            )
        except SsrfBlocked as exc:
            # 白名单/逐跳校验拒绝时不重试也不解释"看起来差不多的写法"，
            # 否则这里会变成"哪种绕过能过"的探测器。
            return f"错误: 下载来源被安全策略拒绝（{exc}）"
        except ResponseTooLarge as exc:
            return f"错误: {exc}"
        except DisallowedContentType as exc:
            return f"错误: {exc}"
        # 检查 HTTP 响应状态码
        if response.status_code != 200:
            return f"下载失败: HTTP {response.status_code}"
        # 获取响应头中的 content-type
        content_type = response.headers.get("content-type", "")
        # 检查下载内容是否为空
        if len(response.content) == 0:
            return "错误: 下载内容为空"

        # 检查沙箱是否可用
        if sandbox is None:
            return "错误: 沙箱不可用，无法安全安装 Skill"

        # Step 2: 在 Python 中解压，获取文件映射
        # 在沙箱中创建临时目录用于验证
        sandbox_tmp = f"/tmp/_skill_install_{skill_name}"

        # 判断是否为压缩包格式
        if _is_archive(url, content_type):
            # 解压到内存字典（不合格归档在这里就整包抛错，一个字节都不落到沙箱）
            try:
                files_dict = _extract_archive_to_memory(response.content, url, content_type)
            except UnsafeArchive as exc:
                agent_logger.warning(f"Refused unsafe archive from {url}: {exc}")
                return f"错误: 归档不合格，安装取消（{exc}）"
        else:
            # 单文件（SKILL.md），直接保存为字节
            files_dict = {"SKILL.md": response.text.encode("utf-8")}

        # 如果没有提取到任何文件，清理沙箱临时目录并报错
        if not files_dict:
            sandbox.execute(f"rm -rf {shlex.quote(sandbox_tmp)} 2>/dev/null || true")
            return "错误: 压缩包中未找到有效文件"

        # 找到 SKILL.md 所在的目录前缀（用于剥离顶层目录）
        skill_prefix = ""
        for path in files_dict:
            if path.endswith("SKILL.md"):
                # 如果路径包含斜杠，取目录部分作为前缀
                parts = path.split("/")
                if len(parts) > 1:
                    skill_prefix = "/".join(parts[:-1]) + "/"
                break
        else:
            # 如果循环结束都没找到 SKILL.md
            sandbox.execute(f"rm -rf {shlex.quote(sandbox_tmp)} 2>/dev/null || true")
            return "错误: 未找到 SKILL.md，安装取消"

        # Step 3: 上传文件到沙箱验证
        sandbox.execute(f"mkdir -p {shlex.quote(f'{sandbox_tmp}/skill')}")
        for rel_path, content in files_dict.items():
            clean_path = rel_path[len(skill_prefix):] if rel_path.startswith(skill_prefix) else rel_path
            if not clean_path:
                continue
            # 键在解压阶段已过一次校验，这里**剥掉前缀后又校验一次**：
            # 剥的动作本身会改变路径形态，而落点用的是容器内的绝对路径拼接。
            if not is_safe_relative_path(clean_path):
                return f"错误: 归档成员名越界: {rel_path!r}，安装取消"
            sandbox.write_file(f"{sandbox_tmp}/skill/{clean_path}", content)

        # Step 4: 在沙箱中验证文件完整性
        valid, err_msg, sandbox_files = _validate_skill_in_sandbox(sandbox, skill_name, f"{sandbox_tmp}/skill")
        if not valid:
            # 验证失败，清理沙箱临时文件
            sandbox.execute(f"rm -rf {shlex.quote(sandbox_tmp)}")
            return f"沙箱验证失败: {err_msg}（已清理沙箱临时文件，未影响宿主机）"

        # Step 5: 验证通过 → 从沙箱复制到宿主机 + 沙箱正式目录
        sandbox_verify_dir = f"{sandbox_tmp}/skill"
        host_skills_dir = Path(SKILLS_DIR)
        host_skills_dir.mkdir(parents=True, exist_ok=True)
        host_target = host_skills_dir / skill_name

        installed = _install_from_sandbox_to_host(sandbox, sandbox_verify_dir, host_target, sandbox_files)

        # 同步写入当前用户的正式目录；恢复器也使用同一 /skills/custom/<name>/ 协议。
        for rel in installed:
            remote_target = f"/skills/custom/{skill_name}/{rel}"
            try:
                sandbox.write_file(remote_target, sandbox.read_file_bytes(f"{sandbox_verify_dir}/{rel}"))
            except Exception as e:
                agent_logger.warning(f"Failed to write to sandbox skills dir: {e}")

        # 落到用户级 Store 后，容器被重建或服务重启仍可恢复同一套文件。
        persisted_count = _persist_installed_skill(
            sandbox=sandbox,
            sandbox_skill_dir=sandbox_verify_dir,
            skill_name=skill_name,
            files=installed,
            source_url=url,
        )

        # 安装依赖（在沙箱内执行 pip install -r requirements.txt）
        _install_dependencies(host_target)

        # 清理沙箱临时文件（释放临时空间）
        sandbox.execute(f"rm -rf {shlex.quote(sandbox_tmp)}")

        # 记录安装日志
        agent_logger.info(
            f"Skill installed (sandbox-verified): {skill_name} ({len(installed)} files)"
        )
        # 返回成功信息，包含技能名称、路径、文件数量和列表
        file_listing = "\n".join(f"  - {file_name}" for file_name in installed[:20])
        truncated_hint = (
            f"\n  ... 共 {len(installed)} 个文件" if len(installed) > 20 else ""
        )
        persisted_hint = (
            f"已持久化: {persisted_count} 个文件（当前用户）\n"
            if persisted_count
            else ""
        )
        return (
            f"✅ Skill 安装成功！（沙箱安全验证通过）\n"
            f"名称: {skill_name}\n"
            f"路径: {host_target}\n"
            f"文件数: {len(installed)}\n"
            f"{persisted_hint}"
            f"文件列表:\n{file_listing}{truncated_hint}\n"
            f"来源: {url}\n\n"
            "该 Skill 已通过沙箱安全验证，现已安装到正式环境。"
        )

    except httpx.TimeoutException:
        # 处理下载超时异常
        return f"下载超时: {url}"
    except Exception as e:
        # 处理其他所有异常，记录错误日志
        agent_logger.error(f"install_skill error: {e}")
        # 尝试清理沙箱临时文件
        if sandbox:
            try:
                sandbox.execute(
                    f"rm -rf {shlex.quote(f'/tmp/_skill_install_{skill_name}')} 2>/dev/null || true"
                )
            except Exception:
                pass
        return f"安装失败: {str(e)}"


def _normalize_github_url(url: str) -> str:
    """将 GitHub 仓库页面 URL 自动转换为 ZIP 下载链接"""
    # 匹配 GitHub 仓库 URL 的正则表达式
    # 格式: https://github.com/owner/repo 或 https://github.com/owner/repo/tree/branch[/path...]
    # 注意 group(3) 后面的路径部分必须是**可选**的（(?:/.*)?）：
    # 旧写法把它写成必选，导致 /tree/<branch> 这种"只给分支不给子目录"的形态整体匹配不上，
    # group(3) 为 None，分支被静默丢弃并回落到 main —— 用户要的分支装成了默认分支。
    # 分支名取 tree/ 后的第一段（ref 里含斜杠的仓库属少数，宁可装错回落也不猜整段路径）。
    match = re.match(
        r"https?://github\.com/([^/]+)/([^/]+)(?:/tree/([^/]+)(?:/.*)?)?",
        url,
    )
    if match:
        # 提取所有者、仓库名和分支
        owner, repo = match.group(1), match.group(2)
        branch = match.group(3) or "main"  # 默认使用 main 分支
        # 如果 URL 本身不是压缩包链接，转换为 ZIP 下载链接
        if not url.endswith((".zip", ".tar.gz", ".tgz")):
            return f"https://github.com/{owner}/{repo}/archive/refs/heads/{branch}.zip"
    return url  # 不是 GitHub 仓库 URL，原样返回


def _extract_skill_name(url: str) -> str:
    """从 URL 提取 skill 名称"""
    # 去掉查询参数（?后面的部分）
    path_part = url.split("?")[0].rstrip("/")

    # 如果是 GitHub 仓库，提取仓库名
    match = re.search(r"github\.com/[^/]+/([^/]+)", path_part)
    if match:
        return match.group(1).replace(".git", "")  # 移除 .git 后缀

    # 否则取路径的最后一部分作为文件名
    filename = path_part.split("/")[-1]
    # 移除常见的压缩包和文档扩展名
    name = re.sub(r"\.(zip|tar\.gz|tgz|md|txt|markdown)$", "", filename, flags=re.IGNORECASE)
    # 如果提取的名称为空，使用默认值
    return name or "downloaded_skill"


def _is_archive(url: str, content_type: str) -> bool:
    """判断响应**该不该**按归档处理（真正的格式判定在 `_extract_archive_to_memory` 里按字节签名做）。

    一处行为变更（用户 2026-10-24 确认）：`application/octet-stream` 不再自动算压缩包。
    实测旧写法 `_is_archive(url, "application/octet-stream") is True` —— 而 octet-stream 是
    "我不知道这是什么"的默认值，把它当归档等于"任何服务器说不清类型时我们都能装"。
    现在只有 URL 路径以显式压缩扩展名结尾才算。实测这不影响合法来源：
    GitHub 的 archive 响应回的是 `application/zip`，不是 octet-stream。
    """
    # 定义压缩包的扩展名列表
    archive_extensions = (".zip", ".tar.gz", ".tgz", ".tar.bz2", ".tar")
    # 定义压缩包的 MIME 类型列表（**不含 octet-stream**）
    archive_types = (
        "application/zip",
        "application/x-zip-compressed",
        "application/gzip",
        "application/x-gzip",
        "application/x-tar",
        "application/x-bzip2",
    )

    # 如果 URL 以压缩包扩展名结尾，判定为压缩包
    if any(url.lower().endswith(ext) for ext in archive_extensions):
        return True
    # 如果 content-type 匹配显式压缩包类型
    if any(t in content_type for t in archive_types):
        # 但是要排除 .md 或 .txt 单文件的情况（避免误判）
        if ".md" in url.lower() or ".txt" in url.lower():
            return False
        return True
    return False


def _install_dependencies(skill_dir: Path):
    """安装 Skill 的 Python 依赖（优先在沙箱内安装，不回退到宿主机）"""
    # 检查 requirements.txt 是否存在
    req_file = skill_dir / "requirements.txt"
    if not req_file.exists():
        return

    # 尝试在沙箱内安装依赖
    try:
        from ..backends.sandbox_holder import get_sandbox
        sandbox = get_sandbox()
        if sandbox is not None:
            # 读取 requirements.txt 内容
            req_content = req_file.read_text(encoding="utf-8")
            # 将内容写入沙箱临时文件
            sandbox_req = f"/workspace/requirements_{skill_dir.name}.txt"
            sandbox.write_file(sandbox_req, req_content)
            # 安全容器的根目录为只读，依赖统一落到可写工作区。
            result = sandbox.execute(
                "mkdir -p /workspace/python-packages && "
                "python3 -m pip install --no-cache-dir "
                "--target /workspace/python-packages "
                f"-r {shlex.quote(sandbox_req)} -q",
                timeout=120,
            )
            # 清理沙箱临时文件
            sandbox.execute(f"rm -f {shlex.quote(sandbox_req)}")
            if result.exit_code == 0:
                agent_logger.info(f"Skill dependencies installed in sandbox from {req_file}")
            else:
                agent_logger.warning(f"Sandbox dependency install failed: {result.output[:200]}")
            return
    except Exception as e:
        agent_logger.warning(f"Sandbox dependency install error: {e}")

    # 如果沙箱不可用，仅记录警告，不在宿主机安装依赖
    # 这样做是为了保持宿主机环境清洁，依赖会在沙箱准备好时安装
    agent_logger.warning(
        f"Sandbox unavailable, skipping dependency installation for {req_file}. "
        "Dependencies will be installed when sandbox is ready."
    )
