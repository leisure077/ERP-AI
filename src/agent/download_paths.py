"""
下载目录与文件名的安全边界。

为什么单独一个模块：下载文件有三个写入点（`document_generator`、
`download_sandbox_file` 的两条分支）和一个读取点（`/api/download/{filename}`），
它们都拼过同一个 `src/download` 根。净化规则只要有任何一处漏掉，那一处就是洞。
所以把"根目录"和"文件名能不能落在这个根里"收进唯一一处，其他地方只能调它。

规则是**两条并存的双保险**，缺一不可：

1. 形态检查 `Path(filename).name == filename`：一次性挡掉 `..`、`/`、`\\`、
   绝对路径以及各种编码变体（`%2f`、`%5c` 到这一层已经是真字符）。
2. 解析后归属检查 `resolve().is_relative_to(root)`：挡符号链接，以及未来有人
   改第 1 条时留下的残余形态。

单靠第 1 条不够，这不是假设：实测过 Starlette 的路径参数 `[^/]+` 会放
`%5c`（反斜杠）通过，而 Windows 把反斜杠当分隔符 —— 只按 `/` 想当然的净化
在 Windows 上是漏的。单靠第 2 条也不够，因为 resolve 之后的比较对
`a/../b` 这类形态可能恰好落在根内。
"""
from __future__ import annotations

from pathlib import Path

from .env_utils import get_env

# 与既有行为保持一致：三个写入点和读取点用的是同一个根。
DOWNLOAD_DIR = Path(__file__).resolve().parent.parent / "download"

# 本地回退（沙箱不可用时）唯一允许**读取**的根。
# 为什么要有这个根：`download_sandbox_file` 的入参 remote_path 是模型给的字符串，
# 旧实现拿到它就 `Path(remote_path).exists()` 然后 copy2 进下载目录 ——
# 于是一条 "/etc/passwd" 或 "../../.env" 就能把宿主机任意文件变成一个 HTTP 下载链接。
# 默认只在下载根内活动（覆盖 document_generator 落在宿主机的产物）；确实需要从
# 别的目录取文件时，由**运维**显式设 ERP_LOCAL_FALLBACK_DIR，而不是由模型挑路径。
LOCAL_FALLBACK_DIR = Path(get_env("ERP_LOCAL_FALLBACK_DIR", str(DOWNLOAD_DIR))).resolve()


def safe_child(filename: str, root: Path = DOWNLOAD_DIR) -> Path | None:
    """把用户/模型给的 filename 映射到 root 内的一个路径。

    返回 None 表示这个文件名不允许落在下载根里（调用方应返回错误，
    不要回退成"就用原路径"）。
    """
    if not filename:
        return None

    # 第 1 条：只接受一个纯文件名，不接受任何分隔符或绝对路径形态。
    candidate = Path(filename)
    if candidate.is_absolute() or candidate.name != filename:
        return None

    root_resolved = root.resolve()
    target = (root_resolved / filename).resolve()

    # 第 2 条：解析后必须仍在根内（顺带挡掉指向根外的符号链接）。
    if not target.is_relative_to(root_resolved):
        return None

    return target


def is_safe_download_name(filename: str) -> bool:
    return safe_child(filename) is not None


# 归档成员名允许的形态：POSIX 风格的相对路径，逐段非空、无 `..`、无盘符、无反斜杠。
# 为什么要单独一个多段变体：`safe_child` 的第 1 条规则是"只能是一个纯文件名"
# （`Path(x).name == x`），归档成员天然带目录（`repo-main/SKILL.md`），
# 用它判会全部拒掉；而"那就放松成不做形态检查"又会把 P0 实测到的反斜杠绕过放回来。
# 所以这里保留两条规则的精神，只是把第 1 条从"单段"改成"逐段检查"。
def is_safe_relative_path(name: str) -> bool:
    """判断一个（归档成员名之类的）相对路径是否可以接受。

    只看形态，不碰文件系统 —— 用于解压器里"键是否干净"的判定。
    """
    if not name or "\x00" in name:
        return False
    # 反斜杠在 Windows 上是分隔符：P0 已实测"只按 / 想当然"的净化在 Windows 上是漏的。
    # 归档成员名按规范本就该用 `/`，出现 `\` 一律当恶意形态处理。
    if "\\" in name:
        return False
    # 绝对路径与盘符形态（`/etc/passwd`、`C:/...`、`C:\...` 已被上一条挡掉）
    if name.startswith("/"):
        return False
    if len(name) > 1 and name[1] == ":" and name[0].isalpha():
        return False
    segments = name.split("/")
    for seg in segments:
        # 空段（`a//b`、`a/`）、`.`、`..` 全部拒绝：`.` 虽无害但会让"剥掉顶层目录"的
        # 下标算错，`..` 是 zip-slip 的正题。
        if seg in ("", ".", ".."):
            return False
        # Windows 会静默去掉路径段结尾的空格和点，导致"校验的路径"与"落盘的路径"不是
        # 同一个东西 —— 直接拒这种形态，比归一化更安全。
        if seg != seg.strip() or seg != seg.rstrip("."):
            return False
    return True


def safe_nested_child(name: str, root: Path) -> Path | None:
    """把多段相对路径映射到 root 内的一个路径；返回 None 表示**整条拒绝**。

    与 `safe_child` 同样是双保险：形态检查 + `resolve()` 后归属检查。
    归属检查不能省，因为它顺带挡掉"根内某段是指向根外的符号链接/junction"。
    """
    if not is_safe_relative_path(name):
        return None

    root_resolved = root.resolve()
    target = root_resolved.joinpath(*name.split("/")).resolve()
    if not target.is_relative_to(root_resolved):
        return None
    return target


def safe_local_source(raw_path: str, root: Path | None = None) -> Path | None:
    """把模型给的宿主机路径映射到回退根内的一个**已存在文件**。

    `root` 默认在**调用时**读模块变量 `LOCAL_FALLBACK_DIR`（不是定义时绑死），
    这样测试与运维可以在运行时换根，不必重新 import。

    与 `safe_child` 的分工不同：那个管的是"能不能落进下载目录"（写入），
    这个管的是"能不能从宿主机读出来"（读取）。读取的形态空间更大，所以规则更硬：

    1. 相对路径一律按回退根解释，不接受模型用相对形态猜目录结构；
    2. `resolve()` 之后必须仍在根内 —— 这一条同时挡 `..`、绝对路径越界，
       以及根内某个符号链接指向根外（Windows 上还有 junction，resolve 同样会跟穿）；
    3. 必须存在且是普通文件。

    返回 None 表示"不许读"。调用方要把它当**拒绝**处理，不要退回去读原路径。
    """
    if not raw_path:
        return None

    root_resolved = (root if root is not None else LOCAL_FALLBACK_DIR).resolve()
    candidate = Path(raw_path)
    resolved = (
        candidate.resolve()
        if candidate.is_absolute()
        else (root_resolved / candidate).resolve()
    )

    if not resolved.is_relative_to(root_resolved):
        return None
    if not resolved.is_file():
        return None
    return resolved
