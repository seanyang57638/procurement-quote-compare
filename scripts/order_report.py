"""Build the four order-comparison views over the same quote evidence."""
from collections import Counter

from pricing import ZERO, canonical
from report import Formula, Line, detail_rows, source_refs


def total_link(sheet, column, start, end, cached):
    ref = f"'{sheet}'!{column}{start}"
    if end != start:
        ref = f"SUM({ref}:{column}{end})"
    return Formula(ref,cached)


def strategy_status(plan, proven):
    if plan:
        return "已核最低" if proven else "可行，尚未证明最优"
    return "已核条件下不可行" if proven else "尚未找到完整方案"


def rule_lines(order_result):
    lines = []
    for p in order_result["policies"]:
        r = p.record
        bands = []
        if not p.problem:
            for at,mode,value in reversed(p.bands):
                bands.append(f"满 {at:f} 减 {value:f}" if mode == "amount_off"
                             else f"满 {at:f} 减免 {value*100:f}%")
        # Keep long lists of covered quotes readable and retain every identifier.
        ids = r["quotes"]
        for offset in range(0,len(ids),10):
            covered = " / ".join(ids[offset:offset+10])
            if offset:
                lines.append(Line([p.id,r["supplier"],r["scope"],None,None,None,None,None,None,None,
                                   "报价范围续",covered,None,None]))
                continue
            if p.problem:
                values = [None] * 6
            else:
                values = [p.minimum,"，".join(bands) or "无整单优惠",p.freight,p.free_at,
                          p.basis if p.free_at is not None else "按基础运费",p.fee]
            state = "待确认" if p.problem else "已核"
            evidence = str(r.get("raw") or "")
            if p.problem:
                evidence = f"{p.problem}。{evidence}"
            lines.append(Line([p.id,r["supplier"],r["scope"],r.get("usage"),*values,state,covered,
                               r.get("source"),evidence],("L","O") if p.problem else ()))
    for rule,ref,state,reason in order_result["changes"]:
        lines.append(Line([rule,None,None,None,None,None,None,None,None,None,state,ref,None,reason],
                          ("L",) if state in ("报价未入选","未达起订额") else ()))
    return lines


def order_sheets(result, order_result):
    positions = {r["q"]["id"]:i for i,r in enumerate(detail_rows(result),8)}
    choices = order_result["cases"]
    plan_ids, spans = {}, {}
    orders, allocations, summary = [], [], []
    for plan, _ in choices.values():
        if not plan or plan.keys in plan_ids:
            continue
        pid = f"FA-{len(plan_ids)+1:02d}"
        plan_ids[plan.keys] = pid
        start = 8+len(orders)
        for i,order in enumerate(plan.orders,1):
            oid = f"{pid}-{i:02d}"
            first = 8+len(allocations)
            for row in order.rows:
                q, item = row["q"], row["item"]
                goods = Formula(f"'报价明细'!T{positions[q['id']]}",row["goods"])
                allocations.append(Line([pid,oid,order.supplier,item["sku"],item["name"],row["actual"],
                                         item["unit"],goods,q["id"],source_refs(q)]))
            r = 8+len(orders)
            linked_goods = total_link("配货清单","I",first,7+len(allocations),order.goods)
            net = Formula(f"ROUND(F{r}-G{r},2)",order.goods-order.discount)
            paid = Formula(f"ROUND(SUM(H{r}:J{r}),2)",order.total)
            orders.append(Line([pid,oid,order.supplier,len(order.rows),linked_goods,order.discount,
                                net,order.freight,order.fee,paid,order.rule or "单项报价",order.note]))
        spans[pid] = (start,7+len(orders))

    baseline, base_proven = choices["逐项分别下单"]
    baseline_row = 8 + list(choices).index("逐项分别下单")
    for r,(title,(plan,proven)) in enumerate(choices.items(),8):
        state = strategy_status(plan,proven)
        if not plan:
            summary.append(Line([title,None,state,None,None,None,None,None,None,None,None,None],("D",)))
            continue
        pid = plan_ids[plan.keys]
        first,last = spans[pid]
        costs = []
        for column,key in [("F","goods"),("G","discount"),("I","freight"),("J","fee"),("K","total")]:
            cached = sum((getattr(o,key) for o in plan.orders),ZERO)
            costs.append(total_link("订单费用",column,first,last,cached))
        discount_vs_baseline = None
        if baseline and base_proven:
            discount_vs_baseline = Formula(f"ROUND($K${baseline_row}-K{r},2)",baseline.cost-plan.cost)
        vendors = Counter(canonical(o.supplier) for o in plan.orders)
        notes = []
        for order in plan.orders[:4]:
            names = [x["item"]["name"] for x in order.rows[:3]]
            contents = "＋".join(names)
            if len(order.rows) > 3:
                contents += f"等 {len(order.rows)} 项"
            notes.append(f"{order.supplier}（{contents}）")
        if len(plan.orders) > 4:
            notes.append(f"共 {len(plan.orders)} 单，见配货清单")
        summary.append(Line([title,pid,state,len(plan.orders),len(vendors),*costs,discount_vs_baseline,
                             " / ".join(notes)],("D",) if not proven else ()))

    note = (f"{result['destination']}    {result['currency']}    {len(order_result['skus'])} 个 SKU。"
            "每个 SKU 整笔分配，同价优先订单较少的方案。")
    if not order_result["exact"]:
        note += "  本轮达到搜索预算，未证最优的结果已标明。"
    if any(p.problem for p in order_result["policies"]):
        note += "  有订单条款待确认。"
    return [
        (note,summary,2),
        ("每个方案号只展开一次。折后货款加实际运费和附加费得到订单实付。",orders,3),
        ("按方案号和单号筛选可查看每个 SKU 的供应商、采购数量及报价依据。",allocations,3),
        ("条款以所列报价、供货主体和收货地为范围。门槛使用含税货款，费用按订单核收。",rule_lines(order_result),2),
    ]
