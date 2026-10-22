"""
ERPNextAdapter 整型 id 的稳定性测试。

背景：原实现用 ``abs(hash(name)) % 10**8`` 生成 id，而 Python 字符串哈希
**逐进程加盐**（受 PYTHONHASHSEED 影响）。后果是重启后同一单据算出新 id，
``get_order(id)`` 静默返回空——没有异常，只是"查不到"。

这类缺陷单进程内测不出来（同进程内 hash 值不变），必须跨进程验证。
本文件用两个不同的 PYTHONHASHSEED 各起一个子进程，比对同一批记录派生的 id。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import unittest
from pathlib import Path

from src.mcp_server.adapters.erpnext_adapter import ERPNextAdapter, stable_id

ROOT = Path(__file__).resolve().parents[2]

PROBE = """
import json
from src.mcp_server.adapters.erpnext_adapter import ERPNextAdapter

a = ERPNextAdapter.__new__(ERPNextAdapter)  # 不建 httpx client，只测映射
print(json.dumps({
    "supplier": a._to_supplier({"name": "SUP-001"}).id,
    "item": a._to_consumable({"item_code": "R0103"}).id,
    "order": a._to_order({"name": "PO0046"}).id,
    "lot": a._to_lot(
        {"item_code": "R0103", "warehouse": "4℃冷库"},
        {"name": "B202610010001"},
    ).id,
}))
"""


def _probe_with_seed(seed: str) -> dict:
    env = {**os.environ, "PYTHONHASHSEED": seed, "PYTHONIOENCODING": "utf-8"}
    out = subprocess.check_output(
        [sys.executable, "-c", PROBE], cwd=str(ROOT), env=env, text=True
    )
    return json.loads(out.strip().splitlines()[-1])


class CrossProcessStabilityTests(unittest.TestCase):
    def test_ids_identical_under_different_hash_seeds(self):
        """核心断言：换个哈希种子，同一批单据的 id 必须一模一样。

        用旧的 abs(hash(...)) 实现时，这里必然不相等。
        """
        first = _probe_with_seed("1")
        second = _probe_with_seed("2")
        self.assertEqual(first, second)

    def test_ids_are_not_the_old_truncated_range(self):
        """旧实现取模 1e8，值必然小于 1e8；新实现是 64 位，不应再落在这个区间。

        这条不是为了"值更大更好"，而是防止有人把实现改回取模而测试仍然通过。
        """
        ids = _probe_with_seed("0")
        for name, value in ids.items():
            self.assertIsInstance(value, int, name)
            self.assertGreaterEqual(value, 0, name)
            self.assertGreater(value, 10 ** 8, f"{name} 落回了旧的取模区间")


class DerivationTests(unittest.TestCase):
    def setUp(self):
        self.adapter = ERPNextAdapter.__new__(ERPNextAdapter)

    def test_same_input_same_id(self):
        self.assertEqual(
            stable_id("item", "R0103"),
            stable_id("item", "R0103"),
        )

    def test_entity_kind_disambiguates_same_name(self):
        """供应商和物料可能同名，前缀保证不会撞成一个 id。"""
        self.assertNotEqual(stable_id("item", "X"), stable_id("supplier", "X"))

    def test_relation_ids_match_across_entities(self):
        """订单/物料的 supplier_id 必须等于供应商自身的 id，否则筛选永远为空。"""
        supplier = self.adapter._to_supplier({"name": "阿拉丁"})
        order = self.adapter._to_order({"name": "PO1", "supplier": "阿拉丁"})
        item = self.adapter._to_consumable(
            {"item_code": "R1", "custom_default_supplier": "阿拉丁"}
        )

        self.assertEqual(order.supplier_id, supplier.id)
        self.assertEqual(item.supplier_id, supplier.id)

    def test_missing_supplier_link_is_zero(self):
        """没有供应关系时保持 0，不要伪造成某个真实 id。"""
        self.assertEqual(self.adapter._to_order({"name": "PO1"}).supplier_id, 0)
        self.assertEqual(self.adapter._to_consumable({"item_code": "R1"}).supplier_id, 0)

    def test_lot_id_depends_on_batch(self):
        base = {"item_code": "R0103", "warehouse": "4℃冷库"}
        a = self.adapter._to_lot(base, {"name": "B1"}).id
        b = self.adapter._to_lot(base, {"name": "B2"}).id
        self.assertNotEqual(a, b)

    def test_missing_fields_do_not_crash(self):
        """ERPNext 返回可能缺字段，映射不应抛异常。"""
        self.adapter._to_consumable({})
        self.adapter._to_order({})
        self.adapter._to_lot({}, None)


if __name__ == "__main__":
    unittest.main(verbosity=2)
