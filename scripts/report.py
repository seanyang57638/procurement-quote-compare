"""Fill the styled XLSX template using only the Python standard library."""
import math
import os
import re
import tempfile
import unicodedata
from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from xml.etree import ElementTree as ET
from zipfile import ZipFile

from pricing import EXCLUDED, OK, REVIEW, number
from sizes import display_size

NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
ET.register_namespace("", NS)
TEMPLATE = Path(__file__).resolve().parents[1] / "assets" / "quote-template.xlsx"
ORDER_TEMPLATE = TEMPLATE.with_name("order-template.xlsx")


def tag(name):
    return f"{{{NS}}}{name}"


@dataclass
class Formula:
    text: str
    cached: object


@dataclass
class Line:
    values: list
    alerts: tuple = ()


def col(index):
    name = ""
    while index:
        index, digit = divmod(index - 1, 26)
        name = chr(65 + digit) + name
    return name


def literal(value):
    if isinstance(value, (dict, list)):
        raise ValueError("文本或数字字段收到嵌套对象，请核实输入")
    return "" if value is None else str(value)


def put(cell, value):
    for child in list(cell):
        cell.remove(child)
    cell.attrib.pop("t", None)
    if isinstance(value, Formula):
        ET.SubElement(cell, tag("f")).text = value.text
        value = value.cached
        if value is not None:
            ET.SubElement(cell, tag("v")).text = str(value)
    elif isinstance(value, (int, float, Decimal)) and not isinstance(value, bool):
        ET.SubElement(cell, tag("v")).text = str(value)
    elif value is not None:
        text = literal(value)
        if len(text) > 32767:
            raise ValueError("单个 Excel 文本单元格超过 32767 字，请保留定位并缩短摘录")
        if re.search(r"[\x00-\x08\x0B\x0C\x0E-\x1F]", text):
            raise ValueError("文本中含 Excel 无法表示的控制字符，请核对摘录")
        cell.set("t", "inlineStr")
        node = ET.SubElement(ET.SubElement(cell, tag("is")), tag("t"))
        node.set("{http://www.w3.org/XML/1998/namespace}space", "preserve")
        node.text = text


def freight_label(q):
    f = q.get("freight") or {}
    if not isinstance(f, dict):
        return "待核"
    parts = [f.get("mode") or "待核"]
    if f.get("amount") is not None:
        parts.append(str(f["amount"]))
    if f.get("mode") == "每公斤" and q.get("weight_kg") is not None:
        parts.append(f"计费重 {q['weight_kg']} kg/单位")
    return "  ".join(parts)


FIELD_COLS = {
    "supplier": ("D",), "source": ("AA",), "spec": ("E",), "unit": ("F",),
    "actual": ("H",), "pack": ("J",), "moq": ("K",), "box_only": ("L",),
    "tiers": ("M","O"), "basis": ("N",), "currency": ("P",), "tax": ("Q","R"),
    "days": ("W",), "freight": ("U","Z"), "weight_kg": ("U","Z"),
    "size": ("E",), "cold_chain": ("AB",), "shelf_days": ("AC",), "extra_fee": ("AD","AE"),
    "price": ("O","S"), "sku": ("C",), "destination": ("Y",), "review_note": ("Y",)
}


def source_refs(q):
    return " / ".join(dict.fromkeys(s for s in (q.get("source"), q.get("latest_source")) if s))


