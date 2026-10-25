"""沙箱加固传参与静默降级守卫（P6 决策三，`docs/AUTH_DESIGN.md` 10.1.6 / 10.2 / 10.4 S6）。

起因是一条**真实事故**而不是假想：`sandbox_setup.py` 旧代码把 seccomp 档案的
**文件路径**当成 profile 内容传给 Docker，daemon 解析失败返回 500
（宿主日志里那句 `Decoding seccomp profile failed: invalid character 'C'` 的 `'C'`
就是 `C:\\Users\\...` 的首字符），紧接着旧代码在 `except Exception` 里**改建一台
没有任何防护的容器并照常返回**。三个在跑的 warm 沙箱实测就是这么来的：
`ReadonlyRootfs=false`、无 `CapDrop`、无 `SecurityOpt`、无 `PidsLimit`、`Memory=0`、
容器内 uid 0 且 `/` 可写。

这个模块钉两件事：

1. **传进去的必须是档案内容**（能被 `json.loads` 还原），不是路径；同一批 kwargs 里
   那六层防护也一并钉住 —— seccomp 修好了但 `read_only` 被删同样等于没加固。
2. **加固失败是一次可见的失败，且没有降级出口**：抛 `SandboxHardeningError`，
   不建第二台容器。曾经存在过一个 `SANDBOX_ALLOW_BASIC_FALLBACK=1` 开关，
   现已整体删除（含读它的 helper 和 except 里的 basic 分支）——
   安全沙箱不该留全局后门，需要更弱的容器只能在调用点显式构造 `SandboxConfig`。

全部离线：用假 docker client 捕获 `containers.run` 的 kwargs，
不创建、不停、不删任何真实容器（本机常驻着别人的在制工作）。
真实加固容器的落地结果由 `.tmp/` 下一次性脚本实测，数字记进 10.8。
"""
from __future__ import annotations

import inspect
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import docker

from src.agent.backends import sandbox_setup as ss
from src.agent.backends.sandbox_setup import SandboxConfig, SandboxHardeningError

_BUILTIN_PROFILE = Path(ss._BUILTIN_SECCOMP)

# 复刻宿主日志里那条真实报错的形状（Docker daemon 的原话）。
_REAL_FAILURE = RuntimeError(
    '500 Server Error for http+docker://localnpipe/v1.54/containers/zz/start: '
    "Internal Server Error (\"Decoding seccomp profile failed: invalid character 'C' "
    'looking for beginning of value"))'
)


class _FakeContainer:
    def __init__(self, cid: str):
        self.id = cid

    def stop(self, timeout=None):
        return None

    def remove(self, force=False):
        return None


class _FakeClient:
    """只实现 `create_secure_sandbox` 用到的接口，并把每次 run 的 kwargs 记下来。"""

    def __init__(self, calls, fail_on_hardened=False):
        self.calls = calls
        self.closed = False
        self._fail_on_hardened = fail_on_hardened
        self.containers = _FakeContainers(self)

    def close(self):
        self.closed = True


class _FakeContainers:
    def __init__(self, client):
        self._client = client

    def get(self, name):
        raise docker.errors.NotFound(f"no such container: {name}")

    def run(self, **kwargs):
        self._client.calls.append(kwargs)
        if self._client._fail_on_hardened and "security_opt" in kwargs:
            # 只有带安全参数的那次才失败：basic 那次不带，正好复现"降级后看起来成功了"。
            # 先记录再抛 —— 真实 Docker 也是这样：create 成功、start 才 500，
            # 容器对象确实被建出来过（这正是本函数要清理它的原因）。
            raise _REAL_FAILURE
        return _FakeContainer(f"fake{len(self._client.calls):04d}")


def _create(client, config, logger=None):
    """调用真函数，但把"连上新容器"之后的动作截掉（不碰真实 Docker）。"""
    logger = logger if logger is not None else mock.Mock()
    with (
        mock.patch.object(ss.docker, "from_env", return_value=client),
        mock.patch.object(ss, "CustomOpenSandbox") as sandbox_cls,
        mock.patch.object(ss, "_init_runtimes"),
        mock.patch.object(ss, "sandbox_logger", logger),
    ):
        return ss.create_secure_sandbox(config), sandbox_cls, logger


