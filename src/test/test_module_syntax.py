"""冒烟守卫：仓库里**每个** .py 都要能被编译（不只是"被用例 import 到的那些"）。

为什么需要它：全量用例只覆盖 import 图可达的模块。某个没被任何用例 import 的文件
（离线脚本、备用适配器、一次性 job）如果语法坏了，632 项照样全绿——直到有人真去跑它。
这条守卫把"能不能编译"变成一次静态检查，代价是遍历目录 + `compile()`，约 1 秒。

为什么用 `compile(source, ...)` 而不是 `py_compile.compile(...)`：前者不落 `.pyc`，
后者会在源码树里写文件。守卫不该有副作用。

注意本守卫**只查语法**，不 import：import 会执行模块级代码（连 Docker、读 .env、起线程），
那属于别的用例的职责，也不该让一条冒烟检查变得又慢又脆。
"""
from __future__ import annotations

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

#: 要扫的根目录。`evals/` 也扫，因为它是"离线能跑但不在 src 里"的那一半。
ROOTS = ("src", "evals")


def compile_errors(root: Path) -> list[str]:
    """返回 `["文件:行号: 原因", ...]`；空列表表示全部通过。"""
    errors: list[str] = []
    for path in sorted(root.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        try:
            # 传 bytes 而不是 str：源码里的编码声明（`# -*- coding: ... -*-`）由
            # Python 自己处理，和真实导入时一致；先按 utf-8 解码会在别处误报。
            compile(path.read_bytes(), str(path), "exec")
        except SyntaxError as exc:
            errors.append(f"{path}:{exc.lineno}: {exc.msg}")
        except ValueError as exc:  # 编码声明自身非法等
            errors.append(f"{path}: <无法编译> {exc}")
    return errors


class TestRepositorySyntax(unittest.TestCase):
    def test_every_python_file_compiles(self):
        for name in ROOTS:
            with self.subTest(root=name):
                root = Path(__file__).resolve().parents[2] / name
                self.assertTrue(root.is_dir(), f"目录不存在：{root}")
                errors = compile_errors(root)
                self.assertEqual(
                    errors, [],
                    "以下文件编译不过（这类错误不会被 import 图覆盖）：\n  "
                    + "\n  ".join(errors),
                )

    def test_boundary_is_not_empty(self):
        """守卫本身也可能"什么都没扫到"——先钉住它确实看得见文件。

        没有这条，"0 个错误"可能只是因为 `rglob` 扫了个空目录（比如根路径拼错），
        那种绿比红更危险：它会让人以为检查过了。
        """
        root = Path(__file__).resolve().parents[2] / "src"
        self.assertGreater(len(list(root.rglob("*.py"))), 50)

    def test_reverse_control_a_broken_file_is_reported(self):
        """反向对照：真放一个坏文件进去，必须被报出来（带文件名与行号）。"""
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "good.py").write_text("x = 1\n", encoding="utf-8")
            bad = root / "zz_broken.py"
            bad.write_text("def f(:\n    pass\n", encoding="utf-8")

            errors = compile_errors(root)
            self.assertEqual(len(errors), 1, errors)
            self.assertIn("zz_broken.py", errors[0])
            self.assertIn(":1:", errors[0])

            # 同一目录下的好文件不许被牵连（否则守卫会变成"一个坏文件全仓红"）
            self.assertTrue((root / "good.py").exists())


if __name__ == "__main__":
    unittest.main()
