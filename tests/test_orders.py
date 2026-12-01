import json
import random
import subprocess
import sys
import tempfile
import unittest
from decimal import Decimal as D
from itertools import combinations
from pathlib import Path
from xml.etree import ElementTree as ET
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT / "scripts"))
from orders import plan_orders
from pricing import compare


def sample(name):
    return json.loads((ROOT/"examples"/name).read_text(encoding="utf-8-sig"))


def materials():
    return sample("合单询价.json"), sample("合单条款.json")


def run(doc,terms,**kw):
    return plan_orders(compare(doc),terms,**kw)


def totals(report):
    return {name:p.cost if p else None for name,(p,_) in report["cases"].items()}


def synthetic(prices):
    n = len(prices[0])
    doc = dict(currency="CNY",destination="仓库",items=[],quotes=[])
    terms = dict(currency="CNY",destination="仓库",policies=[])
    for i in range(n):
        doc["items"].append(dict(sku=f"S{i}",name=f"商品{i}",spec="标准款",unit="件",
                                 qty=1,allow_overbuy=False,max_days=5))
    for v,per_sku in enumerate(prices):
        vendor=f"供应商{v}"
        refs=[]
        for i,price in enumerate(per_sku):
            if price is None:
                continue
            ref=f"V{v}-S{i}"
            doc["quotes"].append(dict(id=ref,supplier=vendor,sku=f"S{i}",spec="标准款",unit="件",
                                      currency="CNY",destination="仓库",basis="件",box_only=False,moq=1,
                                      tiers=[dict(min=1,price=price)],tax="含税",freight={"mode":"包邮"},
                                      days=1,raw="测试报价含税包邮",source=ref))
            refs.append(ref)
        if refs:
            terms["policies"].append(dict(id=f"P{v}",supplier=vendor,quotes=refs,scope="全部订单",
                                          usage="每单可用",min_goods=0,discounts=[],freight={"flat":0,"free_at":None},
                                          fee=0,source=f"P{v}",raw="模拟含税订单条款"))
    return doc,terms


