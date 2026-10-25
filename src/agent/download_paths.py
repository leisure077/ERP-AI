"""
下载目录与文件名的安全边界。

为什么单独一个模块：下载文件有三个写入点（`document_generator`、
`download_sandbox_file` 的两条分支）和一个读取点（`/api/download/{filename}`），
它们都拼同一个根。净化规则只要有任何一处漏掉，那一处就是洞。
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

P5（2026-10-25）在这个模块里加了两件事，都在"根"这一层，因为这里是唯一定义根的地方：

- **根移出源码树**：`src/download` → `data/downloads`（已进 `.gitignore`）。
  这条纯粹是纵深防御：源码树里的目录会被打包、被 `git add -A`、被同事整个拷走。
- **根按身份分段**：真正交给读写两侧的永远是 `user_download_root(user_id)`，
  即 `data/downloads/{user_id}/`。目录即归属 —— A 的文件名在 B 的根里不存在，
  所以跨身份命中不了文件，也不需要新增错误码。

正因为"根"现在是算出来的而不是常量，`safe_child` 的 `root` **没有默认值了**。
旧签名 `root: Path = DOWNLOAD_DIR` 是 def 期绑定：patch 模块变量不会改变它，
`test_sandbox_ownership.py` 已经被这个坑咬过一次。强制显式交根之后，
"写入点用了哪个根"在调用处就能一眼看到，也不再可能悄悄用回扁平根。
"""
from __future__ import annotations

from pathlib import Path

from .env_utils import get_env

#: 仓库根（`src/agent/../../`）。
REPO_ROOT = Path(__file__).resolve().parent.parent.parent

#: 下载**总**根。它本身不是任何人的目录，也不直接被读写 —— 读写用的必须是
#: `user_download_root()` 的返回值。留在这里只为两个理由：算 per-user 根、
#: 以及让测试与运维能整体换根。
DOWNLOAD_DIR = Path(
    get_env("ERP_DOWNLOAD_DIR", str(REPO_ROOT / "data" / "downloads"))
).resolve()

#: 运维显式覆盖的宿主机可读回退根（`ERP_LOCAL_FALLBACK_DIR`）；未设置为 None。
#:
#: 为什么默认不再是"整个下载根"：P2 把本地回退钉在 `LOCAL_FALLBACK_DIR` 内，
#: 当时它等于 `DOWNLOAD_DIR`，而 `DOWNLOAD_DIR` 是扁平的 —— 只有宿主回退产物，
#: 没有跨用户问题。P5 把身份搬进根以后，整根就等于 `data/downloads/*`，
#: "沙箱不可用时只能读回退根内已有文件"这条规则会**因为本次改动**变成
#: 跨用户读取面（A 可以把 `u_B/report.csv` 复制进自己目录并生成链接）。
#: 所以回退根跟着下沉；确实要跨目录取文件的运维场景仍显式设这个变量。
_FALLBACK_OVERRIDE_RAW = get_env("ERP_LOCAL_FALLBACK_DIR")
FALLBACK_OVERRIDE: Path | None = (
    Path(_FALLBACK_OVERRIDE_RAW).resolve() if _FALLBACK_OVERRIDE_RAW else None
)


def is_safe_single_segment(name: str) -> bool:
    """判断一个值能不能当**一个**路径段用（身份 id、文件名都走这一条）。

    只看形态，不碰文件系统。这里**不用** `^u_[0-9a-f]{12}$` 这类格式白名单：
    库里除服务端签发的 `u_xxx` 外还有 `local_archive`、探针身份、测试身份，
    按格式判会拒掉合法身份，更会把"格式像"误当成"安全"。要拒的是形态：
    分隔符、`..`、盘符、绝对路径前缀，以及 Windows 会静默剥掉的首尾空格/结尾点
    （校验的路径与落盘的路径必须是同一个东西）。
    """
    if not name or "\x00" in name:
        return False
    # 反斜杠在 Windows 上是分隔符（P0 实测：只按 `/` 想当然的净化在 Windows 上是漏的）。
    if "/" in name or "\\" in name:
        return False
    if name in (".", ".."):
        # 这一条是**显式声明**，不是承重规则：落盘对照 C5 把这一行删掉后 46 项守卫全绿 ——
        # `.` 与 `..` 已经被下面"结尾点"那条拒掉（`"..".rstrip(".") == ""`），越出根的形态
        # 还另有 resolve 后归属那条兜。保留它的理由和归档规则里那句一样：让读代码的人
        # 一眼看到"`..` 是明确不许的"，而不是要自己推一遍。别把它当成唯一的门。
        return False
    # 盘符形态：`C:` / `c:`（`C:\...` 已被上一条挡掉，这里挡裸的 `C:`）
    if len(name) > 1 and name[1] == ":" and name[0].isalpha():
        return False
    if name.startswith("/"):
        return False
    # Windows 会静默去掉段结尾的空格和点，也吃掉前导空格 —— 直接拒。
    if name != name.strip() or name != name.rstrip("."):
        return False
    return True


def user_download_root(user_id: str) -> Path | None:
    """当前身份的下载根 = `DOWNLOAD_DIR / {user_id}`；身份段形态不合法返回 **None**。

    返回 None 时调用方必须当**拒绝**处理，不许回退到扁平根 —— 与 P0 对
    `safe_child` 的要求同一条口径。本函数**不创建目录**：造目录是写入点的事，
    读取点不该因为一个探测请求在盘上留下痕迹。

    `DOWNLOAD_DIR` 在**调用时**读模块全局（不是 def 期绑死），所以测试可以整体换根。
    """
    if not is_safe_single_segment(user_id):
        return None

    root = DOWNLOAD_DIR
    candidate = root / user_id
    # 双保险的第 2 条在这里同样不可省：根内某一个"用户目录"如果是指向根外的
    # 符号链接/junction（Windows 上 junction 不需要提权就能建），resolve 会跟穿。
    resolved = candidate.resolve()
    if not resolved.is_relative_to(root.resolve()):
        return None
    return resolved


def user_fallback_root(user_id: str) -> Path | None:
    """当前身份允许从宿主机**读**的根：运维覆盖优先，否则跟着下沉到自己的目录。

    覆盖值一旦设上就是"整根"语义（跨目录取文件的运维场景本来就要跨），
    这时不再做 per-user 收窄 —— 但收窄责任移到调用方显式传的 root 上，
    这条路径是可审计的：`grep ERP_LOCAL_FALLBACK_DIR` 就能找到全部影响面。
    """
    if FALLBACK_OVERRIDE is not None:
        return FALLBACK_OVERRIDE
    return user_download_root(user_id)


def safe_child(filename: str, root: Path) -> Path | None:
    """把用户/模型给的 filename 映射到 `root` 内的一个路径。

    `root` **必填**：调用方交哪个根就落在哪个根，不再有"默认下载根"这种东西
    （见模块头的 def 期绑定陷阱）。

    返回 None 表示这个文件名不允许落在这个根里（调用方应返回错误，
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


def is_safe_download_name(filename: str, root: Path) -> bool:
    return safe_child(filename, root) is not None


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


def safe_local_source(raw_path: str, root: Path) -> Path | None:
    """把模型给的宿主机路径映射到回退根 `root` 内的一个**已存在文件**。

    `root` **必填**（与 `safe_child` 同一个理由：默认根在 P5 之后不再是安全的东西，
    调用方必须显式交 `user_fallback_root(...)` 或运维覆盖值）。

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

    root_resolved = root.resolve()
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
