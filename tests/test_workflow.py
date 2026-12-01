import csv
import json
import sys
import tempfile
import unittest
from copy import deepcopy
from decimal import Decimal as D
from pathlib import Path
from xml.etree import ElementTree as ET
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from pricing import EXCLUDED, OK, REVIEW, compare
from report import NS, export_xlsx
from sizes import size_issue


def example(name):
    return json.loads((ROOT / "examples" / name).read_text(encoding="utf-8-sig"))


def index(result, key="id"):
    return {r["q"][key]:r for r in result["rows"]}


def decisions(result):
    return {s["item"]["sku"]:([r["q"]["id"] for r in s["winners"]],s["best"]) for s in result["summary"]}


def one():
    data = example("quotes.json")
    data["items"] = [data["items"][0]]
    data["quotes"] = [data["quotes"][1]]
    return data, data["items"][0], data["quotes"][0]


def sheet_cells(file, number):
    with ZipFile(file) as z:
        assert z.testzip() is None
        sheet = ET.fromstring(z.read(f"xl/worksheets/sheet{number}.xml"))
    cells = {e.get("r"):e for e in sheet.iter(f"{{{NS}}}c")}
    return sheet, cells


def value(cells, address):
    c = cells[address]
    return c.findtext(f"{{{NS}}}v") or c.findtext(f"{{{NS}}}is/{{{NS}}}t")


