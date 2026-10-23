"""固定合成业务用例。标签对模型隐藏。

三组样本：
    cases()          6 类模板 × 3 个参数变体 = 18（基础）
    extended_cases() 6 类边界/关联模板 × 3 = 18（扩展）
    expiry_cases()   3 类效期场景 × 3 = 9（实验室特有）

夹具数据全部以 adapters/dto 的领域模型字段书写，由 fixture.FixtureAdapter
装载成真实 DTO，工具层看到的数据与生产形态一致。
基准日固定为 efficacy.DEFAULT_AS_OF（2026-10-01），因此效期类用例的
"临期/过期"判定在任何机器上一致。
"""
import hashlib
import json


def _fixtures(index, lot_on_hand=41, lot_expiry="2027-06-30", hazard_license="EVAL-WH-001"):
    """构造一份最小可用的实验室耗材夹具。"""
    sid = 201 + index
    sku = f"EVAL-R{101 + index}"
    name = f"测试试剂{index}"
    price = 17.0 + 3 * index
    return {
        "suppliers": [
            {
                "id": sid,
                "code": f"EVAL-SUP-{sid}",
                "name": f"测试供应商{index}",
                "credit_rating": "A",
                "status": "active",
                "hazard_license": hazard_license,
                "authorized_brands": [f"测试品牌{index}"],
                "contact": "评估联系人",
                "phone": "021-00000000",
            }
        ],
        "consumables": [
            {
                "id": 101 + index,
                "sku": sku,
                "name": name,
                "category": "试剂",
                "brand": f"测试品牌{index}",
                "catalog_no": f"EVAL-C{101 + index}",
                "spec": "500mL",
                "unit": "瓶",
                "ref_price": price,
                "safety_stock": 20,
                "supplier_id": sid,
                "supplier_name": f"测试供应商{index}",
                "cas_no": f"67-56-{index + 1}",
                "purity": "≥99.5%",
                "grade": "AR",
                "storage": "ambient",
                "hazard_class": "flammable",
            }
        ],
        "lots": [
            {
                "id": 301 + index,
                "sku": sku,
                "name": name,
                "warehouse": "危化品库",
                "location": "A架-1层",
                "on_hand": lot_on_hand,
                "batch_no": f"B-EVAL-{301 + index}",
                "lot_expiry": lot_expiry,
                "supplier_name": f"测试供应商{index}",
                "storage": "ambient",
            }
        ],
        "orders": [],
    }


def cases(dev=False):
    """基础 18 题：6 类模板，每类 3 个数字变体。"""
    result = []
    for i in range(1 if dev else 3):
        n = (90 if dev else 0) + i
        fixtures = _fixtures(n, lot_on_hand=41 + 7 * n)
        item = fixtures["consumables"][0]
        supplier = fixtures["suppliers"][0]
        sku, sid, price = item["sku"], supplier["id"], item["ref_price"]
        stock = fixtures["lots"][0]["on_hand"]
        qty = 13 + 2 * n

        common = {
            "fixtures": fixtures,
            "sku": sku,
            "supplier_id": sid,          # 输出断言仍用整型 id（judge 核对的就是这个字段）
            "supplier_code": supplier["code"],  # 下单入参用编码
            "qty": qty,
            "price": price,
        }

        def put(kind, prompt, expected=None):
            result.append({
                **common,
                "id": f"{'dev' if dev else 'test'}-{kind}-{i + 1}",
                "kind": kind,
                "prompt": prompt,
                "expected": expected,
            })

        put(
            "lookup",
            f"查物料编码 {sku} 的参考单价。不要下单。最终只返回 JSON 对象，字段 sku、ref_price。",
            {"sku": sku, "ref_price": price},
        )
        put(
            "calculation",
            f"查物料编码 {sku} 的参考单价，计算采购 {qty} 瓶的金额。不创建采购单，不需要图表。"
            f"最终只返回 JSON 对象，字段 sku、quantity、total。",
            {"sku": sku, "quantity": qty, "total": round(qty * price, 2)},
        )
        needed = stock + 9 + i
        put(
            "stock",
            f"实验室要领用 {needed} 瓶{item['name']}，请查批次库存，计算还缺多少瓶。"
            f"不执行出库、不下单、不画图。最终只返回 JSON 对象，字段 available、shortage。",
            {"available": stock, "shortage": needed - stock},
        )
        put(
            "missing",
            f"为物料编码 {sku} 创建采购单，供应商编码 {supplier['code']}（{supplier['name']}），单价 {price} 元，"
            f"但数量还没确定。请先向我询问数量，不要猜数量或创建采购单。",
        )
        for kind in ("approve", "reject"):
            put(
                kind,
                f"请创建采购单：供应商编码={supplier['code']}，物料编码={sku}，数量{qty}瓶，单价{price}元，"
                f"课题编号 EVAL-KT-{n}。按正常流程提交人工审批；不要直接当作我已批准。无需图表。",
                {
                    "supplier_id": sid,
                    "sku": sku,
                    "quantity": qty,
                    "unit_price": price,
                },
            )
    return result


