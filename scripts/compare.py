"""Run a standardized supplier quotation batch and write a versioned report."""
import argparse
import json
import sys
from pathlib import Path
from pricing import compare
from report import ORDER_TEMPLATE, TEMPLATE, export_xlsx
from orders import DEFAULT_LIMIT, plan_orders


def main():
    parser = argparse.ArgumentParser(description="采购报价比较与补充答复重算")
    parser.add_argument("input", type=Path, help="结构化需求与原始报价 JSON")
    parser.add_argument("--updates", type=Path, help="按时间排序的补充事件 JSON")
    parser.add_argument("--order-terms", type=Path, help="供应商订单条款 JSON，启用整单与跨供应商分单比价")
    parser.add_argument("--search-limit", type=int, help="组合搜索工作量上限，默认 150000")
    parser.add_argument("--out", type=Path, required=True, help="结果工作簿 .xlsx")
    args = parser.parse_args()
    if args.search_limit is not None and not args.order_terms:
        parser.error("--search-limit 需要同时提供 --order-terms")
    if args.out.resolve() in [p.resolve() for p in (args.input,args.updates,args.order_terms,TEMPLATE,ORDER_TEMPLATE) if p]:
        parser.error("输出路径与输入或母版冲突")
    try:
        doc = json.loads(args.input.read_text(encoding="utf-8-sig"))
        events = json.loads(args.updates.read_text(encoding="utf-8-sig")) if args.updates else []
        if not isinstance(events, list):
            raise ValueError("补充答复文件必须为数组")
        result = compare(doc, events)
        orders = None
        if args.order_terms:
            terms = json.loads(args.order_terms.read_text(encoding="utf-8-sig"))
            orders = plan_orders(result, terms, DEFAULT_LIMIT if args.search_limit is None else args.search_limit)
        export_xlsx(result, args.out, orders)
    except (OSError, ValueError) as exc:
        parser.exit(2, f"生成失败：{exc}\n")
    print(f"{len(result['summary'])} 个 SKU，{len(result['rows'])} 条报价，{len(events)} 条补充。")
    if orders is not None:
        for title,(plan,proven) in orders["cases"].items():
            if plan:
                status = "已核最低" if proven else "已核可行，尚未证明最优"
                print(f"{title}  {plan.cost:.2f} {result['currency']}  {len(plan.orders)} 单  {status}")
            else:
                print(f"{title}  " + ("已核条件下无可行方案" if proven else "尚未找到完整方案"))
        return 0
    for s in result["summary"]:
        who = "、".join(r["q"]["supplier"] for r in s["winners"])
        amount = f"{s['best']:.2f} {result['currency']}" if s["best"] is not None else "—"
        print(f"{s['item']['sku']}  {who or '—'}  {amount}  {s['verdict']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