class ProcurementTests(unittest.TestCase):
    def test_initial_and_corrected_decisions(self):
        raw = example("quotes.json")
        initial = compare(raw)
        revised = compare(raw, example("clarifications.json"))
        expected = {
            "BX-01":(["Q02"],D("492.00")), "TP-02":(["Q06"],D("572.40")),
            "FD-03":(["Q09"],D("318.00")), "HC-04":(["Q12"],D("288.00")),
            "PK-05":(["Q17"],D("272.00")), "PK-06":(["Q18"],D("64.00")),
            "AP-07":(["Q21"],D("720.00")), "SH-08":(["Q23"],D("960.00")),
        }
        self.assertEqual(decisions(initial),expected)
        expected.update({"BX-01":(["Q03"],D("473.00")), "FD-03":(["Q11"],D("302.00"))})
        self.assertEqual(decisions(revised),expected)
        self.assertEqual(len(initial["evidence"]),24)
        self.assertEqual(len(revised["evidence"]),26)
        self.assertEqual(compare(raw)["evidence"],initial["evidence"])
        self.assertIsNone(index(initial)["Q03"]["total"])
        self.assertIsNone(index(initial)["Q11"]["total"])
        self.assertEqual([index(revised)[key]["status"] for key in ("Q04","Q05","Q07","Q08","Q10","Q13","Q16","Q19","Q22","Q24")],
                         [REVIEW,EXCLUDED,EXCLUDED,REVIEW,EXCLUDED,REVIEW,REVIEW,REVIEW,REVIEW,REVIEW])
        self.assertEqual([index(revised)["Q01"][k] for k in ("actual","extra","threshold","price","total")],
                         [120,20,120,D("105.60"),D("528.00")])
        self.assertEqual([index(revised)["Q06"][k] for k in ("goods","ship","fee")],[D("542.4"),D("30"),D("0")])

    def test_quantity_and_freight_boundaries(self):
        doc,item,q = one()
        q.update(basis="箱",pack=24,box_only=True,moq=24,tiers=[{"min":1,"price":"99"},{"min":120,"price":"91"}])
        q["freight"] = {"mode":"每箱","amount":"3.50"}
        item["qty"]=96
        a=compare(doc)["rows"][0]
        self.assertEqual((a["threshold"],a["ship"],a["total"]),(1,D("14"),D("410")))
        item["qty"]=97
        a=compare(doc)["rows"][0]
        self.assertEqual((a["actual"],a["threshold"],a["ship"],a["total"]),(120,120,D("17.5"),D("472.5")))
        item["allow_overbuy"]=False
        self.assertEqual(compare(doc)["rows"][0]["status"],EXCLUDED)
        item["allow_overbuy"]=None
        self.assertEqual(compare(doc)["rows"][0]["status"],REVIEW)
        q["box_only"]=False
        item["qty"]=120
        q["moq"]=150
        self.assertEqual(compare(doc)["rows"][0]["actual"],150)
        q["pack"]=None
        self.assertIsNone(compare(doc)["rows"][0]["total"])

    def test_zero_blank_and_source_gates(self):
        doc,item,q=one()
        for field,missing in [("currency","USD"),("destination","南京"),("source",""),("tiers",[{"min":1,"price":0}]),("tax","待核"),("box_only",None),("days",None)]:
            with self.subTest(field=field):
                changed=deepcopy(doc)
                changed["quotes"][0][field]=missing
                self.assertFalse(compare(changed)["summary"][0]["winners"])
        for mode in ("整单","每件","每公斤"):
            q["freight"]={"mode":mode,"amount":0}
            q["weight_kg"]=1
            self.assertEqual(compare(doc)["rows"][0]["ship"],D(0))
        q["weight_kg"]=None
        self.assertIsNone(compare(doc)["rows"][0]["total"])
        q["freight"]={"mode":"待核"}
        s=compare(doc)["summary"][0]
        self.assertEqual((s["best"],s["verdict"]),(None,"无可比报价"))
        doc["quotes"]=[]
        self.assertEqual(compare(doc)["summary"][0]["verdict"],"尚无报价")

    def test_duplicates_ties_and_unmatched_sku(self):
        doc,item,q=one()
        q2=dict(q,id="T2",supplier="乙")
        doc["quotes"].append(q2)
        self.assertEqual(compare(doc)["summary"][0]["verdict"],"并列最低")
        self.assertEqual(compare(doc)["summary"][0]["gap"],D(0))
        q2["supplier"]=q["supplier"]
        self.assertTrue(all(r["status"]==REVIEW for r in compare(doc)["rows"]))
        q2["sku"]="?"
        self.assertEqual(index(compare(doc))["T2"]["status"],REVIEW)
        q2["id"]=q["id"]
        with self.assertRaisesRegex(ValueError,"重复"):
            compare(doc)

    def test_confirmed_outlier_rechecks_on_price_revision(self):
        doc=example("quotes.json")
        event={"id":"Q04","source":"供应商核价","raw":"确认该箱价有效。","set":{"price_confirmed":True}}
        self.assertEqual(index(compare(doc,[event]))["Q04"]["status"],OK)
        change=dict(event,raw="新报 12 元/箱。",set={"tiers":[{"min":1,"price":12}]})
        self.assertEqual(index(compare(doc,[event,change]))["Q04"]["status"],REVIEW)
        with self.assertRaises(ValueError):
            compare(doc,[dict(event,source="")])
        with self.assertRaises(ValueError):
            compare(doc,[dict(event,id="NONEXISTENT")])

    def test_cold_chain_shelf_life_and_physical_packaging(self):
        doc=example("quotes.json")
        food=next(q for q in doc["quotes"] if q["id"]=="Q09")
        food.update(cold_chain=False)
        self.assertEqual(index(compare(doc))["Q09"]["status"],EXCLUDED)
        food.update(cold_chain=None,shelf_days=None)
        reasons={i["field"] for i in index(compare(doc))["Q09"]["issues"]}
        self.assertTrue({"cold_chain","shelf_days"} <= reasons)
        food.update(cold_chain=True,shelf_days=90)
        self.assertEqual(index(compare(doc))["Q09"]["status"],OK)
        food["extra_fee"]={"name":"冷链","amount":None}
        self.assertIsNone(index(compare(doc))["Q09"]["total"])
        food["extra_fee"]["amount"]=0
        self.assertEqual(index(compare(doc))["Q09"]["total"],D("306"))

    def test_size_catalog_and_mismatches(self):
        with (ROOT/"examples"/"电商规格表.csv").open(encoding="utf-8-sig",newline="") as f:
            rows=list(csv.DictReader(f))
        self.assertEqual(len(rows),31)
        for r in rows:
            kind=r["品类"]
            with self.subTest(code=r["规格代码"]):
                if kind in ("纸箱","快递袋"):
                    a=dict(type=kind,basis=r["口径"],unit="mm",length=int(r["长"]),width=int(r["宽"]))
                    axis="height" if kind=="纸箱" else "flap"
                    a[axis]=int(r["高"] or r["封舌"])
                    b=dict(a,unit="cm")
                    for key in ("length","width",axis):
                        b[key]=D(a[key])/10
                    if kind=="快递袋":
                        b.update(basis="含舌总长",length=b["length"]+b["flap"])
                    self.assertIsNone(size_issue(a,b))
                    b["length"]+=1
                    self.assertIsNotNone(size_issue(a,b))
                    a["tolerance_mm"]=10
                    self.assertIsNone(size_issue(a,b))
                    b["basis"]="外径" if kind=="纸箱" else "未知"
                    self.assertIsNotNone(size_issue(a,b))
                else:
                    a=dict(type=kind,chart=r["尺码表"],label=r["尺码"],system=r["体系"])
                    self.assertIsNone(size_issue(a,dict(a)))
                    self.assertIsNotNone(size_issue(a,dict(a,chart="另一张表")))
                    if kind=="鞋码":
                        self.assertIsNotNone(size_issue(a,dict(a,system="US")))
        a=dict(type="服装",chart="同版",label="2XL")
        self.assertIsNotNone(size_issue(a,dict(a,label="XXL")))
        a["aliases"]=["XXL"]
        self.assertIsNone(size_issue(a,dict(a,label="XXL")))

    def test_xlsx_evidence_and_missing_freight(self):
        doc=example("quotes.json")
        with tempfile.TemporaryDirectory() as td:
            for filename,events,winner,cost in [("first.xlsx",[],"北辰办公","492"),("next.xlsx",example("clarifications.json"),"云帆商贸","473")]:
                path=Path(td)/filename
                export_xlsx(compare(doc,events),path)
                a,c=sheet_cells(path,1)
                self.assertEqual(value(c,"H8"),winner)
                self.assertEqual(D(value(c,"I8")),D(cost))
                self.assertIn("报价明细",c["I8"].findtext(f"{{{NS}}}f"))
                self.assertIsNotNone(a.find(f"{{{NS}}}autoFilter"))
                b,detail=sheet_cells(path,2)
                self.assertIsNotNone(b.find(f"{{{NS}}}conditionalFormatting"))
                self.assertEqual(value(detail,"V10") is None,not events)
                _,e=sheet_cells(path,4)
                self.assertEqual(value(e,"B31"),"Q24")
                if events:
                    self.assertEqual(value(e,"B33"),"Q11")

    def test_structured_batch_32_suppliers_264_skus(self):
        sample=example("quotes.json")
        doc=dict(title="合成批量测试",currency="CNY",destination="苏州",items=[],quotes=[])
        suppliers=set()
        for i in range(264):
            item=dict(sample["items"][i%8],sku=f"TEST-{i:03d}",qty=100,allow_overbuy=False)
            doc["items"].append(item)
            for j in range(3):
                supplier=f"模拟供应商{(i+j)%32:02d}"
                suppliers.add(supplier)
                q=dict(id=f"Q-{i}-{j}",supplier=supplier,sku=item["sku"],spec=item["spec"],
                       unit=item["unit"],size=item.get("size"),currency="CNY",destination="苏州",
                       basis="件",box_only=False,moq=1,tiers=[dict(min=1,price=10+j)],
                       tax="含税",freight=dict(mode="包邮"),days=1,cold_chain=True,shelf_days=120,
                       source=f"合成数据行 {i*3+j+1}",raw=f"对应 SKU 单价为 {10+j}，含税包邮。")
                doc["quotes"].append(q)
        result=compare(doc)
        self.assertEqual((len(suppliers),len(result["summary"]),len(result["rows"])),(32,264,792))
        for i,s in enumerate(result["summary"]):
            self.assertEqual((s["winners"][0]["q"]["id"],s["best"],s["gap"]),(f"Q-{i}-0",D(1000),D(100)))
        with tempfile.TemporaryDirectory() as td:
            path=Path(td)/"batch.xlsx"
            export_xlsx(result,path)
            _,c=sheet_cells(path,1)
            self.assertEqual(value(c,"C271"),"TEST-263")
            self.assertEqual(D(value(c,"I271")),D(1000))
            _,c=sheet_cells(path,2)
            self.assertEqual(value(c,"B799"),"Q-263-2")
            self.assertEqual(D(value(c,"V799")),D(1200))


if __name__=="__main__":
    unittest.main()