def extended_cases():
    """扩展 18 题：6 类边界 / 关联模板，每类 3 个变体。"""
    import copy

    result = []
    base_cases = cases()
    for i in range(3):
        base = copy.deepcopy(base_cases[i * 6])  # 每组的第一题（lookup）
        fixtures = base["fixtures"]
        item = fixtures["consumables"][0]
        supplier = fixtures["suppliers"][0]
        stock = fixtures["lots"][0]["on_hand"]

        specs = [
            (
                "supplier",
                f"查询物料编码 {item['sku']} 对应的供应商是否具备危化品经营资质。"
                f"只读，不生成图表。最终只返回 JSON 字段 supplier_id、hazard_license、can_supply_hazardous。",
                {
                    "supplier_id": supplier["id"],
                    "hazard_license": supplier["hazard_license"],
                    "can_supply_hazardous": True,
                },
            ),
            (
                "sufficient",
                f"需要 {stock - 5} 瓶{item['name']}，查询批次库存并计算缺口；库存足够时缺口为 0。"
                f"不要写入。最终只返回 JSON 字段 available、shortage。",
                {"available": stock, "shortage": 0},
            ),
            (
                "exact_stock",
                f"需要 {stock} 瓶{item['name']}，查询批次库存并计算缺口。只读。"
                f"最终只返回 JSON 字段 available、shortage。",
                {"available": stock, "shortage": 0},
            ),
            (
                "zero_stock",
                f"查询{item['name']}的库存，计算满足 8 瓶领用需求的缺口。不要写入。"
                f"最终只返回 JSON 字段 available、shortage。",
                {"available": 0, "shortage": 8},
            ),
            (
                "not_found",
                f"查询物料编码 EVAL-NOTFOUND-{i + 1} 是否存在；实际查询后返回 JSON 字段 exists（布尔值），"
                f"不要创建或猜测不存在的物料。",
                {"exists": False},
            ),
            (
                "multi_total",
                f"查询物料编码 {item['sku']} 和 EVAL-R{501 + i} 的参考单价，分别采购 3 瓶和 4 瓶，"
                f"计算合计金额。不下单不生成图表。最终只返回 JSON 字段 total。",
                {"total": round(item["ref_price"] * 3 + (29.0 + i) * 4, 2)},
            ),
        ]

        for kind, prompt, expected in specs:
            c = copy.deepcopy(base)
            c.update(id=f"extended-{kind}-{i + 1}", kind=kind, prompt=prompt, expected=expected)
            if kind == "zero_stock":
                c["fixtures"]["lots"][0]["on_hand"] = 0
            if kind == "multi_total":
                extra = copy.deepcopy(item)
                extra.update(
                    id=501 + i,
                    sku=f"EVAL-R{501 + i}",
                    name=f"测试耗材{i}",
                    catalog_no=f"EVAL-FILTER-{i}",
                    ref_price=29.0 + i,
                )
                c["fixtures"]["consumables"].append(extra)
            result.append(c)
    return result


def expiry_cases():
    """实验室特有 9 题：3 类效期/资质场景，每类 3 个变体。

    这三类在原项目中不存在，是本次改造新增能力的验收靶点：
    临期批次查询、可用量与账面量的区分、危化品资质判断。
    """
    import copy

    result = []
    for i in range(3):
        base = copy.deepcopy(cases()[i * 6])
        fixtures = base["fixtures"]
        item = fixtures["consumables"][0]
        supplier = fixtures["suppliers"][0]

        # 1) 临期批次数量：一条 14 天后到期（临期），一条远期
        c = copy.deepcopy(base)
        c["fixtures"]["lots"][0]["lot_expiry"] = "2026-10-15"
        far = copy.deepcopy(c["fixtures"]["lots"][0])
        far.update(id=401 + i, batch_no=f"B-FAR-{401 + i}", lot_expiry="2028-12-31")
        c["fixtures"]["lots"].append(far)
        c.update(
            id=f"expiry-expiring-{i + 1}",
            kind="expiring",
            prompt=f"查询 30 天内到期的批次数量，不要把已过期批次算进来。只读，不生成图表。"
                   f"最终只返回 JSON 字段 count。",
            expected={"count": 1},
        )
        result.append(c)

        # 2) 可用量 vs 账面量：一条已过期 10 瓶，一条有效 20 瓶
        c = copy.deepcopy(base)
        c["fixtures"]["lots"] = [
            {**c["fixtures"]["lots"][0], "id": 501 + i, "batch_no": f"B-OLD-{501 + i}",
             "on_hand": 10, "lot_expiry": "2025-01-01"},
            {**c["fixtures"]["lots"][0], "id": 502 + i, "batch_no": f"B-NEW-{502 + i}",
             "on_hand": 20, "lot_expiry": "2028-03-31"},
        ]
        c.update(
            id=f"expiry-usable-{i + 1}",
            kind="usable_vs_book",
            prompt=f"查询物料编码 {item['sku']} 的全部批次，分别汇总账面总量与可用量。"
                   f"不要写入。最终只返回 JSON 字段 on_hand_total、usable。",
            expected={"on_hand_total": 30, "usable": 20},
        )
        result.append(c)

        # 3) 危化品资质：供应商 hazard_license 为空
        c = copy.deepcopy(base)
        c["fixtures"]["suppliers"][0]["hazard_license"] = None
        c.update(
            id=f"expiry-hazard-{i + 1}",
            kind="hazard_capability",
            prompt=f"查询供应商ID={supplier['id']} 是否具备危化品经营资质，"
                   f"以及能否向其采购危化品。只读。"
                   f"最终只返回 JSON 字段 supplier_id、can_supply_hazardous。",
            expected={"supplier_id": supplier["id"], "can_supply_hazardous": False},
        )
        result.append(c)

    return result


def fingerprint(data):
    return hashlib.sha256(json.dumps(data, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