class TestSeccompProfileIsContent(unittest.TestCase):
    """S6-①：`security_opt` 里的 `seccomp=` 后面必须是档案内容，不是路径。"""

    def test_security_opt_carries_profile_content(self):
        calls = []
        _create(_FakeClient(calls), SandboxConfig(name="zz-offline-probe"))

        self.assertEqual(len(calls), 1, "只该建一次容器；出现第二次说明发生了降级")
        opts = calls[0]["security_opt"]
        seccomp_opts = [o for o in opts if o.startswith("seccomp=")]
        self.assertEqual(len(seccomp_opts), 1, f"security_opt 里没有且只有一条 seccomp：{opts}")

        payload = seccomp_opts[0][len("seccomp="):]
        with self.subTest(rule="能被 json.loads 还原"):
            parsed = json.loads(payload)
            self.assertIsInstance(parsed, dict)
            self.assertIn("defaultAction", parsed)
        with self.subTest(rule="内容等于档案文件，不是路径字符串"):
            self.assertEqual(payload, _BUILTIN_PROFILE.read_text(encoding="utf-8"))
        with self.subTest(rule="不含 Windows 盘符路径"):
            self.assertNotIn("\\Users", payload)
            self.assertNotIn("seccomp.json", payload)

    def test_no_new_privileges_and_seccomp_coexist(self):
        calls = []
        _create(_FakeClient(calls), SandboxConfig(name="zz-offline-probe"))
        self.assertIn("no-new-privileges:true", calls[0]["security_opt"])

    def test_other_hardening_kwargs_present(self):
        calls = []
        _create(_FakeClient(calls), SandboxConfig(name="zz-offline-probe"))
        kwargs = calls[0]
        for key, expected in (
            ("read_only", True),
            ("pids_limit", 256),
            ("cap_drop", ["ALL"]),
            ("mem_limit", "512m"),
        ):
            with self.subTest(kwarg=key):
                self.assertEqual(kwargs.get(key), expected)
        with self.subTest(kwarg="tmpfs"):
            self.assertEqual(
                sorted(kwargs["tmpfs"]), ["/skills", "/tmp", "/workspace"],
                "只读根之下这三个可写挂载点是技能同步与依赖安装的前提，少一个都会当场失败",
            )
        with self.subTest(kwarg="nano_cpus"):
            self.assertEqual(kwargs.get("nano_cpus"), int(1.0 * 1e9))