def detail_line(r, i):
    q, item = r["q"], r["item"] or {}
    alerts = set()
    for issue in r["issues"]:
        alerts.update(FIELD_COLS[issue["field"]])
    if r["issues"]:
        alerts.add("Y")
    if r["status"] == REVIEW:
        alerts.add("X")
    factor = f"*(1+R{i})" if q.get("tax") == "未税" else ""
    divisor = f"/J{i}" if q.get("basis") == "箱" else ""
    unit = Formula(f"O{i}{factor}{divisor}", r["gross_unit"]) if r["gross_unit"] is not None else None
    goods = Formula(f"ROUND(O{i}*H{i}{factor}{divisor},2)", r["goods"]) if r["goods"] is not None else None
    total = Formula(f"ROUND(SUM(T{i}:U{i},AD{i}),2)", r["total"]) if r["total"] is not None else None
    spec = "  ".join(x for x in (q.get("spec"), display_size(q.get("size"))) if x)
    fee = q.get("extra_fee") if isinstance(q.get("extra_fee"), dict) else {}
    return Line([q["id"], q.get("sku"), q.get("supplier"), spec, q.get("unit"),
                 item.get("qty"), r["actual"], r["extra"], number(q.get("pack")),
                 number(q.get("moq")), {True:"是", False:"否"}.get(q.get("box_only")),
                 r["threshold"], q.get("basis"), r["price"], q.get("currency"), q.get("tax"),
                 number(q.get("tax_rate")), unit, goods, r["ship"], total, number(q.get("days")),
                 r["status"], "、".join(x["reason"] for x in r["issues"]), freight_label(q),
                 source_refs(q), {True:"是",False:"否"}.get(q.get("cold_chain")),
                 number(q.get("shelf_days")), r["fee"], fee.get("name")], tuple(alerts))


def detail_rows(result):
    # Keep each exact SKU contiguous in the workbook, including numeric-looking text IDs.
    order = {s["item"]["sku"]: i for i,s in enumerate(result["summary"])}
    return sorted(result["rows"], key=lambda r: order.get(r["q"].get("sku"), len(order)))


def report_sheets(result):
    rows = detail_rows(result)
    group_positions = defaultdict(list)
    for i,r in enumerate(rows,8):
        group_positions[r["q"].get("sku")].append(i)
    positions = {r["q"]["id"]: i for i, r in enumerate(rows, 8)}
    summaries = []
    for i, s in enumerate(result["summary"], 8):
        item, winners, eligible = s["item"], s["winners"], s["eligible"]
        cost = lambda r: f"'报价明细'!V{positions[r['q']['id']]}"
        counts = []
        group = group_positions[item["sku"]]
        for status, count in [(OK,len(eligible)),(REVIEW,s["held"]),(EXCLUDED,s["excluded"])]:
            if group:
                address = f"'报价明细'!X{group[0]}:X{group[-1]}"
                counts.append(Formula(f'COUNTIFS({address},"{status}")',count))
            else:
                counts.append(0)
        difference = Formula(f"ROUND({cost(eligible[1])}-{cost(eligible[0])},2)", s["gap"]) if len(eligible)>1 else None
        spec = "  ".join(x for x in (item["spec"], display_size(item.get("size"))) if x)
        constraints = ["允许起订或整箱超购" if item.get("allow_overbuy") is True else
                       "限需求数量" if item.get("allow_overbuy") is False else "超购须确认"]
        if item.get("max_days") is not None:
            constraints.append(f"到货≤{item['max_days']}天")
        if item.get("cold_chain"):
            constraints.append("须冷链")
        if item.get("min_shelf_days") is not None:
            constraints.append(f"到货余效≥{item['min_shelf_days']}天")
        summaries.append(Line([item.get("industry"), item["sku"], item["name"], spec, item["qty"], item["unit"],
                               "、".join(r["q"]["supplier"] for r in winners) or None,
                               Formula(cost(winners[0]), s["best"]) if winners else None,
                               difference, *counts, s["verdict"], "，".join(constraints)], ("N",) if not winners else ()))
    reviews = []
    for r in rows:
        q = r["q"]
        for x in r["issues"]:
            reviews.append(Line([q["id"], q.get("sku"), q.get("supplier"), x["kind"], x["reason"],
                                 x["question"], source_refs(q)],
                                ("E","F") if x["kind"] == REVIEW else ()))
    prefix = f"{result['title']}    {result['destination']}    {result['currency']}"
    return [
        (prefix + "    各 SKU 独立下单，按含税到货总额比较。报价变更后重新生成。", summaries, 3),
        (prefix + "    原价及明细金额随币种列。待核与不适用报价从最低价选择中剔除。",
         [detail_line(r,i) for i,r in enumerate(rows,8)], 4),
        (f"同规格至少三家可比时复核含税货价偏差超过 {result['threshold']:.0%} 的报价。", reviews, 2),
        ("报价号关联初始条件和历次答复。原文与来源位置均保留。", [Line(list(e)) for e in result["evidence"]], 2),
    ]


