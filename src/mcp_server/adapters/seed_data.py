"""
实验室耗材种子数据集。

生成原则
--------
1. **完全确定性**：使用固定随机种子与固定基准日 DATA_AS_OF，任何机器、
   任何时间运行都得到逐字节一致的数据。这是业务评测可复现的前提。
   注：正因如此，临期判定默认以 DATA_AS_OF 为"今天"，而不是系统当天。
2. **领域合理**：价格区间、品牌结构、危化品分类、存储条件均贴近真实
   实验室采购场景，便于演示比价、效期巡检、危化品管控三类能力。
3. **刻意制造边界样本**：数据集中包含已过期批次、临期批次、开瓶超期批次、
   低于安全库存的 SKU、无危化品资质的供应商——这些是规则引擎与巡检的
   验证素材，也是评测用例的靶点。

规模：30 家供应商 / 50 个基础条目 × 3 品牌 = 150 个 SKU / 约 380 个批次 / 45 张采购单。
"""
from __future__ import annotations

import random
from datetime import date, timedelta
from typing import Any, Dict, List, Tuple

from .dto import (
    Consumable,
    HazardClass,
    OrderLine,
    OrderStatus,
    PurchaseOrder,
    StockLot,
    Storage,
    Supplier,
    SupplierStatus,
)
from .efficacy import DEFAULT_AS_OF

SEED = 20261020

# 品牌系数：进口品牌溢价，国产价格较低。用于生成同条目不同品牌的价差。
IMPORT_FACTOR = 1.25
DOMESTIC_FACTOR = 0.72

CATEGORY_CODE = {"试剂": "R", "耗材": "S", "防护用品": "P", "仪器配件": "I"}

# --------------------------------------------------------------------------
# 供应商种子（名称 / 品牌简称 / 是否国产品牌 / 代理品牌）
# --------------------------------------------------------------------------

SUPPLIER_SEEDS: List[Tuple[str, str, bool, List[str]]] = [
    ("赛默飞世尔科技（中国）有限公司", "Thermo Fisher", False, ["Thermo Fisher", "Invitrogen", "Gibco"]),
    ("默克化工技术（上海）有限公司", "Sigma-Aldrich", False, ["Sigma-Aldrich", "Merck", "Supelco"]),
    ("思拓凡生物科技（中国）有限公司", "Cytiva", False, ["Cytiva", "GE Healthcare", "Whatman"]),
    ("伯乐生命医学产品（上海）有限公司", "Bio-Rad", False, ["Bio-Rad", "Hercules"]),
    ("凯杰企业管理（上海）有限公司", "Qiagen", False, ["Qiagen", "Operon"]),
    ("安捷伦科技（中国）有限公司", "Agilent", False, ["Agilent", "Varian"]),
    ("沃特世科技（上海）有限公司", "Waters", False, ["Waters", "XBridge"]),
    ("岛津企业管理（中国）有限公司", "Shimadzu", False, ["Shimadzu", "GL Sciences"]),
    ("珀金埃尔默仪器（上海）有限公司", "PerkinElmer", False, ["PerkinElmer", "Nexcelom"]),
    ("艾本德（上海）国际贸易有限公司", "Eppendorf", False, ["Eppendorf", "Eppendorf Bio"]),
    ("康宁生命科学（吴江）有限公司", "Corning", False, ["Corning", "Costar", "Axygen"]),
    ("富士胶片（中国）投资有限公司", "FUJIFILM Wako", False, ["FUJIFILM Wako", "Wako"]),
    ("东京化成工业株式会社上海代表处", "TCI", False, ["TCI", "Tokyo Chemical"]),
    ("阿法埃莎（中国）化学有限公司", "Alfa Aesar", False, ["Alfa Aesar", "Thermo Scientific"]),
    ("爱览化工（上海）有限公司", "Acros", False, ["Acros Organics", "Fisher"]),
    ("纽英伦生物技术（北京）有限公司", "NEB", False, ["NEB", "New England Biolabs"]),
    ("普洛麦格（北京）生物技术有限公司", "Promega", False, ["Promega", "Maxwell"]),
    ("艾博抗（上海）贸易有限公司", "Abcam", False, ["Abcam", "Exalpha"]),
    ("国药集团化学试剂有限公司", "国药沪试", True, ["国药沪试", "沪试", "SCRC"]),
    ("上海阿拉丁生化科技股份有限公司", "阿拉丁", True, ["阿拉丁", "Aladdin"]),
    ("上海麦克林生化科技股份有限公司", "麦克林", True, ["麦克林", "Macklin"]),
    ("上海毕得医药科技股份有限公司", "毕得", True, ["毕得", "Bidepharm"]),
    ("安耐吉化学技术（上海）有限公司", "安耐吉", True, ["安耐吉", "Energy Chemical"]),
    ("百灵威科技有限公司", "百灵威", True, ["百灵威", "J&K Scientific"]),
    ("北京伊诺凯科技有限公司", "伊诺凯", True, ["伊诺凯", "Innochem"]),
    ("生工生物工程（上海）股份有限公司", "生工", True, ["生工", "Sangon Biotech"]),
    ("上海碧云天生物技术有限公司", "碧云天", True, ["碧云天", "Beyotime"]),
    ("北京索莱宝科技有限公司", "索莱宝", True, ["索莱宝", "Solarbio"]),
    ("陶素生化科技有限公司", "陶素", True, ["陶素", "TargetMol"]),
    ("上海泰坦科技股份有限公司", "泰坦", True, ["泰坦", "Adamas", "Greagent"]),
]

