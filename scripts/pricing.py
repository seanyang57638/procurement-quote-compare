"""Procurement cost rules. Amounts stay Decimal until workbook serialization."""
from collections import Counter, defaultdict
from copy import deepcopy
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from statistics import median
from unicodedata import normalize
from sizes import size_issue

ZERO = Decimal("0")
CENT = Decimal("0.01")
OK, REVIEW, EXCLUDED = "可比", "待复核", "不满足需求"
PRICE_FIELDS = {"tiers", "basis", "pack", "box_only", "moq", "tax", "tax_rate",
                "spec", "size", "sku", "unit", "currency"}
UPDATE_FIELDS = PRICE_FIELDS | {"freight", "weight_kg", "days", "destination",
                                "review_note", "price_confirmed", "extra_fee", "cold_chain", "shelf_days"}


def number(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        result = Decimal(str(value))
        return result if result.is_finite() else None
    except (InvalidOperation, ValueError):
        return None


def whole(value, minimum=1):
    n = number(value)
    return int(n) if n is not None and n >= minimum and n == n.to_integral_value() else None


def money(value):
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


def canonical(value):
    return "".join(normalize("NFKC", str(value or "")).casefold().split())


def by_id(records, key, label):
    if not isinstance(records, list):
        raise ValueError(f"{label}必须为数组")
    result = {}
    for row in records:
        if not isinstance(row, dict):
            raise ValueError(f"{label}行必须为对象")
        identifier = row.get(key)
        if not isinstance(identifier, str) or not identifier.strip() or identifier != identifier.strip() or identifier in result:
            raise ValueError(f"{label}编号缺失、含首尾空格或重复：{identifier!r}")
        result[identifier] = row
    return result


def apply_events(records, events):
    quotes = deepcopy(by_id(records, "id", "报价"))
    evidence = []
    for q in quotes.values():
        q["price_confirmed"] = False
        evidence.append((q["id"], q.get("sku"), q.get("supplier"), "原始报价", q.get("source"), q.get("raw")))
    if not isinstance(events, list):
        raise ValueError("补充答复必须为事件数组")
    for i, e in enumerate(events, 1):
        if not isinstance(e, dict) or e.get("id") not in quotes:
            raise ValueError(f"第 {i} 条补充答复未匹配到报价号")
        change = e.get("set")
        if not e.get("source") or not e.get("raw") or not isinstance(change, dict) or not change:
            raise ValueError(f"第 {i} 条补充需要来源、原文和更新字段")
        if set(change) - UPDATE_FIELDS or ("price_confirmed" in change and type(change["price_confirmed"]) is not bool):
            raise ValueError(f"第 {i} 条补充含无效字段或核价状态")
        q = quotes[e["id"]]
        if PRICE_FIELDS & change.keys():
            q["price_confirmed"] = False
        q.update(deepcopy(change))
        q["latest_source"] = e["source"]
        evidence.append((q["id"], q.get("sku"), q.get("supplier"), f"补充 {i}", e["source"], e["raw"]))
    return list(quotes.values()), evidence


def add_issue(row, field, reason, question, *, excluded=False):
    row["issues"].append({"field": field, "reason": reason, "question": question,
                          "kind": EXCLUDED if excluded else REVIEW})


def tariff(quote, actual, row):
    bands = quote.get("tiers")
    prices = {}
    if not isinstance(bands, list) or not bands:
        add_issue(row, "tiers", "缺少报价", "请给出单价、报价单位和适用数量。")
        return
    for band in bands:
        lower = whole(band.get("min")) if isinstance(band, dict) else None
        price = number(band.get("price")) if isinstance(band, dict) else None
        if lower is None or price is None or price <= 0 or lower in prices:
            add_issue(row, "tiers", "单价或阶梯无效", "请确认正数单价和各档唯一的起始数量。")
            return
        prices[lower] = price
    if actual is None:
        return
    eligible = [lower for lower in prices if lower <= actual]
    if not eligible:
        add_issue(row, "tiers", "实购量无适用报价", f"请提供 {actual} 个基本单位适用的全量报价。")
        return
    row["threshold"] = max(eligible)
    row["price"] = prices[row["threshold"]]


def shipping(quote, actual, pack, row):
    freight = quote.get("freight")
    if not isinstance(freight, dict):
        freight = {}
    mode = freight.get("mode")
    rate = number(freight.get("amount"))
    if mode == "包邮":
        if "amount" in freight and rate != ZERO:
            add_issue(row, "freight", "包邮与金额冲突", "请确认包邮是否还需附加费用。")
            return None
        return ZERO
    if mode not in ("整单", "每件", "每箱", "每公斤") or rate is None or rate < 0:
        add_issue(row, "freight", "运费待确认", "请报送达指定地址的含税运费及计费方式。")
        return None
    if mode == "每箱" and pack is None:
        if not any(x["field"] == "pack" for x in row["issues"]):
            add_issue(row, "pack", "运费换算缺箱规", "每个计费箱装多少基本单位？")
        return None
    weight = number(quote.get("weight_kg"))
    if mode == "每公斤" and (weight is None or weight <= 0):
        add_issue(row, "weight_kg", "缺计费重量", "每个基本单位的计费重量是多少千克？")
        return None
    if mode == "整单":
        return money(rate)
    if actual is None:
        return None
    if mode == "每件":
        return money(rate * actual)
    if mode == "每箱":
        return money(rate * ((actual + pack - 1) // pack))
    return money(rate * weight * actual)


def assess(q, item, doc):
    r = {k: None for k in ("actual", "extra", "threshold", "price", "gross_unit",
                            "goods", "ship", "fee", "total", "peer_median")}
    r.update(q=q, item=item, issues=[])
    ask = lambda key, why, question: add_issue(r, key, why, question)
    if not q.get("supplier"):
        ask("supplier", "缺供应商", "请确认报价主体。")
    if not q.get("source") or not q.get("raw"):
        ask("source", "报价证据不全", "请补原始报价、附件位置或消息编号。")
    if not item:
        ask("sku", "待匹配 SKU", "请确认该报价对应采购清单的哪一项。")
    if not q.get("spec") or (item and canonical(q["spec"]) != canonical(item["spec"])):
        expected = item["spec"] if item else "待匹配"
        ask("spec", "规格待核", f"采购要求 {expected}，实际报价 {q.get('spec') or '待补'}。请确认能否按原规格供货。")
    if item:
        size_problem = size_issue(item.get("size"), q.get("size"))
        if size_problem:
            ask("size", "尺寸或尺码待核", size_problem)
        if item.get("cold_chain") is True:
            if q.get("cold_chain") is False:
                add_issue(r, "cold_chain", "不支持冷链", "采购要求冷链运输。", excluded=True)
            elif q.get("cold_chain") is not True:
                ask("cold_chain", "冷链承诺待核", "请确认全程冷链配送条件。")
        shelf = item.get("min_shelf_days")
        if shelf is not None:
            offered_shelf = whole(q.get("shelf_days"), 0)
            if offered_shelf is None:
                ask("shelf_days", "到货余效待核", "请给出到货时保证的最短剩余保质期。")
            elif offered_shelf < shelf:
                add_issue(r, "shelf_days", "到货余效不足", f"只保证 {offered_shelf} 天，采购要求至少 {shelf} 天。", excluded=True)
    if not q.get("unit") or (item and canonical(q["unit"]) != canonical(item["unit"])):
        ask("unit", "基本单位待核", "请确认报价基本单位与需求数量之间的换算。")
    if canonical(q.get("destination")) != canonical(doc["destination"]):
        ask("destination", "适用收货地待核", "此报价和运费是否适用于本次收货地？")
    if canonical(q.get("currency")) != canonical(doc["currency"]):
        ask("currency", "币种待核", f"请提供 {doc['currency']} 口径报价或确认折算条件。")
    pack, moq = whole(q.get("pack")), whole(q.get("moq"))
    if q.get("basis") not in ("箱", "件"):
        ask("basis", "报价单位待核", "这是每箱价格还是每个基本单位的价格？")
    if (q.get("basis") == "箱" or q.get("box_only") is True) and pack is None:
        ask("pack", "箱规待确认", "请确认每箱基本单位数。")
    if type(q.get("box_only")) is not bool:
        ask("box_only", "整箱约束待核", "允许按基本单位拆零购买吗？")
    if moq is None:
        ask("moq", "起订量待核", "请以基本单位确认最低下单数量。")
    if item and moq and type(q.get("box_only")) is bool and (not q["box_only"] or pack):
        step = pack if q["box_only"] else 1
        r["actual"] = ((max(item["qty"], moq) + step - 1) // step) * step
        r["extra"] = r["actual"] - item["qty"]
        if r["extra"] and item.get("allow_overbuy") is not True:
            if item.get("allow_overbuy") is False:
                add_issue(r, "actual", "超出允许数量", f"实购 {r['actual']}，需求 {item['qty']}。需供应商接受拆零或降低起订量。", excluded=True)
            else:
                ask("actual", "超购权限待核", f"请采购方确认是否接受多买 {r['extra']} 个基本单位。")
    tariff(q, r["actual"], r)
    factor = None
    if q.get("tax") == "含税":
        factor = Decimal(1)
    elif q.get("tax") == "未税" and (rate := number(q.get("tax_rate"))) is not None and 0 <= rate <= 1:
        factor = Decimal(1) + rate
    else:
        ask("tax", "含税口径待核", "请确认报价是否含税，并提供未税报价适用的税率。")
    divisor = pack if q.get("basis") == "箱" else (1 if q.get("basis") == "件" else None)
    if r["price"] is not None and factor is not None and divisor:
        # Round the line amount after quantity conversion to retain fractional carton prices.
        gross_price = r["price"] * factor
        r["gross_unit"] = gross_price / divisor
        r["goods"] = money(gross_price * r["actual"] / divisor)
    r["ship"] = shipping(q, r["actual"], pack, r)
    days = whole(q.get("days"), 0)
    if days is None:
        ask("days", "到货交期待核", "付款后最晚几个自然日到货？")
    elif item and item.get("max_days") is not None and days > item["max_days"]:
        add_issue(r, "days", "超过到货上限", f"承诺 {days} 天，需求上限 {item['max_days']} 天。", excluded=True)
    if q.get("review_note"):
        ask("review_note", "其他商务条件待核", str(q["review_note"]))
    r["fee"] = ZERO
    if "extra_fee" in q:
        fee = q["extra_fee"] if isinstance(q["extra_fee"], dict) else {}
        value = number(fee.get("amount"))
        if not fee.get("name") or value is None or value < 0:
            r["fee"] = None
            ask("extra_fee", "附加费待核", "请确认附加费项目及每单含税金额。")
        else:
            r["fee"] = money(value)
    if all(r[k] is not None for k in ("goods","ship","fee")):
        r["total"] = r["goods"] + r["ship"] + r["fee"]
    return r


def classify_rows(rows, threshold):
    groups = defaultdict(list)
    counts = Counter((r["q"].get("sku"), canonical(r["q"].get("supplier"))) for r in rows)
    for r in rows:
        q = r["q"]
        groups[q.get("sku")].append(r)
        if q.get("supplier") and counts[q.get("sku"), canonical(q["supplier"])] > 1:
            add_issue(r, "supplier", "同一供应商重复报价", "请核实有效版本或确认各价格所属的数量档。")
    for group in groups.values():
        peers = [r for r in group if not r["issues"] and r["gross_unit"] is not None]
        if len(peers) < 3:
            continue
        benchmark = median(r["gross_unit"] for r in peers)
        for r in peers:
            r["peer_median"] = benchmark
            if abs(r["gross_unit"] - benchmark) > benchmark * threshold and not r["q"]["price_confirmed"]:
                question = (f"请复核报价单位和小数点。含税货价 {r['gross_unit']:.4f}，"
                            f"同规格中位数 {benchmark:.4f}，偏差超过 {threshold:.0%}。")
                add_issue(r, "price", "单价偏离同规格中位数", question)
    for r in rows:
        kinds = {x["kind"] for x in r["issues"]}
        r["status"] = EXCLUDED if EXCLUDED in kinds else REVIEW if kinds else OK
    return groups


def compare(doc, events=()):
    if not isinstance(doc, dict) or not all(isinstance(doc.get(k), str) and doc[k].strip()
                                           for k in ("currency", "destination")):
        raise ValueError("需求须给出目标币种和收货地")
    items = deepcopy(by_id(doc.get("items"), "sku", "需求"))
    if not items:
        raise ValueError("至少需要一个采购 SKU")
    for item in items.values():
        if not all(isinstance(item.get(k), str) and item[k].strip() for k in ("name", "spec", "unit")):
            raise ValueError(f"{item['sku']} 需要品名、必要规格和基本单位")
        item["qty"] = whole(item.get("qty"))
        if item["qty"] is None:
            raise ValueError(f"{item['sku']} 的需求量须为正整数")
        if item.get("allow_overbuy") is not None and type(item["allow_overbuy"]) is not bool:
            raise ValueError(f"{item['sku']} 的超购约束须为布尔值或 null")
        if item.get("min_shelf_days") is not None:
            item["min_shelf_days"] = whole(item["min_shelf_days"], 0)
            if item["min_shelf_days"] is None:
                raise ValueError(f"{item['sku']} 的到货余效下限须为非负整数")
        if item.get("max_days") is not None:
            item["max_days"] = whole(item["max_days"], 0)
            if item["max_days"] is None:
                raise ValueError(f"{item['sku']} 的到货上限须为非负整数")
    threshold = number(doc.get("outlier_pct", "0.30"))
    if threshold is None or threshold <= 0:
        raise ValueError("异常价阈值须为正数，例如 0.30")
    quotes, evidence = apply_events(doc.get("quotes"), list(events))
    rows = [assess(q, items.get(q.get("sku")), doc) for q in quotes]
    groups = classify_rows(rows, threshold)
    summary = []
    for sku, item in items.items():
        group = groups[sku]
        eligible = sorted((r for r in group if r["status"] == OK),
                          key=lambda r: (r["total"], r["q"]["supplier"], r["q"]["id"]))
        best = eligible[0]["total"] if eligible else None
        wins = [r for r in eligible if r["total"] == best]
        held = sum(r["status"] == REVIEW for r in group)
        if not group:
            verdict = "尚无报价"
        elif not eligible:
            verdict = "无可比报价"
        elif len(eligible) == 1:
            verdict = "仅一家可比"
        elif len(wins) > 1:
            verdict = "并列最低"
        else:
            verdict = "可比报价中最低"
        if held and eligible:
            verdict += "，另有待核"
        summary.append(dict(item=item, eligible=eligible, winners=wins, best=best,
                            gap=eligible[1]["total"] - best if len(eligible) > 1 else None,
                            held=held, excluded=sum(r["status"] == EXCLUDED for r in group),
                            verdict=verdict))
    return dict(title=doc.get("title") or "采购询价", currency=doc["currency"],
                destination=doc["destination"], threshold=threshold, rows=rows,
                summary=summary, evidence=evidence)