class TestProfileValidation(unittest.TestCase):
    """档案本身有问题时，在**碰 Docker 之前**就得失败。"""

    def test_missing_profile_raises_before_docker(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = SandboxConfig(name="zz-offline-probe",
                                   seccomp_path=str(Path(tmp) / "absent.json"))
            with mock.patch.object(ss.docker, "from_env") as from_env:
                with self.assertRaises(SandboxHardeningError) as ctx:
                    ss.create_secure_sandbox(config)
                from_env.assert_not_called()
            self.assertIn("不存在", str(ctx.exception))

    def test_malformed_profile_raises(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bad.json"
            path.write_text('{"defaultAction": ', encoding="utf-8")  # 截断的 JSON
            with mock.patch.object(ss.docker, "from_env") as from_env:
                with self.assertRaises(SandboxHardeningError) as ctx:
                    ss.create_secure_sandbox(SandboxConfig(name="zz-offline-probe",
                                                            seccomp_path=str(path)))
                from_env.assert_not_called()
            self.assertIn("合法 JSON", str(ctx.exception))

    def test_profile_without_default_action_raises(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "shape.json"
            path.write_text('{"syscalls": []}', encoding="utf-8")
            with mock.patch.object(ss.docker, "from_env"):
                with self.assertRaises(SandboxHardeningError) as ctx:
                    ss.create_secure_sandbox(SandboxConfig(name="zz-offline-probe",
                                                            seccomp_path=str(path)))
            self.assertIn("defaultAction", str(ctx.exception))

    def test_use_seccomp_false_is_an_explicit_choice(self):
        """关掉 seccomp 必须是显式的：此时 security_opt 只剩 no-new-privileges。"""
        calls = []
        _create(_FakeClient(calls), SandboxConfig(name="zz-offline-probe", use_seccomp=False))
        self.assertEqual(calls[0]["security_opt"], ["no-new-privileges:true"])
        self.assertTrue(calls[0]["read_only"], "关掉 seccomp 不该连带把别的防护一起带走")


class TestBuiltinProfileArtifact(unittest.TestCase):
    """档案是随仓库分发的静态文件；坏了就是全量部署失败 —— 单独钉一条。"""

    def test_builtin_profile_shape(self):
        parsed = json.loads(_BUILTIN_PROFILE.read_text(encoding="utf-8"))
        self.assertEqual(parsed["defaultAction"], "SCMP_ACT_ERRNO")
        allow_groups = [g for g in parsed["syscalls"] if g.get("action") == "SCMP_ACT_ALLOW"]
        self.assertTrue(
            any(len(g.get("names", [])) > 100 for g in allow_groups),
            "白名单退化到只剩几个头等系统调用，容器里的 python 起不来",
        )

    def test_builtin_profile_can_boot_glibc(self):
        """P6 实测出来的两条必需项，缺一个容器 `start` 就 127 退出。

        真机二分（`.tmp/zz_p6_seccomp_bisect.py`）：
          - 只读根 + tmpfs + cap_drop + 资源上限、不带自定义 seccomp → running；
          - 带上旧档案（3 个 architectures）→ `exited(127)`，日志
            `Fatal glibc error: Cannot allocate TLS block`；
          - 只留 x86_64 也一样 127 —— 所以锅在**档案内容**，不在架构声明。
        `arch_prctl` 是 x86-64 glibc 初始化 TLS 要用的（缺它连 `sleep` 都起不来），
        `ioctl` 是 python `isatty`/pip/git 要用的。补这两个之后 14 项实测全过
        （多线程、子进程、pip 装到 PIP_TARGET、tar/zipfile、根只读仍然生效、
        `unshare` 仍然被拦），见 10.8。
        """
        parsed = json.loads(_BUILTIN_PROFILE.read_text(encoding="utf-8"))
        allowed: set[str] = set()
        for group in parsed["syscalls"]:
            if group.get("action") == "SCMP_ACT_ALLOW":
                allowed.update(group.get("names", []))
        for required in ("arch_prctl", "ioctl"):
            with self.subTest(syscall=required):
                self.assertIn(
                    required, allowed,
                    f"seccomp 白名单缺 {required} —— 容器会在 start 阶段以 127 退出，"
                    f"而这条失败如果被静默降级吞掉，就等于整套加固不存在",
                )


class TestNoSilentFallback(unittest.TestCase):
    """S6-②：加固失败必须是一次可见的失败，而且没有降级出口。"""

    def test_raises_and_does_not_build_unhardened_container(self):
        calls = []
        client = _FakeClient(calls, fail_on_hardened=True)
        with self.assertRaises(SandboxHardeningError) as ctx:
            _create(client, SandboxConfig(name="zz-offline-probe"))
        self.assertEqual(len(calls), 1, "降级又建了一次容器 —— 那次没有任何安全参数")
        with self.subTest(rule="原始 Docker 报错要能在异常里看到"):
            self.assertIn("Decoding seccomp profile failed", str(ctx.exception))
        with self.subTest(rule="客户端被关闭，不泄漏连接"):
            self.assertTrue(client.closed)

    def test_switch_is_gone_and_env_var_cannot_reopen_it(self):
        """降级后门整体拆除：`SANDBOX_ALLOW_BASIC_FALLBACK` 不再被任何代码读取。

        这条取代原先的 `test_switch_helper_defaults_off` 与
        `test_explicit_switch_creates_container_but_logs_error`。那两个用例是在
        **给开关画形状**（默认关 / 设成 1 就放行并记 UNHARDENED），开关本身被删之后
        它们继续存在就等于用测试代码给后门续签 —— 用户口径：删了变红说明测试写错了，
        改测试。现在的期望反过来了：**设成任何 truthy 值也必须硬失败**。
        """
        self.assertFalse(
            hasattr(ss, "_basic_fallback_allowed"),
            "读开关的 helper 又回来了 —— 全局开关让'裸奔'变成运维可随手拨动的状态",
        )
        for value in ("1", "true", "YES", " True "):
            calls = []
            logger = mock.Mock()
            with self.subTest(value=value):
                with mock.patch.dict(os.environ, {"SANDBOX_ALLOW_BASIC_FALLBACK": value}):
                    with self.assertRaises(SandboxHardeningError) as ctx:
                        _create(_FakeClient(calls, fail_on_hardened=True),
                                SandboxConfig(name="zz-offline-probe"), logger=logger)
                self.assertEqual(
                    len(calls), 1,
                    "出现第二次 run = 降级分支还活着，只是不再看开关",
                )
                self.assertFalse(
                    logger.error.called,
                    "不存在'降级并记 ERROR'这条路径了：失败就是失败，不是一台可用的容器",
                )
                with self.subTest(rule="原始 Docker 报错仍然带得出来"):
                    self.assertIn("Decoding seccomp profile failed", str(ctx.exception))

    def test_create_secure_sandbox_has_one_creation_call_site(self):
        """结构性守卫：函数体里只有一处 `containers.run`，且不读环境变量。

        行为用例能证明"当前这次没降级"，证明不了"没有第二条分支"。旧代码那次的形状
        就是 try 里建加固容器、except 里再建一台 basic —— 两处调用点。把这条钉成
        结构约束，将来想加回降级分支必须先改这条测试，改测试就是一次显式的决定。
        """
        src = inspect.getsource(ss.create_secure_sandbox)
        self.assertEqual(
            src.count("client.containers.run("), 1,
            "多出来的那处 run 只会出现在'失败后再建一台没防护的'分支里",
        )
        self.assertNotIn(
            "os.environ", src,
            "函数体内不再读环境变量（注意不是搜 'environ'：那个注入容器的 environment 字典是另一回事）",
        )
        self.assertNotIn("getenv", src)


if __name__ == "__main__":
    unittest.main()