# --------------------------------------------------------------------------
# 条目种子
# (名称, 分类, CAS号, 规格, 单位, 纯度, 级别, 存储条件, 危化品分类, 参考价)
# --------------------------------------------------------------------------

ITEM_SEEDS: List[Tuple[str, str, str, str, str, str, str, str, str, float]] = [
    ("甲醇", "试剂", "67-56-1", "500mL", "瓶", "≥99.5%", "色谱纯", Storage.AMBIENT, HazardClass.FLAMMABLE, 68.0),
    ("乙腈", "试剂", "75-05-8", "500mL", "瓶", "≥99.9%", "色谱纯", Storage.AMBIENT, HazardClass.FLAMMABLE, 128.0),
    ("无水乙醇", "试剂", "64-17-5", "500mL", "瓶", "≥99.7%", "AR", Storage.AMBIENT, HazardClass.FLAMMABLE, 32.0),
    ("异丙醇", "试剂", "67-63-0", "500mL", "瓶", "≥99.7%", "色谱纯", Storage.AMBIENT, HazardClass.FLAMMABLE, 78.0),
    ("盐酸", "试剂", "7647-01-0", "500mL", "瓶", "37%", "AR", Storage.AMBIENT, HazardClass.CORROSIVE, 28.0),
    ("硫酸", "试剂", "7664-93-9", "500mL", "瓶", "98%", "GR", Storage.AMBIENT, HazardClass.CORROSIVE, 35.0),
    ("氢氧化钠", "试剂", "1310-73-2", "500g", "瓶", "≥96%", "AR", Storage.AMBIENT, HazardClass.CORROSIVE, 26.0),
    ("氯化钠", "试剂", "7647-14-5", "500g", "瓶", "≥99.5%", "AR", Storage.AMBIENT, "", 22.0),
    ("Tris 碱", "试剂", "77-86-1", "500g", "瓶", "≥99.9%", "分子生物学级", Storage.AMBIENT, "", 145.0),
    ("EDTA 二钠", "试剂", "6381-92-6", "250g", "瓶", "≥99%", "AR", Storage.AMBIENT, "", 58.0),
    ("十二烷基硫酸钠 SDS", "试剂", "151-21-3", "250g", "瓶", "≥99%", "电泳级", Storage.AMBIENT, "", 86.0),
    ("琼脂糖", "试剂", "9012-36-6", "100g", "瓶", "", "分子生物学级", Storage.AMBIENT, "", 380.0),
    ("丙烯酰胺", "试剂", "79-06-1", "100g", "瓶", "≥99%", "电泳级", Storage.AMBIENT, HazardClass.TOXIC, 210.0),
    ("三氯甲烷", "试剂", "67-66-3", "500mL", "瓶", "≥99%", "AR", Storage.AMBIENT, HazardClass.TOXIC, 96.0),
    ("二甲基亚砜 DMSO", "试剂", "67-68-5", "100mL", "瓶", "≥99.9%", "细胞培养级", Storage.AMBIENT, "", 158.0),
    ("DMEM 高糖培养基", "试剂", "", "500mL", "瓶", "", "细胞培养级", Storage.CHILLED, "", 168.0),
    ("胎牛血清 FBS", "试剂", "", "500mL", "瓶", "", "细胞培养级", Storage.FROZEN, "", 3200.0),
    ("胰蛋白酶 0.25%", "试剂", "", "100mL", "瓶", "", "细胞培养级", Storage.FROZEN, "", 88.0),
    ("青链霉素双抗", "试剂", "", "100mL", "瓶", "", "细胞培养级", Storage.FROZEN, "", 120.0),
    ("PBS 磷酸盐缓冲液", "试剂", "", "500mL", "瓶", "", "细胞培养级", Storage.AMBIENT, "", 45.0),
    ("Taq DNA 聚合酶", "试剂", "", "500U", "支", "", "分子生物学级", Storage.FROZEN, "", 680.0),
    ("dNTP 混合液 10mM", "试剂", "", "1mL", "支", "", "分子生物学级", Storage.FROZEN, "", 320.0),
    ("TRIzol 试剂", "试剂", "", "100mL", "瓶", "", "分子生物学级", Storage.CHILLED, HazardClass.TOXIC, 780.0),
    ("牛血清白蛋白 BSA", "试剂", "9048-46-8", "100g", "瓶", "≥98%", "分子生物学级", Storage.CHILLED, "", 420.0),
    ("逆转录酶 M-MLV", "试剂", "", "10000U", "支", "", "分子生物学级", Storage.ULTRA, "", 1580.0),
    ("RNase 抑制剂", "试剂", "", "2500U", "支", "", "分子生物学级", Storage.ULTRA, "", 980.0),
    ("SYBR Green 荧光染料", "试剂", "", "1mL", "支", "", "分子生物学级", Storage.ULTRA, "", 1250.0),
    ("蛋白酶抑制剂 Cocktail", "试剂", "", "1mL", "支", "", "分子生物学级", Storage.ULTRA, "", 890.0),
    ("离心管 1.5mL", "耗材", "", "500支/包", "包", "", "无菌", Storage.AMBIENT, "", 45.0),
    ("离心管 15mL", "耗材", "", "100支/包", "包", "", "无菌", Storage.AMBIENT, "", 68.0),
    ("离心管 50mL", "耗材", "", "50支/包", "包", "", "无菌", Storage.AMBIENT, "", 52.0),
    ("PCR 八连管", "耗材", "", "125条/盒", "盒", "", "无菌无酶", Storage.AMBIENT, "", 180.0),
    ("96 孔 PCR 板", "耗材", "", "50块/盒", "盒", "", "无菌无酶", Storage.AMBIENT, "", 620.0),
    ("细胞培养皿 100mm", "耗材", "", "20个/包", "包", "", "无菌", Storage.AMBIENT, "", 95.0),
    ("移液器吸头 10μL", "耗材", "", "1000支/包", "包", "", "无菌无酶", Storage.AMBIENT, "", 88.0),
    ("移液器吸头 200μL", "耗材", "", "1000支/包", "包", "", "无菌无酶", Storage.AMBIENT, "", 92.0),
    ("移液器吸头 1000μL", "耗材", "", "500支/包", "包", "", "无菌无酶", Storage.AMBIENT, "", 76.0),
    ("冻存管 2mL", "耗材", "", "500支/包", "包", "", "无菌", Storage.AMBIENT, "", 145.0),
    ("血清移液管 10mL", "耗材", "", "50支/包", "包", "", "无菌", Storage.AMBIENT, "", 118.0),
    ("针头式过滤器 0.22μm", "耗材", "", "100个/盒", "盒", "", "无菌", Storage.AMBIENT, "", 320.0),
    ("载玻片", "耗材", "", "50片/盒", "盒", "", "免洗", Storage.AMBIENT, "", 38.0),
    ("Parafilm 封口膜", "耗材", "", "1卷", "卷", "", "", Storage.AMBIENT, "", 128.0),
    ("丁腈手套", "防护用品", "", "100只/盒", "盒", "", "", Storage.AMBIENT, "", 68.0),
    ("一次性医用口罩", "防护用品", "", "50只/盒", "盒", "", "", Storage.AMBIENT, "", 28.0),
    ("护目镜", "防护用品", "", "1副", "副", "", "防飞溅", Storage.AMBIENT, "", 45.0),
    ("实验服", "防护用品", "", "1件", "件", "", "纯棉", Storage.AMBIENT, "", 78.0),
    ("防毒面具滤盒", "防护用品", "", "1个", "个", "", "防有机气体", Storage.AMBIENT, "", 156.0),
    ("C18 色谱柱 250×4.6mm", "仪器配件", "", "1支", "支", "", "5μm", Storage.AMBIENT, "", 2800.0),
    ("进样瓶 2mL", "仪器配件", "", "100个/盒", "盒", "", "棕色", Storage.AMBIENT, "", 210.0),
    ("蠕动泵管", "仪器配件", "", "1根", "根", "", "", Storage.AMBIENT, "", 340.0),
]

