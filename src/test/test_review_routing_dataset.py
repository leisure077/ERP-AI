"""审查路由数据集的结构与冻结性检查。

重点不是跑模型，而是保证两件事：
1. v2（实验室耗材）与 v1 结构完全对齐，指标才可跨版本比较；
2. v1 一个字都没被改过 —— 它的哈希记在已发布的 paired-v1 manifest 里。
"""
import hashlib
import json
import unittest
from pathlib import Path

from evals.review_routing.dataset_v2 import REVIEW_V2, SKIP_V2, samples_v2

BASE = Path(__file__).resolve().parents[2] / "evals" / "review_routing"


def _sha(path: Path) -> str:
    """换行归一化后取哈希：同一份冻结数据不应因平台不同而哈希不同。"""
    return hashlib.sha256(path.read_bytes().replace(b"\r\n", b"\n")).hexdigest()


class DatasetV2StructureTests(unittest.TestCase):
    def setUp(self):
        self.samples = samples_v2()

    def test_counts_and_families(self):
        self.assertEqual(len(self.samples), 200)
        self.assertEqual(len(SKIP_V2), 25)
        self.assertEqual(len(REVIEW_V2), 25)
        families = {s["family"] for s in self.samples}
        self.assertEqual(len(families), 50)

    def test_four_variants_per_family(self):
        per_family = {}
        for s in self.samples:
            per_family[s["family"]] = per_family.get(s["family"], 0) + 1
        self.assertEqual(set(per_family.values()), {4})

    def test_split_matches_v1(self):
        """与 v1 相同：每组前 10 个族进 dev，其余进 test。"""
        dev = [s for s in self.samples if s["split"] == "dev"]
        test = [s for s in self.samples if s["split"] == "test"]
        self.assertEqual(len(dev), 80)
        self.assertEqual(len(test), 120)

    def test_labels_balance(self):
        labels = [s["label"] for s in self.samples]
        self.assertEqual(labels.count("skip"), 100)
        self.assertEqual(labels.count("review"), 100)

    def test_ids_unique_and_prefix_consistent(self):
        ids = [s["id"] for s in self.samples]
        self.assertEqual(len(set(ids)), 200)
        for s in self.samples:
            self.assertTrue(s["id"].startswith(s["label"] + "-"), s["id"])

    def test_pending_continue_has_pending_todo(self):
        rows = [s for s in self.samples if s["family"] == "pending_continue"]
        self.assertEqual(len(rows), 4)
        for row in rows:
            todos = row["state"]["todos"]
            self.assertTrue(todos)
            self.assertEqual(todos[0]["status"], "pending")

    def test_last_message_is_latest_utterance(self):
        for s in self.samples:
            self.assertTrue(s["state"]["messages"])
            self.assertEqual(s["state"]["messages"][-1]["role"], "human")

    def test_no_motorcycle_domain_leftovers(self):
        """v2 不应残留 v1 的行业词，否则说明只是复制粘贴。"""
        forbidden = ["零件", "摩托", "partId", "P100", "车床"]
        text = json.dumps(self.samples, ensure_ascii=False)
        for word in forbidden:
            self.assertNotIn(word, text, f"v2 仍含旧领域词 {word}")

    def test_lab_specific_families_present(self):
        families = {s["family"] for s in self.samples}
        for family in ("expiry_ambiguous", "hazard_license_check",
                       "batch_usable", "storage_condition", "safety_stock_gap"):
            self.assertIn(family, families)


class FrozenFileTests(unittest.TestCase):
    def test_v2_file_matches_generator(self):
        path = BASE / "dataset_v2.jsonl"
        self.assertTrue(path.exists(), "dataset_v2.jsonl 未生成")
        lines = path.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 200)
        self.assertEqual(
            [json.loads(line) for line in lines],
            samples_v2(),
            "dataset_v2.jsonl 与生成器不一致，说明有人手改过冻结数据集",
        )

    def test_v1_untouched(self):
        """v1 的哈希必须与已发布 paired-v1 manifest 记录的一致。"""
        manifest = json.loads((BASE / "results" / "paired-v1" / "manifest.json").read_text(encoding="utf-8"))
        recorded = manifest["dataset_sha256"]
        actual = _sha(BASE / "dataset_v1.jsonl")
        self.assertEqual(actual, recorded, "v1 冻结数据集被改动，已发布结果失去溯源")

    def test_v1_v2_differ(self):
        self.assertNotEqual(_sha(BASE / "dataset_v1.jsonl"), _sha(BASE / "dataset_v2.jsonl"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