def content_lines(text, width):
    if not isinstance(text, str) or not text:
        return 1
    def width_of(line):
        return sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in line)
    return sum(max(1, math.ceil(width_of(line) / max(5, width - 2))) for line in text.split("\n"))


def worksheet(xml, note, lines, frozen, wrap):
    root = ET.fromstring(xml)
    data = root.find(tag("sheetData"))
    put(data.find(f"{tag('row')}[@r='5']/{tag('c')}[@r='B5']"), note)
    styles = []
    for i in (8, 9):
        model = data.find(f"{tag('row')}[@r='{i}']")
        styles.append({c.get("r")[:-1]: c.get("s", "0") for c in model})
        data.remove(model)
    widths = {int(c.get("min")): float(c.get("width")) for c in root.find(tag("cols"))}
    for i, line in enumerate(lines, 8):
        row = ET.SubElement(data, tag("row"), {"r":str(i), "ht":"14", "customHeight":"1"})
        height_lines = 1
        for j, value in enumerate(line.values, 2):
            c = col(j)
            style = styles[c in line.alerts][c]
            cell = ET.SubElement(row, tag("c"), {"r":c + str(i), "s":style})
            put(cell, value)
            if c in wrap:
                height_lines = max(height_lines, content_lines(value, widths[j]))
        row.set("ht", str(min(409, 14 * height_lines)))
    last = max(8, 7+len(lines))
    last_col = col(len(styles[0]))
    view = root.find(f"{tag('sheetViews')}/{tag('sheetView')}")
    pane = view.find(tag("pane"))
    pane.set("xSplit", str(frozen))
    pane.set("topLeftCell", f"{col(frozen+1)}8")
    pane.set("activePane","bottomRight")
    root.insert(list(root).index(data)+1, ET.Element(tag("autoFilter"), {"ref":f"B7:{last_col}{last}"}))
    for cf in root.findall(tag("conditionalFormatting")):
        cf.set("sqref", re.sub(r"9$", str(last), cf.get("sqref")))
    return ET.tostring(root, encoding="utf-8", xml_declaration=True)


def export_xlsx(result, filename, orders=None):
    output = Path(filename)
    if output.suffix.lower() != ".xlsx":
        raise ValueError("输出文件名须以 .xlsx 结尾")
    sheets = report_sheets(result)
    wraps = [{"E","H","N","O"},{"E","Y","Z","AA","AE"},{"G","H"},{"F","G"}]
    template = TEMPLATE
    if orders is not None:
        from order_report import order_sheets
        _, lines, frozen = sheets[0]
        sheets[0] = (f"{result['title']}    原始单项报价。执行订单条款后的单购基准及分单方案见「整单比价」。", lines, frozen)
        sheets = order_sheets(result,orders) + sheets
        wraps = [{"D","M"},{"L","M"},{"F","K"},{"G","L","M","N","O"}] + wraps
        template = ORDER_TEMPLATE
    output.parent.mkdir(parents=True, exist_ok=True)
    tmp = tempfile.NamedTemporaryFile(prefix=".quotes-", suffix=".xlsx", dir=output.parent, delete=False)
    tmp.close()
    try:
        with ZipFile(template) as src, ZipFile(tmp.name, "w") as dst:
            for info in src.infolist():
                raw = src.read(info.filename)
                match = re.fullmatch(r"xl/worksheets/sheet(\d+)\.xml", info.filename)
                if match:
                    index = int(match[1]) - 1
                    raw = worksheet(raw, *sheets[index], wraps[index])
                dst.writestr(info, raw)
        os.replace(tmp.name, output)
    finally:
        Path(tmp.name).unlink(missing_ok=True)