WAREHOUSE_BY_STORAGE = {
    Storage.AMBIENT: "常温库",
    Storage.CHILLED: "4℃冷库",
    Storage.FROZEN: "-20℃冰箱",
    Storage.ULTRA: "-80℃冰箱",
}

PROJECT_CODES = [
    "KT-2026-014",
    "KT-2026-027",
    "KT-2026-035",
    "KT-2026-042",
    "KT-2026-058",
    "KT-2026-063",
]

FUNDING_SOURCES = [
    "国家自然科学基金",
    "国家重点研发计划",
    "校企合作项目",
    "校基本科研业务费",
    "省部级重点实验室开放课题",
]

CREDIT_CYCLE = ["A", "B", "A", "C", "B", "A", "D"]


def _fmt(base: date, offset: int) -> str:
    return (base + timedelta(days=offset)).strftime("%Y-%m-%d")


def build_dataset() -> Dict[str, Any]:
    """构建完整数据集。纯函数：相同输入恒定输出。"""
    rng = random.Random(SEED)
    as_of = date.fromisoformat(DEFAULT_AS_OF)

    # ---------------- 供应商 ----------------
    suppliers: List[Supplier] = []
    for idx, (name, brand, domestic, brands) in enumerate(SUPPLIER_SEEDS, start=1):
        # 约三分之一的供应商没有危化品经营许可证 —— 规则引擎的关键靶点
        has_license = idx % 3 != 1
        suppliers.append(
            Supplier(
                id=idx,
                code=f"SUP{idx:03d}",
                name=name,
                contact=f"联系人{idx:02d}",
                phone=f"021-{60000000 + idx * 1371:08d}",
                email=f"sales{idx:02d}@supplier.example.com",
                address=f"上海市浦东新区科苑路{idx * 7 + 100}号",
                credit_rating=CREDIT_CYCLE[idx % len(CREDIT_CYCLE)],
                status=SupplierStatus.ACTIVE if idx % 17 != 0 else SupplierStatus.INACTIVE,
                hazard_license=f"沪WH安经字〔{2019 + idx % 6}〕{1000 + idx * 7:06d}" if has_license else None,
                authorized_brands=brands,
            )
        )

    # ---------------- 耗材条目：每个基础条目生成 3 个品牌变体 ----------------
    consumables: List[Consumable] = []
    item_seq_by_cat: Dict[str, int] = {}
    cid = 0

    for i, (name, category, cas, spec, unit, purity, grade, storage, hazard, price) in enumerate(ITEM_SEEDS):
        cat_code = CATEGORY_CODE[category]
        item_seq_by_cat[cat_code] = item_seq_by_cat.get(cat_code, 0) + 1
        item_seq = item_seq_by_cat[cat_code]

        # 确定性选取 3 个互不重复的品牌（混合进口与国产，天然形成价差）
        picked: List[int] = []
        cursor = i
        while len(picked) < 3:
            candidate = (cursor * 7 + len(picked) * 13 + 3) % len(suppliers)
            if candidate not in picked:
                picked.append(candidate)
            cursor += 1

        for brand_idx in picked:
            cid += 1
            supplier = suppliers[brand_idx]
            factor = DOMESTIC_FACTOR if _is_domestic(brand_idx) else IMPORT_FACTOR
            unit_price = round(price * factor * (0.94 + 0.12 * rng.random()), 2)

            consumables.append(
                Consumable(
                    id=cid,
                    sku=f"{cat_code}{item_seq:02d}{brand_idx:02d}",
                    name=name,
                    category=category,
                    brand=supplier.authorized_brands[0],
                    catalog_no=f"{supplier.authorized_brands[0].upper().replace(' ', '')[:6]}{7000 + item_seq * 13 + brand_idx}",
                    spec=spec,
                    unit=unit,
                    ref_price=unit_price,
                    # 安全库存刻意压低：真实实验室里低于安全库存的通常是少数
                    # （约 15~20%），预警清单才有信号价值。
                    safety_stock=int(6 + (item_seq * 11 + brand_idx * 7) % 28),
                    supplier_id=supplier.id,
                    supplier_name=supplier.name,
                    supplier_code=supplier.code,
                    cas_no=cas or None,
                    purity=purity or None,
                    grade=grade or None,
                    storage=storage,
                    hazard_class=hazard or None,
                )
            )

    # ---------------- 批次库存 ----------------
    lots: List[StockLot] = []
    lot_id = 0
    for c in consumables:
        warehouse = (
            "危化品库"
            if c.storage == Storage.AMBIENT and c.hazard_class
            else WAREHOUSE_BY_STORAGE[c.storage]
        )
        # 每个 SKU 2~4 个批次。批次数偏少时，一旦某 SKU 的批次全部过期，
        # 可用量会直接归零，导致预警清单虚高（实测 1~3 批次时达 28%）。
        for b in range(2 + (c.id % 3)):
            lot_id += 1
            roll = rng.random()

            if roll < 0.08:
                expiry_offset = -rng.randint(5, 240)  # 已过期
            elif roll < 0.20:
                expiry_offset = rng.randint(2, 29)  # 临期（30 天窗口内）
            else:
                expiry_offset = rng.randint(90, 900)  # 正常

            lot_expiry = _fmt(as_of, expiry_offset)

            opened_at = None
            opened_expiry = None
            # 约 22% 的批次已开瓶。开瓶效期 30~180 天，其中一部分已经超期，
            # 使开瓶超期样本约占全部批次的 10% —— 这是巡检的重点对象。
            if rng.random() < 0.22:
                opened_offset = -rng.randint(5, 150)
                opened_at = _fmt(as_of, opened_offset)
                opened_expiry = _fmt(as_of, opened_offset + rng.choice([30, 60, 90, 180]))

            shelf = chr(65 + (lot_id % 6))
            lots.append(
                StockLot(
                    id=lot_id,
                    sku=c.sku,
                    name=c.name,
                    warehouse=warehouse,
                    location=f"{warehouse}-{shelf}架-{1 + lot_id % 4}层",
                    on_hand=rng.choice([2, 6, 15, 28, 45, 80, 150, 260]),
                    batch_no=f"B{as_of.strftime('%Y%m%d')}{lot_id:04d}",
                    lot_expiry=lot_expiry,
                    supplier_name=c.supplier_name,
                    storage=c.storage,
                    opened_at=opened_at,
                    opened_expiry=opened_expiry,
                )
            )

    # ---------------- 采购单 ----------------
    orders: List[PurchaseOrder] = []
    status_pool = (
        [OrderStatus.DRAFT] * 4
        + [OrderStatus.PENDING] * 6
        + [OrderStatus.APPROVED] * 8
        + [OrderStatus.SHIPPED] * 6
        + [OrderStatus.RECEIVED] * 9
        + [OrderStatus.COMPLETED] * 9
        + [OrderStatus.CANCELLED] * 3
    )
    rng.shuffle(status_pool)

    for i in range(45):
        status = status_pool[i]
        supplier = suppliers[rng.randrange(len(suppliers))]
        created_offset = -rng.randint(1, 180)
        created_at = _fmt(as_of, created_offset)

        candidates = [c for c in consumables if c.supplier_id == supplier.id] or consumables
        line_count = rng.randint(1, 4)
        lines: List[OrderLine] = []
        for _ in range(line_count):
            item = candidates[rng.randrange(len(candidates))]
            lines.append(
                OrderLine(
                    sku=item.sku,
                    name=item.name,
                    quantity=rng.randint(1, 30),
                    unit_price=item.ref_price,
                )
            )

        total = round(sum(line.amount() for line in lines), 2)
        orders.append(
            PurchaseOrder(
                id=i + 1,
                order_no=f"PO{as_of.strftime('%Y')}{i + 1:04d}",
                supplier_id=supplier.id,
                supplier_name=supplier.name,
                supplier_code=supplier.code,
                lines=lines,
                total_amount=total,
                status=status,
                created_at=created_at,
                expected_date=_fmt(as_of, created_offset + rng.randint(7, 45)),
                project_code=PROJECT_CODES[i % len(PROJECT_CODES)],
                funding_source=FUNDING_SOURCES[i % len(FUNDING_SOURCES)],
                remark=None if i % 5 else "加急，课题结题前必须到货",
            )
        )

    return {
        "as_of": DEFAULT_AS_OF,
        "suppliers": suppliers,
        "consumables": consumables,
        "lots": lots,
        "orders": orders,
        "next_order_id": len(orders) + 1,
    }


def _is_domestic(brand_idx: int) -> bool:
    """按供应商序号判断是否国产品牌（种子表后半段为国产）。"""
    return brand_idx >= 18