class OrderTests(unittest.TestCase):
    def test_three_vendor_example_and_allocation(self):
        doc,terms=materials()
        out=run(doc,terms)
        self.assertEqual(totals(out),dict(可合可拆=D("372"),逐项分别下单=D("404"),
                                        一家一单=D("396"),至少两家分单=D("372")))
        self.assertTrue(all(proved for _,proved in out["cases"].values()))
        self.assertEqual({ref for group,ref,state,_ in out["changes"] if state=="单购未达起订额"},
                         {"B2","B3"})
        plan=out["cases"]["可合可拆"][0]
        orders={o.supplier:o for o in plan.orders}
        a=orders["梧桐纸品"]
        self.assertEqual((a.goods,a.discount,a.freight,a.fee,a.total),
                         (D(320),D(20),D(0),D(0),D(300)))
        self.assertEqual({r["q"]["id"] for r in a.rows},{"A1","A2"})
        self.assertEqual([r["q"]["id"] for r in orders["云帆商贸"].rows],["C3"])

    def test_a_cent_flips_the_best_supplier_strategy(self):
        doc,terms=materials()
        c=terms["policies"][2]
        c["freight"]["flat"]="24.00"
        out=run(doc,terms)
        self.assertEqual(totals(out)["一家一单"],D(396))
        self.assertEqual(totals(out)["至少两家分单"],D(396))
        self.assertEqual(len(out["cases"]["可合可拆"][0].orders),1)
        c["freight"]["flat"]="24.01"
        out=run(doc,terms)
        self.assertEqual(totals(out)["至少两家分单"],D("396.01"))
        self.assertEqual(totals(out)["可合可拆"],D("396"))

    def test_minimum_pre_discount_and_shipping_base_after_discount(self):
        doc,terms=synthetic([[250,70]])
        p=terms["policies"][0]
        p.update(min_goods=320,discounts=[{"at":320,"amount_off":20}],fee="1.26",
                 freight=dict(flat=18,free_at=300,basis="折后货款"))
        self.assertEqual(totals(run(doc,terms))["一家一单"],D("301.26"))
        self.assertIsNone(totals(run(doc,terms))["逐项分别下单"])
        p["freight"]["free_at"]="300.01"
        self.assertEqual(totals(run(doc,terms))["一家一单"],D("319.26"))
        p["freight"]["basis"]="折前货款"
        self.assertEqual(totals(run(doc,terms))["一家一单"],D("301.26"))
        p["min_goods"]="320.01"
        self.assertIsNone(totals(run(doc,terms))["可合可拆"])

    def test_percentage_tiers_round_once(self):
        doc,terms=synthetic([["200.01","201.19"]])
        p=terms["policies"][0]
        p.update(discounts=[{"at":100,"amount_off":2},{"at":350,"rate_off":"0.02"}])
        order=run(doc,terms)["cases"]["一家一单"][0].orders[0]
        self.assertEqual((order.goods,order.discount,order.total),(D("401.20"),D("8.02"),D("393.18")))

    def test_repeated_discount_and_once_per_batch(self):
        doc,terms=synthetic([[60]*4])
        p=terms["policies"][0]
        p["discounts"]=[dict(at=120,amount_off=30)]
        self.assertEqual(totals(run(doc,terms))["可合可拆"],D(180))
        p["usage"]="每批限一单"
        out=totals(run(doc,terms))
        self.assertEqual(out["可合可拆"],D(210))
        self.assertIsNone(out["逐项分别下单"])
        p["scope"]="仅合单"
        out=totals(run(doc,terms))
        self.assertEqual((out["可合可拆"],out["逐项分别下单"]),(D(210),D(240)))
        self.assertIsNone(out["至少两家分单"])

    def test_missing_or_explicitly_pending_rules_do_not_create_free_freight(self):
        doc,terms=synthetic([[40,35]])
        p=terms["policies"][0]
        del p["freight"]["free_at"]
        out=run(doc,terms)
        self.assertTrue(out["policies"][0].problem)
        self.assertIsNone(totals(out)["可合可拆"])
        p["freight"]={"flat":0,"free_at":None,"per_kg":2}
        self.assertIsNone(totals(run(doc,terms))["可合可拆"])
        p["scope"]="仅合单"
        self.assertEqual(totals(run(doc,terms))["可合可拆"],D(75))
        p["pending"]="待确认是否可同车"
        self.assertIsNone(totals(run(doc,terms))["一家一单"])

    def test_order_costs_can_clear_freight_but_not_product_holds(self):
        doc,terms=synthetic([[45,60]])
        q=doc["quotes"][0]
        q["freight"]={"mode":"待核"}
        q["extra_fee"]={"name":"装卸费","amount":None}
        result=compare(doc)
        self.assertIsNone(result["summary"][0]["best"])
        plan=plan_orders(result,terms)
        self.assertEqual(totals(plan)["可合可拆"],D(105))
        self.assertTrue(any(x[2]=="订单费用已核" for x in plan["changes"]))
        q["days"]=9
        self.assertIsNone(totals(run(doc,terms))["可合可拆"])
        q["days"]=1
        q["spec"]="另一种规格"
        self.assertIsNone(totals(run(doc,terms))["可合可拆"])
        doc,terms=synthetic([[5],[45],[47]])
        self.assertEqual(totals(run(doc,terms))["可合可拆"],D(45))

    def test_scopes_coverage_and_budget(self):
        doc,terms=materials()
        out=run(doc,terms,search_limit=1)
        self.assertFalse(out["cases"]["可合可拆"][1])
        self.assertIsNotNone(out["cases"]["可合可拆"][0])
        self.assertTrue(out["cases"]["一家一单"][1])
        terms["skus"]=["TP-03"]
        self.assertEqual(totals(run(doc,terms))["可合可拆"],D(72))
        self.assertIsNone(totals(run(doc,terms))["至少两家分单"])
        terms["policies"][1]["quotes"]=["A1"]
        with self.assertRaises(ValueError):
            run(doc,terms)
        doc,terms=synthetic([[20,None],[None,30]])
        self.assertEqual(totals(run(doc,terms))["至少两家分单"],D(50))
        self.assertIsNone(totals(run(doc,terms))["一家一单"])
        terms["policies"][1]["supplier"]="供应商0"
        with self.assertRaises(ValueError):
            run(doc,terms)

    def test_separate_fulfillment_groups_of_same_vendor(self):
        doc,terms=synthetic([[20,30]])
        p=terms["policies"][0]
        p["quotes"]=["V0-S0"]
        terms["policies"].append(dict(p,id="冷链仓",quotes=["V0-S1"]))
        out=totals(run(doc,terms))
        self.assertEqual(out["可合可拆"],D(50))
        self.assertIsNone(out["一家一单"])
        self.assertIsNone(out["至少两家分单"])

    def test_large_sparse_scope_and_dense_unproven_result(self):
        doc,terms=synthetic([[10]*264,[11]*264])
        terms["policies"]=[]
        out=run(doc,terms,search_limit=1)
        self.assertTrue(out["exact"])
        self.assertEqual(totals(out)["可合可拆"],D(2640))
        self.assertEqual(totals(out)["至少两家分单"],D(2641))
        doc,terms=synthetic([[10]*24,[11]*24])
        out=run(doc,terms,search_limit=100)
        self.assertFalse(out["exact"])
        best=out["cases"]["可合可拆"][0]
        self.assertEqual(len({r["q"]["sku"] for o in best.orders for r in o.rows}),24)

    def test_spreadsheet_cli_with_correction(self):
        cli=[sys.executable,"-B",str(ROOT/"scripts"/"compare.py"),str(ROOT/"examples"/"合单询价.json")]
        terms=str(ROOT/"examples"/"合单条款.json")
        with tempfile.TemporaryDirectory() as folder:
            dest=Path(folder)/"result.xlsx"
            cmd=cli+["--order-terms",terms,"--out",str(dest)]
            subprocess.run(cmd,check=True,stdout=subprocess.PIPE)
            ns={"s":"http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
            def read():
                with ZipFile(dest) as z:
                    self.assertIsNone(z.testzip())
                    wb=ET.fromstring(z.read("xl/workbook.xml"))
                    sheet=ET.fromstring(z.read("xl/worksheets/sheet1.xml"))
                    names=[s.get("name") for s in wb.findall("s:sheets/s:sheet",ns)]
                    cost=sheet.find(".//s:c[@r='K8']",ns)
                    self.assertIn("订单费用",cost.findtext("s:f",namespaces=ns))
                    return names,D(cost.findtext("s:v",namespaces=ns))
            names,cost=read()
            self.assertEqual(names,["整单比价","订单费用","配货清单","合单条款","比价结果","报价明细","异常与复核","报价依据"])
            self.assertEqual(cost,D(372))
            update=ROOT/"examples"/"合单补充.json"
            subprocess.run(cmd+["--updates",str(update)],check=True,stdout=subprocess.PIPE)
            self.assertEqual(read()[1],D(390))
            with ZipFile(dest) as z:
                self.assertIn("复询 C3",z.read("xl/worksheets/sheet8.xml").decode())


    def test_against_independent_exhaustive_order_partitions(self):
        rng=random.Random(6591)
        for case in range(32):
            n=3+case%2
            prices=[[rng.choice([25,35,45,55]) for _ in range(n)] for _ in range(2)]
            doc,terms=synthetic(prices)
            settings=[]
            for p in terms["policies"]:
                minimum=rng.choice([0,40,80])
                threshold=rng.choice([60,85])
                rebate=rng.choice([5,10,15])
                free_at=rng.choice([50,80,100])
                shipping=rng.choice([8,12,20])
                fee=rng.choice([0,2])
                once=bool(rng.randrange(2))
                post=bool(rng.randrange(2))
                settings.append((minimum,threshold,rebate,free_at,shipping,fee,once,post))
                p.update(min_goods=minimum,discounts=[{"at":threshold,"amount_off":rebate}],fee=fee,
                         freight={"flat":shipping,"free_at":free_at,"basis":"折后货款" if post else "折前货款"},
                         usage="每批限一单" if once else "每单可用")
            expected={k:None for k in ("可合可拆","逐项分别下单","一家一单","至少两家分单")}

            def check(remaining,placed):
                if not remaining:
                    cost=sum(x[2] for x in placed)
                    modes=["可合可拆"]
                    if all(len(x[1])==1 for x in placed):
                        modes.append("逐项分别下单")
                    if len(placed)==1:
                        modes.append("一家一单")
                    if len({x[0] for x in placed})>1:
                        modes.append("至少两家分单")
                    for m in modes:
                        expected[m]=cost if expected[m] is None else min(expected[m],cost)
                    return
                first,*rest=sorted(remaining)
                for k in range(len(rest)+1):
                    for extra in combinations(rest,k):
                        basket=(first,*extra)
                        for v,(minimum,threshold,rebate,free_at,shipping,fee,once,post) in enumerate(settings):
                            if once and any(s==v for s,_,_ in placed):
                                continue
                            goods=sum(prices[v][i] for i in basket)
                            if goods < minimum:
                                continue
                            net=goods-(rebate if goods >= threshold else 0)
                            paid=net+fee+(0 if (net if post else goods)>=free_at else shipping)
                            check(remaining-set(basket),placed+[(v,basket,paid)])
            check(set(range(n)),[])
            with self.subTest(case=case):
                actual=run(doc,terms)
                self.assertTrue(actual["exact"])
                self.assertEqual(totals(actual),expected)
